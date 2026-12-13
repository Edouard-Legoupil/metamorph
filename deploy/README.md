# Per-instance MCP deployment

Host units that give every knowledge base its own MCP server.

## What is here

| File | Role |
|---|---|
| `metamorph.container` | The backend unit — the canonical deployment |
| | **The gunicorn `--timeout` lives here**, and here overrides the image `CMD`. |
| `metamorph-redis.container` | The job broker. 512 MB, `noeviction`, AOF |
| `metamorph-worker-model.container` | Celery, queue `kb-model`, **concurrency 1** |
| `metamorph-worker-io.container` | Celery, queue `kb-io`, concurrency 2 |
| `metamorph-kb-mcp@.container` | Templated unit — one instance per `@<slug>` |
| `metamorph-kb-mcp-sync.path` | Watches `instances/*.env` |
| `metamorph-kb-mcp-sync.service` | Runs the reconcile script |

`metamorph.container` was previously not versioned, which is how a 120-second worker
timeout — low enough to kill a large upload mid-transfer — stayed invisible. The
quadlet **overrides the image's `CMD`**, so the timeout must be changed here as
well as in `backend/Dockerfile`.

The wiki MCP unit (`metamorph-wiki-mcp.service`) is a single instance and lives
with the rest of the stack's units; it is not templated because there is only one.

### The queue units, and why two of them

`metamorph-redis` is the broker. The two workers split by the resource they
compete for, and Celery's `--concurrency` is per worker process, so they are
separate units rather than two queues on one worker: `kb-model` runs one job at a
time because concurrent model requests are what killed the vLLM server, and
`kb-io` runs two so an upload does not wait behind a card regeneration. The units
are identical apart from the queue name, the concurrency and the container name.

They are optional. With `KB_JOB_BACKEND=thread` in `.env`, jobs run in the web
process and none of the three needs to be started.

**All three mount `upload-staging` at the same container path as the API.** An
upload is written by the API and imported by a worker in a different container, so
a mismatch here means the job cannot find its input. The mount carries `:z`, not
`:Z`, because more than one container reads it.

### Paths

Every unit names `/home/edouard/parcimonie/metamorph` explicitly. That is the
reference host's layout; a different checkout means editing the prefix in the
`EnvironmentFile=` and `Volume=` lines. They are literal paths rather than
`%h/...` because `%h` is a systemd specifier that expands to the home directory
inside *every* field — including `Exec=`, where Celery's own `--hostname=%h` would
be silently mangled.

## Install

```bash
cp deploy/metamorph-kb-mcp@.container ~/.config/containers/systemd/
cp deploy/metamorph-kb-mcp-sync.service deploy/metamorph-kb-mcp-sync.path ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now metamorph-kb-mcp-sync.path
```

## How a knowledge base gets a server

1. Creating an instance in the application provisions its database and allocates
   a loopback port.
2. The application writes `instances/<slug>.env` — **database name and port only**.
3. The path unit notices the new file and runs `scripts/sync_kb_mcp.sh`.
4. The script starts `metamorph-kb-mcp@<slug>.service`; removing the instance
   stops and removes the matching unit.

The application never calls systemd, and **no credential is written to
`instances/`** — the unit reads the shared `.env` for those. Reconciliation is
idempotent, so running the script by hand is always safe.

## Check it

```bash
systemctl --user list-units --type=service | grep metamorph-kb-mcp
systemctl --user status metamorph-kb-mcp@<slug>.service
bash scripts/sync_kb_mcp.sh          # reconcile now
```

The port is in `instances/<slug>.env` and in the instance payload
(`mcp_port`, `mcp_url`).

## Rebuild after a change to `mcp/kb`

The server is a separate image and does not pick up backend changes:

```bash
podman build -f mcp/kb/Containerfile -t localhost/metamorph-kb-mcp:latest mcp/kb
systemctl --user restart metamorph-kb-mcp@<slug>.service
```
