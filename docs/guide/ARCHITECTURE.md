# Metamorph — system architecture

What runs, what talks to what, and where the boundaries are. Every component
named here exists in the repository and runs in the reference deployment; the
module that implements it is named so a reader can check.

If you are looking for the *reasoning* behind a decision rather than its
description, the records live in [`docs/adr/`](../adr/).

---

## 1. Six application processes, and their dependencies

The reference deployment is a set of systemd quadlet units on one host. There is
no Kubernetes, no message bus beyond Redis, and no graph database.

| Process | Image | Port | Why it exists |
|---|---|---|---|
| `metamorph` | backend | 8000 (loopback) | FastAPI + gunicorn (2 workers). Serves the API **and** the built React SPA |
| `metamorph-redis` | redis:7-alpine | 6379 (loopback) | Job broker. 512 MB, `noeviction` |
| `metamorph-worker-model` | backend | — | Celery, queue `kb-model`, **concurrency 1** |
| `metamorph-worker-io` | backend | — | Celery, queue `kb-io`, concurrency 2 |
| `metamorph-kb-mcp@<slug>` | `mcp/kb` | one per instance | That knowledge base's MCP server, read-only |
| `metamorph-wiki-mcp` | `mcp/wiki` | 8480 | The legacy single-tenant card surface (see §7) |
| PostgreSQL 17 + pgvector | external | 5432 (loopback) | Control database + one database per knowledge base |
| vLLM: `llm`, `embed`, `rerank` | external | 8001 / 8002 / 8006 | OpenAI-compatible chat, embeddings, cross-encoder |

PostgreSQL and the three model servers are dependencies, not parts of this
repository: four services the six processes above talk to. The compose file and
the quadlet units assume they are already running on the same host.

```mermaid
flowchart TB
  B["Browser<br/>the SPA, served by the API"] -->|HTTP| API["API<br/>FastAPI · gunicorn · :8000"]
  A["Agent<br/>MCP client"] -->|MCP| MCP["MCP server<br/>one per knowledge base"]
  API -->|enqueue| R[("Redis<br/>broker · noeviction")]
  R -->|kb-model| WM
  R -->|kb-io| WI["worker-io<br/>concurrency 2"]
  subgraph WM["worker-model · concurrency 1"]
    direction TB
    EX["Extract<br/>one chunk at a time · a date per fact"]
    CS["Contradiction scan<br/>two sources · one property · different values"]
    SU["Suggest<br/>cards · merges · ontology"]
    EX --> CS --> SU
  end
  WM -->|SQL · facts| PG[("PostgreSQL 17 + pgvector<br/>control DB · one DB per knowledge base")]
  WI --> PG
  WM -->|model calls| LLM["vLLM services<br/>llm :8001 · embed :8002 · rerank :8006"]
  WI --> LLM
  MCP -.->|read-only| PG
```

---

## 2. Two databases, and what lives in which

This is the split that explains most of the code layout.

**The control database** (`metamorph`) holds what is true across knowledge bases:
the instance registry (`kb_instances`), users and sessions
(`app_users`, `app_user_sessions`, `app_auth_events`), per-instance membership
(`kb_instance_members`), and the legacy single-tenant tables
(`knowledge_cards`, `kg_entities`, `websites`, …) that the older surfaces still
read.

**Each knowledge base is its own database** (`kb_<slug>`). It owns its registry,
chunks, embeddings, graph, cards, suggestions, ontology versions and audit log.
Creating an instance provisions a database and allocates a loopback MCP port;
deleting it drops the database.

Isolation is structural rather than a filter: a document id from knowledge base A
cannot resolve in B, because B's connection cannot see A's tables. The API opens
one session per request against the instance named in the path
(`app/services/kb/session.py`).

Per-instance settings that the *control* database needs to know — the MCP port,
the database name, the ontology version, the auto-accept threshold — are
mirrored on the `kb_instances` row, which is why `_mirror_version` appears in the
ontology code.

---

## 3. The request path

```
Browser ──▶ gunicorn ──▶ FastAPI route ──▶ instance_session(instance_id) ──▶ service function
```

- **Routing.** Every knowledge-base route lives under `/api/v1/kb/instances/{id}/…`
  in `backend/app/api/v1/endpoints/kb.py`. Each handler resolves the control row,
  opens that instance's database, and calls a function in
  `app/services/kb/service.py` or a sibling module. The HTTP layer translates; it
  does not decide.
- **One address per instance.** `/<slug>/api/v1/x` is a rewrite to
  `/api/v1/kb/instances/<id>/x` inside the same process, and `/<slug>/mcp` is a
  streamed proxy to that instance's MCP process. A reader of the API sees
  `GET /unhcr-kb/api/v1/documents`, not a template to fill in.
- **Authentication** is one dependency (`app/core/security.py`): a service key in
  `X-API-Key`, or a signed session cookie. Permissions are declared in
  `app/core/authz.py` — four roles, eighteen permissions, the matrix asserted by
  tests. See [SECURITY.md](./SECURITY.md).

### Request or job?

Work that can exceed the web server's worker timeout leaves the request and
becomes a **job**. The job is a row (`kb_jobs`), and the row is the progress
record — not an in-memory dict, because the deployment runs more than one worker
and a restart must not erase the answer.

| Runs in the request | Runs as a job |
|---|---|
| Read a card, list documents, search | Upload import / archive expansion |
| Create an instance, edit the ontology | The pipeline (ingest → index → suggest) |
| Regenerate **one** card section | Regenerate a whole card |
| Approve a card, resolve a suggestion | Refresh every stale card, regenerate all cards |

---

## 4. The job layer

`app/services/kb/jobs.py` owns the contract; `app/services/kb/job_tasks.py` owns
the work.

- **A job is named, not closed over.** `job_tasks.py` is a registry from a task
  name to a handler taking JSON-serialisable parameters. That is what lets work
  cross a process boundary — a closure capturing the request's session cannot.
- **Two backends, one contract.** `KB_JOB_BACKEND=thread` runs jobs in a
  `ThreadPoolExecutor` inside the web process (no Redis needed);
  `KB_JOB_BACKEND=celery` sends them to a worker. The job row is the source of
  truth either way, so switching backend does not change what `GET /jobs/{id}`
  returns.
- **Two queues, because they compete for different resources.** `kb-model` is
  every task that calls the model server, at concurrency 1: six concurrent model
  requests were enough to trigger the kernel's OOM killer on this host, and a
  killed model server does not fail one request — it silently turns every card
  in flight into a list of facts. `kb-io` parses and embeds documents, does not
  compete for the reasoning model, and runs two at a time so an upload never
  waits behind a card regeneration.
- **Degradation is a documented path.** If Redis is unreachable, submission falls
  back to the in-process executor and records why on the job
  (`detail.dispatch_note`). A queue that is down must not mean a job that is
  lost.
- **Delivery is at-least-once.** `jobs._run` skips a job whose row is already
  `complete` or `failed`, which is what makes a Celery redelivery safe.

The queue also defines where an upload waits: the API writes the bytes to
`KB_UPLOAD_STAGING_DIR`, and the job that imports them runs in a different
container, so the API and both workers mount that path at the same location.

---

## 5. The knowledge layer

All of it is in the instance database. `app/services/kb/service.py` (the largest
module, ~7,800 lines) orchestrates; the work is split across 43 modules in
`app/services/kb/`.

| Stage | Module | Writes |
|---|---|---|
| Discovery | `discovery.py`, `fetch_policy.py` | `kb_registry_documents` as `candidate` |
| Conversion | `uploads.py`, `ingestion/` | `content_text`, `content_hash` |
| Document gate | `document_quality.py` | rejects feeds, listing pages, empty scans |
| Chunking | `chunking.py`, `section_typing.py` | `kb_chunks` with section labels |
| Embedding | `vectors.py`, `providers.py` | `document_embeddings` (pgvector) |
| Extraction | `extraction.py`, `entity_validation.py`, `gazetteer_discovery.py` | `kb_entities`, `kb_relationships`, `kb_entity_mentions` |
| Graph writes | `service.index_document`, `eligibility.py` | entities in one of three tiers |
| Framework mapping | `mapper.py`, `bands.py`, `citation_check.py` | `kb_mapping_runs`, `kb_document_mappings` |
| Suggestion | `service.generate_suggestions`, `eligibility.py` | `kb_suggestions` |
| Card generation | `narrative.py`, `service.py` | `kb_wiki_pages` |
| Search | `search.py`, `rerank.py` | — (reads) |
| Audit | `service._audit` | `kb_audit_events` |

Two design rules are visible in that table and worth stating, because they
explain most of the defensive code:

1. **Extraction is recall-first; publication is precision-first.** The graph
   tolerates a wrong node, because it is visible, mergeable and cheap. A card is
   published to a reader, so an admission gate (`eligibility.py`) decides what
   may carry one.
2. **A failure is a failure.** An unreachable model, an unparseable reply, a
   refused fetch — each is recorded with its reason. None becomes a zero, an
   empty list or a silently missing document, because all three read as *"there
   is nothing here"* and would be wrong.

See [PIPELINE.md](./PIPELINE.md) for the stages in order and
[DATABASE.md](./DATABASE.md) for the tables.

---

## 6. The model layer

Three vLLM services, all OpenAI-compatible, configured per instance through
`kb_model_providers` with the environment as fallback (`providers.py`):

| Kind | Default | Used by |
|---|---|---|
| `llm` | `LLM_BASE_URL` → `:8001`, `qwen3-30b` | Card prose, framework scoring, extraction (when enabled) |
| `embedding` | `EMBED_BASE_URL` → `:8002`, `bge-m3` (1024 dims) | Chunk embedding, search, extraction relevance |
| `rerank` | `RERANK_BASE_URL` → `:8006`, `bge-reranker-v2-m3` | Re-scoring the top of a search result list |

Every call goes through one seam (`services/kb/llm.py`), so usage and cost are
recorded per instance in `kb_llm_usage` and no call can bypass accounting.

A model is an enhancement, not a dependency. Deterministic extraction
(`KB_EXTRACTION_MODE=rules`, the default) needs no model at all; without one, a
card section is labelled `facts only` and a mapping run fails with
`model unavailable` rather than recording a zero.

---

## 7. The agent surface

Every knowledge base is an MCP server (`mcp/kb`, 19 tools) started with one
database name and no parameter that selects another. Every query is a `SELECT`
and connections open `readonly=True`; a contract test asserts the query module
contains no write verb. See [API.md](./API.md).

`mcp/wiki` (7 tools) is a **legacy** surface: it reads `knowledge_cards` in the
control database, which the knowledge-base builder does not write. It is kept
because the single-tenant UI still reads that schema, and it is expected to
return nothing on a deployment that only uses `/kb`. Do not build against it.

---

## 8. Repository layout

```
backend/
  app/
    api/v1/endpoints/     HTTP: kb.py is the knowledge-base surface (~3,000 lines)
    core/                 config, security, authz, logging
    db/                   engine, migrations.py (the ordered ledger), migrate.py (CLI)
    models/sql/           SQLAlchemy: kb.py is the instance schema
    models/graph/         typed entity models for the legacy graph
    services/kb/          43 modules: the knowledge-base pipeline
    services/             legacy + shared: ingestion, extraction, trust, routing,
                          reconciliation, graph_store, vector_store, net_guard
    worker/               celery_app.py, tasks.py (one generic task)
  tests/                  unit / integration / contract
frontend/src/
  pages/kb/               the workspace: WorkspacePage + 11 panels
mcp/kb/                   19-tool read-only server, one process per instance
mcp/wiki/                 7-tool legacy server
deploy/                   quadlet units for the API and the per-instance MCP servers
scripts/                  backup, graph maintenance, rebuild, reindex, pilot runs
registry/                 sources.yaml, the master source catalogue
docs/                     this guide, ADRs, ontology, plans
```

The legacy services under `backend/app/services/` (ingestion, extraction,
knowledge_graph, knowledge_cards, trust, routing, reconciliation) serve the
single-tenant endpoints and the `mcp/wiki` schema. The knowledge-base path under
`services/kb/` does not depend on them, with two named exceptions:
`graph_store.py` (which replaced a Neo4j module and keeps its function names) and
`document_access.py` / `net_guard.py` (fetching and SSRF, shared by both).

---

## 9. Deployment

Three ways, in order of what the repository actually uses:

1. **Quadlet units** (canonical). `deploy/metamorph.container`,
   `deploy/metamorph-kb-mcp@.container`, plus `metamorph-redis` and the two
   workers. systemd supervises; the units bind loopback and Caddy is the
   perimeter.
2. **`docker-compose.yml`** (development). Same services, `network_mode: host`.
3. **`start_c.sh`** (developer convenience). Builds, starts, waits for health.

See [OPS.md](./OPS.md) for the units, backup, migration and troubleshooting.

---

## 10. What is deliberately absent

Recording these matters as much as listing what exists, because a reader who
assumes one of them is present will design the wrong thing.

- **No graph database.** The graph is relational PostgreSQL; see
  [DATABASE.md](./DATABASE.md).
- **No object store.** `STORAGE_PROVIDER=local`; originals are files on a mounted
  volume.
- **No wiki product.** The card UI is a panel in the application.
- **No identity provider.** Users, sessions and roles are local; OAuth
  discovery is served so an external client can authenticate, not so this
  application can delegate to one.
- **No message bus for anything but jobs.** Redis carries Celery tasks and
  nothing else.
- **No prose relationship extraction, by default.** A rule that looks for
  "X verb Y" cannot tell a statement from a fragment; measured, 139 edges of
  which about four were true. Off unless `KB_EXTRACTION_PROSE_RELATIONS=on`.

---

See [PIPELINE.md](./PIPELINE.md) for the stages, [DATABASE.md](./DATABASE.md) for
the schema, and [CURATION.md](./CURATION.md) for the review loop.
