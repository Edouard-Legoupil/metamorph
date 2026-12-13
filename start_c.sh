#!/usr/bin/env bash
#
# Start the Metamorph stack locally with Podman or Docker Compose.
#
# Brings up docker-compose.yml: the backend image (which builds the React bundle
# and serves it from FastAPI), a Redis broker and two Celery workers, reading
# PostgreSQL and the model servers from the host. With KB_JOB_BACKEND=thread the
# three queue services do nothing and only the backend matters.
#
# No MinIO, no Wiki.js, no nginx: there is no object store, no wiki product and
# no proxy in this stack.
#
# Usage:
#   ./start_c.sh              # build and start
#   ./start_c.sh --skip-build # reuse existing images
#   ./start_c.sh --logs       # follow logs after the health checks pass
#   ./start_c.sh --help

set -euo pipefail

RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[1;33m'
BLUE=$'\033[0;34m'
NC=$'\033[0m'

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
LOG_DIR="$ROOT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/startup_$(date '+%Y%m%d_%H%M%S').log"

DEBUG=false
SKIP_BUILD=false
FOLLOW_LOGS=false

log_info()  { printf '%s[INFO]%s %s\n'  "$GREEN"  "$NC" "$*" | tee -a "$LOG_FILE"; }
log_warn()  { printf '%s[WARN]%s %s\n'  "$YELLOW" "$NC" "$*" | tee -a "$LOG_FILE"; }
log_error() { printf '%s[ERROR]%s %s\n' "$RED"    "$NC" "$*" | tee -a "$LOG_FILE" >&2; }
log_debug() { $DEBUG && printf '%s[DEBUG]%s %s\n' "$BLUE" "$NC" "$*"; return 0; }

usage() {
  cat <<'USAGE'
Usage: ./start_c.sh [OPTIONS]

Options:
  --skip-build   Do not rebuild images; start what is already built
  --logs         Follow the backend log after the health checks pass
  --debug        Verbose output
  -h, --help     Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-build) SKIP_BUILD=true ;;
    --logs)       FOLLOW_LOGS=true ;;
    --debug)      DEBUG=true ;;
    -h|--help)    usage; exit 0 ;;
    *) log_error "Unknown option: $1"; usage; exit 2 ;;
  esac
  shift
done

# --- runtime detection -----------------------------------------------------
COMPOSE=""
if command -v podman >/dev/null 2>&1 && podman compose version >/dev/null 2>&1; then
  COMPOSE="podman compose"
elif command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v podman-compose >/dev/null 2>&1; then
  COMPOSE="podman-compose"
fi

if [[ -z "$COMPOSE" ]]; then
  log_error "No container compose runtime found."
  log_error "Install one of: podman + 'podman compose', docker + 'docker compose', or podman-compose."
  exit 1
fi
log_info "Using: $COMPOSE"

# --- prerequisites ---------------------------------------------------------
if [[ ! -f .env ]]; then
  log_error ".env is missing. Copy .env.example to .env and fill in the database,"
  log_error "LLM and embedding settings before starting."
  exit 1
fi

missing=()
grep -q '^DATABASE_URL=.\+'  .env || missing+=("DATABASE_URL")
grep -q '^POSTGRES_PASSWORD=.\+' .env || missing+=("POSTGRES_PASSWORD")
if (( ${#missing[@]} > 0 )); then
  log_error "These required variables are empty in .env: ${missing[*]}"
  exit 1
fi

# The shared PostgreSQL this stack reuses. It is a separate, independently
# supervised container (parcimonie-pg); this script does not start it.
check_port() { (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1; }

wait_for_port() {
  local port="$1" label="$2" attempts="${3:-30}"
  for ((i = 1; i <= attempts; i++)); do
    if check_port "$port"; then
      log_info "$label is ready on :$port"
      return 0
    fi
    log_debug "$label not ready yet (attempt $i/$attempts)"
    sleep 2
  done
  log_error "$label did not become ready on :$port"
  return 1
}

log_info "Checking host prerequisites (these are NOT started by this script):"
if ! check_port 5432; then
  log_error "PostgreSQL is not reachable on 127.0.0.1:5432."
  log_error "Start the parcimonie-pg container first, or point DATABASE_URL elsewhere."
  exit 1
fi
log_info "PostgreSQL reachable on :5432"

check_port 8001 && log_info "LLM server reachable on :8001" || \
  log_warn "No LLM server on :8001 — narrative generation and LLM extraction will degrade to rules/evidence."
check_port 8002 && log_info "Embedding server reachable on :8002" || \
  log_warn "No embedding server on :8002 — semantic search will report 'degraded' and ingest without vectors."

# --- build and start -------------------------------------------------------
if ! $SKIP_BUILD; then
  log_info "Building images..."
  $COMPOSE build 2>&1 | tee -a "$LOG_FILE"
else
  log_info "Skipping build (--skip-build)"
fi

log_info "Starting services..."
$COMPOSE up -d 2>&1 | tee -a "$LOG_FILE"

# --- health ----------------------------------------------------------------
log_info "Waiting for the backend..."
if ! wait_for_port 8000 "Backend" 40; then
  log_error "Backend did not open :8000. Recent logs:"
  $COMPOSE logs --tail=40 backend | tee -a "$LOG_FILE" >&2 || true
  exit 1
fi

health=""
for _ in $(seq 1 30); do
  health="$(curl -fsS http://127.0.0.1:8000/health 2>/dev/null || true)"
  [[ -n "$health" ]] && break
  sleep 2
done

if [[ -z "$health" ]]; then
  log_error "/health did not answer. Recent logs:"
  $COMPOSE logs --tail=40 backend | tee -a "$LOG_FILE" >&2 || true
  exit 1
fi

log_info "Health: $health"
if ! grep -q '"status": *"ok"' <<<"$health"; then
  log_warn "Health response does not report status ok: $health"
fi

# The backend answering does not mean the stack works. With the queue backend
# selected, a job submitted while a worker is down sits at `queued` and the UI
# shows a progress bar that never moves — the failure looks like slowness, so it
# is checked here rather than discovered later.
JOB_BACKEND="$(grep -E '^KB_JOB_BACKEND=' .env 2>/dev/null | cut -d= -f2- | tr -d ' "'"'"'' || true)"
JOB_BACKEND="${JOB_BACKEND:-thread}"
if [[ "$JOB_BACKEND" == "celery" ]]; then
  log_info "Checking the job queue (KB_JOB_BACKEND=celery)..."
  if ! podman exec metamorph-redis redis-cli ping 2>/dev/null | grep -q PONG; then
    log_error "Redis is not answering: jobs will fall back to running in-process."
    log_error "The application still works; check 'podman logs metamorph-redis'."
  else
    for q in kb-model kb-io; do
      worker="metamorph-worker-${q#kb-}"
      if [[ "$(podman inspect -f '{{.State.Running}}' "$worker" 2>/dev/null)" != "true" ]]; then
        log_error "$worker is not running: jobs on $q will queue and never start."
        log_error "Recent logs:"; podman logs --tail=20 "$worker" >&2 || true
      else
        log_info "  $q worker running"
      fi
    done
  fi
else
  log_info "Jobs run in-process (KB_JOB_BACKEND=$JOB_BACKEND); no broker needed."
fi

log_info "Metamorph is up:"
log_info "  API + SPA : http://127.0.0.1:8000"
log_info "  Health    : http://127.0.0.1:8000/health"
log_info "  Config    : http://127.0.0.1:8000/config.js"
log_info "  API docs  : http://127.0.0.1:8000/docs"

if $FOLLOW_LOGS; then
  exec $COMPOSE logs -f backend
fi
