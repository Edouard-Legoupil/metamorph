# Knowledge Base Builder — alignment review and implementation notes

**Specification:** `parcimonie/docs/knowledge-base-builder-user-journey-specification.md`  
**Implementation:** `parcimonie/metamorph/backend/app/{models/sql/kb.py,services/kb/*,api/v1/endpoints/kb.py}` and `frontend/src/pages/kb/*`  
**Review date:** 2026-12-09 (requirement 8 corrected 2026-12-09 after the extraction gap was found and closed)  
**UI architecture:** see [ui-information-architecture-review.md](ui-information-architecture-review.md) for the screen-level separation of consult / manage / configure / administer.

This document records what the specification asks for, what the codebase did
before this change, what was added or adjusted, and what remains deliberately
unfinished. It is the audit trail for the coding-agent validation checklist in
§18 of the specification.

---

## 1. What existed before

The application already had a working document-to-knowledge pipeline, but it was
single-tenant and card-type-first rather than instance-and-ontology-first:

- **Registry:** `websites` / `discovered_files` / `scrape_sessions` traffic in
  URLs, selection flags, and per-site scrape jobs. No content-hash identity, no
  instance key, no lifecycle status beyond a URL row.
- **Ingestion:** document parsing, chunking through the legacy pipeline, and a
  pgvector table (`document_embeddings`) shared by everything.
- **Graph:** `kg_entities` / `kg_relationships` in PostgreSQL, with provenance
  as a JSON blob, but no instance key and no explicit entity-resolution stage.
- **Cards:** six fixed card types (`KC-1` … `KC-6`) hard-coded in
  `services/wiki/card_templates.py` and `knowledge_cards` / `wiki_blocks` rows.
  Cards could be created directly through the API; nothing gated creation on a
  review queue.
- **UI:** pages for websites, scraping, ingestion, knowledge cards, and a
  preview wiki. The card templates were duplicated in the frontend as a
  hard-coded object.

The legacy features are still present and still work. The builder is a new,
correctly isolated layer over the same infrastructure rather than a rename of
the old one.

---

## 2. Architecture of the change

### Same infrastructure

- **PostgreSQL** (`parcimonie-pg`): all new tables are `kb_*` in the same
  database.
- **pgvector**: chunks are embedded through the existing `llm-embed` server and
  stored in the existing `document_embeddings` table under a namespaced id
  (`kb:{instance_id}:{document_id}:{chunk_index}`). No second vector database.
- **FastAPI** serves the new API and the existing SPA; no new service.
- **React/Vite** hosts the new journey UI; no new build system.
- **Auth**: the existing `X-API-Key` dependency is applied to every new route.

### Instance isolation

Every builder table carries `instance_id` with an `ON DELETE CASCADE` foreign
key. Service functions always filter on it, and unique constraints include it:

- `(instance_id, content_hash)` — the same bytes are one document per instance.
- `(instance_id, entity_type, name)` — one graph node per typed name.
- `(instance_id, version)` — ontology versions are per instance.

Hard deletion removes the instance's rows and its namespaced vector rows.
Archiving is the default and keeps everything.

### Source of truth

The knowledge graph (`kb_entities`, `kb_relationships`) is authoritative. The
vector index is derived: chunks reference a namespaced vector row, and
re-ingestion replaces chunks and vector rows deterministically. The ontology is
versioned as a complete JSON document per version (`kb_ontology_versions`), so
any version can be inspected or re-applied without reconstructing deltas.

---

## 3. Validation checklist (§18)

| # | Requirement | Verdict | Where |
|---|-------------|---------|-------|
| 1 | KB instance entity with isolation of registry, ontology, vector store, graph, cards | **Exists** | Dedicated database per instance (`kb_<slug>`); control database holds only `kb_instances`; UI `/kb` |
| 2 | Ontology CRUD with versioning, relationships, population statistics | **Exists** | `KBOntologyVersion`, `GET/PUT /ontology`, `ontology_population`; population counts per type/property/relationship and zero-population flags |
| 3 | Card template CRUD with ontology validation and default generation | **Exists** | `KBCardTemplate`, `validate_template`, `ensure_default_template`, `generate_default_templates`; six authored templates seeded |
| 4 | Registry wizard: sites, discovery, one-shot and scheduled modes, hash dedupe | **Partial** | Sites and modes are stored; discovery runs on demand and duplicates are suppressed by hash. Recurring schedules are persisted metadata, not a cron worker (see §6) |
| 5 | Candidate review UI with accept/reject and status tracking | **Exists** | Candidate tab: preview, bulk accept/reject, status transitions audited; rejection reason retained |
| 6 | Ingestion: chunking, embedding, ontology-aligned metadata, idempotency, versioning | **Exists** | `ingest_document`, `_chunk_text`, namespaced vectors with registry metadata; re-ingest replaces; changed hash on same URL creates a new version and diff |
| 7 | Entity resolution: similarity candidates, adjudication, confidence, logged and reversible merges | **Exists** | `_resolve_entity`: exact match → merge; ≥0.90 auto-merge; 0.75–0.90 creates a node plus a reviewable merge suggestion; <0.75 new node; merges are audited and reversible |
| 8 | Graph indexing on ingestion: automatic, ontology-conformant, idempotent, provenance, fact timestamps | **Fixed 2026-12-09** | Previously **not wired**: `index_document` read `crawl_metadata["triples"]`, which discovery never wrote, so a real document indexed to zero facts (the graph filled only from `demo.py`). `app/services/kb/extraction.py` now extracts on ingest and `index_document` consumes it. Verified end to end by `tests/integration/test_kb_pipeline.py`. See `docs/plans/2026-12-09-vibexp-alignment-implementation-plan.md` §P1 |
| 9 | Ontology refinement loop: unmapped tracking and proposals through the queue | **Exists** | `KBUnmappedSignal`, `generate_suggestions`, `ontology_refinement` suggestions, `_apply_ontology_patch` |
| 10 | Suggestion engine: five types, confidence, grouped queue, dismiss reason, configurable auto-accept | **Exists** | `KBSuggestion`; new card, update, merge, ontology refinement, contradiction; grouped by entity type in the UI; per-instance threshold |
| 11 | Card creation strictly gated by validation or explicit auto-accept | **Exists** | Cards are only created by `_apply_suggestion`; the UI has no direct card-create path |
| 12 | Freshness: re-crawl with diffing, supersession marking, contradiction arbitration | **Partial** | Versioning, diff, stale facts and contradictions exist; re-crawl is an API call (`/recrawl`) rather than a scheduled crawler |
| 13 | Consistency: graph as source of truth, vector rebuild path | **Exists** | Derived vector rows in the instance database; deletion drops the database; re-ingest rebuilds; no graph mutation depends on the vector index |
| 14 | Evaluation metrics and instance dashboard | **Exists** | `/metrics`; acceptance rate, auto-accept precision, entity-resolution precision, ontology coverage, registry throughput, wiki state |
| 15 | Wiki browsing, search, manual edit, provenance display | **Exists** | Wiki tab: cards by entity type, graph list, semantic search, section editing protected from automatic overwrite, source list |

Legend: **Exists** = implemented and exercised in the demo; **Partial** = the
user-facing behaviour exists but an automatic/scheduled concern is not wired to
a background worker.

---

## 4. Decisions on the specification's open points (§17)

| Open point | Decision | Rationale |
|------------|----------|-----------|
| Instance deletion | **Archive by default; hard delete on explicit `?hard=true`** | Archiving is reversible and keeps the audit trail. Hard delete cascades and clears the instance's vector rows. |
| Template change policy | **Keep existing cards; mark stale only when their entity type disappears from a published ontology version** | Rewriting approved cards on a template edit would destroy curation work. Staleness is explicit and visible. |
| Approved update touching a user-edited field | **Skip the section, record the conflict on the suggestion** | The alternative (overwrite) makes manual edits meaningless. The UI marks edited sections and the update response lists conflicts. |
| Document leaving the registry | **Soft delete, provenance preserved** | The registry row stays with `status=stale`; derived facts are flagged `orphaned`; nothing is silently deleted from the graph. |
| Default auto-accept threshold | **0.9, per instance, editable in Settings → Retrieval & review** | Conservative default; the demo keeps the default and still auto-accepts only high-confidence card suggestions. |
| Suggestion cadence | **Per pipeline run and on demand** | The pipeline is the batched form of a discovery run; the queue can be rescanned at any time. |

---

## 5. Demo instance (the provided ontology and card template)

The "Seed demonstration instance" button creates one instance from the two
artefacts already in the repository:

- `docs/ontology/unhcr-knowledge-ontology.ttl` → **83 entity types, 137 object
  properties, 101 datatype properties, 7 concept schemes**. The Turtle reader is
  a narrow, dependency-free parser for the declaration pattern this ontology
  uses; it is not a general OWL reasoner.
- `docs/guide/knowledge-card.yaml` → **six templates** (KC-1 … KC-6) with their
  authored sections, word limits, generation guidance, and curation notes.
  `Country → KC-2` is the default for the demo card; `Settlement` gets a
  generated default template so a second card type is also visible.

The demo then seeds three reference sites, six registry documents (three
ingested, one validated, one candidate, one rejected), a duplicate under a
second URL that is suppressed by content hash, graph entities and relationships
with provenance, unmapped signals, and the full suggestion set. It ends with:

- **Three wiki cards**: an approved Field Context Card for Kenya (all ten
  authored sections, each grounded in graph facts and citing source documents)
  and draft Settlement cards for Kakuma and Dadaab.
- **Eight pending suggestions**: new-card proposals, two ontology refinements,
  an ambiguous entity merge, and a population contradiction with both facts and
  sources.
- **Metrics** showing the auto-accepted cards and the unresolved queue.

The Kenya card is generated from the graph, not from a fixture paragraph. Every
line is a fact with a source document, a date where available, and a stale or
orphaned marker where relevant. Sections that the ontology and documents cannot
ground say so explicitly instead of inventing prose.

---

## 6. Known gaps and deliberate limits

These are real, not cosmetic:

1. **Scheduled discovery is metadata, not a scheduler.** `discovery_mode` and
   `schedule` are stored and displayed, and discovery runs on demand. A periodic
   worker would need to call `discover_site` from the existing APScheduler; this
   was not added because the demo and the journey do not depend on it, and a
   silent cron that crawls external sites is an operational decision for the
   owner.
2. **Live crawling is bounded.** Without supplied candidates, discovery fetches
   the declared URL, keeps same-origin links, and caps at 20 candidates. It does
   not recursively crawl the whole site or compute content hashes by fetching
   every linked page. The deterministic path (candidates supplied by a caller)
   is what the demo and tests use.
3. **Extraction is fixture-first.** The demo supplies ontology-shaped triples
   with its documents. For arbitrary documents, `index_document` ingests the
   triples in `crawl_metadata`; anything the extractor cannot map becomes an
   unmapped signal. Wiring the existing LLM extraction pipeline into this hook
   is the next step, not a claim made here.
4. **Contradiction detection covers property facts, not every relationship.**
   The current rule is same entity, same property, same fact date, different
   value. Relational contradictions are represented only when a document marks
   them; a general graph-level contradiction pass is future work.
5. **The legacy pages remain.** `/cards`, `/websites`, `/scraping`, and
   `/ingestion` still serve the old single-tenant flows. They are not wired into
   the new instance model. Keeping them avoids breaking existing links while
   the journey UI becomes the primary path.
6. **Each instance now has its own vector table**, inside its own database. The
   earlier namespaced-id workaround was replaced by the dedicated-database
   revision in §8; the shared-table caveat no longer applies.
7. **Authentication is still a single operator API key.** There is no per-user
   attribution beyond the key string recorded as the actor. The audit trail is
   complete at that granularity.

---

## 7. How to verify

Backend:

```bash
cd parcimonie/metamorph
podman build -f backend/Dockerfile -t localhost/metamorph-backend:latest .
systemctl --user restart metamorph
curl -s -H "X-API-Key: $MCP_API_KEY" http://127.0.0.1:8000/api/v1/kb/instances
```

UI:

1. Open `http://127.0.0.1:8000/kb` (through Caddy on the deployed host).
2. "Seed demonstration instance" (or open the already-seeded one).
3. Walk the tabs in journey order: Overview → Ontology → Card templates →
   Registry → Candidates → Suggestions → Wiki.
4. In Suggestions, accept the ontology refinement, revert an auto-accepted card,
   and arbitrate the population contradiction; each action is visible in the
   audit feed and in the metrics.

Tests exercised during implementation:

- Ontology parser against the authored TTL (83 types, 137 relationships, 7
  schemes) and the card YAML (6 templates, 52 sections).
- Seeded instance: 3 sites, 6 documents, 20+ entities, 17+ relationships, 3
  cards, 11 suggestions; 8/10 journey phases complete with phases 8 and 9
  correctly partial.
- Suggestion lifecycle: accept ontology patch → version 2; revert → version 3;
  accept merge → node count decreases; revert → node count restored; arbitrate
  contradiction; revert an auto-accepted card → page removed.
- HTTP smoke tests for every builder route, including 401 on a bad key and a
  4-result semantic search.
- Frontend production build (`npm run build`) and the FastAPI SPA fallback for
  `/kb`.

---

## 8. Revision: dedicated database and MCP server per instance

The first implementation isolated instances with an `instance_id` column in one
shared database. That is correct but not the isolation the deployment needs: a
quote, a backup, a restore, or a dropped table still spans every knowledge base.
The revised design gives each instance its own database and its own MCP server.

### Storage

- **Control database** (`metamorph`): one table, `kb_instances`. It holds the
  registry of instances, the allocated MCP port, and the database name.
- **Instance database** (`kb_<slug>`): every other `kb_*` table, plus its own
  `kb_instances` row so foreign keys resolve locally and the database is a
  self-contained export. pgvector and `document_embeddings` live here too.
- Provisioning creates the database with `CREATE DATABASE`, runs
  `KBBase.metadata.create_all`, installs the vector schema, and mirrors the
  instance row. Deletion drops the database and its MCP unit.
- The application role needs `CREATEDB`. The `vector` extension is installed in
  `template1` once so new databases inherit it without superuser rights at
  request time.

Migration from the previous layout is automatic and idempotent: on startup, any
instance whose database is missing — or whose rows are still in the control
database — is moved into a dedicated database under an advisory lock. The
legacy per-instance tables are dropped from the control database once empty.

### MCP server

- One `mcp/kb` server process per instance, image `localhost/metamorph-kb-mcp`.
- Tools: `kb_info`, `kb_search`, `kb_list_cards`, `kb_get_card`,
  `kb_find_entity`, `kb_related_entities`, `kb_registry`,
  `kb_pending_suggestions`, `kb_ontology`.
- Isolation is structural: the process is started with one `KB_DATABASE_NAME`
  and has no parameter that selects another. Queries are SELECT-only on READ
  ONLY connections.
- Lifecycle: the backend writes `instances/<slug>.env` (database name, port,
  instance identity — no credentials). `metamorph-kb-mcp-sync.path` watches the
  directory and runs `scripts/sync_kb_mcp.sh`, which starts or stops
  `metamorph-kb-mcp@<slug>.service`, a templated quadlet that reads the shared
  `.env` for credentials. The application never calls systemd, and the MCP
  process never gains the application's write surface.

### UI

- The top menu carries an instance switcher. The choice is persisted and
  broadcast, so `/cards`, `/wiki` and the workspace all follow it.
- `/cards` lists the active instance's card templates — the six authored KC
  templates plus any generated defaults — with the cards instantiated from each,
  and links to a read-only card view at `/cards/<page-id>`.
- The workspace crash on a new instance was a response-shape bug: counts were a
  sibling of `instance`, and the header read `instance.counts`. The API now
  embeds counts in the instance object and the workspace normalises both shapes
  with defaults.

### Verification performed

- Control database reduced to `kb_instances`; demo moved to
  `kb_unhcr_humanitarian_knowledge_base` with 3 cards, 21 entities,
  11 suggestions and 4 vector rows.
- Creating an instance over HTTP produced `kb_dedicated_db_check`, port 8505,
  a running `metamorph-kb-mcp@dedicated-db-check.service`, and a successful MCP
  `initialize` handshake; deleting it dropped the database, removed the spec,
  and stopped the unit.
- Demo APIs (templates, pages, search) read from the dedicated database.
- Two pre-existing instances (`test`, the demonstration) were migrated without
  changing their identifiers.
