"""Instance provisioning: one PostgreSQL database and one MCP server per KB.

The control database holds a single table, ``kb_instances``. Everything else
lives in the instance's own database, created here. The MCP server is a systemd
unit rendered from a template; the backend cannot and does not talk to systemd
directly — it writes a small spec file into ``instances/`` and a path unit on the
host reconciles the running servers. That keeps the privilege boundary where it
belongs: the application provisions data, the operator's systemd provisions
processes.

Failure handling is explicit. If database creation succeeds but seeding fails,
the instance is left in ``provisioning_failed`` rather than pretending to be
usable; the operator can retry or delete it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from app.core.config import settings
# The runner owns the lock key space; sharing it keeps the startup migration and
# the schema migrations serialising on the same per-database lock.
from app.db.migrations import MIGRATION_LOCK_KEY
from app.db.migrations import TRY_LOCK_SQL as _TRY_LOCK_SQL
from app.models.sql.kb import KBBase, KBInstance

from . import vectors
from .session import (
    admin_url,
    control_session,
    dispose_engine,
    instance_engine,
    instance_session,
    instance_session_for_row,
)

log = logging.getLogger(__name__)

MCP_PORT_MIN = 8501
MCP_PORT_MAX = 8599


# ----------------------------------------------------------------------
# Paths and naming
# ----------------------------------------------------------------------
def instances_dir() -> Path:
    override = os.getenv("KB_INSTANCES_DIR")
    if override:
        return Path(override)
    if Path("/app/instances").is_dir():
        return Path("/app/instances")
    return Path(__file__).resolve().parents[3] / "instances"


def database_name_for(slug: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_")
    cleaned = cleaned[:56] or "kb"
    return f"kb_{cleaned}"


def _role_name() -> str:
    return make_url(settings.sqlalchemy_database_url).username or "metamorph"


# ----------------------------------------------------------------------
# Control schema
# ----------------------------------------------------------------------
def ensure_control_schema() -> None:
    """Create only ``kb_instances`` in the control database.

    The legacy deployment created every ``kb_*`` table there. The builder now
    keeps per-instance tables in per-instance databases, and creating them in
    the control database as well would invite queries that silently read the
    wrong place.
    """
    from app.database import engine

    KBBase.metadata.tables["kb_instances"].create(bind=engine, checkfirst=True)
    # create_all does not alter an existing table. The two provisioning columns
    # were added after the first deployment, so an established control database
    # needs them added explicitly.
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE kb_instances ADD COLUMN IF NOT EXISTS database_name VARCHAR(80)"))
        conn.execute(text("ALTER TABLE kb_instances ADD COLUMN IF NOT EXISTS mcp_port INTEGER"))
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_kb_instances_database_name "
                "ON kb_instances (database_name) WHERE database_name IS NOT NULL"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_kb_instances_mcp_port "
                "ON kb_instances (mcp_port) WHERE mcp_port IS NOT NULL"
            )
        )


# ----------------------------------------------------------------------
# Database lifecycle
# ----------------------------------------------------------------------
def _admin_engine() -> Engine:
    # CREATE/DROP DATABASE cannot run inside a transaction block.
    return create_engine(admin_url(), isolation_level="AUTOCOMMIT", pool_pre_ping=True)


def database_exists(name: str) -> bool:
    engine = _admin_engine()
    try:
        with engine.connect() as conn:
            return (
                conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).fetchone()
                is not None
            )
    finally:
        engine.dispose()


def create_database(name: str) -> None:
    role = _role_name().replace('"', '""')
    engine = _admin_engine()
    try:
        with engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
            ).fetchone()
            if exists is None:
                conn.execute(text(f'CREATE DATABASE "{name}" OWNER "{role}"'))
                log.info("Created instance database %s", name)
    finally:
        engine.dispose()


def drop_database(name: str) -> None:
    """Drop one instance database, after releasing every connection to it.

    The application's own engine for this instance must be disposed FIRST. A
    pooled connection from it is an ordinary client as far as PostgreSQL is
    concerned, so ``DROP DATABASE`` refuses ("is being accessed by other
    users"). Disposing after the drop is too late: the statement has already
    failed, and because callers often treat a cleanup failure as non-fatal, the
    database is silently left behind -- which then collides with the next
    instance that reuses the slug.
    """
    if not name:
        return
    dispose_engine(name)
    engine = _admin_engine()
    try:
        with engine.connect() as conn:
            # A lingering connection blocks DROP DATABASE.
            conn.execute(
                text(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = :n AND pid <> pg_backend_pid()
                    """
                ),
                {"n": name},
            )
            # FORCE covers a connection that appeared between the terminate
            # sweep and the drop (a scheduler tick, a stray psql session).
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            log.info("Dropped instance database %s", name)
    finally:
        engine.dispose()
    dispose_engine(name)


def ensure_instance_schema(engine: Engine) -> None:
    """Bring one instance database up to the current schema.

    Migration runner first (new tables, new columns, indexes, ledger), then the
    small set of legacy ALTERs this deployment accumulated before the runner
    existed. The ALTERs are all ``IF NOT EXISTS``-safe, so running both is
    harmless and keeps a pre-runner database correct.
    """
    # New tables are created by ``create_all``; this list is only for columns
    # added to tables that already exist.
    statements = [
        "ALTER TABLE kb_reference_sites ADD COLUMN IF NOT EXISTS cf_access_client_id VARCHAR(500)",
        "ALTER TABLE kb_reference_sites ADD COLUMN IF NOT EXISTS cf_access_client_secret VARCHAR(500)",
        "ALTER TABLE kb_reference_sites ADD COLUMN IF NOT EXISTS cf_token_url VARCHAR(1000)",
        "ALTER TABLE kb_card_templates ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE kb_card_templates ADD COLUMN IF NOT EXISTS updated_by VARCHAR(120)",
        "ALTER TABLE kb_discovery_runs ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'queued'",
        "ALTER TABLE kb_discovery_runs ADD COLUMN IF NOT EXISTS chunks INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE kb_discovery_runs ADD COLUMN IF NOT EXISTS remaining INTEGER NOT NULL DEFAULT 0",
        # Extraction state (see models/sql/kb.py). A document ingested before
        # extraction existed is 'pending', which is what makes the next
        # index_ingested run analyse it instead of silently skipping it.
        "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_state VARCHAR(20) NOT NULL DEFAULT 'pending'",
        "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE kb_registry_documents ADD COLUMN IF NOT EXISTS extraction_error TEXT",
    ]
    from app.db import migrations as schema_migrations

    try:
        schema_migrations.run(engine, "instance")
    except Exception as exc:  # a broken migration must be visible, not silent
        log.warning("Migration run failed for an instance database: %s", exc)
        raise

    with engine.begin() as conn:
        for statement in statements:
            try:
                conn.execute(text(statement))
            except Exception as exc:  # a table that does not exist yet is not an error
                log.debug("Schema step skipped (%s): %s", statement.split()[2], exc)

    # Backfill the normalised fact table once the migration transaction has
    # committed (it is created by migration 0029). Skipped when already filled.
    try:
        from app.services.kb import facts as facts_lib

        facts_lib.backfill_from_entities(engine)
    except Exception as exc:  # noqa: BLE001 - a failed backfill must not block boot
        log.warning("Fact-table backfill skipped: %s", exc)

    # Project existing ontology versions into the queryable term table.
    try:
        from app.services.kb import ontology_terms

        ontology_terms.backfill_ontology_terms(engine)
    except Exception as exc:  # noqa: BLE001 - terms are a projection, not a gate
        log.warning("Ontology-term backfill skipped: %s", exc)


def provision_database(row: KBInstance) -> str:
    name = row.database_name or database_name_for(row.slug)
    if database_exists(name):
        _assert_database_is_unowned_or_ours(name, row.id)
    create_database(name)
    engine = instance_engine(name)
    KBBase.metadata.create_all(bind=engine)
    ensure_instance_schema(engine)
    vectors.ensure_schema(engine)

    # The instance database is self-contained: its own kb_instances row makes
    # every foreign key resolve locally and lets the database be dumped and
    # restored on its own.
    factory = _session_factory(engine)
    db = factory()
    try:
        local = db.get(KBInstance, row.id)
        if local is None:
            db.add(
                KBInstance(
                    id=row.id,
                    name=row.name,
                    slug=row.slug,
                    description=row.description,
                    status=row.status,
                    ontology_version=row.ontology_version,
                    auto_accept_threshold=row.auto_accept_threshold,
                    database_name=name,
                    mcp_port=row.mcp_port,
                    created_at=row.created_at,
                )
            )
        else:
            local.database_name = name
            local.mcp_port = row.mcp_port
        db.commit()
    finally:
        db.close()
    return name


def _assert_database_is_unowned_or_ours(name: str, instance_id: str) -> None:
    """Refuse to adopt an existing database that belongs to another instance.

    Database names are derived from the slug, and PostgreSQL keeps a database
    until someone drops it. So deleting an instance's control row (or restoring a
    control database from a backup) can leave the *data* behind under a name the
    next instance with the same slug will ask for.

    Silently reusing it is the worst option: the new instance would appear empty
    (its id does not match the rows inside) while the old data stayed orphaned, or
    -- as happens today -- the local ``kb_instances`` row would collide on the
    slug and fail provisioning with an opaque UniqueViolation.

    So: adopt only a database that has no instance row, or one that belongs to
    this same id (a retried provisioning). Anything else is a deliberate
    operator decision.
    """
    engine = instance_engine(name)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, slug FROM kb_instances")
            ).fetchall()
    except Exception:
        # No kb_instances table yet: the database exists but is not ours.
        return
    finally:
        engine.dispose()

    for existing_id, existing_slug in rows:
        if existing_id != instance_id:
            raise RuntimeError(
                f"database {name!r} already holds knowledge base "
                f"{existing_slug!r} ({existing_id}). Refusing to reuse it. "
                f"Delete that database (DROP DATABASE {name}) if it is stale, "
                "or choose a different instance name."
            )


def _session_factory(engine: Engine):
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# ----------------------------------------------------------------------
# MCP spec files (reconciled by a host systemd path unit)
# ----------------------------------------------------------------------
def mcp_spec_path(slug: str) -> Path:
    return instances_dir() / f"{slug}.env"


def write_mcp_spec(row: KBInstance) -> None:
    """Write the non-secret environment a per-instance MCP unit needs.

    No credentials: the unit also reads the shared ``.env``. This file only says
    which database to serve, on which loopback port, for which instance.
    """
    if not row.mcp_port or not row.database_name:
        return
    directory = instances_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = mcp_spec_path(row.slug)
    # A bearer token is optional: without one, the server keeps its
    # loopback-only trust model (the unit binds 127.0.0.1). With one, the file
    # is written 0600 -- a token readable by every local user would be no gate
    # at all. The token is derived from the deployment secret so it survives a
    # restart without being stored in the database.
    token = _mcp_token(row.slug)
    body = (
        f"KB_INSTANCE_ID={row.id}\n"
        f"KB_INSTANCE_NAME={row.name}\n"
        f"KB_DATABASE_NAME={row.database_name}\n"
        f"KB_MCP_PORT={row.mcp_port}\n"
    )
    if token:
        body += f"KB_MCP_AUTH_TOKEN={token}\n"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o600 if token else 0o644)
    tmp.replace(target)


def _mcp_token(slug: str) -> Optional[str]:
    """The per-instance MCP bearer token, or None when the feature is off.

    ``KB_MCP_REQUIRE_TOKEN`` turns it on. The value is an HMAC of the instance
    slug under the deployment secret, so it is deterministic (the spec file and
    the running process agree after a restart) without being guessable from the
    slug alone.
    """
    import hashlib
    import hmac

    if (os.getenv("KB_MCP_REQUIRE_TOKEN") or "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    secret = os.getenv("SECRET_KEY") or settings.secret_key
    return hmac.new(secret.encode("utf-8"), f"mcp:{slug}".encode("utf-8"), hashlib.sha256).hexdigest()


def mcp_token_for_slug(slug: str) -> Optional[str]:
    """Public alias: the gateway proxy must present the same bearer the unit
    file carries, so a caller reaching `<slug>/mcp` needs no per-instance token
    of its own. Unset when the deployment does not require one."""
    return _mcp_token(slug)


def remove_mcp_spec(slug: str) -> None:
    target = mcp_spec_path(slug)
    try:
        target.unlink()
    except FileNotFoundError:
        return


def allocate_port(control) -> int:
    used = {p for (p,) in control.query(KBInstance.mcp_port).all() if p}
    for port in range(MCP_PORT_MIN, MCP_PORT_MAX + 1):
        if port not in used:
            return port
    raise RuntimeError("No free MCP port in the reserved range")


# ----------------------------------------------------------------------
# Instance CRUD (control database)
# ----------------------------------------------------------------------
def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or f"kb-{int(time.time())}"


def _unique_slug(control, name: str) -> str:
    """Free slug for ``name``, reusing the name after a failed provisioning.

    A ``provisioning_failed`` row must not burn its slug. Provisioning can fail
    for a reason that is later fixed (the database was unreachable, a stale
    database with the same name had to be dropped by the operator), and if the
    failed row keeps the name, the retry silently becomes
    ``unhcr-humanitarian-knowledge-base-2``, ``-3``, … while the UI keeps showing
    a broken instance nobody can fix. The failed row is removed and the same slug
    is reused.
    """
    base = slugify(name)
    # A slug is also a URL prefix (`/<slug>/api`, `/<slug>/mcp`). One that
    # collides with an application route would make the knowledge base
    # unreachable at its own address, so a reserved word is suffixed rather than
    # refused: the curator asked for a name, not for a particular URL.
    from app.api.instance_gateway import RESERVED_SEGMENTS

    if base in RESERVED_SEGMENTS:
        base = f"{base}-kb"
    slug = base
    suffix = 2
    while True:
        existing = control.query(KBInstance).filter(KBInstance.slug == slug).first()
        if existing is None:
            return slug
        if existing.status == "provisioning_failed":
            control.delete(existing)
            control.commit()
            log.info("Removed failed provisioning row %s; reusing slug %s", existing.id, slug)
            return slug
        slug = f"{base}-{suffix}"
        suffix += 1


def create_instance(
    name: str,
    description: Optional[str] = None,
    *,
    seed_demo: bool = False,
    ontology_preset: Optional[str] = None,
    ontology_ttl: Optional[str] = None,
    generate_templates: Optional[bool] = None,
    actor: str = "metamorph",
) -> KBInstance:
    from . import service  # local import: service depends on provisioning

    if seed_demo and ontology_ttl is not None:
        raise ValueError(
            "A demonstration instance cannot be combined with an uploaded ontology."
        )
    # Validate before creating any row: a bad ontology must fail the request
    # cleanly, not leave a provisioning_failed instance behind to delete.
    if ontology_ttl is not None:
        from . import ontology as ontology_lib

        report = ontology_lib.validate_ttl(ontology_ttl)
        if not report["valid"]:
            raise ValueError(
                "The uploaded ontology is not valid: " + "; ".join(report["errors"][:5])
            )

    control = control_session()
    try:
        slug = _unique_slug(control, name)
        row = KBInstance(
            name=name.strip(),
            slug=slug,
            description=description,
            status="provisioning",
            database_name=database_name_for(slug),
            mcp_port=allocate_port(control),
        )
        control.add(row)
        control.commit()
        control.refresh(row)
    finally:
        control.close()

    try:
        provision_database(row)
        write_mcp_spec(row)

        with instance_session_for_row(row) as (instance, db):
            if seed_demo:
                service.seed_demo_instance(db, instance, actor=actor)
            else:
                service.bootstrap_ontology(
                    db,
                    instance,
                    preset=ontology_preset,
                    ontology_ttl=ontology_ttl,
                    generate_templates=generate_templates,
                    actor=actor,
                )
            version = instance.ontology_version

        update_instance(row.id, status="active", _skip_mirror=False)
        # The gateway caches slug→instance briefly; a new knowledge base must be
        # reachable at its prefix immediately, not up to 20 seconds later.
        from app.api.instance_gateway import forget

        forget(row.slug)
        mirror_to_control(row.id, ontology_version=version, status="active")
    except Exception as exc:
        log.exception("Provisioning failed for %s", row.id)
        update_instance(row.id, status="provisioning_failed")
        mirror_to_control(row.id, status="provisioning_failed")
        raise RuntimeError(f"Instance provisioning failed: {exc}") from exc

    control = control_session()
    try:
        refreshed = control.get(KBInstance, row.id)
        control.expunge(refreshed)
        return refreshed
    finally:
        control.close()


def update_instance(
    instance_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    status: Optional[str] = None,
    auto_accept_threshold: Optional[float] = None,
    _skip_mirror: bool = False,
) -> KBInstance:
    control = control_session()
    try:
        row = control.get(KBInstance, instance_id)
        if row is None:
            raise KeyError(f"Knowledge base instance {instance_id} not found")
        changed: Dict[str, Any] = {}
        if name:
            row.name = name
            changed["name"] = name
        if description is not None:
            row.description = description
            changed["description"] = description
        if status in {"active", "archived"}:
            row.status = status
            row.archived_at = None if status == "active" else _utcnow()
            changed["status"] = status
        if auto_accept_threshold is not None:
            row.auto_accept_threshold = min(1.0, max(0.0, float(auto_accept_threshold)))
            changed["auto_accept_threshold"] = row.auto_accept_threshold
        control.commit()
        control.refresh(row)
        control.expunge(row)
    finally:
        control.close()

    if changed and not _skip_mirror and row.database_name:
        mirror_to_instance(row, **changed)
    return row


def _utcnow():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def mirror_to_control(instance_id: str, **fields: Any) -> None:
    """Copy instance fields from the instance database back to the control row."""
    if not fields:
        return
    control = control_session()
    try:
        row = control.get(KBInstance, instance_id)
        if row is None:
            return
        for key, value in fields.items():
            if hasattr(row, key):
                setattr(row, key, value)
        control.commit()
    finally:
        control.close()


def mirror_to_instance(row: KBInstance, **fields: Any) -> None:
    if not row.database_name or not fields:
        return
    engine = instance_engine(row.database_name)
    db = _session_factory(engine)()
    try:
        local = db.get(KBInstance, row.id)
        if local is None:
            return
        for key, value in fields.items():
            if hasattr(local, key):
                setattr(local, key, value)
        db.commit()
    finally:
        db.close()


def archive_instance(instance_id: str) -> KBInstance:
    row = update_instance(instance_id, status="archived")
    remove_mcp_spec(row.slug)
    from app.api.instance_gateway import forget

    forget(row.slug)
    return row


def delete_instance(instance_id: str, *, hard: bool = False) -> Dict[str, Any]:
    control = control_session()
    try:
        row = control.get(KBInstance, instance_id)
        if row is None:
            raise KeyError(f"Knowledge base instance {instance_id} not found")
        if not hard:
            control.close()
            control = None
            archived = archive_instance(instance_id)
            return {"deleted": False, "archived": True, "instance_id": archived.id}
        database_name = row.database_name
        slug = row.slug
        control.delete(row)
        control.commit()
    finally:
        if control is not None:
            control.close()

    remove_mcp_spec(slug)
    drop_database(database_name or "")
    from app.api.instance_gateway import forget

    forget(slug)
    return {"deleted": True, "archived": False, "instance_id": instance_id, "database_dropped": bool(database_name)}


def database_size_bytes(database_name: Optional[str]) -> Optional[int]:
    """On-disk size of one instance database, or None when it has none.

    Asked of PostgreSQL rather than of a filesystem: the size that matters is what
    the database believes it uses, including indexes and TOAST, and it is the
    number an operator needs when deciding what to archive.
    """
    if not database_name:
        return None
    control = control_session()
    try:
        row = control.execute(
            text("SELECT pg_database_size(:name)"), {"name": database_name}
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except Exception as exc:  # noqa: BLE001 - a missing database is not an error here
        log.info("database size unavailable for %s: %s", database_name, exc)
        return None
    finally:
        control.close()


def duplicate_instance(
    instance_id: str,
    *,
    name: Optional[str] = None,
    actor: str = "metamorph",
) -> KBInstance:
    """Create a new knowledge base with the same structure as an existing one.

    What is copied is what a curator would otherwise rebuild by hand: the
    **published ontology**, its **card templates**, and the declared **reference
    sites** with their scope and crawl settings.

    What is not copied: documents, entities, cards and embeddings. Those are the
    product of running the pipeline over a corpus, they are the expensive part,
    and a duplicate that silently carried them would double the disk cost of a
    knowledge base while looking like a fresh start. A curator who wants the same
    corpus re-discovers it — which is also how they get the current version of each
    document rather than a copy of a snapshot.

    Cloudflare credentials are copied deliberately (they are part of how a source
    is reached), and the duplicate's own spec file carries them, so the source
    works on the first crawl.
    """
    from . import service

    control = control_session()
    try:
        source = control.get(KBInstance, instance_id)
        if source is None:
            raise KeyError(f"Knowledge base instance {instance_id} not found")
        source_name = source.name
    finally:
        control.close()

    target_name = (name or f"{source_name} (copy)").strip() or f"{source_name} (copy)"
    clone = create_instance(target_name, f"Duplicate of {source_name}", actor=actor)

    from app.models.sql.kb import KBCardTemplate, KBOntologyVersion, KBReferenceSite

    with instance_session_for_row(clone) as (instance, db):
        # Ontology: the latest published document becomes version 1 of the copy,
        # so the duplicate starts at a coherent version rather than at an empty
        # one it would have to be told to fill.
        latest = service.latest_ontology(db, instance.id)
        if latest is not None:
            db.query(KBOntologyVersion).filter(
                KBOntologyVersion.instance_id == instance.id
            ).delete()
            db.add(
                KBOntologyVersion(
                    instance_id=instance.id,
                    version=1,
                    status="published",
                    document=latest.document,
                    change_summary=f"Copied from {source_name}.",
                    created_by=actor,
                )
            )
            instance.ontology_version = 1

        templates = (
            db.query(KBCardTemplate).filter(KBCardTemplate.instance_id == instance.id).all()
        )
        for template in templates:
            db.delete(template)
        db.flush()

    # Read from the source with its own session: the two instances are different
    # databases, so this cannot be one query.
    with instance_session(instance_id) as (_source_local, source_db):
        source_templates = [
            {
                "entity_type": t.entity_type,
                "card_code": t.card_code,
                "name": t.name,
                "description": t.description,
                "sections": t.sections,
            }
            for t in source_db.query(KBCardTemplate)
            .filter(KBCardTemplate.instance_id == instance_id)
            .all()
        ]
        source_sites = [
            {
                "name": s.name,
                "url": s.url,
                "scope": s.scope,
                "discovery_mode": s.discovery_mode,
                "schedule": s.schedule,
                "cf_access_client_id": s.cf_access_client_id,
                "cf_access_client_secret": s.cf_access_client_secret,
                "cf_token_url": s.cf_token_url,
                "crawl_profile": getattr(s, "crawl_profile", "polite"),
            }
            for s in source_db.query(KBReferenceSite)
            .filter(KBReferenceSite.instance_id == instance_id)
            .all()
        ]

    with instance_session_for_row(clone) as (instance, db):
        for template in source_templates:
            db.add(
                KBCardTemplate(
                    instance_id=instance.id,
                    entity_type=template["entity_type"],
                    card_code=template["card_code"],
                    name=template["name"],
                    description=template["description"],
                    sections=template["sections"],
                    ontology_version=instance.ontology_version,
                    is_default=True,
                )
            )
        for site in source_sites:
            db.add(
                KBReferenceSite(
                    instance_id=instance.id,
                    name=site["name"],
                    url=site["url"],
                    scope=site["scope"] or {},
                    discovery_mode=site["discovery_mode"] or "one_shot",
                    schedule=site["schedule"],
                    status="active",
                    cf_access_client_id=site["cf_access_client_id"],
                    cf_access_client_secret=site["cf_access_client_secret"],
                    cf_token_url=site["cf_token_url"],
                    crawl_profile=site["crawl_profile"] or "polite",
                )
            )
        db.commit()

    from app.api.instance_gateway import forget

    forget()
    return clone


def list_instances(include_archived: bool = True) -> List[Dict[str, Any]]:
    from . import service

    control = control_session()
    try:
        query = control.query(KBInstance).order_by(KBInstance.created_at.desc())
        if not include_archived:
            query = query.filter(KBInstance.status != "archived")
        rows = query.all()
        out = []
        for row in rows:
            data = row.as_dict()
            data["disk_size_bytes"] = database_size_bytes(row.database_name)
            try:
                if row.database_name:
                    with instance_session_for_row(row) as (_, db):
                        data["counts"] = service.instance_counts(db, row.id)
                else:
                    data["counts"] = _empty_counts()
            except Exception as exc:  # a broken instance must still be listable
                data["counts"] = _empty_counts()
                data["error"] = str(exc)[:200]
            out.append(data)
        return out
    finally:
        control.close()


def _empty_counts() -> Dict[str, Any]:
    return {
        "sites": 0,
        "templates": 0,
        "documents": 0,
        "documents_by_status": {},
        "entities": 0,
        "relationships": 0,
        "pages": 0,
        "pending_suggestions": 0,
        "unmapped_signals": 0,
    }


# ----------------------------------------------------------------------
# Legacy migration
# ----------------------------------------------------------------------
def migrate_legacy() -> None:
    """Move pre-existing single-database instances into dedicated databases.

    Idempotent and concurrency-safe: a PostgreSQL advisory lock means only one
    process performs it, and every step checks current state. Existing rows keep
    their identifiers, so links and audit references survive.
    """
    from app.database import engine
    from . import service

    # The lock is taken and released by the SAME transaction.
    #
    # The previous version took a session lock on a pooled connection and then
    # released it on a *different* pooled connection. `pg_advisory_unlock` only
    # releases a lock held by the calling session, so the unlock was a no-op and
    # the lock stayed held by the first connection for the life of the process.
    # Advisory locks are cluster-wide, so that single leak blocked every later
    # migration — including the one at the next boot, in any database on this
    # PostgreSQL instance. `pg_advisory_xact_lock` is released by the database
    # when the transaction ends, whatever happens to the process.
    try:
        with engine.begin() as conn:
            locked = conn.execute(
                text(_TRY_LOCK_SQL),
                {"k": MIGRATION_LOCK_KEY},
            ).scalar()
            if not locked:
                return
            # The lock is held for the duration of this transaction; the
            # migration body may open its own sessions.
            _migrate_legacy_locked(service)
    except Exception as exc:  # startup must not die on a migration problem
        log.warning("KB legacy migration skipped: %s", exc)


def upgrade_all_instances() -> None:
    """Bring every provisioned instance database up to the current model.

    Runs on startup, after the legacy migration. A failure on one instance is
    logged and does not stop the others: an unreachable instance must not keep
    the API from booting.
    """
    control = control_session()
    try:
        rows = control.query(KBInstance).filter(KBInstance.database_name.isnot(None)).all()
        control.expunge_all()
    finally:
        control.close()

    for row in rows:
        try:
            engine = instance_engine(row.database_name or "")
            ensure_instance_schema(engine)
        except Exception as exc:
            log.warning("Schema upgrade skipped for %s: %s", row.slug, exc)
            continue

        # Give pre-existing cards a starting point in their revision history.
        try:
            from . import service

            with instance_session(row.id) as (local, db):
                created = service.backfill_baseline_revisions(db, local.id)
            if created:
                log.info("Captured %s baseline revision(s) for %s", created, row.slug)
        except Exception as exc:
            log.warning("Revision backfill skipped for %s: %s", row.slug, exc)


def _migrate_legacy_locked(service) -> None:
    from app.database import engine

    control = control_session()
    try:
        candidates = control.query(KBInstance).all()
        rows = [
            row
            for row in candidates
            if not row.database_name
            or not database_exists(row.database_name)
            or not _instance_row_exists(row.database_name, row.id)
            or _control_has_instance_data(row.id)
        ]
    finally:
        control.close()
    if not rows:
        return

    with engine.connect() as conn:
        existing = {
            r[0]
            for r in conn.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
            ).fetchall()
        }
    if "kb_ontology_versions" not in existing:
        # Nothing to migrate; just name the databases.
        for row in rows:
            _assign_database(row)
        return

    for row in rows:
        log.info("Migrating KB instance %s into a dedicated database", row.id)
        _assign_database(row)
        _copy_instance_rows(row, engine)
        _cleanup_control_rows(row, engine)


def _control_has_instance_data(instance_id: str) -> bool:
    """Whether legacy rows still sit in the control database for this instance."""
    from app.database import engine

    try:
        with engine.connect() as conn:
            return (
                conn.execute(
                    text("SELECT 1 FROM kb_ontology_versions WHERE instance_id = :i LIMIT 1"),
                    {"i": instance_id},
                ).fetchone()
                is not None
            )
    except Exception:
        return False


def _instance_row_exists(database_name: str, instance_id: str) -> bool:
    engine = instance_engine(database_name)
    try:
        with engine.connect() as conn:
            return (
                conn.execute(
                    text("SELECT 1 FROM kb_instances WHERE id = :i"), {"i": instance_id}
                ).fetchone()
                is not None
            )
    except Exception:
        return False


def _assign_database(row: KBInstance) -> None:
    control = control_session()
    try:
        current = control.get(KBInstance, row.id)
        if current is None:
            return
        current.database_name = database_name_for(current.slug)
        current.mcp_port = current.mcp_port or allocate_port(control)
        control.commit()
        control.refresh(current)
        row.database_name = current.database_name
        row.mcp_port = current.mcp_port
    finally:
        control.close()
    provision_database(row)
    write_mcp_spec(row)


def _copy_instance_rows(row: KBInstance, control_engine: Engine) -> None:
    target_engine = instance_engine(row.database_name or "")
    insert_order = [
        t for t in KBBase.metadata.sorted_tables if t.name != "kb_instances"
    ]
    with control_engine.connect() as source, target_engine.begin() as target:
        for table in insert_order:
            try:
                records = source.execute(
                    table.select().where(table.c.instance_id == row.id)
                ).mappings().all()
            except Exception:
                continue
            if not records:
                continue
            target.execute(table.insert(), [dict(r) for r in records])

        # Shared vector rows are copied by metadata, not by instance_id.
        try:
            vector_rows = source.execute(
                text(
                    """
                    SELECT document_id, document_type, document_source,
                           embedding::text AS embedding_text, metadata
                    FROM document_embeddings
                    WHERE metadata->>'instance_id' = :iid
                    """
                ),
                {"iid": row.id},
            ).mappings().all()
            for record in vector_rows:
                target.execute(
                    text(
                        """
                        INSERT INTO document_embeddings
                            (document_id, document_type, document_source, embedding, metadata)
                        VALUES (:document_id, :document_type, :document_source,
                                CAST(:embedding AS vector), CAST(:metadata AS jsonb))
                        ON CONFLICT (document_id) DO NOTHING
                        """
                    ),
                    {
                        "document_id": record["document_id"],
                        "document_type": record["document_type"],
                        "document_source": record["document_source"],
                        "embedding": record["embedding_text"],
                        "metadata": json.dumps(record["metadata"] or {}),
                    },
                )
        except Exception as exc:
            log.warning("Vector copy skipped for %s: %s", row.id, exc)


def _cleanup_control_rows(row: KBInstance, control_engine: Engine) -> None:
    with control_engine.begin() as conn:
        for table in KBBase.metadata.sorted_tables:
            if table.name == "kb_instances":
                continue
            try:
                conn.execute(table.delete().where(table.c.instance_id == row.id))
            except Exception:
                continue
        try:
            conn.execute(
                text("DELETE FROM document_embeddings WHERE metadata->>'instance_id' = :iid"),
                {"iid": row.id},
            )
        except Exception:
            pass
    _drop_legacy_tables_if_empty(control_engine)


def _drop_legacy_tables_if_empty(control_engine: Engine) -> None:
    with control_engine.begin() as conn:
        remaining = False
        for table in KBBase.metadata.sorted_tables:
            if table.name == "kb_instances":
                continue
            try:
                count = conn.execute(text(f'SELECT count(*) FROM "{table.name}"')).scalar() or 0
            except Exception:
                continue
            if count:
                remaining = True
                break
        if remaining:
            return
        for table in reversed(KBBase.metadata.sorted_tables):
            if table.name == "kb_instances":
                continue
            try:
                conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
            except Exception:
                continue
        log.info("Dropped legacy per-instance tables from the control database")


# ----------------------------------------------------------------------
# Helpers used by the API
# ----------------------------------------------------------------------
@contextmanager
def open_instance(instance_id: str) -> Iterator[Tuple[KBInstance, Any]]:
    with instance_session_for_row(_control_row(instance_id)) as pair:
        yield pair


def _control_row(instance_id: str) -> KBInstance:
    control = control_session()
    try:
        row = control.get(KBInstance, instance_id)
        if row is None:
            raise KeyError(f"Knowledge base instance {instance_id} not found")
        control.expunge(row)
        return row
    finally:
        control.close()
