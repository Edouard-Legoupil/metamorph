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
| POST | `/instances` | Create (provisions database + MCP port). Body: `name`, `description`, `seed_demo`, `ontology_preset` (`core` default, `unhcr`, `empty` for a blank knowledge base), `ontology_ttl` (Turtle text to start from; validated first), `generate_templates` (for `ontology_ttl`: generate a default card template per card-worthy type; default `false`) |
| POST | `/instances/{id}/duplicate` | Copy the ontology, card templates and sources into a new knowledge base (no documents, cards or embeddings) |
| GET | `/instances/{id}/storage` | Disk used by this knowledge base's database, with counts |
| POST | `/instances/seed-demo` | Create the demo instance |
| GET/PATCH/DELETE | `/instances/{id}` | Read / update / delete |
| GET | `/instances/{id}/journey`, `/metrics`, `/pulse`, `/audit` | Progress and activity |
| GET/POST/DELETE | `/instances/{id}/members` | Per-instance membership |

### Discovery and documents

Documents can carry **per-document extraction parameters** (`mode`, chunk
counts, budgets, `gazetteer`, `prose_relations`, …). The defaults are the
deployment settings; only overridden keys are stored on the document. The
document detail (`GET …/documents/{id}`) returns the extraction record and the
tunable parameter specs so a curator can inspect the recorded triples and
re-extract just that document after tuning.

| Method | Path | Purpose |
|---|---|---|
| GET | `/ontology/presets` | The starting vocabularies (`core`, `unhcr`, `empty`) with their size |
| GET/POST | `/instances/{id}/sites` | Reference sites |
| PATCH/DELETE | `/instances/{id}/sites/{site_id}` | Edit or remove a site |
| GET | `…/sites/export?format=json\|yaml` | Download the full website registry as a portable file (`metamorph.site-registry/v1`; upload references excluded, Cloudflare secrets never exported) |
| POST | `…/sites/import-registry` | Bulk-import website references from a registry file (`definition` or `definition_text` JSON/YAML; `dry_run`, `update_existing`). Returns per-entry created/updated/skipped/error counts |
| POST | `/instances/{id}/sites/{site_id}/discover` | Start a background discovery run |
| GET | `/instances/{id}/discovery-runs` | Run history with outcomes |
| GET | `/instances/{id}/discovery-runs/{run_id}` | One run's full report |
| POST | `…/discovery-runs/{run_id}/cancel` | Kill a queued/running crawl (its author or an administrator); stops after the current chunk |
| GET | `/instances/{id}/documents` | The registry. `?site_id=` restricts to one source (`site_id=none` for documents with no source) |
| POST | `…/documents/upload` | Upload files or a zip as candidates (multipart: `files`, optional `source_name` / `source_id`). Returns **202** with a `job_id` |
| GET | `…/documents/upload-limits` | What this deployment accepts, so a UI can state it before an upload starts |
| GET | `…/jobs/{job_id}` | Progress of one long operation. `detail.dispatched_to` says whether it went to the queue or ran in-process |
| GET | `…/jobs` | Recent jobs, newest first |
| POST | `…/jobs/{job_id}/cancel` | Kill a queued/running job. The job's author or an administrator (`job.cancel`); optional `{"reason": "…"}`. The row is marked `cancelled` at once and the work unwinds at its next checkpoint |
| GET/PATCH/DELETE | `/instances/{id}/documents/{document_id}` | Read / decide / remove |
| PATCH | `…/documents/{document_id}/content` | Correct the source text (new version) |
| GET | `…/documents/{document_id}/versions` | Version history |
| GET | `…/documents/{document_id}/sources` | Every source that included this document |
| GET | `…/pages/{page_id}` | Read a card / delete it (`?remember=true` keeps it from being proposed again). The response carries `graph_nodes` (primary + linked nodes) and each section's resolved `links` |
| GET/PUT | `…/pages/{page_id}/graph-nodes` | Read or set the additional graph nodes the card is built on (`{"entity_ids": [...]}`); the primary node is kept |
| POST | `…/pages/bulk-delete` | Delete a set of cards: `{"page_ids": [...], "remember": true, "reason": "..."}` |
| POST | `…/cards/regenerate-all` | Rewrite every card's sections as one job (`?background=true`, `?include_approved=true` to void approvals) |
| GET/PUT | `…/pages/{page_id}/sections` | List every section of one card (see below) |
| GET | `…/pages/{page_id}/sections/{section_key}` | One section, with its card for context |
| PUT | `…/pages/{page_id}/sections/{section_key}` | Replace one section's prose |
| PUT | `…/pages/{page_id}/sections/{section_key}/links` | Bind a section to graph nodes and properties: `{"links": [{"entity_id": "kbe_…", "property": "population"}]}` (`property: null` links the whole node) |
| GET | `…/documents/{document_id}/chunks` | Chunks with section labels |
| PATCH | `…/documents/{document_id}/chunks/{chunk_id}/section` | Human section correction |
| POST | `…/documents/{document_id}/ingest` | Ingest (chunk, embed, extract) and re-index synchronously (script/API form) |
| POST | `…/documents/{document_id}/extract` | Re-extract graph facts synchronously (with optional `{"params": {...}, "reindex": true}` body; `?force=true` to re-run). A forced re-index retires the document's previous contribution (its facts, its provenance on edges, redundant `proposed` nodes) before writing the new one |
| POST | `…/documents/{document_id}/reingest` | Background job: force re-chunk, re-embed, re-extract and re-index one document. Optional body `{"params": {...}, "save_params": true, "reindex": true}`; returns `job_id` to poll |
| POST | `…/documents/{document_id}/reextract` | Background job: re-extract from stored text and re-index one document; same body. Progress stages include each model-read chunk and graph-indexing phase; `detail.advice` carries the ingestion recommendations |
| GET | `…/documents/{document_id}/ingestion-advice` | Deterministic ingestion report for the document: checks, recommendations (with ready-to-apply per-document `params`), and what to look at |
| POST | `…/documents/{document_id}/rejected/restore` | Undo extraction rejection(s): `{"index": 0}` or `{"indices": [0, 2]}` (positions in the extraction's `rejected` list). The candidate(s) are indexed into the graph and recorded as restored overrides so future extractions keep them; returns the restored identity/identities. Older extraction records with entity rejections can be restored from name/type; triples and properties need one re-extraction first so the candidate payload is stored |
| GET | `…/documents/{document_id}/extraction` | The detailed extraction record: effective parameters + overrides, coverage and per-chunk yields, triples, properties, entities, rejected candidates, unmapped signals, extraction history, graph registration |
| GET/PUT | `…/documents/{document_id}/extraction-params` | Read/save per-document extraction overrides (`{"params": {...}}`; empty object clears). The defaults come from `GET /extraction/params` |
| GET | `/extraction/params` | The tunable extraction parameters with current deployment defaults and validation rules. `llm_max_chunks` and `llm_budget_seconds` default to `0` = auto (every chunk; budget derived from measured per-chunk latency, capped by `KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS`), flagged `auto: true`; `"auto"` is accepted as an input value |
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

### Cards built on graph nodes

A card is anchored to its primary graph node (`entity_id`) and can be built on
additional nodes (`linked_entity_ids`, set through `PUT …/graph-nodes`). Each
section can be bound to any graph node and, optionally, one property of it:

```json
PUT …/pages/{id}/sections/population/links
{"links": [{"entity_id": "kbe_kakuma", "property": "populationFigure"},
           {"entity_id": "kbe_kenya", "property": null}]}
```

A property link reads that property on that node; a whole-node link
(`property: null`) reads all recorded properties of the node plus its direct
graph relationships. When a section has links, both narrative generation and
the deterministic fallback render from **exactly** those links (and the section
keeps them across regeneration). With no links the section keeps the automatic
keyword/neighbourhood selection. An unknown node or an undeclared property is
refused with 400 — a property name is accepted when the ontology declares it for
the node's type or the node already records it. Linking a node automatically
adds it to the card's linked nodes. Deleting a node leaves its link visible with
`exists: false`.

### Long operations run as jobs

Uploading an archive and running the pipeline both take longer than a request can
hold — and longer than the web server's **worker timeout**, which kills the worker
and surfaces to the client as an opaque 502 with nothing in the application log.
That is exactly how a 5 GB upload failed: 756 seconds on the wire, then
`use of closed network connection` at the proxy.

Both are therefore jobs. `kb_jobs` is the progress record, persisted rather than
held in memory because the deployment runs more than one worker — a job submitted
to worker A is polled from worker B, and a restart must not erase the answer.

Single-document re-ingest and re-extract run as `document` jobs too
(`POST …/documents/{id}/reingest` and `…/reextract`). Their `done`/`total` is a
0–100 progress scale across all stages (chunking, each embedded chunk, each
model-read chunk, graph indexing) and the final `detail` contains the extraction
summary plus `advice` — the same object `GET …/ingestion-advice` returns and the
document detail modal renders: checks with status, prioritised recommendations
(with `params` ready to apply as per-document overrides), and a `what_to_look_at`
list pointing at the coverage line, rejected candidates, unmapped signals, and
the extracted Markdown.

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
a UI polling it then stops instead of spinning on work nobody is doing. A job
still queued in the broker is not marked `running` by its dispatch note, so a
serial queue does not look like concurrent runs and the stuck-job check does not
accuse a job waiting its turn.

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
| POST | `/instances/{id}/frameworks/import-definition` | Import a portable JSON/YAML framework definition (`definition` or `definition_text`) |
| GET | `/instances/{id}/frameworks/{framework_id}` | One version with its components |
| PATCH | `/instances/{id}/frameworks/{framework_id}` | Edit a draft's name, description, source URL, settings |
| POST | `…/frameworks/{framework_id}/new-version` | Clone a published version into the next draft (or return the existing draft) |
| GET | `…/frameworks/{framework_id}/export?format=json\|yaml` | Download a portable `metamorph.framework/v1` definition keyed by component code |
| POST | `…/frameworks/{framework_id}/components` | Add components and crosswalk links |
| PATCH | `…/frameworks/{framework_id}/components/{component_id}` | Edit one component of a draft (code, title, description, level, parent; cycle refused) |
| DELETE | `…/frameworks/{framework_id}/components/{component_id}` | Delete one component with its descendants and links (draft only) |
| POST | `…/frameworks/{framework_id}/publish` | Freeze it (immutable afterwards) |
| GET/POST | `/instances/{id}/mapping-runs` | List / create a scoring run |
| POST | `/instances/{id}/mapping-runs/{run_id}/execute` | Run it |
| GET | `/instances/{id}/mapping-runs/{run_id}` | Status, summary, error |
| GET | `/instances/{id}/mapping-runs/diff?from=&to=` | What changed between two runs |
| GET | `/instances/{id}/documents/{document_id}/mappings` | Scores for one document |
| GET | `/instances/{id}/framework-components/{component_id}/documents` | Documents that are evidence for a component |

A run scores each document against one published framework; the interface can
queue one run per framework when several published frameworks are ticked for the
same documents, and the runs remain separate. Every score carries a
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
| Ontology | `GET/PUT /ontology`, `GET /ontology/export.ttl` (download the published ontology as Turtle), `POST /ontology/preset` (`{"preset": "core"}` or `"unhcr"`; omitted = the instance's own), `POST /ontology/validate` (check a Turtle `.ttl` and return errors/warnings/summary), `POST /ontology/import-ttl` (validate and publish a `.ttl` as a new version), `GET /ontology/population`, `GET /ontology/unmapped` |
| Templates | `GET/POST /templates`, `PATCH /templates/{id}`, `POST /templates/validate`, `POST /templates/draft` (model proposes a template for `{entity_type, brief, previous?, feedback?}` and returns its reasoning plus a compliance report; saves nothing), `POST /templates/generate-defaults`, `GET /templates/export.yaml` (all templates as one YAML file), `GET /templates/{id}/export.yaml` (one definition as YAML), `POST /templates/import` (`{"yaml": "…", "filename": "…", "dry_run": true|false}`) |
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
| `system` | 5 | Deployment status (`/api/v1/system/info`); active jobs across every knowledge base with kill (`GET /api/v1/system/jobs`, administrators); the documented settings catalogue (`GET /api/v1/system/settings`); setting updates (`PATCH /api/v1/system/settings` with `{"values": {"KEY": value-or-null}}`, `PUT /api/v1/system/settings/{key}` with `{"value": …}`). Overrides are stored in `app_settings.override_value`; secrets are write-only. Instance settings use the existing `/kb/instances/{id}/settings/search|governance` endpoints |

The retired single-tenant surfaces (websites, topics, legacy cards, legacy graph,
vector store, analytics, alerts, agentic content, sources, trust, curation,
templates, blocks, users/teams, ingestion, scraping) are no longer mounted.
Declaring a source, discovering candidates, ingesting and curating happen inside a
knowledge base under `/api/v1/kb`.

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

**`mcp/kb` — 20 tools**

| Group | Tools |
|---|---|
| Orientation | `kb_info`, `kb_coverage`, `kb_statuses`, `kb_citation_health` |
| Search | `kb_search` (hybrid; reports degradation) |
| Cards | `kb_list_cards`, `kb_get_card` |
| Graph | `kb_find_entity`, `kb_find_facts`, `kb_get_entity`, `kb_list_entities`, `kb_related_entities` |
| Registry | `kb_registry`, `kb_pending_suggestions` |
| Ontology | `kb_ontology`, `kb_relations` |
| **Frameworks** | `kb_list_frameworks`, `kb_framework_components`, `kb_document_mappings`, `kb_component_documents` |

Graph tools default to the **asserted** tier (nodes whose status is not
`rejected` or `mentioned`); pass `include_mentioned=True` to `kb_find_entity` or
`kb_list_entities` to see mention-only nodes, which are returned with their
`status` so a reader can tell a vocabulary mention from an assertion.
`kb_find_facts(query, entity_type=None, limit=20)` searches the facts themselves
— entity name, property or value — returning each with its date, validity window,
evidence snippet and status, source document and confidence; stale, orphaned,
rejected and mention-only facts are excluded. `kb_get_entity` returns its edges
with the neighbour's name, type and status, and `kb_list_entities` includes
`provenance`.

The four framework tools carry their interpretation in the description rather than
assuming it: `FUNDAMENTAL`/`RELEVANT` are worth an expert's attention, an
unverified quote is a lead and not a fact, and an empty result means nothing
scored above the band — widen it or ingest more, rather than reading the empty
answer as certainty.

A tool that cannot answer returns `{"error": ...}` with the allowed values named,
rather than raising: a raising tool breaks the agent's turn, a structured error
lets it recover.

**Optional bearer gate.** When `KB_MCP_AUTH_TOKEN` is set, every request must
present it. OAuth access tokens minted by the API's authorization server are also
accepted, and the token's `aud` must name *this* instance's resource — that
audience check is what keeps one knowledge base's token from opening another's.
Unset, the server keeps the loopback-only trust model, which is why it binds
`127.0.0.1`.
