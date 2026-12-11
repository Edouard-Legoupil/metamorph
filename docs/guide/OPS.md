# Operations

How the thing runs on a host, how to back it up, and what to check when a screen
is empty.

---

## Topology

Three systemd **user** units, each a Podman container:

| Unit | Container | Serves |
|---|---|---|
| `metamorph.service` | `metamorph` | API + SPA on `127.0.0.1:8000` |
| `metamorph-wiki-mcp.service` | `metamorph-wiki-mcp` | Wiki MCP on `127.0.0.1:8480/mcp` |
| `metamorph-kb-mcp@<slug>.service` | `metamorph-kb-mcp-<slug>` | One knowledge base's MCP, on its own port |

Plus `metamorph-kb-mcp-sync.path`, which watches `instances/*.env` and reconciles
the templated units. The application never calls systemd: it writes a spec file
and the path unit reacts.

A reverse proxy (Caddy, nginx) in front of `:8000` is the edge; the units bind
loopback only, so the proxy is the only public surface.

### Unit files

Canonical copies live in `deploy/`. Install them once:

```bash
cp deploy/metamorph-kb-mcp@.container ~/.config/containers/systemd/
cp deploy/metamorph-kb-mcp-sync.service deploy/metamorph-kb-mcp-sync.path ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now metamorph-kb-mcp-sync.path
```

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

### A job stays "running" forever

A worker killed mid-job leaves the row saying `running`. Startup marks such rows
`failed` with "Interrupted: the process running this job stopped." If a row is
still `running` and nothing is doing it, the process died after startup — mark it
by restarting, or inspect `kb_jobs` in that instance's database.

### Ingestion is slow or runs out of memory

`KB_EXTRACTION_MODE=rules` avoids model calls entirely. For large PDFs, OCR is
bounded by `KB_OCR_MAX_PAGES`. `KB_EXTRACTION_MAX_CHARS` caps what is sent to a
model.

### The migration runner waits 30 seconds then errors

Another process holds the advisory lock. Inspect `pg_locks` where
`locktype = 'advisory'` and `pg_stat_activity` for the holder. The lock is
transaction-scoped, so it is released on commit, rollback, or process death —
a persistent hold means a live process is genuinely mid-migration.

---

## Health checks

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/config.js        # runtime config the SPA reads
curl -fsS http://127.0.0.1:8480/mcp -o /dev/null -w '%{http_code}\n'
systemctl --user is-active metamorph.service metamorph-wiki-mcp.service
```

A knowledge base's MCP port is in `instances/<slug>.env` and in the instance
payload (`mcp_port`, `mcp_url`).

---

## Upgrading

```bash
git pull
podman build -f Dockerfile -t localhost/metamorph-backend:latest .
systemctl --user restart metamorph.service
```

Migrations run on boot. Restart the MCP units too when `mcp/` changed — they are
separate images and do not pick up backend changes:

```bash
podman build -f mcp/kb/Containerfile -t localhost/metamorph-kb-mcp:latest mcp/kb
podman build -f mcp/wiki/Containerfile -t localhost/metamorph-wiki-mcp:latest mcp/wiki
systemctl --user restart metamorph-wiki-mcp.service
systemctl --user restart 'metamorph-kb-mcp@*'   # or list them explicitly
```

Roll back by retagging the previous image and restarting; keep a `pre-<date>` tag
before each upgrade.
