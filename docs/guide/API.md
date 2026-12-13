# API, CLI and MCP surfaces

Three ways in: the HTTP API, the migration CLI, and one MCP server per knowledge
base. All are reachable from an agent; only the HTTP API writes.

- Base path: `/api/v1`
- Interactive schema: `GET /docs` (OpenAPI), `GET /openapi.json`
- 137 method+path pairs under `/api/v1/kb`, across 112 distinct paths
- 319 method+path pairs under `/api/v1` in total, across 256 paths

---

## One address per knowledge base

Every knowledge base is reachable under its own slug, on the application port,
with no second port to remember:

```
https://host/<slug>/api/v1/...      the instance-scoped API
https://host/<slug>/mcp             its MCP server (streamed)
https://host/<slug>/redoc           ReDoc for that API
https://host/<slug>/openapi.json    its OpenAPI document
```

`/<slug>/api/v1/x` is a **rewrite** to `/api/v1/kb/instances/<id>/x` inside the
same process — one auth check, one error contract, no second surface to keep in
step. `/<slug>/mcp` is a **proxy** to that instance's own MCP process, streamed so
server-sent events survive. A slug that does not resolve is not claimed: the
request falls through to the normal routes, which is why a knowledge base cannot
shadow the application even if it is named `api`.

The per-instance OpenAPI document keeps only the routes that take this instance
and drops the `{instance_id}` parameter, because the prefix already names it. A
reader sees `GET /unhcr-kb/api/v1/documents`, not a template to fill in.

## Authentication

Two credentials, resolved by one dependency:

| Credential | How | Use |
|---|---|---|
| Service key | `X-API-Key: <key>` | Scripts, CI, the MCP server, server-to-server |
| Session | `POST /api/v1/auth/session`, then the signed cookie | The browser |

The service key must match one of the comma-separated values in `MCP_API_KEY`.
Roles and permissions are declared in `app/core/authz.py`, which *is* the
specification — the tests assert every cell of the matrix. See
[SECURITY.md](./SECURITY.md).

Errors are `application/problem+json` with a stable `code`, a human `detail`, a
`request_id`, and the offending `instance` path — so a client can branch on the
code rather than parse prose.

---

## The knowledge base surface (`/api/v1/kb`)

Everything a person does in the workspace, an agent can do over HTTP with a
service key. Instances are resolved from `{instance_id}`; a document id from
another knowledge base is a 404, not a cross-instance read.

### Instances

| Method | Path | Purpose |
|---|---|---|
| GET | `/instances` | List, with counts |
| POST | `/instances` | Create (provisions database + MCP port). Body: `name`, `description`, `seed_demo`, `ontology_preset` (`core` default, `unhcr`) |
| POST | `/instances/{id}/duplicate` | Copy the ontology, card templates and sources into a new knowledge base (no documents, cards or embeddings) |
| GET | `/instances/{id}/storage` | Disk used by this knowledge base's database, with counts |
| POST | `/instances/seed-demo` | Create the demo instance |
| GET/PATCH/DELETE | `/instances/{id}` | Read / update / delete |
| GET | `/instances/{id}/journey`, `/metrics`, `/pulse`, `/audit` | Progress and activity |
| GET/POST/DELETE | `/instances/{id}/members` | Per-instance membership |

### Discovery and documents

| Method | Path | Purpose |
|---|---|---|
| GET | `/ontology/presets` | The starting vocabularies (`core`, `unhcr`) with their size |
| GET/POST | `/instances/{id}/sites` | Reference sites |
| PATCH/DELETE | `/instances/{id}/sites/{site_id}` | Edit or remove a site |
| POST | `/instances/{id}/sites/{site_id}/discover` | Start a background discovery run |
| GET | `/instances/{id}/discovery-runs` | Run history with outcomes |
| GET | `/instances/{id}/discovery-runs/{run_id}` | One run's full report |
| GET | `/instances/{id}/documents` | The registry. `?site_id=` restricts to one source (`site_id=none` for documents with no source) |
| POST | `…/documents/upload` | Upload files or a zip as candidates (multipart: `files`, optional `source_name` / `source_id`). Returns **202** with a `job_id` |
| GET | `…/documents/upload-limits` | What this deployment accepts, so a UI can state it before an upload starts |
| GET | `…/jobs/{job_id}` | Progress of one long operation. `detail.dispatched_to` says whether it went to the queue or ran in-process |
| GET | `…/jobs` | Recent jobs, newest first |
| GET/PATCH/DELETE | `/instances/{id}/documents/{document_id}` | Read / decide / remove |
| PATCH | `…/documents/{document_id}/content` | Correct the source text (new version) |
| GET | `…/documents/{document_id}/versions` | Version history |
| GET | `…/documents/{document_id}/sources` | Every source that included this document |
| GET/DELETE | `…/pages/{page_id}` | Read a card / delete it (`?remember=true` keeps it from being proposed again) |
| POST | `…/pages/bulk-delete` | Delete a set of cards: `{"page_ids": [...], "remember": true, "reason": "..."}` |
| POST | `…/cards/regenerate-all` | Rewrite every card's sections as one job (`?background=true`, `?include_approved=true` to void approvals) |
| GET/PUT | `…/pages/{page_id}/sections` | List every section of one card (see below) |
| GET | `…/pages/{page_id}/sections/{section_key}` | One section, with its card for context |
| PUT | `…/pages/{page_id}/sections/{section_key}` | Replace one section's prose |
| GET | `…/documents/{document_id}/chunks` | Chunks with section labels |
| PATCH | `…/documents/{document_id}/chunks/{chunk_id}/section` | Human section correction |
| POST | `…/documents/{document_id}/ingest` | Ingest (chunk, embed, extract) |
| POST | `…/documents/{document_id}/recrawl` | Re-fetch from source |

### Uploading instead of crawling

`POST …/documents/upload` is the alternative to declaring a source, for files a
curator already holds:

```bash
curl -X POST -H "X-API-Key: $KEY" \
  -F "files=@bundle.zip" \
  -F "source_name=Partner evaluations" \
  "$BASE/documents/upload"
```

Every file becomes a **candidate** against one upload source (URL
`upload:<slug>`), so the per-source filter and the review queue treat uploads and
crawls identically. A `.zip` is expanded server-side; the response reports what
was imported, what duplicated, what was unreadable and what was skipped, each by
name. Archives are bounded (member count, per-file and total expanded size) and
nothing is written to disk.

An upload source cannot be crawled — `POST …/sites/{id}/discover` returns **400**
with that reason rather than queuing a job that must fail.

### Card sections

A card is composed of named sections — overview, findings, recommendations — and a
section is the unit a reader reads, a curator edits, a verifier checks and an agent
cites. They therefore have their own routes rather than being a key inside one
large page document.

`GET …/pages/{id}/sections` returns them in **template order** (falling back to
generation order when the template has changed), each with:

- `content` and `name`, plus the template's `instructions` and `word_limit`;
- `mode` — `narrative`, `evidence`, `facts` or `empty`. This is the honesty flag:
  an empty string would read as "there is nothing on this subject" when the truth
  may be that the model was unreachable;
- `edited` / `edited_by` — whether a human changed it, so a regeneration knows
  what it must not overwrite;
- `citations` and `citation_count`.

`PUT …/sections/{key}` replaces one section's prose and nothing else: citations,
mode and provenance are produced by the generator, and letting a caller set them
would let an edited section claim a source it does not have.

### Long operations run as jobs

Uploading an archive and running the pipeline both take longer than a request can
hold — and longer than the web server's **worker timeout**, which kills the worker
and surfaces to the client as an opaque 502 with nothing in the application log.
That is exactly how a 5 GB upload failed: 756 seconds on the wire, then
`use of closed network connection` at the proxy.

Both are therefore jobs. `kb_jobs` is the progress record, persisted rather than
held in memory because the deployment runs more than one worker — a job submitted
to worker A is polled from worker B, and a restart must not erase the answer.

`GET …/jobs/{id}` returns:

- `status` — `queued`, `running`, `complete`, `failed`;
- `stage` — one sentence a person reads ("expanding bundle.zip", "indexed 12 of 40");
- `total`, `done`, `percent` — `percent` is `null` when there is no meaningful
  total, rather than `0`, which would draw an empty bar and read as "nothing
  happened";
- `detail` — counts and warnings, accumulated rather than replaced;
- `error` — present only on failure.

A worker killed mid-job leaves a row saying `running` forever, so startup marks
such rows `failed` with *"Interrupted: the process running this job stopped."* —
a UI polling it then stops instead of spinning on work nobody is doing.

### Upload limits, stated up front

`GET …/upload-limits` publishes the ceilings, and the UI checks the selection
against them **before** transferring it:

- `max_file_bytes` — one uploaded file. A zip is a single uploaded file, so this
  must be at least as large as the biggest archive you expect.
- `max_member_bytes` — one document extracted from an archive.
- `max_total_bytes` / `max_request_bytes` — one request.
- `max_members` — documents per archive.

These were previously one number, which made the stated use case impossible: with
a 2 GB "per file" limit, a 5 GB zip was refused however generous the total was.
Configure with `KB_UPLOAD_MAX_FILE_BYTES` (default 8 GB),
`KB_UPLOAD_MAX_MEMBER_BYTES` (2 GB), `KB_UPLOAD_MAX_TOTAL_BYTES` (8 GB) and
`KB_UPLOAD_MAX_MEMBERS` (5000). An oversized upload is refused with **413** before the body is
read, naming the limit and the declared size — the check lives in middleware
because a FastAPI handler that declares `files: UploadFile` has already consumed
the whole body by the time it runs.

The multipart parser has already spooled the body to disk by the time the handler
runs, so the handler **moves** that file into staging rather than copying it —
copying would write the same bytes a second time. The job then opens the archive
by path and reads **one member at a time**, extracting text and releasing the bytes
before the next member is read.

Measured: a 257 MB archive holding 120 documents transfers in 1.1 s and imports in
1.1 s, with container memory growing by 5 MB; a 1.07 GB single file peaking at
359 MB. Passing the archive as bytes instead of a path is what turns this into
swap — `import_uploads` accepts either, but the API always passes paths.

### One document, many sources

A registry document is unique by **content hash**, so the same PDF found on two
sites — or uploaded twice under different names — is one document with one set of
chunks, one set of embeddings and one extraction. That is the expensive work, done
once.

What a single `site_id` column could not express is that both sources included
it. `kb_document_sources` is that join: one row per (document, source), so

- `GET …/documents/{id}/sources` lists every source, with the address each used;
- `?site_id=` filters by **membership**, so a document found by two sites appears
  under both;
- `?site_id=none` means no *named* source, not "no row" — every document now has
  a link row, a sourceless one with a null `site_id`;
- the document list carries `source_count` and `sources`, so a table can show
  "found in 2 sources" without a second request.

Re-ingesting unchanged content is skipped by comparing the stored
`ingested_hash` against the document's content hash, so the same PDF never pays
for its embeddings twice. A changed document has a new hash and re-ingests
normally.

### Frameworks and mapping

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/instances/{id}/frameworks` | List / create a framework version |
| POST | `/instances/{id}/frameworks/import` | Import an iomeval-style vocabulary directory |
| GET | `/instances/{id}/frameworks/{framework_id}` | One version with its components |
| POST | `…/frameworks/{framework_id}/components` | Add components and crosswalk links |
| POST | `…/frameworks/{framework_id}/publish` | Freeze it (immutable afterwards) |
| GET/POST | `/instances/{id}/mapping-runs` | List / create a scoring run |
| POST | `/instances/{id}/mapping-runs/{run_id}/execute` | Run it |
| GET | `/instances/{id}/mapping-runs/{run_id}` | Status, summary, error |
| GET | `/instances/{id}/mapping-runs/diff?from=&to=` | What changed between two runs |
| GET | `/instances/{id}/documents/{document_id}/mappings` | Scores for one document |
| GET | `/instances/{id}/framework-components/{component_id}/documents` | Documents that are evidence for a component |

A run scores each document against a published framework. Every score carries a
band derived from the score by code, and above `PERIPHERAL` the passage it rests
on. An unparseable reply, an unknown component, or an unreachable model marks the
run `failed` with the reason — never a zero.

`mapping-runs/diff` compares two runs of the **same** framework and refuses a pair
that scores different ones, because a diff across frameworks compares unrelated
numbers. It reports **band transitions** first (the signal an analyst reads), then
deltas, and only runs a significance test when the sample supports one.

### Ontology, templates, cards, curating

| Group | Paths |
|---|---|
| Design review | `POST /assistant/review` — `{kind: "ontology"\|"template", document}` returns mechanical findings plus optional model commentary |
| Ontology | `GET/PUT /ontology`, `POST /ontology/preset` (`{"preset": "core"}` or `"unhcr"`; omitted = the instance's own), `GET /ontology/population`, `GET /ontology/unmapped` |
| Templates | `GET/POST /templates`, `PATCH /templates/{id}`, `POST /templates/validate`, `POST /templates/generate-defaults` |
| Pages (cards) | `GET/POST /pages`, `PATCH /pages/{id}`, `DELETE /pages/{id}`, `POST /pages/bulk-delete`, `POST /pages/{id}/approve`, `…/regenerate`, `POST /cards/regenerate-all`, `…/lock`, `…/revisions`, `…/comments` |
| Suggestions | `GET /suggestions`, `POST /suggestions/generate`, `…/{id}/accept`, `…/dismiss`, `…/revert`; `POST /suggestions/auto-accept` never creates cards |
| Search | `GET /search`, `GET/PUT /settings/search` |
| Governance | `GET/PUT /settings/governance`, `GET/POST /freshness/rules`, `POST /freshness/evaluate`, `GET/POST /relations` |
| Evaluation | `GET/POST /evaluations/datasets`, `…/experiments`, `POST …/run`, `GET …/runs` |
| Models | `GET/POST/DELETE /models/providers`, `GET /models/resolved` |
| Export | `GET/POST /export/brief` |
| Usage | `GET /llm-usage`, `GET /llm-usage/basis` |

---

## The rest of the application

| Group | Paths | Purpose |
|---|---|---|
| `auth` | 9 | Session, password, OAuth discovery |
| `cards` | 22 | The legacy card surface, now bridged to the wiki |
| `knowledge-graph` | 14 | Entities and relationships over PostgreSQL |
| `search` | 6 | Legacy top-level search |
| `analytics` | 11 | Usage and coverage metrics |
| `vector` | 9 | Embedding store, coverage, reindex |
| `alerts` | 6 | Delta alerts |
| `agentic` | 6 | Content assembled for an agent consumer |
| `topics`, `website-topics`, `websites` | 4 / 4 / 20 | Legacy single-tenant surfaces, kept for compatibility; the UI routes to `/kb` |
| `users`, `teams`, `team-members` | 3 / 2 / 2 | Administration |
| `sources`, `templates`, `trust`, `curation`, `blocks` | 4 / 2 / 2 / 1 / 4 | Supporting surfaces |

The legacy website/scraping endpoints still work but are no longer the intended
path; declaring a source inside a knowledge base is. See
[the UI architecture review](../ui-information-architecture-review.md).

---

## CLI

One command, for schema state:

```bash
python -m app.db.migrate list              # every step, in order, with scope
python -m app.db.migrate status            # current version per database
python -m app.db.migrate upgrade           # control + every instance
python -m app.db.migrate upgrade --scope control
python -m app.db.migrate upgrade --scope instance
```

It is safe to run at any time: recorded steps are skipped, the advisory lock
serialises concurrent runs, and a step whose definition changed after it was
applied is refused rather than re-run.

---

## MCP servers

One process per knowledge base, streamable HTTP at `http://127.0.0.1:<port>/mcp`.

**Isolation is structural.** The server is started with one database name and has
no parameter that selects another. Every query is a `SELECT` and connections are
opened `readonly=True`; a contract test asserts the query module contains no write
verb. A curator's decisions reach the system through the HTTP suggestion queue,
where they are attributed to a person.

**`mcp/kb` — 19 tools**

| Group | Tools |
|---|---|
| Orientation | `kb_info`, `kb_coverage`, `kb_statuses`, `kb_citation_health` |
| Search | `kb_search` (hybrid; reports degradation) |
| Cards | `kb_list_cards`, `kb_get_card` |
| Graph | `kb_find_entity`, `kb_get_entity`, `kb_list_entities`, `kb_related_entities` |
| Registry | `kb_registry`, `kb_pending_suggestions` |
| Ontology | `kb_ontology`, `kb_relations` |
| **Frameworks** | `kb_list_frameworks`, `kb_framework_components`, `kb_document_mappings`, `kb_component_documents` |

The four framework tools carry their interpretation in the description rather than
assuming it: `FUNDAMENTAL`/`RELEVANT` are worth an expert's attention, an
unverified quote is a lead and not a fact, and an empty result means nothing
scored above the band — widen it or ingest more, rather than reading the empty
answer as certainty.

**`mcp/wiki` — 7 tools** — `wiki_search`, `wiki_list_cards`, `wiki_get_card`,
`wiki_get_block`, `wiki_graph`, `wiki_sources`, `wiki_stats`.

`mcp/wiki` is **legacy**: it reads `knowledge_cards` in the control database, which
the knowledge-base builder does not write. On a deployment that only uses `/kb` it
returns nothing, by construction. The surface is kept because the single-tenant
endpoints still read that schema; do not build against it. The knowledge-base
server (`mcp/kb`, per instance) is the supported one.

A tool that cannot answer returns `{"error": ...}` with the allowed values named,
rather than raising: a raising tool breaks the agent's turn, a structured error
lets it recover.

**Optional bearer gate.** When `KB_MCP_AUTH_TOKEN` is set, every request must
present it. OAuth access tokens minted by the API's authorization server are also
accepted, and the token's `aud` must name *this* instance's resource — that
audience check is what keeps one knowledge base's token from opening another's.
Unset, the server keeps the loopback-only trust model, which is why it binds
`127.0.0.1`.
