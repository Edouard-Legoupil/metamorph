"""
Knowledge Base Builder — instance-scoped models.

Everything here is namespaced by ``instance_id``. The builder introduces a
second, isolated layer over the same PostgreSQL instance the rest of the
application already uses: the same pgvector extension, the same embedding
server, the same API process.

Why a dedicated schema
----------------------
The retired single-tenant registry, graph and card store carried no instance
key and deduplicated by URL rather than content hash. Adding a nullable
``instance_id`` to them would have made every existing query silently wrong and
would not give the "same content at a new URL is the same document" rule. The
knowledge-base builder therefore owns ``kb_*`` tables that are correct by
construction.

Isolation is enforced in the service layer, but the schema carries the keys and
the unique constraints too, so a missing ``WHERE instance_id`` is a correctness
bug that shows up in review rather than a cross-tenant data leak that stays
invisible.
"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import declarative_base
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)

def new_id(prefix: str) -> str:
    """Stable, prefixed identifier. String(64) columns hold it comfortably."""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# Dedicated metadata for the builder. Each KB instance owns a PostgreSQL database
# that holds exactly these tables; the control database holds only ``kb_instances``.
# Keeping a separate base is what lets ``KBBase.metadata.create_all(engine)``
# provision one instance database without dragging in unrelated models.
KBBase = declarative_base()


class KBInstance(KBBase):
    """One independent knowledge base."""

    __tablename__ = "kb_instances"

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbi"))
    name = Column(String(200), nullable=False)
    slug = Column(String(120), nullable=False, unique=True, index=True)
    description = Column(Text, nullable=True)

    # active | archived. Deleting is explicit and destructive; archiving is the
    # reversible default the API documents.
    status = Column(String(20), nullable=False, default="active", index=True)

    ontology_version = Column(Integer, nullable=False, default=0)
    # The spec leaves the initial value to the instance owner; 0.9 keeps the
    # queue focused on genuinely ambiguous suggestions.
    auto_accept_threshold = Column(Float, nullable=False, default=0.9)

    # Dedicated storage and tooling. Each instance owns one PostgreSQL database
    # and one loopback MCP server; ``database_name`` is NULL only for a row whose
    # database provisioning has not completed yet.
    database_name = Column(String(80), nullable=True, unique=True, index=True)
    mcp_port = Column(Integer, nullable=True, unique=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    archived_at = Column(DateTime(timezone=True), nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "description": self.description,
            "status": self.status,
            "ontology_version": self.ontology_version,
            "auto_accept_threshold": self.auto_accept_threshold,
            "database_name": self.database_name,
            "mcp_port": self.mcp_port,
            "mcp_url": f"http://127.0.0.1:{self.mcp_port}/mcp" if self.mcp_port else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "archived_at": self.archived_at.isoformat() if self.archived_at else None,
        }


class KBOntologyVersion(KBBase):
    """An immutable snapshot of one instance's ontology.

    ``document`` is the whole ontology as JSON: entity types, their properties,
    and the typed relationships. Keeping the full document per version makes the
    version history self-contained — it can be diffed, re-applied, or exported
    without reconstructing it from a chain of deltas.
    """

    __tablename__ = "kb_ontology_versions"
    __table_args__ = (
        UniqueConstraint("instance_id", "version", name="uq_kb_ontology_instance_version"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbo"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False, default="published")
    document = Column(JSON, nullable=False)
    change_summary = Column(Text, nullable=True)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "version": self.version,
            "status": self.status,
            "document": self.document or {},
            "change_summary": self.change_summary,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBOntologyTerm(KBBase):
    """One ontology term (entity type, property, relationship, scheme) as a row.

    The immutable ``kb_ontology_versions.document`` JSON is the source of truth
    for an ontology version. This table is its queryable projection: the class
    hierarchy (``parent`` and ``ancestors``), property definitions and
    relationship declarations can be joined in SQL instead of walking JSON in
    Python. It is rebuilt for a version whenever that version is published.

    ``payload`` carries the term's definition (label, description, datatype,
    domain/range, cardinality, concepts). ``ancestors`` is an ordered list from
    direct parent to root, so a subclass check is a membership test and a
    descendant query is a JSON containment test.
    """

    __tablename__ = "kb_ontology_terms"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "ontology_version", "kind", "name",
            name="uq_kb_ontology_term",
        ),
        Index("ix_kb_ontology_term_version", "instance_id", "ontology_version", "kind"),
        Index("ix_kb_ontology_term_name", "instance_id", "name"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbot"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    ontology_version = Column(Integer, nullable=False)
    kind = Column(String(30), nullable=False)  # entity_type | property | relationship | concept_scheme
    name = Column(String(200), nullable=False)
    label = Column(String(300), nullable=True)
    parent = Column(String(120), nullable=True)
    ancestors = Column(JSON, nullable=False, default=list)
    payload = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class KBCardTemplate(KBBase):
    """A wiki-page template attached to an entity type.

    ``sections`` is an ordered list; each section maps to ontology fields or
    relationships and carries generation guidance. Validation against the
    ontology happens in the service, because a template is only valid relative
    to a specific ontology version.
    """

    __tablename__ = "kb_card_templates"

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbt"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entity_type = Column(String(120), nullable=False, index=True)
    card_code = Column(String(40), nullable=False)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    sections = Column(JSON, nullable=False, default=list)
    # What a card of this kind must be built on before it may be proposed:
    # required properties or relationships, a minimum number of supporting
    # documents, or membership in a concept list. Empty means the type-wide
    # gate in ``services/kb/eligibility.py`` is the whole contract.
    eligibility = Column(JSON, nullable=False, default=dict)
    ontology_version = Column(Integer, nullable=False, default=0)
    # Increments on every accepted edit, so a card can say which template
    # revision produced it and a reviewer can tell what changed.
    version = Column(Integer, nullable=False, default=1)
    is_default = Column(Boolean, nullable=False, default=False)
    # Provenance of the last change, kept next to the thing it changed.
    updated_by = Column(String(120), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "entity_type": self.entity_type,
            "card_code": self.card_code,
            "name": self.name,
            "description": self.description,
            "sections": self.sections or [],
            "eligibility": self.eligibility or {},
            "ontology_version": self.ontology_version,
            "version": self.version,
            "updated_by": self.updated_by,
            "is_default": self.is_default,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class KBReferenceSite(KBBase):
    """A user-declared trusted source of candidate documents."""

    __tablename__ = "kb_reference_sites"
    __table_args__ = (
        # A reference is identified by where it points. Without this, two
        # concurrent uploads to the same source name both ran SELECT-then-INSERT,
        # both missed, and both inserted — which produced two "Shape" references
        # over the same `upload:shape` URL, each holding a copy of the same
        # document membership. The service reuses a site by URL, but a reuse check
        # cannot survive a race; only the database can.
        UniqueConstraint("instance_id", "url", name="uq_kb_reference_site_url"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbs"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(200), nullable=False)
    url = Column(String(1000), nullable=False)
    scope = Column(JSON, nullable=False, default=dict)
    # one_shot | recurring — both modes exist; the schedule is user-configurable.
    discovery_mode = Column(String(20), nullable=False, default="one_shot")
    schedule = Column(String(120), nullable=True)
    status = Column(String(20), nullable=False, default="active")

    # Cloudflare Access, for trusted sources behind an Access application. The
    # secret is stored and never returned: ``as_dict`` reports only whether one
    # exists. Without these, a protected site answers 302 to a login page and
    # discovery silently finds zero documents.
    cf_access_client_id = Column(String(500), nullable=True)
    cf_access_client_secret = Column(String(500), nullable=True)
    cf_token_url = Column(String(1000), nullable=True)
    # How hard this site is crawled: polite | standard | aggressive. Per site,
    # because the acceptable posture is a property of the site's terms, not of
    # the deployment. See services/kb/fetch_policy.py for what each one does and
    # what none of them will do.
    crawl_profile = Column(String(20), nullable=False, default="polite")
    last_discovered_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "name": self.name,
            "url": self.url,
            "scope": self.scope or {},
            "discovery_mode": self.discovery_mode,
            "schedule": self.schedule,
            "status": self.status,
            # Presence, not value: the secret must never reach a browser.
            "cf_access_client_id": self.cf_access_client_id,
            "cf_token_url": self.cf_token_url,
            "crawl_profile": self.crawl_profile or "polite",
            "has_cloudflare_credentials": bool(
                self.cf_access_client_id and self.cf_access_client_secret
            ),
            "last_discovered_at": self.last_discovered_at.isoformat()
            if self.last_discovered_at
            else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBDiscoveryRun(KBBase):
    """One discovery execution against one reference site.

    A run is recorded even when it surfaces nothing, because "nothing appeared in
    the registry" is the symptom of at least four different causes — the site is
    blocked, robots.txt denies the documents, the scope patterns match nothing, or
    the pages were all unchanged. Without the run record the curator can only
    guess. The full report is kept so a failure can be diagnosed after the fact,
    not only while the request is open.
    """

    __tablename__ = "kb_discovery_runs"
    __table_args__ = (Index("ix_kb_discovery_run_site", "site_id", "started_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbdr"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    site_id = Column(
        String(64),
        ForeignKey("kb_reference_sites.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trigger = Column(String(20), nullable=False, default="manual")  # manual | scheduled
    actor = Column(String(120), nullable=False, default="system")
    # Lifecycle of the job. ``running`` is a real state now that discovery is
    # asynchronous: the request returns immediately and a worker drains the site.
    status = Column(String(20), nullable=False, default="queued", index=True)
    # ok | empty | partial | blocked | error
    outcome = Column(String(20), nullable=False, default="ok", index=True)
    # How many chunks have run, and how many URLs are still queued.
    chunks = Column(Integer, nullable=False, default=0)
    remaining = Column(Integer, nullable=False, default=0)

    discovered = Column(Integer, nullable=False, default=0)
    created = Column(Integer, nullable=False, default=0)
    updated = Column(Integer, nullable=False, default=0)
    duplicates = Column(Integer, nullable=False, default=0)
    fetched = Column(Integer, nullable=False, default=0)
    blocked = Column(Integer, nullable=False, default=0)
    robots_denied = Column(Integer, nullable=False, default=0)

    duration_ms = Column(Integer, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    # Everything the crawler reported: seed status, links, sitemaps, errors.
    report = Column(JSON, nullable=False, default=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "site_id": self.site_id,
            "trigger": self.trigger,
            "actor": self.actor,
            "status": self.status,
            "outcome": self.outcome,
            "chunks": self.chunks,
            "remaining": self.remaining,
            "discovered": self.discovered,
            "created": self.created,
            "updated": self.updated,
            "duplicates": self.duplicates,
            "fetched": self.fetched,
            "blocked": self.blocked,
            "robots_denied": self.robots_denied,
            "duration_ms": self.duration_ms,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "report": self.report or {},
        }


class KBRegistryDocument(KBBase):
    """A candidate/validated/ingested document in an instance registry.

    Identity is the content hash, not the URL: ``(instance_id, content_hash)`` is
    unique, so the same bytes discovered under a second URL surface as a
    duplicate rather than re-entering the registry. The URL is provenance.
    """

    __tablename__ = "kb_registry_documents"
    __table_args__ = (
        UniqueConstraint("instance_id", "content_hash", name="uq_kb_registry_doc_hash"),
        Index("ix_kb_registry_status", "instance_id", "status"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbd"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    site_id = Column(
        String(64), ForeignKey("kb_reference_sites.id", ondelete="SET NULL"), nullable=True
    )
    canonical_url = Column(String(1000), nullable=False)
    content_hash = Column(String(64), nullable=False)
    title = Column(String(500), nullable=False)
    content_type = Column(String(80), nullable=False, default="text/html")
    snippet = Column(Text, nullable=True)
    publication_date = Column(DateTime(timezone=True), nullable=True)

    # candidate | validated | rejected | ingested | stale | failed
    status = Column(String(20), nullable=False, default="candidate")
    version = Column(Integer, nullable=False, default=1)

    discovered_at = Column(DateTime(timezone=True), server_default=func.now())
    validated_at = Column(DateTime(timezone=True), nullable=True)
    ingested_at = Column(DateTime(timezone=True), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    crawl_metadata = Column(JSON, nullable=False, default=dict)
    content_text = Column(Text, nullable=True)
    # Extraction state is separate from ingestion state on purpose: a document
    # can be ingested (chunked and embedded) with no facts extracted yet, which
    # is exactly the state the pipeline was stuck in before extraction existed.
    # ``pending`` → the text has not been analysed; ``extracted`` → facts are in
    # crawl_metadata; ``failed`` → the last attempt raised (see extraction_error).
    extraction_state = Column(String(20), nullable=False, default="pending")
    extraction_version = Column(Integer, nullable=False, default=0)
    extraction_error = Column(Text, nullable=True)
    # Per-document overrides of the extraction parameters (mode, budgets,
    # chunk counts). Sparse: only the overridden keys are stored; everything
    # else follows the deployment default in settings.
    extraction_params = Column(JSON, nullable=False, default=dict)

    def as_dict(self, include_content: bool = False) -> dict:
        data = {
            "id": self.id,
            "instance_id": self.instance_id,
            "site_id": self.site_id,
            "canonical_url": self.canonical_url,
            "content_hash": self.content_hash,
            "title": self.title,
            "content_type": self.content_type,
            "snippet": self.snippet,
            "publication_date": self.publication_date.isoformat()
            if self.publication_date
            else None,
            "status": self.status,
            "version": self.version,
            "discovered_at": self.discovered_at.isoformat() if self.discovered_at else None,
            "validated_at": self.validated_at.isoformat() if self.validated_at else None,
            "ingested_at": self.ingested_at.isoformat() if self.ingested_at else None,
            "rejection_reason": self.rejection_reason,
            "crawl_metadata": self.crawl_metadata or {},
            "extraction_state": self.extraction_state,
            "extraction_version": self.extraction_version,
            "extraction_error": self.extraction_error,
            "extraction_params": self.extraction_params or {},
        }
        if include_content:
            data["content_text"] = self.content_text
        return data


class KBJob(KBBase):
    """A long-running operation, with its progress.

    Uploading a large archive and running the pipeline over a corpus both take
    longer than an HTTP request can hold — and longer than the web server's
    worker timeout, which is what killed a 5 GB upload with an opaque 502 after
    twelve minutes. Such work therefore runs in the background, and this row is
    how a caller watches it.

    Persisted rather than held in a process dict because the deployment runs more
    than one worker: a job submitted to worker A must be pollable from worker B,
    and progress must survive a restart rather than vanish with the process that
    was making it.
    """

    __tablename__ = "kb_jobs"
    __table_args__ = (
        Index("ix_kb_job_instance_status", "instance_id", "status"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbj"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # upload | pipeline | ingest
    kind = Column(String(30), nullable=False, default="upload")
    # queued | running | complete | failed
    status = Column(String(20), nullable=False, default="queued", index=True)
    # One line a person can read: "expanding archive", "embedding 12 of 40".
    stage = Column(String(120), nullable=True)
    # Counters, always both present so a UI can render a bar without null checks.
    total = Column(Integer, nullable=False, default=0)
    done = Column(Integer, nullable=False, default=0)
    # Anything else worth showing: per-file results, counts by kind, warnings.
    detail = Column(JSON, nullable=False, default=dict)
    error = Column(Text, nullable=True)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    def as_dict(self) -> dict:
        percent = None
        if self.total and self.total > 0:
            percent = min(100, int(round(100.0 * (self.done or 0) / self.total)))
        elif self.status == "complete":
            percent = 100
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "kind": self.kind,
            "status": self.status,
            "stage": self.stage,
            "total": self.total or 0,
            "done": self.done or 0,
            "percent": percent,
            "detail": self.detail or {},
            "error": self.error,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


class KBDocumentSource(KBBase):
    """Which sources included a document.

    A registry document is unique by content hash, so the same PDF found on two
    sites — or uploaded twice under different names — is **one** document with
    **one** set of embeddings. What was missing is the provenance: the document
    row carries a single ``site_id``, so a second source that found the same file
    looked as though it had found nothing.

    This table is the join: one row per (document, source). A document therefore
    appears under every source that included it, while the expensive work —
    chunking, embedding, extraction — happens once.

    ``site_id`` is nullable for a document with no declared source (a direct
    upload before uploads had a source, or an operator's manual entry). The
    uniqueness that matters is enforced in ``services.kb.service`` rather than by
    a constraint, because PostgreSQL treats NULLs as distinct and a partial
    index would behave differently on SQLite, where the unit tests run.
    """

    __tablename__ = "kb_document_sources"
    __table_args__ = (
        Index("ix_kb_doc_source_document", "instance_id", "document_id"),
        Index("ix_kb_doc_source_site", "instance_id", "site_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbds"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id = Column(
        String(64),
        ForeignKey("kb_registry_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    site_id = Column(
        String(64),
        ForeignKey("kb_reference_sites.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Where this source saw it: the page URL that linked it, or the file name for
    # an upload. Two sources can reference the same bytes at different addresses.
    url = Column(String(1000), nullable=True)
    run_id = Column(String(64), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "document_id": self.document_id,
            "site_id": self.site_id,
            "url": self.url,
            "run_id": self.run_id,
            "first_seen_at": self.first_seen_at.isoformat() if self.first_seen_at else None,
            "last_seen_at": self.last_seen_at.isoformat() if self.last_seen_at else None,
        }


class KBDocumentVersion(KBBase):
    """A content snapshot of a registry document."""

    __tablename__ = "kb_document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version", name="uq_kb_doc_version"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbv"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id = Column(
        String(64),
        ForeignKey("kb_registry_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    content_hash = Column(String(64), nullable=False)
    version = Column(Integer, nullable=False)
    content_text = Column(Text, nullable=True)
    change_summary = Column(Text, nullable=True)
    crawled_at = Column(DateTime(timezone=True), server_default=func.now())


class KBEntity(KBBase):
    """A node in the instance knowledge graph.

    The graph is the source of truth; the vector index is derived from it and
    the registry content. ``properties`` is open (extractor output) and each
    property value may be a list of ``{value, date, source_document_id}`` so a
    card can mark a fact stale against a newer-dated fact from a trusted source.
    """

    __tablename__ = "kb_entities"
    __table_args__ = (
        UniqueConstraint("instance_id", "entity_type", "name", name="uq_kb_entity_name"),
        Index("ix_kb_entity_type", "instance_id", "entity_type"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbe"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    entity_type = Column(String(120), nullable=False)
    name = Column(String(500), nullable=False)
    properties = Column(JSON, nullable=False, default=dict)
    provenance = Column(JSON, nullable=False, default=dict)
    confidence = Column(Float, nullable=True)
    status = Column(String(20), nullable=False, default="proposed")
    low_confidence_merge = Column(Boolean, nullable=False, default=False)
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "entity_type": self.entity_type,
            "name": self.name,
            "properties": self.properties or {},
            "provenance": self.provenance or {},
            "confidence": self.confidence,
            "status": self.status,
            "low_confidence_merge": self.low_confidence_merge,
            "version": self.version,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBEntityMention(KBBase):
    """Where an entity is actually named in the corpus.

    Extraction records the document and chunk a node came from. The suggestion
    engine used to count support with ``content_text ILIKE '%name%'``, which
    matched a two-letter name inside unrelated words and could not distinguish
    "the document mentions Kenya" from "the document is about Kenya". A mention
    row is a verified occurrence: the name matched on word boundaries, in a
    named chunk, so one row is one piece of real evidence.

    There is one row per (entity, document): ``occurrence`` counts the
    word-boundary matches in the document's text, ``chunk_id`` names the first
    chunk that contains the name, and ``snippet`` shows that first match in
    context. The pair is unique, so re-extraction replaces a document's rows
    instead of adding a second copy and inflating the count.

    A character offset is deliberately not stored: the text is replaced on
    re-extraction, so an offset into the old text would point at the wrong
    place, while the chunk and the snippet stay meaningful.
    """

    __tablename__ = "kb_entity_mentions"
    __table_args__ = (
        UniqueConstraint(
            "entity_id", "document_id", name="uq_kb_mention_entity_document"
        ),
        Index("ix_kb_mention_entity", "instance_id", "entity_id"),
        Index("ix_kb_mention_document", "instance_id", "document_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbm"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    entity_id = Column(
        String(64), ForeignKey("kb_entities.id", ondelete="CASCADE"), nullable=False
    )
    document_id = Column(
        String(64),
        ForeignKey("kb_registry_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_id = Column(String(64), nullable=True)
    occurrence = Column(Integer, nullable=False, default=1)
    # The matched text as written, so a curator can see the basis ("UNHCR
    # Kenya") rather than the normalised node name.
    snippet = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "entity_id": self.entity_id,
            "document_id": self.document_id,
            "chunk_id": self.chunk_id,
            "occurrence": self.occurrence,
            "snippet": self.snippet,
        }


class KBRelationship(KBBase):
    """A directed, typed edge in the instance knowledge graph."""

    __tablename__ = "kb_relationships"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "subject_id", "predicate", "object_id", name="uq_kb_relationship"
        ),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbr"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    subject_id = Column(
        String(64), ForeignKey("kb_entities.id", ondelete="CASCADE"), nullable=False
    )
    predicate = Column(String(120), nullable=False, index=True)
    object_id = Column(
        String(64), ForeignKey("kb_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    properties = Column(JSON, nullable=False, default=dict)
    provenance = Column(JSON, nullable=False, default=dict)
    confidence = Column(Float, nullable=True)
    status = Column(String(20), nullable=False, default="proposed")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "subject_id": self.subject_id,
            "predicate": self.predicate,
            "object_id": self.object_id,
            "properties": self.properties or {},
            "provenance": self.provenance or {},
            "confidence": self.confidence,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBFact(KBBase):
    """A normalised property fact: one row per (entity, property, value, source).

    Facts used to live only inside ``KBEntity.properties`` as a JSON history
    array. That was readable but not queryable: no index on value, property or
    date, every new fact rewrote the whole blob, and contradiction detection had
    to load and parse every entity in Python. This table is the indexed,
    temporal representation; the JSON history on the entity remains the
    materialised view the API and card generator read.

    ``fact_date`` is the validity date as recorded (ISO date/month/year text, not
    a coerced timestamp, because a model may only know a year). ``stale`` marks
    a superseded value; ``orphaned`` marks a fact whose source document left the
    corpus. A fact is unique per (entity, property, value, source document,
    fact_date) so re-ingestion updates the row instead of duplicating it.
    """

    __tablename__ = "kb_facts"
    __table_args__ = (
        UniqueConstraint(
            "entity_id", "property", "value_text", "source_document_id", "fact_date",
            name="uq_kb_fact_source",
        ),
        Index("ix_kb_fact_entity_property", "entity_id", "property"),
        Index("ix_kb_fact_property_value", "property", "value_text"),
        Index("ix_kb_fact_document", "source_document_id"),
        Index("ix_kb_fact_status", "stale", "orphaned"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbf"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    entity_id = Column(
        String(64), ForeignKey("kb_entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entity_type = Column(String(120), nullable=False, index=True)
    property = Column(String(200), nullable=False)
    value_text = Column(Text, nullable=False, default="")
    value_numeric = Column(Float, nullable=True)
    datatype = Column(String(40), nullable=False, default="string")
    fact_date = Column(String(40), nullable=False, default="")
    source_document_id = Column(String(64), nullable=False, default="")
    source_title = Column(String(500), nullable=True)
    source_url = Column(String(1000), nullable=True)
    confidence = Column(Float, nullable=True)
    stale = Column(Boolean, nullable=False, default=False)
    orphaned = Column(Boolean, nullable=False, default=False)
    # Curation outcome for a contradiction: "chosen" for the value the
    # curator kept, "rejected" for the other value(s), NULL when the fact
    # has not been arbitrated. The rejecting side stays in the table as
    # auditable history, but scans and evidence readers ignore it.
    arbitration = Column(String(20), nullable=True)
    arbitration_suggestion_id = Column(String(64), nullable=True)
    arbitrated_at = Column(DateTime(timezone=True), nullable=True)
    arbitrated_by = Column(String(120), nullable=True)
    # Evidence provenance from the model pass: the quoted source text the fact
    # was verified against and how the verification went (verified, verified_fuzzy,
    # missing, unchecked).
    evidence_text = Column(Text, nullable=True)
    evidence_status = Column(String(20), nullable=True)
    evidence_method = Column(String(20), nullable=True)
    evidence_chunk = Column(Integer, nullable=True)
    valid_from = Column(String(40), nullable=True)
    valid_until = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class KBLlmCache(KBBase):
    """Chunk-level cache for model extraction responses.

    The prompt (chunk text + ontology vocabulary + budgets) is hashed into an id.
    Re-extracting a document after raising the chunk ceiling or the time budget
    then reuses the answers for chunks already read instead of paying for them
    again; a changed ontology or model changes the prompt and therefore misses
    the cache. Rows are instance-scoped and can be pruned at any time.
    """

    __tablename__ = "kb_llm_cache"
    __table_args__ = (
        Index("ix_kb_llm_cache_instance_id", "instance_id"),
    )
    id = Column(String(64), primary_key=True)
    instance_id = Column(String(64), nullable=False)
    model = Column(String(120), nullable=True)
    response = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "model": self.model,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBChunk(KBBase):
    """A chunk of an ingested document.

    The embedding lives in the existing ``document_embeddings`` table under a
    namespaced id (``kb:{instance_id}:{document_id}:{index}``), so the builder
    reuses the vector infrastructure instead of creating a second index. This
    row carries the mapping and the text; the vector row carries the distance.
    """

    __tablename__ = "kb_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_kb_chunk_index"),
        Index("ix_kb_chunks_document_id", "document_id"),
        Index("ix_kb_chunks_section_type", "instance_id", "section_type"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbc"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False
    )
    document_id = Column(
        String(64),
        ForeignKey("kb_registry_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    # Document-section label (findings, methodology, …), assigned by
    # services/kb/section_typing.py. "other" until typing runs, so the column is
    # never NULL and a filter can always match it.
    section_type = Column(String(40), nullable=False, default="other")
    section_type_source = Column(String(20), nullable=False, default="default")
    embedding_ref = Column(String(255), nullable=True)
    embedding_status = Column(String(20), nullable=False, default="pending")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class KBSuggestion(KBBase):
    """A reviewable action proposed by the suggestion engine.

    The system never creates a card directly: it proposes, and only an accepted,
    auto-accepted, or user-approved suggestion instantiates a card. Dismissals
    keep their reason so the same evidence is not re-proposed.
    """

    __tablename__ = "kb_suggestions"
    __table_args__ = (Index("ix_kb_suggestion_status", "instance_id", "status"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbsg"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # new_card | card_update | entity_merge | ontology_refinement | contradiction
    suggestion_type = Column(String(40), nullable=False, index=True)
    entity_type = Column(String(120), nullable=True, index=True)
    title = Column(String(500), nullable=False)
    summary = Column(Text, nullable=True)
    justification = Column(Text, nullable=True)
    confidence = Column(Float, nullable=False, default=0.5)

    # pending | approved | auto_accepted | dismissed | reverted | applied
    status = Column(String(20), nullable=False, default="pending", index=True)
    payload = Column(JSON, nullable=False, default=dict)
    evidence = Column(JSON, nullable=False, default=list)
    template_id = Column(String(64), nullable=True)
    entity_id = Column(String(64), nullable=True)

    auto_accepted = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String(120), nullable=True)
    resolution_reason = Column(Text, nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "suggestion_type": self.suggestion_type,
            "entity_type": self.entity_type,
            "title": self.title,
            "summary": self.summary,
            "justification": self.justification,
            "confidence": self.confidence,
            "status": self.status,
            "payload": self.payload or {},
            "evidence": self.evidence or [],
            "template_id": self.template_id,
            "entity_id": self.entity_id,
            "auto_accepted": self.auto_accepted,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolved_by": self.resolved_by,
            "resolution_reason": self.resolution_reason,
        }


class KBWikiPage(KBBase):
    """An instantiated knowledge card / wiki page.

    ``sections`` keeps the rendered content per section; ``user_edited_sections``
    records which sections a human touched. A later update must not silently
    overwrite those, so the update path skips them and flags the conflict in the
    suggestion instead.
    """

    __tablename__ = "kb_wiki_pages"
    __table_args__ = (Index("ix_kb_page_entity", "instance_id", "entity_type"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbp"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entity_id = Column(
        String(64), ForeignKey("kb_entities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The primary graph node stays in ``entity_id``. A card may be built on
    # more than one node — a Country card supported by its settlements and
    # operations — and those additional node ids live here. Section-level links
    # (which node and which property feeds each section) are stored on the
    # section itself under ``links``.
    linked_entity_ids = Column(JSON, nullable=False, default=list)
    template_id = Column(String(64), nullable=True)
    card_code = Column(String(40), nullable=True)
    entity_type = Column(String(120), nullable=False, index=True)
    title = Column(String(500), nullable=False)
    # draft | approved | stale
    status = Column(String(20), nullable=False, default="draft", index=True)
    sections = Column(JSON, nullable=False, default=dict)
    user_edited_sections = Column(JSON, nullable=False, default=list)
    source_document_ids = Column(JSON, nullable=False, default=list)
    confidence = Column(Float, nullable=True)
    ontology_version = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(String(120), nullable=True)
    # A lock protects a card from deletion and renaming while leaving its content
    # editable. "Locked" is exactly one predicate (locked_by IS NOT NULL), and the
    # CHECK constraint below requires a timestamp and a reason with it, so a
    # half-locked row cannot exist.
    locked_by = Column(String(120), nullable=True)
    locked_at = Column(DateTime(timezone=True), nullable=True)
    lock_comment = Column(Text, nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "entity_id": self.entity_id,
            "linked_entity_ids": list(self.linked_entity_ids or []),
            "template_id": self.template_id,
            "card_code": self.card_code,
            "entity_type": self.entity_type,
            "title": self.title,
            "status": self.status,
            "sections": self.sections or {},
            "user_edited_sections": self.user_edited_sections or [],
            "source_document_ids": self.source_document_ids or [],
            "confidence": self.confidence,
            "ontology_version": self.ontology_version,
            "version": self.version,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "approved_by": self.approved_by,
            "locked_by": self.locked_by,
            "locked_at": self.locked_at.isoformat() if self.locked_at else None,
            "lock_comment": self.lock_comment,
            "locked": self.locked_by is not None,
        }


class KBPageRevision(KBBase):
    """A snapshot of a card at one version.

    Every mutation of a page writes a revision, so the card has a diff-style
    history rather than a version counter that names a state nobody can inspect.
    The snapshot is the whole ``sections`` document, not a delta: cards are small,
    and a full document can be rendered or restored without replaying a chain.
    """

    __tablename__ = "kb_page_revisions"
    __table_args__ = (
        UniqueConstraint("page_id", "version", name="uq_kb_page_revision_version"),
        Index("ix_kb_page_revision_page", "page_id", "version"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbpr"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_id = Column(
        String(64),
        ForeignKey("kb_wiki_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version = Column(Integer, nullable=False)
    # created | section_edited | section_regenerated | regenerated | approved |
    # suggestion_applied | suggestion_reverted | reverted
    change_type = Column(String(40), nullable=False, default="updated")
    summary = Column(Text, nullable=True)
    # Sections touched by this change, so the history can point at what moved.
    changed_sections = Column(JSON, nullable=False, default=list)
    status = Column(String(20), nullable=False, default="draft")
    sections = Column(JSON, nullable=False, default=dict)
    user_edited_sections = Column(JSON, nullable=False, default=list)
    source_document_ids = Column(JSON, nullable=False, default=list)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self, include_sections: bool = False) -> dict:
        data = {
            "id": self.id,
            "instance_id": self.instance_id,
            "page_id": self.page_id,
            "version": self.version,
            "change_type": self.change_type,
            "summary": self.summary,
            "changed_sections": self.changed_sections or [],
            "status": self.status,
            "user_edited_sections": self.user_edited_sections or [],
            "source_document_ids": self.source_document_ids or [],
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_sections:
            data["sections"] = self.sections or {}
        return data


class KBPageComment(KBBase):
    """A discussion note on a card, optionally anchored to one section.

    Card-specific questions — "is this figure from the 2024 or the 2025
    evaluation?", "two documents disagree here" — belong next to the section they
    are about, not in a general queue. ``resolved`` closes a thread without
    deleting it, so the reasoning stays on the record.
    """

    __tablename__ = "kb_page_comments"
    __table_args__ = (Index("ix_kb_page_comment_page", "page_id", "created_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbpc"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_id = Column(
        String(64),
        ForeignKey("kb_wiki_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # NULL anchors the note to the card as a whole.
    section_key = Column(String(120), nullable=True, index=True)
    body = Column(Text, nullable=False)
    kind = Column(String(30), nullable=False, default="note")  # note | issue | decision
    resolved = Column(Boolean, nullable=False, default=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String(120), nullable=True)
    created_by = Column(String(120), nullable=False, default="curator")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "page_id": self.page_id,
            "section_key": self.section_key,
            "body": self.body,
            "kind": self.kind,
            "resolved": self.resolved,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolved_by": self.resolved_by,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBUnmappedSignal(KBBase):
    """An extraction that did not fit the current ontology.

    These are the raw material of the refinement loop. A recurring label above
    the threshold becomes an ontology-refinement suggestion; a label with one
    occurrence stays invisible noise.
    """

    __tablename__ = "kb_unmapped_signals"
    __table_args__ = (
        UniqueConstraint("instance_id", "kind", "label", name="uq_kb_unmapped_label"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbu"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind = Column(String(40), nullable=False)  # entity | relationship | property
    label = Column(String(300), nullable=False)
    # The type the label was read under, when there was one. A column in a
    # Country table is evidence for a Country property; the same word in free
    # prose is not evidence for anything. Without it the refinement loop
    # attached every unresolved column to the abstract root, which is a schema
    # change nobody can judge.
    entity_type = Column(String(120), nullable=True)
    occurrences = Column(Integer, nullable=False, default=1)
    examples = Column(JSON, nullable=False, default=list)
    resolved = Column(Boolean, nullable=False, default=False)
    first_seen_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "kind": self.kind,
            "label": self.label,
            "entity_type": self.entity_type,
            "occurrences": self.occurrences,
            "examples": self.examples or [],
            "resolved": self.resolved,
            "first_seen_at": self.first_seen_at.isoformat() if self.first_seen_at else None,
            "last_seen_at": self.last_seen_at.isoformat() if self.last_seen_at else None,
        }


class KBAuditEvent(KBBase):
    """Append-only audit trail for every state transition.

    One row per decision: status change, ingestion, indexing, merge/split,
    suggestion resolution, card creation/update. The UI reads this for the
    per-instance activity feed; the metrics read it for acceptance and revert
    rates.
    """

    __tablename__ = "kb_audit_events"
    __table_args__ = (Index("ix_kb_audit_instance_time", "instance_id", "created_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kba"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type = Column(String(60), nullable=False, index=True)
    actor = Column(String(120), nullable=False, default="system")
    target_type = Column(String(60), nullable=True)
    target_id = Column(String(64), nullable=True)
    detail = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "event_type": self.event_type,
            "actor": self.actor,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "detail": self.detail or {},
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ----------------------------------------------------------------------
# Resource governance: typed relations, freshness, per-instance settings
# ----------------------------------------------------------------------
class KBResourceRelation(KBBase):
    """A typed, provenance-tiered edge between two curated resources.

    Distinct from ``KBRelationship`` (the extracted knowledge graph): this is a
    governance edge a human or an agent asserts *about the resources
    themselves* — this card is governed by that SOP, this card supersedes that
    one. The endpoint types are validated by ``RELATION_TYPE_MATRIX`` in the
    service, not by the database, because the matrix is policy and policy
    changes without a migration.
    """

    __tablename__ = "kb_resource_relations"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "from_type", "from_id", "relation_type", "to_type", "to_id",
            name="uq_kb_relation_edge",
        ),
        Index("ix_kb_relation_from", "instance_id", "from_type", "from_id"),
        Index("ix_kb_relation_to", "instance_id", "to_type", "to_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbrel"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_type = Column(String(40), nullable=False)
    from_id = Column(String(64), nullable=False)
    relation_type = Column(String(40), nullable=False)
    to_type = Column(String(40), nullable=False)
    to_id = Column(String(64), nullable=False)
    origin = Column(String(20), nullable=False, default="human")   # human | ai
    status = Column(String(20), nullable=False, default="confirmed")  # suggested | confirmed
    note = Column(Text, nullable=True)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "from_type": self.from_type,
            "from_id": self.from_id,
            "relation_type": self.relation_type,
            "to_type": self.to_type,
            "to_id": self.to_id,
            "origin": self.origin,
            "status": self.status,
            "note": self.note,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBFreshnessRule(KBBase):
    """A staleness rule: a card older than N days, optionally for one type."""

    __tablename__ = "kb_freshness_rules"

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbfr"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(200), nullable=False)
    max_age_days = Column(Integer, nullable=False)
    entity_type = Column(String(120), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "name": self.name,
            "max_age_days": self.max_age_days,
            "entity_type": self.entity_type,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBResourceFreshness(KBBase):
    """The staleness state of one card under one rule.

    A row exists only while the resource is stale, so "is it fresh" is the
    absence of a row — there is no third state to interpret.
    """

    __tablename__ = "kb_resource_freshness"
    __table_args__ = (
        UniqueConstraint("page_id", "rule_id", name="uq_kb_freshness_page_rule"),
        Index("ix_kb_freshness_instance", "instance_id", "status"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbfs"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_id = Column(
        String(64),
        ForeignKey("kb_wiki_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rule_id = Column(String(64), nullable=True)
    status = Column(String(20), nullable=False, default="stale")
    reason = Column(String(40), nullable=False, default="rule_run")
    marked_at = Column(DateTime(timezone=True), server_default=func.now())
    cleared_at = Column(DateTime(timezone=True), nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "page_id": self.page_id,
            "rule_id": self.rule_id,
            "status": self.status,
            "reason": self.reason,
            "marked_at": self.marked_at.isoformat() if self.marked_at else None,
            "cleared_at": self.cleared_at.isoformat() if self.cleared_at else None,
        }


class KBInstanceSettings(KBBase):
    """Per-instance configuration, as one JSON document per instance."""

    __tablename__ = "kb_instance_settings"

    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), primary_key=True
    )
    search = Column(JSON, nullable=False, default=dict)
    # Governance flags that are not about search: citation verification on/off,
    # and room for the next such switch without a migration per flag.
    governance = Column(JSON, nullable=False, default=dict)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    updated_by = Column(String(120), nullable=True)

    def as_dict(self) -> dict:
        return {
            "instance_id": self.instance_id,
            "search": self.search or {},
            "governance": self.governance or {},
            "updated_by": self.updated_by,
        }


# ----------------------------------------------------------------------
# Evaluation: measuring whether the output is any good
# ----------------------------------------------------------------------
class KBEvalDataset(KBBase):
    """A reusable set of cases for one capability.

    Datasets hold inputs only; the expectation lives on the experiment, so the
    same dataset can be scored under different definitions of "good".
    """

    __tablename__ = "kb_eval_datasets"

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbed"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(200), nullable=False)
    # retrieval | card_section | extraction
    capability = Column(String(40), nullable=False)
    description = Column(Text, nullable=True)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "name": self.name,
            "capability": self.capability,
            "description": self.description,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBEvalCase(KBBase):
    """One input to evaluate.

    ``query`` is the question or search string; ``filters`` narrows it (section
    types, status); ``expected`` is JSON whose shape depends on the capability
    (``doc_ids`` for retrieval, ``points`` for a card section, ``triples`` for
    extraction). ``origin`` records whether a human wrote the case or the seed
    generator proposed it and nobody has reviewed it yet.
    """

    __tablename__ = "kb_eval_cases"
    __table_args__ = (Index("ix_kb_eval_case_dataset", "dataset_id", "created_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbec"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset_id = Column(
        String(64),
        ForeignKey("kb_eval_datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    capability = Column(String(40), nullable=False)
    query = Column(Text, nullable=False)
    filters = Column(JSON, nullable=False, default=dict)
    expected = Column(JSON, nullable=False, default=dict)
    tags = Column(JSON, nullable=False, default=list)
    notes = Column(Text, nullable=True)
    origin = Column(String(20), nullable=False, default="human")  # human | seeded
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "dataset_id": self.dataset_id,
            "capability": self.capability,
            "query": self.query,
            "filters": self.filters or {},
            "expected": self.expected or {},
            "tags": self.tags or [],
            "notes": self.notes,
            "origin": self.origin,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBEvalExperiment(KBBase):
    """A dataset plus a definition of what a good result is."""

    __tablename__ = "kb_eval_experiments"

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbex"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset_id = Column(
        String(64),
        ForeignKey("kb_eval_datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(200), nullable=False)
    # Run configuration: mode, weights, section_types, model, judge_model,
    # judge_threshold. Kept as JSON so a new knob needs no migration.
    config = Column(JSON, nullable=False, default=dict)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "dataset_id": self.dataset_id,
            "name": self.name,
            "config": self.config or {},
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBEvalRun(KBBase):
    """One execution of an experiment.

    The summary records which model generated the output and which judged it, so
    the circularity of judging a model with itself is visible rather than
    assumed away.
    """

    __tablename__ = "kb_eval_runs"
    __table_args__ = (Index("ix_kb_eval_run_experiment", "experiment_id", "started_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kber"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    experiment_id = Column(
        String(64),
        ForeignKey("kb_eval_experiments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String(20), nullable=False, default="queued")  # queued|running|complete|failed
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)
    summary = Column(JSON, nullable=False, default=dict)
    error = Column(Text, nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "experiment_id": self.experiment_id,
            "status": self.status,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "summary": self.summary or {},
            "error": self.error,
        }


class KBEvalResult(KBBase):
    """The outcome of one case in one run."""

    __tablename__ = "kb_eval_results"
    __table_args__ = (Index("ix_kb_eval_result_run", "run_id", "case_id"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbres"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id = Column(
        String(64),
        ForeignKey("kb_eval_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    case_id = Column(
        String(64),
        ForeignKey("kb_eval_cases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    score = Column(Float, nullable=True)
    passed = Column(Boolean, nullable=False, default=False)
    verdict = Column(JSON, nullable=False, default=dict)
    output = Column(JSON, nullable=False, default=dict)
    latency_ms = Column(Integer, nullable=True)
    tokens_in = Column(Integer, nullable=True)
    tokens_out = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "case_id": self.case_id,
            "score": self.score,
            "passed": self.passed,
            "verdict": self.verdict or {},
            "output": self.output or {},
            "latency_ms": self.latency_ms,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "error": self.error,
        }


class KBLlmUsage(KBBase):
    """One LLM call: what asked, what answered, what it cost.

    Written by the single LLM seam (``services/kb/llm.py``) for every call,
    success or failure. ``estimated`` is true when the provider reported no token
    usage and the counts were derived from text length — never presented as
    measured. Cost is nullable because a local model has no per-token price.
    """

    __tablename__ = "kb_llm_usage"
    __table_args__ = (Index("ix_kb_llm_usage_instance_time", "instance_id", "created_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbllm"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    operation = Column(String(40), nullable=False, index=True)
    model = Column(String(200), nullable=False)
    provider = Column(String(80), nullable=True)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Float, nullable=True)
    # Environmental estimate ranges (nullable: no published figures is not zero).
    energy_kwh_min = Column(Float, nullable=True)
    energy_kwh_max = Column(Float, nullable=True)
    gwp_kgco2e_min = Column(Float, nullable=True)
    gwp_kgco2e_max = Column(Float, nullable=True)
    water_l_min = Column(Float, nullable=True)
    water_l_max = Column(Float, nullable=True)
    footprint_basis = Column(JSON, nullable=False, default=dict)
    status = Column(String(20), nullable=False, default="ok")  # ok | failed
    estimated = Column(Boolean, nullable=False, default=False)
    latency_ms = Column(Integer, nullable=True)
    actor = Column(String(120), nullable=True)
    request_id = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "operation": self.operation,
            "model": self.model,
            "provider": self.provider,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": self.cost_usd,
            "status": self.status,
            "estimated": self.estimated,
            "latency_ms": self.latency_ms,
            "actor": self.actor,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KBModelProvider(KBBase):
    """A configured model endpoint for one instance.

    Separates *which model* from *how the process was started*. Before this,
    ``EMBEDDING_MODEL`` and ``LLM_MODEL`` were process-wide environment values, so
    two knowledge bases could not use different models and changing one meant
    editing a deployment file. A row here overrides the environment for that
    instance and kind; with no rows, behaviour is unchanged.
    """

    __tablename__ = "kb_model_providers"
    __table_args__ = (
        UniqueConstraint("instance_id", "kind", "name", name="uq_kb_provider_name"),
        Index("ix_kb_provider_kind", "instance_id", "kind"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbmp"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind = Column(String(20), nullable=False)  # embedding | llm | rerank
    name = Column(String(120), nullable=False)
    base_url = Column(String(500), nullable=False)
    model = Column(String(200), nullable=False)
    dimensions = Column(Integer, nullable=True)  # embedding only
    # A reference to a secret, never the secret: "env:LLM_API_KEY". Storing the
    # key here would put a credential in the instance database and in every dump.
    api_key_ref = Column(String(120), nullable=True)
    is_default = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "kind": self.kind,
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "dimensions": self.dimensions,
            "api_key_ref": self.api_key_ref,
            "is_default": self.is_default,
        }


class KBResultRating(KBBase):
    """A 1-5 rating of one search result.

    Feedback only: it does not feed ranking. Collecting a signal and acting on it
    are separate decisions, and acting without a stated objective is how a
    ranking system learns to flatter. The (query, result, rater) triple is unique,
    so re-rating updates rather than stacks.
    """

    __tablename__ = "kb_result_ratings"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "query", "result_kind", "result_id", "rater",
            name="uq_kb_rating_rater",
        ),
        Index("ix_kb_rating_instance", "instance_id", "created_at"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbrt"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    query = Column(Text, nullable=False)
    result_kind = Column(String(20), nullable=False, default="document")
    result_id = Column(String(64), nullable=False, index=True)
    rating = Column(Integer, nullable=False)
    comment = Column(Text, nullable=True)
    rater = Column(String(120), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "query": self.query,
            "result_kind": self.result_kind,
            "result_id": self.result_id,
            "rating": self.rating,
            "comment": self.comment,
            "rater": self.rater,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ----------------------------------------------------------------------
# Strategic frameworks: classifying documents *along* a vocabulary
#
# A framework component is NOT an ontology entity. An entity is a thing the
# corpus talks about (Kakuma, WFP); a component is a dimension to classify a
# document along (GCM objective 7). Conflating them would put a scoring
# dimension into the graph and make every extraction query ambiguous.
# ----------------------------------------------------------------------
class KBFramework(KBBase):
    """A versioned strategic framework: the vocabulary a document is scored against.

    Versions are immutable once ``published``. A reworded objective is a new
    version, never an edit, because scores recorded against the old wording must
    stay attributable to it.
    """

    __tablename__ = "kb_frameworks"
    __table_args__ = (
        UniqueConstraint("instance_id", "slug", "version", name="uq_kb_framework_version"),
        Index("ix_kb_framework_status", "instance_id", "status"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbfw"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(200), nullable=False)
    slug = Column(String(120), nullable=False)
    version = Column(Integer, nullable=False, default=1)
    # draft | published | superseded
    status = Column(String(20), nullable=False, default="draft")
    description = Column(Text, nullable=True)
    source_url = Column(String(1000), nullable=True)
    # Calibrated thresholds and anything else a published version carries.
    settings = Column(JSON, nullable=False, default=dict)
    created_by = Column(String(120), nullable=False, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "name": self.name,
            "slug": self.slug,
            "version": self.version,
            "status": self.status,
            "description": self.description,
            "source_url": self.source_url,
            "settings": self.settings or {},
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "published_at": self.published_at.isoformat() if self.published_at else None,
        }


class KBFrameworkComponent(KBBase):
    """One component of a framework, optionally nested (objective → outcome → output).

    ``level`` makes the layers explicit so coarse-to-fine narrowing can score the
    top layer and then only the linked components of the layer below.
    """

    __tablename__ = "kb_framework_components"
    __table_args__ = (
        UniqueConstraint(
            "framework_id", "code", "parent_id", name="uq_kb_component_code"
        ),
        Index("ix_kb_component_framework_level", "framework_id", "level"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbfc"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    framework_id = Column(
        String(64),
        ForeignKey("kb_frameworks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_id = Column(String(64), nullable=True, index=True)
    code = Column(String(60), nullable=False, index=True)
    title = Column(String(500), nullable=False)
    description = Column(Text, nullable=True)
    level = Column(Integer, nullable=False, default=1)
    sort_order = Column(Integer, nullable=False, default=0)
    # Whatever the vocabulary carries beyond title and description.
    metadata_json = Column("metadata", JSON, nullable=False, default=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "framework_id": self.framework_id,
            "parent_id": self.parent_id,
            "code": self.code,
            "title": self.title,
            "description": self.description,
            "level": self.level,
            "sort_order": self.sort_order,
            "metadata": self.metadata_json or {},
        }


class KBFrameworkLink(KBBase):
    """A crosswalk edge between two components, possibly across frameworks.

    This is what makes a large vocabulary traversable: score the 23 objectives,
    follow the links to the 100+ outputs they govern, and score only those.
    """

    __tablename__ = "kb_framework_links"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "from_component_id", "to_component_id", "link_type",
            name="uq_kb_framework_link",
        ),
        Index("ix_kb_link_from", "instance_id", "from_component_id"),
        Index("ix_kb_link_to", "instance_id", "to_component_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbfl"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_component_id = Column(String(64), nullable=False)
    to_component_id = Column(String(64), nullable=False)
    # addresses | contributes-to | measures
    link_type = Column(String(40), nullable=False, default="addresses")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "from_component_id": self.from_component_id,
            "to_component_id": self.to_component_id,
            "link_type": self.link_type,
        }


class KBMappingRun(KBBase):
    """One scoring pass over one framework.

    A re-run is a new row, so old scores stay inspectable and a prompt or model
    change is comparable (F4.2 diffs two runs).
    """

    __tablename__ = "kb_mapping_runs"
    __table_args__ = (Index("ix_kb_mapping_run_framework", "instance_id", "framework_id"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbmr"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    framework_id = Column(
        String(64),
        ForeignKey("kb_frameworks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String(20), nullable=False, default="queued")  # queued|running|complete|failed
    scope = Column(JSON, nullable=False, default=dict)
    config = Column(JSON, nullable=False, default=dict)
    summary = Column(JSON, nullable=False, default=dict)
    error = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "framework_id": self.framework_id,
            "status": self.status,
            "scope": self.scope or {},
            "config": self.config or {},
            "summary": self.summary or {},
            "error": self.error,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


class KBDocumentMapping(KBBase):
    """How strongly one document addresses one framework component.

    ``band`` is derived from ``score`` by code, not taken from the model: the
    score is the measurement and the band is its interpretation. ``evidence``
    holds the quoted passage the score rests on, with whether that quote was
    verified against the text the model actually read.
    """

    __tablename__ = "kb_document_mappings"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "component_id", "run_id", name="uq_kb_document_mapping"
        ),
        Index("ix_kb_mapping_document", "instance_id", "document_id"),
        Index("ix_kb_mapping_component", "instance_id", "component_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbdm"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id = Column(String(64), nullable=False, index=True)
    framework_id = Column(String(64), nullable=False, index=True)
    component_id = Column(String(64), nullable=False, index=True)
    run_id = Column(
        String(64),
        ForeignKey("kb_mapping_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    score = Column(Float, nullable=False)
    band = Column(String(30), nullable=False)
    reasoning = Column(Text, nullable=True)
    evidence = Column(JSON, nullable=False, default=dict)
    model = Column(String(200), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "document_id": self.document_id,
            "framework_id": self.framework_id,
            "component_id": self.component_id,
            "run_id": self.run_id,
            "score": self.score,
            "band": self.band,
            "reasoning": self.reasoning,
            "evidence": self.evidence or {},
            "model": self.model,
        }


class KBChunkCorrection(KBBase):
    """A human's section-type correction that must survive re-ingestion.

    Keyed on the document's content hash and chunk index, not the chunk row's id:
    re-ingesting unchanged content creates new chunk rows, and a correction that
    vanished on re-ingest would be worse than no correction at all.
    """

    __tablename__ = "kb_chunk_corrections"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "content_hash", "chunk_index", name="uq_kb_chunk_correction"
        ),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbcc"))
    instance_id = Column(
        String(64), ForeignKey("kb_instances.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id = Column(String(64), nullable=False, index=True)
    content_hash = Column(String(64), nullable=False, index=True)
    chunk_index = Column(Integer, nullable=False)
    section_type = Column(String(40), nullable=False)
    previous_type = Column(String(40), nullable=True)
    corrected_by = Column(String(120), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "document_id": self.document_id,
            "content_hash": self.content_hash,
            "chunk_index": self.chunk_index,
            "section_type": self.section_type,
            "previous_type": self.previous_type,
            "corrected_by": self.corrected_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
