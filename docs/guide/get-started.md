# Get started

Get Metamorph running locally, create a knowledge base, and ingest your first
document.

If you only read one thing: **the application is one container.** The backend
image builds the React bundle and serves it, and talks to PostgreSQL and a model
endpoint on the host. There is no Neo4j, MinIO, Qdrant, Wiki.js or Keycloak.

A job queue — Redis plus two Celery workers — is *optional* and off by default:
with `KB_JOB_BACKEND=thread`, long work runs in the web process and needs no
broker. Turn it on when you run more than one API worker or want the model lane
serialized; see [§8](#8-optional-the-job-queue).

---

## Prerequisites

| Need | Why |
|---|---|
| Podman or Docker with `compose` | To run the stack |
| PostgreSQL 15+ with `pgvector` | Every knowledge base is its own database |
| An OpenAI-compatible model endpoint (optional) | Narrative generation and framework mapping |
| Python 3.11 + Node 22 (only for native development) | Tests, lint, frontend work. Vite 8 requires Node 20.19+ |

A model endpoint is genuinely optional: without one, extraction runs in rules
mode, card sections are labelled `facts only`, and a mapping run fails with
"model unavailable" rather than recording a zero.

---

## 1. Configure

```bash
cp .env.example .env
```

The minimum:

```env
DATABASE_URL=postgresql+psycopg2://metamorph:change-me@127.0.0.1:5432/metamorph
MCP_API_KEY=<a long random string>
SECRET_KEY=<a different long random string>
```

Optional, for generation and mapping:

```env
LLM_BASE_URL=http://127.0.0.1:8001/v1      # chat, OpenAI-compatible
LLM_MODEL=qwen3-30b

EMBED_BASE_URL=http://127.0.0.1:8002/v1    # embeddings
EMBEDDING_MODEL=bge-m3
VECTOR_DIMENSIONS=1024                     # must match the model's output size

RERANK_BASE_URL=http://127.0.0.1:8006/v1   # cross-encoder; unset = no reranking
RERANK_MODEL=bge-reranker-v2-m3
```

These are the *environment fallbacks*. An instance can override any of them in
`kb_model_providers`, which is what makes two knowledge bases able to use
different models in one deployment. `RERANK_BASE_URL` must point at a
cross-encoder: on the reference host :8006 is the reranker and :8003 is
speech-to-text, and a wrong port here is worse than leaving it unset, because
every search that uses it will fail.

Generate the secrets rather than inventing them:

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

---

## 2. Database privileges, once

A knowledge base owns its own database, so the application role must be allowed to
create them, and every new database inherits `pgvector` from `template1`:

```bash
psql -U parcimonie -d metamorph -c 'ALTER ROLE metamorph CREATEDB;'
psql -U parcimonie -d template1 -c 'CREATE EXTENSION IF NOT EXISTS vector;'
```

Without `CREATEDB`, creating an instance fails at provisioning with a permission
error rather than a vague 500.

---

## 3. Start

```bash
./start_c.sh              # build and start
./start_c.sh --skip-build # reuse existing images
./start_c.sh --logs       # follow logs after health checks pass
./start_c.sh --help
```

The script builds the image, starts the stack, waits for `:8000`, checks
`/health`, and prints the URLs.

| Surface | URL |
|---|---|
| API + SPA | http://127.0.0.1:8000 |
| Health | http://127.0.0.1:8000/health |
| OpenAPI | http://127.0.0.1:8000/docs |

Migrations run on boot. To run them explicitly:

```bash
python -m app.db.migrate status
python -m app.db.migrate upgrade
```

---

## 4. Create a knowledge base

Two ways:

**From the UI.** Open http://127.0.0.1:8000 → *Knowledge bases* → **New**. Choose
a starting vocabulary:

- **Core starter ontology** (default) — 24 general classes with generated card
  templates. Right for almost any corpus.
- **Blank knowledge base** — no ontology and no card templates. Start from
  nothing, then upload a `.ttl` or add types in the Ontology panel. A blank
  instance extracts nothing until an ontology exists, and the UI states that
  before creating it.
- **Upload my own ontology (.ttl)** — a Turtle file you provide. It is validated
  before the instance is created (class declarations, relationship targets,
  duplicate names and syntax); an invalid file is shown with its errors and is
  not imported partially. Card templates are not generated automatically; the
  dialog offers an optional checkbox (off by default) to generate a default
  template for each card-worthy type, and you can create templates later in Card
  templates — including with the guided AI assistant that drafts a template from
  a brief and shows its reasoning.
- **Full demonstration** — the UNHCR preset plus sample sites, documents, graph
  and cards.

(The UNHCR ontology is still available through the API — `ontology_preset:
"unhcr"` — and in the ontology workspace as *Use UNHCR ontology*, but it is not
one of the radio options in this screen.)

**From the API.**

```bash
export KEY=<your MCP_API_KEY>

# Demo instance (fastest path to something to look at)
curl -s -X POST -H "X-API-Key: $KEY" \
  http://127.0.0.1:8000/api/v1/kb/instances/seed-demo | head -40

# Or a blank one (no ontology, no templates)
curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"My knowledge base","description":"First try","ontology_preset":"empty"}' \
  http://127.0.0.1:8000/api/v1/kb/instances

# Or validate a Turtle ontology before creating an instance with it
curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d "$(python -c 'import json; print(json.dumps({"ttl": open("my-ontology.ttl").read()}))')" \
  http://127.0.0.1:8000/api/v1/kb/ontology/validate
```

Each instance gets its own database (`kb_<slug>`) and its own MCP server on a
loopback port. The payload includes `mcp_url`.

---

## 5. Add a source and ingest

Inside the workspace (`/kb/<instance>`):

1. **Configure → Sources → Websites** → add a URL. Set the crawl depth (0 = seed page
   only), and a `Document hosts` allowlist if PDFs are served from a CDN or a data
   subdomain.
2. **Refresh discovery.** The request returns immediately with a run id; the crawl
   continues in the background and the run log shows progress.
3. **Manage → Candidate review.** Accept the documents you want. Each shows its
   real title, type and text.
4. **Ingest.** Chunks, embeds and extracts. The document's chunk list shows section
   labels, and any label a human corrected is marked `human`.

Discovery never ingests on its own — that separation is deliberate, so a crawl
cannot silently fill the corpus.

**Registry file.** The Sources → Websites view has **Export registry** and
**Import registry** controls. Export downloads every website reference as a
portable JSON file (`metamorph.site-registry/v1`) — upload references are
excluded, and Cloudflare client secrets are never written, so a protected site
needs its secret re-entered after import. Import reads a JSON or YAML registry
file in bulk: it previews how many sites are new, already declared or invalid,
then adds the new ones. Already-declared URLs are skipped (never duplicated) and
an invalid entry is reported with its row and URL without discarding the valid
ones.

### If you already have the files

Declaring a source assumes the documents are on a website. When they are already
on your machine — a partner's zip, a download bundle, one report — use
**Configure → Or upload documents** instead: pick files (a zip is expanded) and
optionally name the batch. They arrive as candidates in an *upload source*, which
appears in the same list and the same per-source filter as a crawled site.

The response tells you what was imported, what was a duplicate, and which files
were skipped and why — never a silent partial import.

### Reaching a protected site

If a site sits behind Cloudflare Access, give it a **service token** on the site
row, or set `cfAccessClientId` / `cfAccessClientSecret` in `.env` to cover every
site at once. If a run reports `blocked`, read the report's `block.kind`:
`challenge` is bot management and no credential will help; `access` is the one a
service token fixes. See [OPS.md](./OPS.md#troubleshooting).

---

## 6. Read the result

- **Cards** (`/cards`) — curated prose with per-claim citations
- **Search** (`/search`) — hybrid, and honest when the semantic arm is degraded
- **Workspace → Cards** — history and discussion per card

Every view is addressable: the workspace keeps its tab, focused card and focused
section in the URL, so the **Permalink** button in the workspace header copies a
link to exactly what you are looking at. Each knowledge base also answers at
`/<slug>/api/v1`, `/<slug>/mcp` and `/<slug>/redoc` — the last is the link the
vignette offers as *API documentation*.

---

## 7. Optional: map documents onto a framework

This is the capability that answers *which documents are evidence for objective
X*. In a knowledge base's workspace it lives under **Manage → Frameworks**: create
or import a framework, add components, publish the version, select documents and
score them. Several published frameworks can be ticked at once so the same
documents are scored against each of them in one pass (one mapping run per
framework). Drafts are editable in place; a published version is cloned with
**New version to edit**; **Export JSON** / **Export YAML** and the definition
import move a framework between knowledge bases. The same steps through the API:

```bash
INSTANCE=<instance id>
BASE=http://127.0.0.1:8000/api/v1/kb/instances/$INSTANCE

# 1. Create a framework, add components, publish it
FW=$(curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"name":"My framework"}' $BASE/frameworks | python3 -c 'import json,sys;print(json.load(sys.stdin)["framework"]["id"])')

curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"components":[{"code":"WASH","title":"Water, sanitation and hygiene","description":"Water and sanitation services."}]}' \
  $BASE/frameworks/$FW/components

curl -s -X POST -H "X-API-Key: $KEY" $BASE/frameworks/$FW/publish

# 2. Create and execute a run over one document
RUN=$(curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
      -d "{\"framework_id\":\"$FW\",\"document_ids\":[\"<document id>\"]}" \
      $BASE/mapping-runs | python3 -c 'import json,sys;print(json.load(sys.stdin)["run"]["id"])')

curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"budget_tokens":6000}' $BASE/mapping-runs/$RUN/execute

# 3. Read the scores, with the quoted passage and whether it verified
curl -s -H "X-API-Key: $KEY" "$BASE/documents/<document id>/mappings"
```

A score above `PERIPHERAL` carries the passage it rests on, checked against the
text the model actually read. An unverifiable quote keeps the score but marks it
`verified: false`.

---

## 8. Optional: the job queue

Long work (upload import, the pipeline, card regeneration) always becomes a job
whose progress is a row. *Where* it runs is a setting:

```env
KB_JOB_BACKEND=thread   # default: a thread pool inside the API. No broker.
# KB_JOB_BACKEND=celery # a worker container, over Redis
```

Choose `celery` when you run more than one API worker, or when you want model work
serialized across the whole deployment rather than per process. Start the three
extra services (the compose file defines them, as do the quadlet units):

```bash
podman compose up -d redis worker-model worker-io
```

| Service | Queue | Concurrency | Why |
|---|---|---|---|
| `redis` | — | — | Broker. 512 MB, `noeviction` |
| `worker-model` | `kb-model` | **1** | Every task that calls the model server |
| `worker-io` | `kb-io` | 2 | Upload import and parsing |

The model lane is one wide on purpose: six concurrent model requests were enough
to trigger the kernel's OOM killer on the reference host, and a killed model
server silently turns every card in flight into a list of facts rather than failing
loudly.

Two consequences worth knowing before you switch:

- **The API and both workers must mount the same upload staging directory**
  (`KB_UPLOAD_STAGING_DIR`). An upload is written by the API and read by a worker
  in a different container.
- **If Redis is unreachable, submission falls back to `thread`** and records why on
  the job (`detail.dispatch_note`). The job is not lost.

The job row is the progress record either way, so `GET /jobs/{id}` behaves
identically under both backends. See
[ADR-0003](../adr/0003-background-jobs-redis-and-celery.md).

## 9. Run the tests

```bash
# Backend — 960 tests pass in the unit suite; provisions its own schema against
# DATABASE_URL when one is set, and skips the PostgreSQL-backed ones when it is not
cd backend
python -m ruff check app tests
python -m pytest tests/unit

# Frontend
cd frontend
npm install
npm run typecheck && npm run test:unit && npm run build

# MCP contract tests
cd mcp
python -m pytest kb/tests
```

A PostgreSQL `DATABASE_URL` is optional for the backend suite: when set, the
schema is created once per session; without it, the SQLite-backed tests still run
and the rest skip.

---

## Native development (hot reload)

**Backend**

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL=postgresql+psycopg2://metamorph:change-me@127.0.0.1:5432/metamorph
uvicorn app.main:app --reload --port 8000
```

**Frontend**

```bash
cd frontend
npm install
npm run dev      # http://localhost:3000, proxying /api and /mcp to :8000
```

---

## Key paths

| Path | What |
|---|---|
| `backend/app/main.py` | App factory, middleware, SPA mount |
| `backend/app/services/kb/` | The knowledge base — 43 modules |
| `backend/app/services/document_access.py` | Cloudflare + PDF.js viewer resolution |
| `backend/app/services/net_guard.py` | Outbound SSRF guard |
| `backend/app/db/migrations.py` | The migration list |
| `frontend/src/pages/kb/` | The workspace and its panels |
| `mcp/kb/` | The knowledge-base MCP server |
| `deploy/` | systemd units for the MCP servers |

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `relation "kb_instances" does not exist` | Database never migrated | `python -m app.db.migrate upgrade`, or restart so `init_db()` runs |
| Discovery reports `blocked` with `kind: challenge` | Cloudflare bot management | Not a credential problem — see [OPS.md](./OPS.md#troubleshooting) |
| Discovery finds nothing, outcome `ok` | Seed page had no in-scope links | Check the site's `url_patterns` and document allowlist |
| Cards say `facts only` | No reachable model endpoint | Set `LLM_BASE_URL`; facts are still correct |
| Mapping run `failed: model unavailable` | No endpoint, or it refused | Check the endpoint; nothing was written |
| Migration waits 30s then errors | Another process holds the advisory lock | Inspect `pg_locks` for the holder |
| `pgvector` extension missing | `template1` lacks it | `CREATE EXTENSION vector;` in `template1` before creating instances |
| Job stays `queued`, `dispatch_note: queue unavailable` | Redis stopped | Start `metamorph-redis`; the job ran in-process meanwhile |
| Job stays `running` after a crash | Broker visibility timeout (12 h) holds the delivery | Restart the API — `interrupt_stale` marks it `failed / Interrupted` |
| Card sections come back `facts only` while the model looks healthy | The model server was killed mid-run | `journalctl --user -u llm-reasoning \| grep -i oom`; see [OPS.md](./OPS.md#the-model-server-is-oom-killed-under-load) |

More in [OPS.md](./OPS.md).

---

## Next

- [Architecture](./ARCHITECTURE.md) — how the layers fit, including framework mapping
- [Curation](./CURATION.md) — the review loop and the audit trail
- [API and MCP](./API.md) — every surface, including the 19 agent tools
- [Backlog](./IMPLEMENTATION_BACKLOG.md) — what is built, deferred, or deliberately absent
