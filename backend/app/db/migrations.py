"""Schema migrations for the control database and every instance database.

Why not Alembic
---------------
The deployment evolves two kinds of database: one control database holding the
instance registry, and one database per knowledge base. Alembic's single
``alembic_version`` table per database works for the first and is workable for
the second, but it brings a ``env.py``, a versions directory and a CLI that each
have to be taught about the per-instance URL. This project needs three things
from its migrations, in this order:

1. **Idempotence.** ``init_db`` runs on every boot, in several worker processes,
   against databases that may already be current.
2. **Baseline adoption.** Existing deployments were created with
   ``create_all`` and have no migration history. They must be adopted without
   re-running DDL that would fail.
3. **Auditability.** *What* ran, *when*, and whether the file changed afterwards.

So the runner is deliberately small: an ordered list of named, checksummed
steps, a ``schema_migrations`` ledger, and a PostgreSQL advisory lock so two
workers cannot apply the same step simultaneously. A step is either a list of
SQL statements (each ``IF NOT EXISTS``-safe) or a callable.

Scopes
------
A migration declares the scope it applies to:

* ``control``  — control database only.
* ``instance`` — every instance database (and a newly provisioned one).
* ``both``     — either kind of database.

``run(engine, scope)`` applies every step whose scope matches.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, List, Optional, Sequence

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

log = logging.getLogger(__name__)

# One stable advisory-lock key for "apply migrations". Any constant works as
# long as it is the same in every process; it must not collide with the
# per-site discovery locks (derived from a sha256 of the site id).
MIGRATION_LOCK_KEY = 728411

# How long to wait for the lock before giving up.
#
# A blocking ``pg_advisory_lock`` has no timeout, so a migrator that died while
# holding the lock — or a container that was killed rather than stopped — leaves
# every subsequent boot waiting forever with no diagnostic. A bounded wait turns
# that into an error a human can act on ("another process is migrating; check
# pg_stat_activity"). Thirty seconds is comfortably longer than any real
# migration in this repository.
MIGRATION_LOCK_TIMEOUT_SECONDS = 30

# Advisory locks in PostgreSQL are CLUSTER-wide, not per-database: a lock taken
# in `metamorph` blocks the same key in `metamorph_test`. That is the wrong
# granularity here — the serialisation this needs is "two workers migrating the
# SAME database", and a stuck lock in one knowledge base must not stall the
# others or the control database. So the second key component is the database
# name, which keeps the guarantee per database and removes the coupling.
LOCK_KEY_SQL = "hashtext(current_database())"
TRY_LOCK_SQL = f"SELECT pg_try_advisory_xact_lock(:k, {LOCK_KEY_SQL})"
LOCK_SQL = f"SELECT pg_advisory_xact_lock(:k, {LOCK_KEY_SQL})"


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    scope: str = "both"
    statements: Sequence[str] = field(default_factory=tuple)
    apply: Optional[Callable[[Engine], None]] = None

    @property
    def checksum(self) -> str:
        """A digest of the step's own definition.

        Recorded on apply; a later run that computes a different digest for an
        already-applied version is a fatal error, because it means the file was
        edited after it shipped and the database no longer matches the code.

        **Limitation, deliberate:** for a callable step the digest covers the
        function's *name*, not its body. Hashing the body would change the
        checksum of every existing baseline on the next release and refuse every
        deployed database. The consequence is a rule for authors: **a callable
        migration must be idempotent and self-healing** (create-if-absent), so
        re-running it is always safe even if its body changed. Statement
        migrations already have that property by construction.
        """
        payload = self.version + "|" + self.name + "|" + "|".join(self.statements)
        if self.apply is not None:
            payload += "|" + getattr(self.apply, "__qualname__", "callable")
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class MigrationError(RuntimeError):
    pass


# ----------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------
def _create_instance_tables(*table_names: str) -> Callable[[Engine], None]:
    """Return a migration step that creates named ``kb_*`` tables if absent.

    Used instead of raw DDL so a new table's definition lives in exactly one
    place (the model) and the migration cannot drift from it. ``create_all`` with
    an explicit table list is idempotent and creates foreign-key targets in the
    right order.
    """

    def apply(engine: Engine) -> None:
        from app.models.sql.kb import KBBase

        tables = [KBBase.metadata.tables[name] for name in table_names]
        KBBase.metadata.create_all(bind=engine, tables=tables)

    return apply


def _create_control_tables(*table_names: str) -> Callable[[Engine], None]:
    """Create named tables in the control database, if absent."""

    def apply(engine: Engine) -> None:
        import app.models.sql.auth  # noqa: F401  (registers the tables)
        from app.models.sql.base import Base

        tables = [Base.metadata.tables[name] for name in table_names]
        Base.metadata.create_all(bind=engine, tables=tables)

    return apply


def _seed_settings_catalog(engine: Engine) -> None:
    """Document every setting in the control database's ``app_settings`` table.

    ``app.core.settings_catalog`` is the source of truth: each row carries the
    key, default, type/scope/secret metadata, description and category. The
    seeder upserts by key, so applying this step to a database that already has
    partial rows heals them instead of duplicating or failing.
    """
    from app.core.settings_catalog import seed_app_settings

    seed_app_settings(engine)


# Tables that belonged to the retired single-tenant pipeline. The code that read
# them is gone; this migration removes the empty ones so the control database
# only carries the schema the application still uses.
LEGACY_TABLES = (
    "website_topics",
    "discovered_files",
    "scrape_sessions",
    "ingestion_jobs",
    "websites",
    "topics",
    "crawler_settings",
    "notification_settings",
    "team_members",
    "teams",
    "users",
    "wiki_blocks",
    "block_provenance",
    "validation_cards",
    "discussion_comments",
    "discussion_threads",
    "search_index",
    "knowledge_cards",
    "knowledge_card_embeddings",
    "kg_relationships",
    "kg_entities",
    # The legacy vector store also created document_embeddings in the control
    # database. Knowledge bases now own that table per instance database.
    "document_embeddings",
)


def _drop_legacy_tables(engine: Engine) -> None:
    """Drop the retired single-tenant tables when they hold no rows.

    A table with rows is left in place and logged: removing code is not a reason
    to destroy data that may still be wanted for an export. Empty tables are
    dropped with CASCADE; running this on a database that never had them is a
    no-op.
    """
    with engine.begin() as conn:
        for table in LEGACY_TABLES:
            exists = conn.execute(
                text("SELECT to_regclass(:t)"), {"t": f"public.{table}"}
            ).scalar()
            if exists is None:
                continue
            count = conn.execute(text(f'SELECT count(*) FROM "{table}"')).scalar() or 0
            if count:
                log.warning(
                    "Legacy table %s still holds %s row(s); left in place", table, count
                )
                continue
            conn.execute(text(f'DROP TABLE IF EXISTS "{table}" CASCADE'))
            log.info("Dropped legacy table %s", table)


def _baseline(engine: Engine) -> None:
    """Install the baseline schema.

    On a fresh database this creates every table the models declare. On an
    existing database ``create_all`` is a no-op, which is exactly the adoption
    path: the deployment keeps its schema and simply gains a ledger row.
    """
    # NOTE: the models' base, not ``app.database.Base``. Those were two separate
    # declarative bases with two separate metadata registries; using the wrong
    # one silently creates nothing. There is now exactly one (see
    # app/database.py, which imports it).
    from app.models.sql.base import Base

    # Every model module must be imported for ``create_all`` to see its tables:
    # SQLAlchemy only knows about classes that have been defined. A module added
    # later (auth, here) that is not listed produces a database missing that
    # module's tables -- which surfaces as a runtime "relation does not exist"
    # at the first query, not at startup.
    import app.models.sql.auth  # noqa: F401  (registers app_users, sessions, members)
    import app.models.sql.settings  # noqa: F401  (registers app_settings)

    Base.metadata.create_all(bind=engine)


def _baseline_instance(engine: Engine) -> None:
    from app.models.sql.kb import KBBase

    KBBase.metadata.create_all(bind=engine)


MIGRATIONS: List[Migration] = [
    Migration(
        version="0001",
        name="baseline",
        scope="control",
        apply=_baseline,
    ),
    Migration(
        version="0001",
        name="baseline",
        scope="instance",
        apply=_baseline_instance,
    ),
    Migration(
        version="0002",
        name="kb_extraction_state",
        scope="instance",
        statements=(
            "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_state VARCHAR(20) NOT NULL DEFAULT 'pending'",
            "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_version INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_error TEXT",
            "CREATE INDEX IF NOT EXISTS ix_kb_registry_documents_extraction_state "
            "ON kb_registry_documents (instance_id, extraction_state)",
        ),
    ),
    Migration(
        version="0003",
        name="kb_card_locks",
        scope="instance",
        statements=(
            "ALTER TABLE kb_wiki_pages ADD COLUMN IF NOT EXISTS locked_by VARCHAR(120)",
            "ALTER TABLE kb_wiki_pages ADD COLUMN IF NOT EXISTS locked_at TIMESTAMP WITH TIME ZONE",
            "ALTER TABLE kb_wiki_pages ADD COLUMN IF NOT EXISTS lock_comment TEXT",
            "ALTER TABLE kb_wiki_pages DROP CONSTRAINT IF EXISTS ck_kb_wiki_pages_lock",
            "ALTER TABLE kb_wiki_pages ADD CONSTRAINT ck_kb_wiki_pages_lock "
            "CHECK (locked_by IS NULL OR (locked_at IS NOT NULL AND lock_comment IS NOT NULL))",
        ),
    ),
    Migration(
        version="0004",
        name="kb_resource_relations_and_freshness",
        scope="instance",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS kb_resource_relations (
                id VARCHAR(64) PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL REFERENCES kb_instances(id) ON DELETE CASCADE,
                from_type VARCHAR(40) NOT NULL,
                from_id VARCHAR(64) NOT NULL,
                relation_type VARCHAR(40) NOT NULL,
                to_type VARCHAR(40) NOT NULL,
                to_id VARCHAR(64) NOT NULL,
                origin VARCHAR(20) NOT NULL DEFAULT 'human',
                status VARCHAR(20) NOT NULL DEFAULT 'confirmed',
                note TEXT,
                created_by VARCHAR(120) NOT NULL DEFAULT 'system',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                CONSTRAINT uq_kb_relation_edge UNIQUE (instance_id, from_type, from_id, relation_type, to_type, to_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_kb_relation_from ON kb_resource_relations (instance_id, from_type, from_id)",
            "CREATE INDEX IF NOT EXISTS ix_kb_relation_to ON kb_resource_relations (instance_id, to_type, to_id)",
            """
            CREATE TABLE IF NOT EXISTS kb_freshness_rules (
                id VARCHAR(64) PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL REFERENCES kb_instances(id) ON DELETE CASCADE,
                name VARCHAR(200) NOT NULL,
                max_age_days INTEGER NOT NULL,
                entity_type VARCHAR(120),
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS kb_resource_freshness (
                id VARCHAR(64) PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL REFERENCES kb_instances(id) ON DELETE CASCADE,
                page_id VARCHAR(64) NOT NULL REFERENCES kb_wiki_pages(id) ON DELETE CASCADE,
                rule_id VARCHAR(64),
                status VARCHAR(20) NOT NULL DEFAULT 'stale',
                reason VARCHAR(40) NOT NULL DEFAULT 'rule_run',
                marked_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                cleared_at TIMESTAMP WITH TIME ZONE,
                CONSTRAINT uq_kb_freshness_page_rule UNIQUE (page_id, rule_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_kb_freshness_instance ON kb_resource_freshness (instance_id, status)",
        ),
    ),
    Migration(
        version="0005",
        name="kb_search_settings_and_cosine_index",
        scope="instance",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS kb_instance_settings (
                instance_id VARCHAR(64) PRIMARY KEY REFERENCES kb_instances(id) ON DELETE CASCADE,
                search JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_by VARCHAR(120)
            )
            """,
            # The cosine index on document_embeddings is created with the table
            # by vectors.ensure_schema, because the column's width is
            # deployment-specific (VECTOR_DIMENSIONS) and the table may not exist
            # yet when this runner executes. Keeping it there means one owner for
            # the vector schema.
        ),
    ),
    Migration(
        version="0006",
        name="kb_evaluation",
        scope="instance",
        apply=_create_instance_tables(
            "kb_eval_datasets",
            "kb_eval_cases",
            "kb_eval_experiments",
            "kb_eval_runs",
            "kb_eval_results",
        ),
    ),
    Migration(
        version="0007",
        name="kb_chunk_section_type",
        scope="instance",
        statements=(
            "ALTER TABLE kb_chunks ADD COLUMN IF NOT EXISTS section_type VARCHAR(40) NOT NULL DEFAULT 'other'",
            "ALTER TABLE kb_chunks ADD COLUMN IF NOT EXISTS section_type_source VARCHAR(20) NOT NULL DEFAULT 'default'",
            "CREATE INDEX IF NOT EXISTS ix_kb_chunks_section_type "
            "ON kb_chunks (instance_id, section_type)",
        ),
    ),
    Migration(
        version="0008",
        name="kb_llm_usage",
        scope="instance",
        apply=_create_instance_tables("kb_llm_usage"),
        statements=(
            "CREATE INDEX IF NOT EXISTS ix_kb_llm_usage_instance_time "
            "ON kb_llm_usage (instance_id, created_at)",
        ),
    ),
    Migration(
        version="0009",
        name="kb_instance_governance_settings",
        scope="instance",
        statements=(
            "ALTER TABLE kb_instance_settings "
            "ADD COLUMN IF NOT EXISTS governance JSON NOT NULL DEFAULT '{}'",
        ),
    ),
    Migration(
        version="0010",
        name="kb_model_providers",
        scope="instance",
        # create_all also creates the model's declared indexes, so no separate
        # statement is needed — one owner for the table's shape.
        apply=_create_instance_tables("kb_model_providers"),
    ),
    Migration(
        version="0011",
        name="auth_hardening",
        scope="control",
        # Create first, then alter: a control database adopted before the auth
        # tables existed must be healed here, not fail on the first ALTER.
        apply=_create_control_tables(
            "app_users", "app_user_sessions", "kb_instance_members", "app_auth_events"
        ),
        statements=(
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS password_history JSON NOT NULL DEFAULT '[]'",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS failed_attempts INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP WITH TIME ZONE",
            """
            CREATE TABLE IF NOT EXISTS app_auth_events (
                id VARCHAR(64) PRIMARY KEY,
                email VARCHAR(320),
                user_id VARCHAR(64),
                event VARCHAR(40) NOT NULL,
                reason VARCHAR(120),
                client_ip VARCHAR(64),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
            """,
        ),
    ),
    Migration(
        version="0012",
        name="kb_result_ratings",
        scope="instance",
        apply=_create_instance_tables("kb_result_ratings"),
    ),
    # Strategic frameworks: the vocabulary a document is scored against.
    # A component is a classification dimension, not a graph entity — Kakuma is
    # an entity; "GCM objective 7" is a dimension to rank documents along.
    Migration(
        version="0013",
        name="kb_strategic_frameworks",
        scope="instance",
        apply=_create_instance_tables(
            "kb_frameworks", "kb_framework_components", "kb_framework_links"
        ),
    ),
    Migration(
        version="0014",
        name="kb_document_mappings",
        scope="instance",
        apply=_create_instance_tables("kb_mapping_runs", "kb_document_mappings"),
    ),
    Migration(
        version="0015",
        name="kb_chunk_corrections",
        scope="instance",
        apply=_create_instance_tables("kb_chunk_corrections"),
    ),
    Migration(
        version="0016",
        name="kb_site_crawl_profile",
        scope="instance",
        # Per-site crawl posture. Defaults to the polite profile, so every
        # existing site keeps exactly the behaviour it had before this column
        # existed.
        statements=(
            "ALTER TABLE kb_reference_sites "
            "ADD COLUMN IF NOT EXISTS crawl_profile VARCHAR(20) NOT NULL DEFAULT 'polite'",
        ),
    ),
    Migration(
        version="0017",
        name="kb_document_sources",
        scope="instance",
        apply=_create_instance_tables("kb_document_sources"),
        # Backfill: every document that already carries a site_id gains one
        # source row, so the per-source filter keeps working for documents
        # registered before this table existed. Idempotent by the NOT EXISTS
        # guard, and it never overwrites a row the application already wrote.
        statements=(
            """
            INSERT INTO kb_document_sources
                (id, instance_id, document_id, site_id, url, first_seen_at, last_seen_at)
            SELECT
                'kbds_' || substr(md5(d.id || d.site_id), 1, 16),
                d.instance_id, d.id, d.site_id, d.canonical_url, NOW(), NOW()
            FROM kb_registry_documents d
            WHERE d.site_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM kb_document_sources s
                  WHERE s.document_id = d.id AND s.site_id = d.site_id
              )
            """,
        ),
    ),
    Migration(
        version="0018",
        name="kb_jobs",
        scope="instance",
        apply=_create_instance_tables("kb_jobs"),
    ),
    Migration(
        version="0019",
        name="widen_vector_embedding_columns",
        scope="instance",
        statements=(
            # `document_embeddings` is created by `vectors.ensure_schema`, but a
            # deployment that already holds a knowledge base never re-provisions
            # it, so correcting the CREATE TABLE alone would leave every
            # existing database wrong. Guarded because a fresh instance database
            # may not have the table yet; `vectors.ensure_schema` creates it with
            # the corrected widths.
            #
            # The defect this closes: `document_type` was VARCHAR(50) while the
            # caller passes the document's MIME type, and the Office Open XML
            # types are longer than that -- a DOCX is 71 characters. Every DOCX
            # and XLSX chunk therefore failed to embed with
            # `value too long for type character varying(50)`, which also aborted
            # the surrounding transaction and took the whole document down with
            # it. `document_source` was VARCHAR(255) against a canonical URL the
            # registry allows to reach 1000.
            """
            DO $$
            BEGIN
                IF to_regclass('document_embeddings') IS NOT NULL THEN
                    ALTER TABLE document_embeddings
                        ALTER COLUMN document_type TYPE VARCHAR(255);
                    ALTER TABLE document_embeddings
                        ALTER COLUMN document_source TYPE VARCHAR(1000);
                END IF;
            END $$;
            """,
        ),
    ),
    Migration(
        version="0020",
        name="unique_reference_url",
        scope="instance",
        statements=(
            # Merge duplicate references before the constraint can exist.
            #
            # Two concurrent uploads to the same source name both ran
            # SELECT-then-INSERT, both missed, and both inserted: two "Shape"
            # references over `upload:shape`, each holding a membership row for
            # the same documents. The survivor is the oldest row; the duplicate's
            # memberships are re-pointed to it, except where the survivor already
            # has that document, in which case the redundant row is dropped rather
            # than left to make the corpus count the same document twice.
            """
            WITH ranked AS (
                SELECT id, instance_id, url,
                       ROW_NUMBER() OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS rn,
                       FIRST_VALUE(id) OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS keep_id
                FROM kb_reference_sites
            )
            DELETE FROM kb_document_sources s
            USING ranked r
            WHERE s.site_id = r.id AND r.rn > 1
              AND EXISTS (
                  SELECT 1 FROM kb_document_sources k
                  WHERE k.document_id = s.document_id AND k.site_id = r.keep_id
              )
            """,
            """
            WITH ranked AS (
                SELECT id, instance_id, url,
                       ROW_NUMBER() OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS rn,
                       FIRST_VALUE(id) OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS keep_id
                FROM kb_reference_sites
            )
            UPDATE kb_document_sources s
            SET site_id = r.keep_id
            FROM ranked r
            WHERE s.site_id = r.id AND r.rn > 1
            """,
            """
            WITH ranked AS (
                SELECT id, instance_id, url,
                       ROW_NUMBER() OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS rn,
                       FIRST_VALUE(id) OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS keep_id
                FROM kb_reference_sites
            )
            UPDATE kb_registry_documents d
            SET site_id = r.keep_id
            FROM ranked r
            WHERE d.site_id = r.id AND r.rn > 1
            """,
            """
            WITH ranked AS (
                SELECT id, instance_id, url,
                       ROW_NUMBER() OVER (
                           PARTITION BY instance_id, url
                           ORDER BY created_at NULLS LAST, id
                       ) AS rn
                FROM kb_reference_sites
            )
            DELETE FROM kb_reference_sites s
            USING ranked r
            WHERE s.id = r.id AND r.rn > 1
            """,
            # No duplicates remain, so this can succeed. Guarded so re-running
            # is a no-op.
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint WHERE conname = 'uq_kb_reference_site_url'
                ) THEN
                    ALTER TABLE kb_reference_sites
                        ADD CONSTRAINT uq_kb_reference_site_url UNIQUE (instance_id, url);
                END IF;
            END $$;
            """,
        ),
    ),
    Migration(
        version="0021",
        name="kb_entity_mentions_and_template_eligibility",
        scope="instance",
        apply=_create_instance_tables("kb_entity_mentions"),
        statements=(
            # A template states what a card of its kind must be built on, so the
            # suggestion engine can refuse a card the concept cannot carry.
            "ALTER TABLE kb_card_templates "
            "ADD COLUMN IF NOT EXISTS eligibility JSON NOT NULL DEFAULT '{}'",
            "CREATE INDEX IF NOT EXISTS ix_kb_mention_entity "
            "ON kb_entity_mentions (instance_id, entity_id)",
            "CREATE INDEX IF NOT EXISTS ix_kb_mention_document "
            "ON kb_entity_mentions (instance_id, document_id)",
        ),
    ),
    Migration(
        version="0022",
        name="kb_unmapped_signal_type_context",
        scope="instance",
        statements=(
            "ALTER TABLE kb_unmapped_signals ADD COLUMN IF NOT EXISTS entity_type VARCHAR(120)",
        ),
    ),
    Migration(
        version="0023",
        name="kb_entity_mentions_unique_per_document",
        scope="instance",
        statements=(
            # One mention row per (entity, document). Without the constraint a
            # re-index could leave a second row for the same pair and double the
            # evidence count; the oldest row is kept and the rest are dropped.
            # The model declares the same constraint, so a fresh database gets it
            # from create_all and this statement is a no-op there.
            "DELETE FROM kb_entity_mentions a USING kb_entity_mentions b "
            "WHERE a.entity_id = b.entity_id AND a.document_id = b.document_id "
            "AND a.ctid < b.ctid",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_mention_entity_document "
            "ON kb_entity_mentions (entity_id, document_id)",
        ),
    ),
    Migration(
        version="0024",
        name="kb_card_graph_nodes",
        scope="instance",
        statements=(
            # A card can be built on one or more graph nodes. The primary node
            # stays in entity_id; additional linked nodes live here, and each
            # section carries its own links (node + property) inside its JSON.
            "ALTER TABLE kb_wiki_pages ADD COLUMN IF NOT EXISTS linked_entity_ids JSON NOT NULL DEFAULT '[]'",
        ),
    ),
    Migration(
        version="0025",
        name="settings_catalog",
        scope="control",
        # Settings are deployment-level (environment variables) or per-instance
        # (kb_instance_settings). Documenting them in the control database's
        # app_settings table makes the catalogue queryable next to the registry
        # instead of living only in source comments.
        apply=_seed_settings_catalog,
    ),
    Migration(
        version="0026",
        name="app_settings_overrides",
        scope="control",
        statements=(
            # The administration screen writes an override here; `value` stays
            # the documented default so the catalogue can always show both.
            "ALTER TABLE app_settings ADD COLUMN IF NOT EXISTS override_value TEXT",
            "ALTER TABLE app_settings ADD COLUMN IF NOT EXISTS updated_by VARCHAR(120)",
        ),
    ),
    Migration(
        version="0027",
        name="drop_legacy_tables",
        scope="control",
        apply=_drop_legacy_tables,
    ),
    Migration(
        version="0028",
        name="kb_document_extraction_params",
        scope="instance",
        statements=(
            # Per-document extraction overrides: a curator can tune one hard
            # document without changing the global extraction settings.
            "ALTER TABLE kb_registry_documents "
            "ADD COLUMN IF NOT EXISTS extraction_params JSON NOT NULL DEFAULT '{}'",
        ),
    ),
    Migration(
        version="0029",
        name="kb_search_and_graph_indexes",
        scope="instance",
        statements=(
            # Trigram + full-text indexes and duplicate-index cleanup. Every
            # instance owns its own database, so instance_id is a constant in
            # every query; the composite indexes on it were never needed as
            # standalone leading columns.
            "CREATE EXTENSION IF NOT EXISTS pg_trgm",
            "DROP INDEX IF EXISTS ix_kb_entities_instance_id",
            "DROP INDEX IF EXISTS ix_kb_entities_entity_type",
            "DROP INDEX IF EXISTS ix_kb_entities_name",
            "DROP INDEX IF EXISTS ix_kb_relationships_instance_id",
            "DROP INDEX IF EXISTS ix_kb_relationships_subject_id",
            "DROP INDEX IF EXISTS ix_kb_entity_mentions_instance_id",
            "DROP INDEX IF EXISTS ix_kb_entity_mentions_entity_id",
            "DROP INDEX IF EXISTS ix_kb_entity_mentions_document_id",
            "DROP INDEX IF EXISTS ix_kb_chunks_instance_id",
            "DROP INDEX IF EXISTS ix_kb_chunks_document_id",
            "DROP INDEX IF EXISTS ix_kb_registry_documents_instance_id",
            "DROP INDEX IF EXISTS ix_kb_registry_documents_status",
            "DROP INDEX IF EXISTS ix_kb_registry_documents_content_hash",
            # Case-insensitive identity lookup and fuzzy name search.
            "CREATE INDEX IF NOT EXISTS ix_kb_entities_name_lower ON kb_entities (lower(name))",
            "CREATE INDEX IF NOT EXISTS ix_kb_entities_name_trgm "
            "ON kb_entities USING gin (name gin_trgm_ops)",
            "CREATE INDEX IF NOT EXISTS ix_kb_registry_documents_title_trgm "
            "ON kb_registry_documents USING gin (title gin_trgm_ops)",
            # Full-text index on chunk text for the lexical search arm.
            "ALTER TABLE kb_chunks ADD COLUMN IF NOT EXISTS content_tsv tsvector "
            "GENERATED ALWAYS AS (to_tsvector('simple', coalesce(content, ''))) STORED",
            "CREATE INDEX IF NOT EXISTS ix_kb_chunks_content_tsv ON kb_chunks USING gin (content_tsv)",
            # The section-type index was created single-column by the model
            # before the composite migration; make it composite.
            "DROP INDEX IF EXISTS ix_kb_chunks_section_type",
            "CREATE INDEX IF NOT EXISTS ix_kb_chunks_section_type "
            "ON kb_chunks (instance_id, section_type)",
            "CREATE INDEX IF NOT EXISTS ix_kb_entity_type_name_cover "
            "ON kb_entities (entity_type, name)",
            # Normalised fact table (created here as well as by the model so an
            # existing instance database gains it without a locking callable
            # step). Backfilled by provisioning after this migration commits.
            """
            CREATE TABLE IF NOT EXISTS kb_facts (
                id VARCHAR(64) PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL REFERENCES kb_instances(id) ON DELETE CASCADE,
                entity_id VARCHAR(64) NOT NULL REFERENCES kb_entities(id) ON DELETE CASCADE,
                entity_type VARCHAR(120) NOT NULL,
                property VARCHAR(200) NOT NULL,
                value_text TEXT NOT NULL DEFAULT '',
                value_numeric DOUBLE PRECISION,
                datatype VARCHAR(40) NOT NULL DEFAULT 'string',
                fact_date VARCHAR(40) NOT NULL DEFAULT '',
                source_document_id VARCHAR(64) NOT NULL DEFAULT '',
                source_title VARCHAR(500),
                source_url VARCHAR(1000),
                confidence DOUBLE PRECISION,
                stale BOOLEAN NOT NULL DEFAULT FALSE,
                orphaned BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE,
                CONSTRAINT uq_kb_fact_source UNIQUE
                    (entity_id, property, value_text, source_document_id, fact_date)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_kb_facts_entity_id ON kb_facts (entity_id)",
            "CREATE INDEX IF NOT EXISTS ix_kb_facts_entity_type ON kb_facts (entity_type)",
            "CREATE INDEX IF NOT EXISTS ix_kb_fact_entity_property ON kb_facts (entity_id, property)",
            "CREATE INDEX IF NOT EXISTS ix_kb_fact_property_value ON kb_facts (property, value_text)",
            "CREATE INDEX IF NOT EXISTS ix_kb_fact_document ON kb_facts (source_document_id)",
            "CREATE INDEX IF NOT EXISTS ix_kb_fact_status ON kb_facts (stale, orphaned)",
            "CREATE INDEX IF NOT EXISTS ix_kb_facts_value_trgm "
            "ON kb_facts USING gin (value_text gin_trgm_ops)",
        ),
    ),
    Migration(
        version="0031",
        name="kb_vector_halfvec_index",
        scope="instance",
        statements=(
            # Replace the full-precision cosine HNSW index with a halfvec
            # expression (half the index/storage) and drop the unused L2 index.
            # The dimension is read from the column itself; a fresh database has
            # no table yet and skips (vectors.ensure_schema creates it).
            """
            DO $$
            DECLARE dims integer;
            BEGIN
                IF to_regclass('document_embeddings') IS NULL THEN
                    RETURN;
                END IF;
                SELECT atttypmod INTO dims
                FROM pg_attribute
                WHERE attrelid = 'document_embeddings'::regclass
                  AND attname = 'embedding'
                  AND NOT attisdropped;
                IF dims IS NULL OR dims < 1 THEN
                    RETURN;
                END IF;
                -- A parallel index build allocates a dynamic shared-memory
                -- segment of maintenance_work_mem; on a container whose /dev/shm
                -- is 64 MB that fails with DiskFull. Build in-process instead.
                SET LOCAL max_parallel_maintenance_workers = 0;
                SET LOCAL maintenance_work_mem = '16MB';
                EXECUTE 'DROP INDEX IF EXISTS idx_kb_document_embeddings_hnsw';
                EXECUTE 'DROP INDEX IF EXISTS idx_kb_document_embeddings_hnsw_cosine';
                EXECUTE format(
                    'CREATE INDEX IF NOT EXISTS idx_kb_document_embeddings_hnsw_halfvec '
                    'ON document_embeddings USING hnsw '
                    '((embedding::halfvec(%s)) halfvec_cosine_ops)',
                    dims
                );
            END $$;
            """,
        ),
    ),
    Migration(
        version="0032",
        name="kb_ontology_terms",
        scope="instance",
        statements=(
            # Queryable projection of each ontology version: class hierarchy
            # (parent + ancestor list), properties and relationships as rows.
            """
            CREATE TABLE IF NOT EXISTS kb_ontology_terms (
                id VARCHAR(64) PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL REFERENCES kb_instances(id) ON DELETE CASCADE,
                ontology_version INTEGER NOT NULL,
                kind VARCHAR(30) NOT NULL,
                name VARCHAR(200) NOT NULL,
                label VARCHAR(300),
                parent VARCHAR(120),
                ancestors JSON NOT NULL DEFAULT '[]'::json,
                payload JSON NOT NULL DEFAULT '{}'::json,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                CONSTRAINT uq_kb_ontology_term UNIQUE (instance_id, ontology_version, kind, name)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_kb_ontology_term_version "
            "ON kb_ontology_terms (instance_id, ontology_version, kind)",
            "CREATE INDEX IF NOT EXISTS ix_kb_ontology_term_name "
            "ON kb_ontology_terms (instance_id, name)",
        ),
    ),    Migration(
        version="0033",
        name="kb_jsonb_and_entity_lower_name",
        scope="instance",
        statements=(
            # Standardise the hot JSON columns on jsonb (binary storage and
            # future GIN indexing). The row tables (kb_facts) are the queryable
            # form of facts; these columns remain the document-shaped views.
            "ALTER TABLE kb_entities ALTER COLUMN properties TYPE JSONB USING properties::jsonb",
            "ALTER TABLE kb_entities ALTER COLUMN provenance TYPE JSONB USING provenance::jsonb",
            "ALTER TABLE kb_relationships ALTER COLUMN provenance TYPE JSONB USING provenance::jsonb",
            "ALTER TABLE kb_registry_documents ALTER COLUMN crawl_metadata TYPE JSONB USING crawl_metadata::jsonb",
            "ALTER TABLE kb_ontology_versions ALTER COLUMN document TYPE JSONB USING document::jsonb",
            "ALTER TABLE kb_suggestions ALTER COLUMN payload TYPE JSONB USING payload::jsonb",
            # Case-insensitive identity guard per entity type, created only when
            # existing data has no case-variant duplicates.
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM kb_entities
                    GROUP BY entity_type, lower(name)
                    HAVING count(*) > 1
                ) THEN
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_entity_type_lower_name
                    ON kb_entities (entity_type, lower(name));
                END IF;
            END $$;
            """,
        ),
    ),
    Migration(
        version="0034",
        name="kb_fact_arbitration",
        scope="instance",
        statements=(
            # Contradiction curation recorded on the fact rows themselves:
            # 'chosen' for the value the curator kept, 'rejected' for the others.
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS arbitration VARCHAR(20)",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS arbitration_suggestion_id VARCHAR(64)",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS arbitrated_at TIMESTAMP WITH TIME ZONE",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS arbitrated_by VARCHAR(120)",
            "CREATE INDEX IF NOT EXISTS ix_kb_facts_arbitration ON kb_facts (arbitration)",
        ),
    ),
    Migration(
        version="0035",
        name="kb_fact_evidence",
        scope="instance",
        statements=(
            # Evidence provenance: the verbatim quote from the source chunk that
            # the model cited for this fact, and the verification outcome.
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS evidence_text TEXT",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS evidence_status VARCHAR(20)",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS evidence_method VARCHAR(20)",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS evidence_chunk INTEGER",
            "CREATE INDEX IF NOT EXISTS ix_kb_facts_evidence_status ON kb_facts (evidence_status)",
        ),
    ),
    Migration(
        version="0036",
        name="kb_fact_validity_and_llm_cache",
        scope="instance",
        statements=(
            # Validity intervals on property facts: valid_from/valid_until allow
            # a disagreement to be checked for overlap, so values valid in
            # disjoint periods are a change over time rather than a conflict.
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS valid_from VARCHAR(40)",
            "ALTER TABLE kb_facts ADD COLUMN IF NOT EXISTS valid_until VARCHAR(40)",
            # Chunk-level LLM extraction result cache keyed by the prompt hash.
            """
            CREATE TABLE IF NOT EXISTS kb_llm_cache (
                id VARCHAR(64) NOT NULL PRIMARY KEY,
                instance_id VARCHAR(64) NOT NULL,
                model VARCHAR(120),
                response JSON NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_kb_llm_cache_instance_id ON kb_llm_cache (instance_id)",
        ),
    ),

]


# ----------------------------------------------------------------------
# Runner
# ----------------------------------------------------------------------
def _ensure_ledger(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version VARCHAR(20) NOT NULL,
                name VARCHAR(120) NOT NULL,
                scope VARCHAR(20) NOT NULL,
                checksum VARCHAR(64) NOT NULL,
                applied_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                PRIMARY KEY (version, scope)
            )
            """
        )
    )


def _ensure_ledger_tolerant(conn) -> None:
    """Create the ledger, tolerating a concurrent creator.

    A read-only caller has no lock to serialise with, so if another worker is
    creating the table at the same moment this one may lose the race. The loser
    rolls back and retries; by then the table exists.
    """
    for attempt in range(3):
        try:
            _ensure_ledger(conn)
            conn.commit()
            return
        except SQLAlchemyError:
            conn.rollback()
            if attempt == 2:
                raise
            time.sleep(0.2)


def _applied(conn) -> dict:
    rows = conn.execute(
        text("SELECT version, scope, checksum FROM schema_migrations")
    ).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}  # (version, scope) -> checksum


def pending(engine: Engine, scope: str) -> List[Migration]:
    """Migrations for ``scope`` that this database has not yet recorded."""
    run_engine = _migration_engine(engine)
    try:
        return _pending(run_engine, scope)
    finally:
        run_engine.dispose()


def _pending(engine: Engine, scope: str) -> List[Migration]:
    with engine.connect() as conn:
        _ensure_ledger_tolerant(conn)
        applied = _applied(conn)
    out = []
    for migration in MIGRATIONS:
        if migration.scope not in (scope, "both"):
            continue
        if (migration.version, migration.scope) in applied:
            continue
        out.append(migration)
    return out


def _migration_engine(engine: Engine) -> Engine:
    """A NON-POOLED engine for the migration run.

    An advisory lock is held by a *session*, and a pooled connection returned to
    the pool keeps its session alive — so a run that raised left the lock held by
    a connection the next caller would check out, and the next boot waited for a
    lock held by itself. ``NullPool`` makes ``close()`` a real disconnect, so the
    lock dies with the session no matter how the run ends.
    """
    return create_engine(engine.url, poolclass=NullPool, future=True)


def run(engine: Engine, scope: str) -> List[Migration]:
    """Apply every pending migration for ``scope``.

    Returns the migrations applied in this call. Held under a session advisory
    lock on a non-pooled connection so concurrent workers serialise and a failed
    run cannot leak the lock; each migration commits with its ledger row, so a
    partial failure leaves the database at a known version.
    """
    applied_now: List[Migration] = []
    run_engine = _migration_engine(engine)
    try:
        return _run(run_engine, scope, applied_now)
    finally:
        run_engine.dispose()


def _run(engine: Engine, scope: str, applied_now: List[Migration]) -> List[Migration]:
    """Apply pending migrations inside ONE transaction.

    ``pg_advisory_xact_lock`` is the right primitive and it took two bugs to get
    here. A *session* lock belongs to the connection, so a pooled connection
    returned to the pool kept the lock after a raised run — and the next boot
    waited for a lock held by itself. A transaction-scoped lock is released by the
    database on commit or rollback, whatever happens to the process, so the leak
    is impossible rather than merely avoided.

    One transaction also makes the run atomic: either every pending migration and
    its ledger row commits, or none does. That is a stronger guarantee than the
    previous per-migration commit, and it is correct here because each step is
    ``IF NOT EXISTS``-safe and short.
    """
    with engine.begin() as conn:
        # Take the lock BEFORE creating anything. ``CREATE TABLE IF NOT EXISTS``
        # is not race-safe: two gunicorn workers booting together both see the
        # table missing, then one fails on the duplicated type
        # ("duplicate key ... pg_type_typname_nsp_index"). Serialising first means
        # only one worker ever runs the DDL, and the other waits then finds it.
        conn.execute(text("SET LOCAL lock_timeout = :ms"),
                     {"ms": MIGRATION_LOCK_TIMEOUT_SECONDS * 1000})
        try:
            conn.execute(
                text(LOCK_SQL), {"k": MIGRATION_LOCK_KEY}
            )
        except SQLAlchemyError as exc:
            raise MigrationError(
                "could not acquire the migration lock within "
                f"{MIGRATION_LOCK_TIMEOUT_SECONDS}s: another process is applying "
                "migrations. Inspect pg_locks WHERE locktype = 'advisory' and "
                "pg_stat_activity for the holder."
            ) from exc

        _ensure_ledger(conn)
        recorded = _applied(conn)
        for migration in MIGRATIONS:
            if migration.scope not in (scope, "both"):
                continue
            key = (migration.version, migration.scope)
            if key in recorded:
                if recorded[key] != migration.checksum:
                    raise MigrationError(
                        f"migration {migration.version}_{migration.name} "
                        f"({migration.scope}) was applied with a different "
                        "definition; the file changed after it shipped. Add a "
                        "new migration instead of editing an applied one."
                    )
                continue

            log.info("Applying migration %s_%s (%s)", migration.version, migration.name, scope)
            try:
                if migration.apply is not None:
                    migration.apply(engine)
                for statement in migration.statements:
                    conn.execute(text(statement))
                conn.execute(
                    text(
                        "INSERT INTO schema_migrations (version, name, scope, checksum) "
                        "VALUES (:v, :n, :s, :c)"
                    ),
                    {
                        "v": migration.version,
                        "n": migration.name,
                        "s": migration.scope,
                        "c": migration.checksum,
                    },
                )
            except SQLAlchemyError as exc:
                # ``engine.begin()`` rolls the whole run back on the way out.
                raise MigrationError(
                    f"migration {migration.version}_{migration.name} failed: {exc}"
                ) from exc
            applied_now.append(migration)
    return applied_now


def current_version(engine: Engine, scope: str) -> Optional[str]:
    run_engine = _migration_engine(engine)
    try:
        return _current_version(run_engine, scope)
    finally:
        run_engine.dispose()


def _current_version(engine: Engine, scope: str) -> Optional[str]:
    with engine.connect() as conn:
        _ensure_ledger_tolerant(conn)
        row = conn.execute(
            text(
                "SELECT version FROM schema_migrations WHERE scope = :s "
                "ORDER BY version DESC LIMIT 1"
            ),
            {"s": scope},
        ).fetchone()
    return row[0] if row else None


def describe(scope: str) -> Iterable[dict]:
    return [
        {
            "version": m.version,
            "name": m.name,
            "scope": m.scope,
            "checksum": m.checksum,
        }
        for m in MIGRATIONS
        if m.scope in (scope, "both")
    ]
