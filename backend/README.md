# Metamorph backend

FastAPI (Python 3.11). This is the whole service: the API, the ingestion
pipeline, the knowledge base, the MCP OAuth endpoints, and — in the default
deployment — the built React bundle it serves as static files.

## Layout

```
backend/
  app/
    main.py              app factory, middleware, static SPA mount
    database.py          engine, session factory, init_db()
    api/v1/endpoints/    one module per surface (28); see docs/guide/API.md
    core/                config, authn/authz, errors, rate-limit, CSRF, observability
    db/                  migration runner + the migration list + CLI
    models/sql/          SQLAlchemy models
    services/            the logic; endpoints are thin
  tests/
    unit/ integration/   pytest; conftest provisions the schema
  requirements.txt
  pyproject.toml         ruff config (the lint gate)
```

## Where things live

| Concern | Module |
|---|---|
| Knowledge base (the primary surface) | `services/kb/` — 30 modules |
| Discovery crawl | `services/kb/discovery.py`, `discovery_jobs.py` |
| Document → framework scoring | `services/kb/mapper.py`, `frameworks.py`, `bands.py` |
| Reaching protected sites / viewers | `services/document_access.py` |
| Extraction into the graph | `services/kb/extraction.py`, `services/extraction/` |
| Knowledge cards / narrative | `services/kb/narrative.py`, `services/knowledge_cards.py` |
| Graph storage (PostgreSQL) | `services/graph_store.py` |
| Vector storage (pgvector) | `services/vector_store.py` |
| Hybrid search | `services/kb/search.py` |
| Evaluation harness | `services/kb/evaluation.py` |
| Outbound SSRF guard | `services/net_guard.py` |
| Single LLM seam | `services/kb/llm.py` |

Nothing in `services/kb/` calls a model directly; every call goes through
`llm.py`, which records usage per instance and honours the record/replay seam.

## Running

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql+psycopg2://user:pw@127.0.0.1:5432/metamorph
python -m uvicorn app.main:app --reload --port 8000
```

The schema is applied at startup; to do it explicitly:

```bash
python -m app.db.migrate upgrade     # control database + every instance
python -m app.db.migrate status      # current version per database
```

## Tests

```bash
python -m ruff check app tests          # the lint gate CI runs
python -m pytest tests                  # 736 tests
python -m pytest tests/unit -q          # faster loop
```

A PostgreSQL `DATABASE_URL` is optional. When one is set, `tests/conftest.py`
runs `init_db()` once per session, so a fresh database works without a manual
migration — the suite does not depend on state left by an earlier run. Without a
PostgreSQL URL, the SQLite-backed tests still run and the rest skip.

Model calls are stubbed or replayed; no test needs a model server. To record real
responses for a new test, set `KB_LLM_RECORD_DIR`, then `KB_LLM_REPLAY_DIR` to
replay them — a replay miss fails loudly rather than calling out.

## Notes

- Migrations are an ordered, checksummed list in `app/db/migrations.py`, not
  Alembic. A callable step must be idempotent; editing an applied statement
  migration is refused by design.
- Errors are returned as `application/problem+json` with a stable `code`.
- Every endpoint that touches an instance opens that instance's own database
  through `services/kb/session.py`; a control-database query is the exception,
  not the rule.
