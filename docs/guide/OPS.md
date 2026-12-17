# Operations

How the thing runs on a host, how to back it up, and what to check when a screen
is empty.

---

## Topology

Five systemd **user** units, each a Podman container:

| Unit | Container | Serves |
|---|---|---|
| `metamorph.service` | `metamorph` | API + SPA on `127.0.0.1:8000` |
| `metamorph-redis.service` | `metamorph-redis` | Job broker on `127.0.0.1:6379` |
| `metamorph-worker-model.service` | `metamorph-worker-model` | Celery, queue `kb-model`, concurrency 1 |
| `metamorph-worker-io.service` | `metamorph-worker-io` | Celery, queue `kb-io`, concurrency 2 |
| `metamorph-kb-mcp@<slug>.service` | `metamorph-kb-mcp-<slug>` | One knowledge base's MCP, on its own port |

Plus `metamorph-kb-mcp-sync.path`, which watches `instances/*.env` and reconciles
the templated units. The application never calls systemd: it writes a spec file
and the path unit reacts.

The three queue units are **optional**: with `KB_JOB_BACKEND=thread` the API runs
jobs itself and they can stay stopped. See
[§ Background jobs](#background-jobs-the-queue-and-what-each-lane-is-for).

A reverse proxy (Caddy, nginx) in front of `:8000` is the edge; the units bind
loopback only, so the proxy is the only public surface.

### Unit files

Canonical copies live in `deploy/`. Install them once:

```bash
cp deploy/metamorph.container ~/.config/containers/systemd/
cp deploy/metamorph-redis.container ~/.config/containers/systemd/
cp deploy/metamorph-worker-model.container deploy/metamorph-worker-io.container ~/.config/containers/systemd/
cp deploy/metamorph-kb-mcp@.container ~/.config/containers/systemd/
cp deploy/metamorph-kb-mcp-sync.service deploy/metamorph-kb-mcp-sync.path ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now metamorph-kb-mcp-sync.path
```

Every unit names `/home/edouard/parcimonie/metamorph` explicitly; a different
checkout means editing the prefix in the `EnvironmentFile=` and `Volume=` lines.
See [deploy/README.md](../../deploy/README.md) for the dependency layout.

---

## First run

```bash
cp .env.example .env        # then fill DATABASE_URL, MCP_API_KEY, SECRET_KEY
./start_c.sh                # builds, starts, health-checks, prints URLs
```

`start_c.sh` also works with an already-running stack:

```bash
./start_c.sh --skip-build   # reuse images
./start_c.sh --logs         # follow logs after health checks pass
```

Without a model endpoint the application still starts. Extraction falls back to
rules mode, narrative sections are labelled `facts only`, and mapping runs fail
with "model unavailable" rather than recording a zero. That is intentional: an
empty knowledge base should not be mistaken for a healthy one.

---

## Schema

```bash
python -m app.db.migrate status             # current version, per database
python -m app.db.migrate upgrade            # control + every instance
python -m app.db.migrate upgrade --scope control
```

Migrations also run at boot (`init_db()`), under a transaction-scoped advisory
lock keyed per database — so two workers starting at once serialise, and a stuck
crawl in one knowledge base cannot stall another's startup. If a step's definition
changed after it was applied, the run is refused with the version and name: add a
new migration rather than editing a shipped one.

### Adding a migration

1. Append a `Migration(...)` to `backend/app/db/migrations.py` with the next version.
2. Give it `scope="instance"` if it touches `kb_*` tables, `"control"` if it
   touches the registry, `"both"` only if it genuinely applies to either.
3. A statement step must be `IF NOT EXISTS`-safe. A callable step must be
   idempotent and self-healing, because its body is not part of the checksum.
4. Verify: `python -m app.db.migrate list`, then run it against a scratch database.

---

## Backup

```bash
./scripts/backup_metamorph_db.sh
```

A timestamped, gzipped `pg_dump` written through `podman exec` (no port, no
password, no client install), with `--no-owner --no-acl` so it restores under any
role, written to `.tmp` and moved on success so an interrupted dump never looks
like a good backup.

This exists because on 2026-12-09 the tables were found empty with no dump, no WAL
archive and no snapshot — the rows were unrecoverable. Schedule it; the cheapest
backup is the one that runs by itself.

**Restore:**

```bash
zcat backup-<stamp>.sql.gz | podman exec -i parcimonie-pg psql -U metamorph -d metamorph
```

Per-instance databases (`kb_<slug>`) are separate databases and need their own
dump — `pg_dump` does not cross databases.

---

## Troubleshooting

### A workspace tab is empty or every request 404s

Check the browser's request URL. A doubled prefix (`/api/v1/api/v1/…`) means the
client resolved an already-absolute path — `src/pages/kb/kbApi.ts` is the only
place that should build those URLs. CI has a test for it.

### Discovery reports `blocked`

The run report carries a `block` object with a `kind` and a remedy:

| `kind` | Meaning | Fix |
|---|---|---|
| `challenge` | Cloudflare bot management (`cf-mitigated: challenge`) | Not solvable by a credential. Use a source that serves the document directly, or arrange an allowlisted route. |
| `access` | An Access policy (`cf-mitigated: login`) | Configure the site's service token, or set `cfAccessClientId` / `cfAccessClientSecret` in the environment. |
| `throttled` | `429`/`503` | Slow the crawl or retry later. |

A `challenge` reported as a credential problem is the failure mode ADR-0002 exists
to prevent — check the `kind` before changing credentials.

Before escalating, check the run report's `profile`. A site crawled `polite` may
simply not have been tried properly: set the site's **Crawl profile** to
`standard` (coherent browser headers) or `aggressive` (adds HTTP/2, a referer
chain, one retry on a transient 403, and mines feeds, sitemaps and JSON-LD first)
and re-run. `aggressive` deliberately still cannot solve a bot challenge, rotate
proxies, or cycle user agents — if it is still blocked, the answer is a service
token, an official API, or an agreement with the publisher.

### Discovery finds nothing but reports `ok`

Look at `documents_queued` and `links_found` in the report. Zero of both means the
seed page had no in-scope links (check the site's `url_patterns` and document
allowlist). Non-zero queued but zero fetched means the time budget was reached —
the run is resumable and the next one continues from its frontier.

### Cards are labelled `facts only`

The model endpoint is unreachable or returned an unparseable reply. The facts are
still correct; only the prose is missing. Check `LLM_BASE_URL` and
`GET /instances/{id}/llm-usage` for failed calls.

### A mapping run is `failed`

The run's `error` field names the reason, and the three causes are distinct:

- `model unavailable` — no endpoint, or it refused the call.
- `model returned unknown component code` — the reply named a component outside the
  framework; the model misread the vocabulary, and nothing was written.
- `model omitted N of M components` — a partial reply. Treated as failure, because
  the skipped components would be indistinguishable from ones scored zero.

### A large upload fails with 502 and nothing in the log

That is the web server's **worker timeout**, not an application error: gunicorn
kills a worker whose request has not completed, the socket closes, and the proxy
reports `use of closed network connection` while the application log shows nothing,
because the worker was killed rather than raising.

`--timeout` is set in `deploy/metamorph.container` (and the backend Dockerfile). It
must accommodate the slowest upload this deployment expects; 120s killed a 5 GB
transfer that legitimately needed twelve minutes. Check both places if you change
it — the quadlet overrides the image's `CMD`.

An upload larger than the configured ceiling is refused with **413** before the
body is read, naming the limit. Raise `KB_UPLOAD_MAX_TOTAL_BYTES` /
`KB_UPLOAD_MAX_FILE_BYTES` if the ceiling is the problem rather than the timeout.

### A zip upload is refused as "too large" when it is under the total limit

There were two ceilings doing one job: a per-file limit (2 GB) and a per-request
limit (8 GB). A zip is **one uploaded file**, so the per-file limit refused a 5 GB
archive that the total allowed. They are now separate —
`KB_UPLOAD_MAX_FILE_BYTES` for the uploaded file and `KB_UPLOAD_MAX_MEMBER_BYTES`
for a document inside it — and the UI checks the selection before transferring
anything.

### An upload completes, but no source appears

Check the job first — `GET …/jobs/{id}` carries the reason:

```json
{ "status": "failed",
  "error": "ValueError: A string literal cannot contain NUL (0x00) characters." }
```

That was a real failure: PDF text extraction emitted a NUL (a malformed glyph),
PostgreSQL refuses NUL in a `text` column, and because the import committed once
at the end, **every** document rolled back and the source was never created.

Two changes fixed it, and both are worth knowing when reading a future failure:

- text is **sanitised at the persistence boundary** (`sanitise_text`), removing
  NUL and the non-whitespace control characters. The document is kept; only the
  unrepresentable character goes — a corpus that silently drops a 200-page report
  over one bad glyph is worse than one that stores it minus the glyph;
- each document is written inside a **savepoint**, so a document that still cannot
  be stored costs that document and not the batch. It is reported by name in the
  job's `problems`, and the rest commit — including the source.

If a job is `failed`, the staging directory is now cleared in a `finally`; before
that, each failed attempt left the archive in `/tmp` (five gigabytes per attempt).

### An upload is slow: measure it before changing anything

The upload response now reports the transfer of *this* request:

```json
{ "bytes_received": 5368709120, "receive_seconds": 61.2, "receive_mbps": 83.4 }
```

It is also logged (`upload received instance=… bytes=… seconds=… mbps=…`) and shown
in the UI after the import. Quote that number when reporting slowness: it
separates the wire from the application.

Measured on this host, so you know what the server is not responsible for:

| Path | Throughput |
|---|---|
| direct to the API (loopback) | 313 MB/s |
| through Caddy, HTTP/1.1 | 625 MB/s |
| through Caddy, HTTP/1.1 + gzip | 506 MB/s |
| through Caddy, TLS + HTTP/2 | 291 MB/s |

5 GB at 291 MB/s is about 18 seconds. If a browser upload reports far less, the
constraint is between the browser and the host — the client's link, its WiFi, or
its source disk. To test that path without the application:

```bash
# from the client machine; 1 GB of zeros, discarded
head -c 1073741824 /dev/zero | curl -s -o /dev/null \
  -w '%{speed_upload} B/s\n' -X POST --data-binary @- \
  -H "X-API-Key: $KEY" \
  "http://192.168.1.24:8000/api/v1/kb/instances/<id>/documents/upload"
```

A 5 GB upload over gigabit LAN should take under a minute; over 100 Mb/s Ethernet or
WiFi it takes several, and no server change will alter that.

### An upload's progress bar is very slow

Two phases, and they are measured separately for a reason: the bar shows **bytes
sent**, then the server's **stage**. If the transfer is slow, the bottleneck is
between the browser and this host — measured here, the server accepts uploads at
187 MB/s direct, 357 MB/s through Caddy, and 281 MB/s over TLS + HTTP/2, so a
slow transfer is the client's link, not the stack.

If the *processing* phase is slow, the cause has been fixed twice already:

- the archive was read whole into memory (a 5 GB zip is 5 GB resident, then every
  member on top of it) — it now streams one member at a time;
- the body was written to disk twice, once by the multipart parser and again by a
  1 MB copy loop — the spooled file is now *moved*, which is a rename.

Measured after both fixes: a 257 MB archive of 120 documents transfers in 1.1 s and
imports in 1.1 s, with container memory growing by 5 MB.

Check which phase is slow before changing anything: the job's `stage` says
`reading <file>` while processing, and the browser-side percentage stops moving
during the transfer.

### Background jobs: the queue, and what each lane is for

Long work runs as a job. *Where* it runs is `KB_JOB_BACKEND`:

| Setting | Where the work runs | Use when |
|---|---|---|
| `thread` (default) | a `ThreadPoolExecutor` inside the web process | one worker, no Redis |
| `celery` | a worker container, over Redis | more than one web worker, or you need the model lane |

The **job row in PostgreSQL is the progress record in both cases**. The queue only
decides which process does the work, so `GET /jobs/{id}` is never dependent on the
broker being up, and the UI contract does not change when you switch.

Two queues, because they compete for different resources:

| Queue | Tasks | Concurrency | Why |
|---|---|---|---|
| `kb-model` | pipeline, regenerate card, refresh cards, regenerate all | **1** | six concurrent model requests OOM-killed vLLM on this host |
| `kb-io` | upload import / parsing | 2 | CPU and disk; must not queue behind a card regeneration |

Each queue is its own container, because Celery's `--concurrency` is per worker
process, not per queue. Both use `--pool=threads`: with concurrency 1 or 2 there is
nothing to gain from prefork, and threads share one interpreter (~80 MB each
instead of ~1 GB).

Nothing imports `app.worker.tasks` from the API any more, and that is deliberate —
the worker learns about a new job type from `services/kb/job_tasks.py`, so adding
one does not need a worker deploy.

**Uploads cross a container boundary.** The API writes an upload to
`KB_UPLOAD_STAGING_DIR` and the job that imports it runs in a different container.
All three containers must mount that path at the same location, or the job cannot
find its own input. It is mounted in `metamorph.container`,
`metamorph-worker-io.container` and `metamorph-worker-model.container` (unused
there, but harmless and it keeps the units identical).

**If Redis is down**, submission falls back to the thread executor and records why
on the job (`detail.dispatch_note`). A queue that is down must not mean a job that
is lost. Verified: with Redis stopped, `POST /cards/refresh` returned
`{"backend": "thread", "fallback": true}` and the job completed.

**If a worker is killed**, its job stays `running` because the broker's visibility
timeout (12 h, sized for the longest job) delays redelivery. The row is cleared to
`failed` / "Interrupted" at the next API startup by `interrupt_stale`. To clear one
sooner, restart the API or update `kb_jobs` directly.

**If only one worker is missing**, nothing fails loudly — and that is the trap.
The broker accepts the job, the remaining worker never subscribed to that lane,
and the job sits at `queued` indefinitely. It looks like a slow run. The Observe
tab reports this as `queue.unserved`, and it is the reason the queue probe asks
each worker what it consumes instead of counting workers:

```bash
podman exec metamorph-worker-model celery -A app.worker.celery_app:celery_app \
  inspect active_queues
```

A count of two workers where `kb-model` has no consumer reads as healthy by every
other measure.

### A job stays "running" forever

A worker killed mid-job leaves the row saying `running`. Startup marks such rows
`failed` with "Interrupted: the process running this job stopped." If a row is
still `running` and nothing is doing it, the process died after startup — mark it
by restarting, or inspect `kb_jobs` in that instance's database.

### Ingestion is slow or runs out of memory

`KB_EXTRACTION_MODE=rules` avoids model calls entirely. For large PDFs, OCR is
bounded by `KB_OCR_MAX_PAGES`. `KB_EXTRACTION_MAX_CHARS` caps the text the
pipeline reads. The LLM pass reads a document chunk by chunk with
`KB_EXTRACTION_MAX_TOKENS=2400` as the reply cap per call. By default the chunk
ceiling and time budget are **auto** (`KB_EXTRACTION_LLM_MAX_CHUNKS=0`,
`KB_EXTRACTION_LLM_BUDGET_SECONDS=0`): every chunk the document has is read,
under a budget derived from the chunk count and the measured median latency of
recent extraction calls (25% headroom, capped by
`KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS=7200`, which covers a ~120-chunk
handbook with margin). A positive value pins either setting as a hard ceiling
for every document. Short documents fall back to the bounded
`KB_EXTRACTION_LLM_CHARS=8000` excerpt. Coverage read is recorded in the
document's extraction metadata (`coverage` characters, `chunks_coverage`
chunks, the resolved `chunk_ceiling` and `budget_seconds`); lower the ceiling or
cap if a single model worker cannot absorb the time per document.

### The registry holds things that are not documents

A crawl queues anything that might be a document and lets a curator decide, which
is right for discovery and wrong for a knowledge base: 295 of 3,471 rows were RSS
feeds, listing pages (`/country/kenya`, `/organization/fao`), site chrome and
map scans with no text layer. Each carried a chunk, an embedding and a mention of
every country it listed.

`services/kb/document_quality.py` is the gate, and it is applied in one place so
a crawl, an admission and a cleanup agree on what a document is. To see what it
would do:

```bash
python scripts/rebuild_knowledge_graph.py --instance kbi_...          # dry run
python scripts/rebuild_knowledge_graph.py --instance kbi_... --apply
```

The rebuild also removes duplicate copies of one file (1,314 files had been
uploaded through two paths and converted twice; the better conversion is chosen
by `document_quality.conversion_quality`, which detects reversed right-to-left
text and letter-spaced text — the two ways a converter silently corrupts a
document).

### The graph has thousands of nodes but few have facts

Check the three tiers separately, because one number hides the difference:

```sql
SELECT status, count(*) FROM kb_entities GROUP BY status;
```

* `proposed` — an assertion the extractor made. Cards can be built on these.
* `mentioned` — a known name found in the text by the vocabulary scan
  (`gazetteer_discovery`). Searchable, visible with
  `GET /graph?status=mentioned`, and not eligible for a card until it is
  promoted, because naming a country is not a claim about it.

  Promotion is `POST /instances/{id}/mentions/promote`: a name that appears on
  word boundaries in five or more documents is recorded as an assertion, with the
  count in its provenance. It is still evidence-poor — no properties, no
  relationships — so a card about it needs fifty documents. That difference is
  deliberate: five documents make a name worth storing, fifty make a card worth
  writing.
* `rejected` — a name that cannot be a thing of its assigned type. Restorable
  with `POST /entities/{id}/restore`.

`GET /instances/{id}` reports `entities`, `entities_mentioned` and
`entities_rejected` so a graph of assertions is never confused with a graph of
names.

### Documents yielded no entities

Deterministic extraction needs structure — a typed heading, a known table column,
a relation-shaped sentence. A PDF converted to one paragraph has none, and on a
real corpus 1,424 of 3,513 documents had no line breaks at all. Three things
help, in order of cost:

1. `KB_GAZETTEER_DISCOVERY=on` (default) recovers known names from any text.
2. `python scripts/reindex_documents.py --instance kbi_... --apply` re-runs
   extraction over documents that produced nothing, applying the current rules.
3. `KB_EXTRACTION_MODE=llm` (or `auto`) reads prose no rule can parse. Budget
   about 70–110 seconds per document on a 30B model, **one at a time**: six
   concurrent requests OOM-killed the model server (18.7 GB peak). Measured 49
   entities and 11 triples from a 10k-character security update where rules found
   none.

   The LLM pass reads chunks up to `KB_EXTRACTION_LLM_MAX_CHUNKS` within
   `KB_EXTRACTION_LLM_BUDGET_SECONDS` — both default to `0` (auto: every chunk,
   budget derived from measured latency and capped by
   `KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS`) (short documents use the bounded
   `KB_EXTRACTION_LLM_CHARS` excerpt) and replies within
   `KB_EXTRACTION_MAX_TOKENS`. All are capped, and the prompt states a budget
   (`KB_EXTRACTION_ENTITY_BUDGET` etc.) because a reply cut off by the limit is
   an unparseable reply: measured, 7 of 12 documents came back truncated mid
   JSON and were silently discarded. A truncated reply is now detected from
   `finish_reason` and retried once at half budget.

   To judge the trade on your own corpus before committing:

   ```bash
   python scripts/llm_extraction_pilot.py --instance kbi_... --limit 15
   ```

   It reports entities, properties and triples per document and projects the
   wall-clock cost. Measured on this deployment: ~60 seconds per document, 45
   triples from a 10-document sample, and about 30 hours for 1,851 documents.

### Changing a setting without editing a file

Knowledge-base and platform settings are editable from **Administration →
Settings** (`/admin/settings`). Every catalogue entry is listed with its
description, default, effective value and source. Saving writes an override into
the control database (`app_settings.override_value`) — precedence is override >
environment > default:

* **Live settings** (extraction, discovery, uploads, model endpoints, cards,
  contradictions, auth policy, …) apply to every worker within a couple of
  seconds; clearing the override restores the environment value or default.
* **Restart-required settings** (database URL, CORS, trusted proxies, rate
  limiting, logging, frontend build dir, job/worker pools, pgvector index
  columns, search scheduler tick) are persisted and applied on the next start —
  the screen labels them and shows `pending restart` until the service is
  restarted.
* **Secrets** are write-only: the API never returns a stored value; leave the
  field blank to keep it, type a value to replace it, or reset the override to
  fall back to the environment.
* **Per-knowledge-base settings** (search weights, mode, rerank, governance
  `verify_citations`) are edited in the same screen by selecting a knowledge
  base; they are stored in that instance's `kb_instance_settings` row.

The catalogue lives in `backend/app/core/settings_catalog.py` and is seeded into
`app_settings` (migration `0025_settings_catalog`; override columns in
`0026_app_settings_overrides`). A unit test fails if a new environment variable
is read without a catalogue entry.

### The model server is OOM-killed under load

`llm-reasoning` reserves memory with `--gpu-memory-utilization`, and on this host
(unified memory, 59 GB total) **0.68 reserved 38.1 GiB** for weights and KV cache
on top of ~7 GB for the other resident containers. There was no headroom, so a
card regeneration that ran ten sections in a row pushed the box to 58/59 GB and
the kernel killed vLLM mid-run.

The symptom is not an error in the UI. The killed server answers nothing, every
section in flight falls back to the deterministic renderer, and the card comes
out as ten coverage gaps — which looks like "the corpus has no evidence" when the
truth is "the model died". Check with:

```bash
journalctl --user -u llm-reasoning --no-pager | grep -i oom
```

The unit now uses `--gpu-memory-utilization 0.50 --max-model-len 32768
--max-num-seqs 4`, which leaves ~10 GB free and survives sustained regeneration
(measured: ten sections back to back, available memory flat at 10.6–11.3 GB).
Also: **one request at a time.** Six concurrent extraction requests reached an
18.7 GB peak and were killed.

### Search ignores the reranker that is running

Three independent gates have to be open, and all three shipped closed:

1. `RERANK_BASE_URL` unset → `rerank.available()` is False.
2. `search.rerank` defaulted to `"off"` → the code never called it.
3. The built-in fallback URL was `:8003`, which on this host is **speech-to-text**,
   not the cross-encoder on `:8006`.

The symptom is silent: search returns results, `degraded` is null unless the
setting is `local`, and the ranking is simply worse than it could be. Check with:

```bash
curl -s localhost:8000/api/v1/kb/instances/<id>/models/resolved | jq .rerank
```

`search.rerank` now defaults to `"auto"` — use the local cross-encoder when one
is configured, skip silently when none is — because a capability nobody switches
on is a capability nobody has. Results carry `"rerank"` in `sources` when it ran.
Measured on 5 queries, reranking changed 19 of 25 results and removed a duplicate
document; it is a real precision gain, not cosmetic.

### A file is ingested twice under different upload channels

`_source_key` in `scripts/rebuild_knowledge_graph.py` derives identity from the
source filename, not the upload path. It originally named two known prefixes and
missed a third (`upload:uploaded-documents/`), so five files were ingested twice
and one surfaced twice in a single search result. Any `upload:<channel>/` prefix
is now normalised, so a new channel cannot reopen the gap.

### Relationships are off by default

`KB_EXTRACTION_PROSE_RELATIONS=off` is the default and the reason is a
measurement. A regex that looks for "X <verb> Y" cannot tell a statement from a
sentence fragment. On 1,851 documents it produced 139 edges — "Due to the
increase comparedTo Class I systems", "Faso targeting mainly nomad refugees
partOf Mali" — of which about four were true. Requiring both operands to be
entities the document establishes cut it to six; requiring a sound noun phrase
left 41 with a third still fragments.

The machinery stays behind the flag for a structured or model-assisted pass. The
graph ships without guessed edges because four true edges and none false is worth
more than 139 with twenty false.

### The migration runner waits 30 seconds then errors

Another process holds the advisory lock. Inspect `pg_locks` where
`locktype = 'advisory'` and `pg_stat_activity` for the holder. The lock is
transaction-scoped, so it is released on commit, rollback, or process death —
a persistent hold means a live process is genuinely mid-migration.

---

## Observe

The **Observe** tab (`/observe`, `GET /api/v1/kb/instances/{id}/observe`)
assembles what the system is doing and, more usefully, derives **findings**: the
checks an operator would otherwise have to perform from memory. A count is data;
"nine documents failed extraction in the last day" is a defect.

Read it top-down. Findings come first and are graded `critical` / `warning` /
`info`; the panels below them are the evidence. Nothing on the page writes,
retries or repairs — an observability screen that changes the system is not an
observability screen.

What each finding means, in the order they are worth acting on:

- **`queue.no_workers`** (critical) — no worker subscribed to anything. Jobs are
  accepted and never start.
- **`queue.unserved`** (critical) — workers are connected, but none subscribes to a
  lane the router targets. Every job on that lane waits forever.
- **`queue.redis_down`** (warning, not critical) — submission falls back to the
  thread executor and each job records `detail.dispatch_note`. Jobs still run;
  what is lost is the serialisation of the model lane and durability across a
  restart.
- **`models.*_unreachable`** — an unreachable reasoning model is critical (cards
  cannot be generated); an unreachable embedding or rerank endpoint is a warning.
- **`jobs.failed` / `jobs.stuck.*` / `jobs.queued_too_long`** — a job that ended
  `failed`, one still `running` past 45 minutes, one never picked up.
- **`models.calls_failed`** — the count comes from `kb_llm_usage`. A failure is
  recorded rather than an empty result, which is why this is exact.
- **`entities.rejected_share`**, **`ontology.unmapped`** — extraction quality. Many
  labels that do not fit the ontology are raw material for an ontology refinement,
  and the panel names the most frequent ones.
- **`cards.stale`**, **`search.embeddings_pending`** — coverage gaps between the
  graph and what is served.
- **`graph.facts_without_evidence`** — facts with no evidence snippet. A fact
  with no evidence cannot be checked by a reader or an agent; re-extract the
  affected documents (structured XML facts now keep the element they came from).
- **`graph.collapsed_identities`** — a single-valued property carrying several
  values on one node, which usually means two records were merged under one name
  (for IATI, a transaction ref reused across activities). Re-extract after the
  reader scopes transaction names to their activity.

Probes are cached in-process for 15 seconds (`PROBE_TTL_SECONDS`), so a browser tab
polling every few seconds cannot become a load source. A cold snapshot costs about
one second — two worker broadcasts issued concurrently — and a warm one about
80 ms.

---

## Health checks

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/config.js        # runtime config the SPA reads
podman exec metamorph-redis redis-cli ping        # PONG
systemctl --user is-active metamorph.service metamorph-redis.service \
  metamorph-worker-model.service metamorph-worker-io.service
```

A worker's own view, when a job is not moving:

```bash
podman exec metamorph-worker-model celery -A app.worker.celery_app:celery_app inspect active
podman exec metamorph-redis redis-cli llen kb-model    # queued depth
```

`inspect active` naming a worker you did not start is worth noticing: an orphaned
worker from an earlier run will happily consume production jobs.

A knowledge base's MCP port is in `instances/<slug>.env` and in the instance
payload (`mcp_port`, `mcp_url`).

---

## Upgrading

```bash
git pull
podman build -f backend/Dockerfile -t localhost/metamorph-backend:latest .
systemctl --user restart metamorph.service
# The workers run the same image: restart them too, or they keep executing old
# code against a migrated schema.
systemctl --user restart metamorph-worker-model.service metamorph-worker-io.service
```

The `--network=host` build flag is needed on a host whose DNS resolution happens
outside the build network; without it `pip install` can fail to reach the index
even though the host can.

Migrations run on boot. Restart the MCP units too when `mcp/` changed — they are
separate images and do not pick up backend changes:

```bash
podman build -f mcp/kb/Containerfile -t localhost/metamorph-kb-mcp:latest mcp/kb
systemctl --user restart 'metamorph-kb-mcp@*'   # or list them explicitly
```

Roll back by retagging the previous image and restarting; keep a `pre-<date>` tag
before each upgrade.
