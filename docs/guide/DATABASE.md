# Metamorph — database schema and data model

One PostgreSQL server. A control database for the registry of knowledge bases, and
**one database per knowledge base** that owns everything about it.

The schema is defined in `backend/app/models/sql/kb.py`; migrations are the
ordered, checksummed ledger in `backend/app/db/migrations.py`. If this page and
the model disagree, the model is right — and that is a bug in this page.

---

## 1. Two databases

**Control database** (`metamorph`) — what is true across knowledge bases:

| Table | Holds |
|---|---|
| `kb_instances` | The registry: name, slug, database name, MCP port, ontology version, auto-accept threshold |
| `kb_instance_members` | Which user has which role on which instance |
| `app_users`, `app_user_sessions`, `app_auth_events` | Local accounts, sessions, auth audit |
| `app_settings`, `notification_settings`, `teams`, `team_members` | Application settings |
| `websites`, `topics`, `website_topics`, `knowledge_cards`, `validation_cards`, `kg_entities`, `kg_relationships`, `wiki_blocks`, `search_index`, … | The **legacy** single-tenant schema. Still read by the legacy endpoints and by `mcp/wiki`. Empty on a deployment that only uses `/kb`. |

**Instance database** (`kb_<slug>`) — everything about one knowledge base. The
tables are listed in §3. It is created when the instance is provisioned and
dropped when it is deleted.

A document id from one instance cannot resolve in another, because the connection
cannot see the other's tables. Isolation is structural, not a `WHERE` clause.

Per-instance configuration that the control database needs to know is **mirrored**
onto the `kb_instances` row (database name, MCP port, ontology version). That
mirror is why `_mirror_version` appears in the ontology code: the control row has
to learn that the instance's ontology moved.

---

## 2. Conventions

**Identifiers** are prefixed strings, not UUIDs: `kbi_` instance, `kbd_` document,
`kbe_` entity, `kbc_` chunk, `kbp_` page, `kbsg_` suggestion, `kbj_` job,
`kbu_` unmapped signal, `kbr_` relationship, `kbm_` mention. A prefixed id is
self-describing in a log line or a URL; a bare UUID is not.

**JSON columns** carry open data (`properties`, `provenance`, `sections`,
`crawl_metadata`, `detail`). SQL columns carry anything that is ever filtered,
sorted or joined on. Moving a field from JSON to a column is a migration, not a
refactor.

**Provenance is a column, not a store.** Every derived row records which document
produced it and with what confidence. Nothing is derived into a separate
database, because there is no separate database — no Neo4j, no object store, no
second index.

**Timestamps** are `timestamptz`, always. A registry that spans time zones and
gets copied between environments cannot afford naive timestamps.

---

## 3. The instance schema

### Configuration and provenance

| Table | Holds | Notes |
|---|---|---|
| `kb_ontology_versions` | An immutable ontology snapshot per version | Editing publishes a new version; nothing rewrites an old one |
| `kb_card_templates` | A template per entity type: sections, and the `eligibility` contract a card must satisfy | Versioned; risky edits must be acknowledged |
| `kb_instance_settings` | Search and governance settings, one JSON document per instance | Instance-local, so two knowledge bases can search differently |
| `kb_model_providers` | A configured endpoint per kind (`llm`, `embedding`, `rerank`) | Stores an environment-variable *name*, never a key |

### Sources and the registry

| Table | Holds |
|---|---|
| `kb_reference_sites` | A declared source: URL, crawl posture, scope, document hosts, Cloudflare credentials (secret never returned) |
| `kb_discovery_runs` | One crawl: outcome, counts per reason, report |
| `kb_registry_documents` | One document: title, URL, content type, `content_hash`, `content_text`, status, extraction state, `crawl_metadata` |
| `kb_document_sources` | One row per (document, source) — which sources included it |
| `kb_document_versions` | A content snapshot per version, with a change summary |

`kb_registry_documents.status` is a lifecycle, not a label:

| Status | Means |
|---|---|
| `candidate` | Discovered or uploaded; awaiting a curator |
| `validated` | Accepted; eligible for ingestion |
| `ingested` | Chunked, embedded, extracted; in the graph |
| `rejected` | Refused, with a reason in `rejection_reason` |
| `stale` | Removed from the corpus; facts keep their provenance, flagged orphaned |
| `failed` | Conversion or ingestion failed, with the reason |

**Identity is `content_hash`.** The same bytes found twice is one document with
one set of chunks and one set of embeddings. A changed document has a new hash and
becomes a new version.

**Which count am I looking at?** `GET /instances/{id}` reports `documents` as
every registry row — discovered, validated, ingested, rejected, stale and failed —
and `documents_by_status` as the breakdown. Only `ingested` rows are in the graph,
in the search index and in a card's evidence. A corpus of 3,500 rows of which
1,850 are ingested is a normal shape after a cleanup, not a partial import.

### Text and retrieval

| Table | Holds |
|---|---|
| `kb_chunks` | A chunk: text, index, `section_type`, `section_type_source` (`default`, `rules`, `llm`, `human`) |
| `kb_chunk_corrections` | A human's section-label correction, keyed so it survives re-ingestion |
| `document_embeddings` | pgvector rows, keyed `"{instance}:{document}:{chunk_index}"`, dimension from `VECTOR_DIMENSIONS` |

The embedding column's width is deployment-specific: changing the embedding model
means dropping and rebuilding both embedding tables. This is why the cosine index
is created by `vectors.ensure_schema` rather than by a migration — the width is
read from configuration at boot.

### The graph

| Table | Holds |
|---|---|
| `kb_entities` | A node: `entity_type`, `name`, `properties`, `provenance`, `confidence`, `status` |
| `kb_relationships` | A directed, typed edge between two entities |
| `kb_entity_mentions` | Where an entity is actually named: document, chunk, occurrence count, snippet |

Two unique constraints do the work that a graph database would otherwise do:
`uq_kb_entity_name` on `(instance_id, entity_type, name)` prevents the same thing
becoming two nodes, and `uq_kb_relationship` on
`(instance_id, subject_id, predicate, object_id)` makes re-ingesting a document
idempotent.

`kb_entities.status` is one of three tiers, and the distinction is load-bearing:

| Status | Meaning | In the graph view | Can carry a card |
|---|---|---|---|
| `proposed` | An assertion | yes | yes, if the eligibility gate passes |
| `mentioned` | A name the text uses, from the vocabulary scan | no (`?status=mentioned` shows them) | not until promoted |
| `rejected` | Cannot be a thing of its type; kept with its reason | no | no |

Entity properties are an open map. Each value is a **history**, not a scalar:

```json
{"populationFigure": [
  {"value": 285000, "datatype": "integer", "date": "2025-01-15",
   "source_document_id": "kbd_…", "source_title": "…", "confidence": 0.9,
   "stale": false, "orphaned": false}
]}
```

That shape is what lets a card say *285,000 as of January 2025, superseded by a
newer figure*, and what lets a fact whose source was removed be flagged rather
than deleted.

### Curation

| Table | Holds |
|---|---|
| `kb_suggestions` | A reviewable action: `new_card`, `card_update`, `entity_merge`, `ontology_refinement`, `contradiction`, `citation_issue` |
| `kb_wiki_pages` | A card: sections, edited sections, source documents, status, version, lock |
| `kb_page_revisions` | A snapshot of a card at one version |
| `kb_page_comments` | A discussion note, optionally anchored to one section |
| `kb_unmapped_signals` | An extraction that did not fit the ontology, with `entity_type` when one applied |
| `kb_resource_relations` | A typed, provenance-tiered edge between curated resources (not graph entities) |
| `kb_freshness_rules`, `kb_resource_freshness` | Staleness: a card older than N days, and the resulting state |

`kb_suggestions.status` is `pending`, `approved`, `auto_accepted`, `dismissed`,
`reverted` or `applied`. A **dismissal is a decision**: the engine does not
re-propose what a curator turned down, which is why `_has_open_suggestion` counts
`dismissed` as answered.

`kb_wiki_pages.status` is `draft`, `approved` or `stale`. An approved card is not
rewritten by a refresh; it is reported as needing review, because replacing the
text under an approval voids the approval.

### Operations

| Table | Holds |
|---|---|
| `kb_jobs` | A long operation and its progress: `status`, `stage`, `total`, `done`, `detail`, `error` |
| `kb_audit_events` | Append-only: every state transition, with actor, target and structured detail |
| `kb_llm_usage` | One model call: operation, model, tokens, cost when a price table is configured |
| `kb_result_ratings` | A 1–5 rating of one search result |
| `kb_eval_*` | Datasets, cases, experiments, runs, results for the evaluation harness |
| `kb_frameworks`, `kb_framework_components`, `kb_framework_links` | A versioned strategic vocabulary and its crosswalks |
| `kb_mapping_runs`, `kb_document_mappings` | One scoring pass, and how strongly each document addresses each component |

`kb_jobs` is the progress record for both execution backends. The queue decides
*where* work runs; the row decides *what happened*, which is why `GET /jobs/{id}`
does not depend on the broker being up.

---

## 4. Migrations

`backend/app/db/migrations.py` is an ordered list of named, checksummed steps, a
`schema_migrations` ledger, and a PostgreSQL advisory lock. Not Alembic, for three
reasons stated in the file: idempotence (every boot runs it, in several
processes), **baseline adoption** (existing deployments were created with
`create_all` and have no history), and auditability (*what* ran and whether the
file changed afterwards).

A step declares its scope: `control`, `instance`, or `both`. `init_db()` applies
every applicable step at startup; `python -m app.db.migrate` runs them explicitly.

Two properties are load-bearing:

- **A step whose definition changed after it was applied is refused**, not
  re-run. Editing a shipped migration is a build error; add a new one.
- **Concurrent runs are serialised** by an advisory lock with a bounded wait, so a
  second boot waits and then reports *who* holds it rather than hanging forever.

The ledger currently ends at **0022** (`kb_unmapped_signal_type_context`).

---

## 5. Sizing and backup

Backup is `pg_dump` of the control database **and every instance database**;
`scripts/backup_metamorph_db.sh` does both, and the MCP servers hold no state of
their own. Restoring one instance without the control row leaves a database no
route can reach, so the two are backed up together and restored together.

There is no separate blob store to back up in the default deployment, but there
are files: `originals/` (retained source files) and `uploads/`. A restore that
takes the database and not those has provenance rows pointing at bytes that no
longer exist — which is why the backup script names them.

---

## 6. What this schema does not have

Listing these saves a reader from designing against a table that was removed:

- **No `kg_entities` / `kg_relationships` in the instance schema.** Those names
  belong to the legacy control-DB graph. The knowledge-base graph is `kb_entities`
  / `kb_relationships`.
- **No claims/evidence-span tables.** The intended `knowledge.claims` model in an
  earlier design was not adopted; a fact is a property history on an entity, and a
  claim's support is the passage on the card, verified at generation time.
- **No `core.` / `knowledge.` / `review.` schemas.** Everything is `public` in the
  instance database, prefixed `kb_`.
- **No separate vector database.** pgvector, in the same instance database.

---

For how the tables are written, see [PIPELINE.md](./PIPELINE.md). For how a
curator acts on them, see [CURATION.md](./CURATION.md).
