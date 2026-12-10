# VibeXP → Metamorph alignment: implementation plan

**Date:** 2026-12-09
**Inputs:** comparative architecture review of `metamorph/` vs `vibexp/`
**Status of this document:** living implementation record. **All phases implemented and verified.** Verification evidence is in §13; what is deferred is in §11. Each work item carries a
status, the files it touches, and the command that proves it. Statuses are only
moved to `done` with evidence attached.

---

## 0. Purpose and scope

The review found two systems with incompatible runtimes but highly transferable
*engineering patterns*. This plan ports the patterns — not the code — and fixes the
defects the review surfaced in Metamorph itself.

It is deliberately ordered so that **the product's core claim becomes true before
anything is decorated**: a real document must produce real graph facts. Everything
else (substrate, perimeter, governance, search, UI) builds on that.

Out of scope for this plan, with reasons in §9: a full OIDC identity provider,
the embedded OAuth 2.1 Authorization Server, and the multi-KB MCP gateway. Their
design is recorded so the increment is not lost, but they are their own projects.

---

## 1. Findings → work items (traceability)

| # | Finding from the review | Where it is addressed |
|---|---|---|
| F1 | KB path never extracts triples; `index_document` iterates `crawl_metadata["triples"]`, which discovery never writes; graph populates only from `demo.py` | P1 |
| F2 | `extract_triplets.py` is a stub; `glinker_query` is emulated | P1 |
| F3 | Schema created with `create_all()`; `Makefile migrate` points at a non-existent alembic tree | P2.1 |
| F4 | `postgresql://` default selects psycopg v3, which is not installed → import-time failure without `DATABASE_URL` | P2.1 |
| F5 | One shared API key is the entire auth model; user/team models unused | P3.1, P3.2 |
| F6 | No rate limiting although `rate_limit_per_minute` is configured | P3.3 |
| F7 | Crawler/CF token fetch has no SSRF protection | P3.4 |
| F8 | CORS `*` with credentials; no trusted-host or proxy handling; duplicate `FastAPI()`; deprecated `on_event` | P2.3 |
| F9 | Errors are ad-hoc `HTTPException(detail=str)`; no machine-readable codes | P2.2 |
| F10 | No request correlation / structured logging in practice | P2.4 |
| F11 | MCP tools are read-only, unauthenticated, silently clamp pagination, no calling convention | P4 |
| F12 | No locking; card updates are last-write-wins | P5.1 |
| F13 | Relations are generic graph edges; no typed resource relations with provenance tier | P5.2 |
| F14 | Card expiry is prose; no rule engine or evaluation | P5.3 |
| F15 | No activity feed distinguishing humans from agents | P5.4 |
| F16 | Search is separate ILIKE and L2-vector paths; no fusion, no per-instance weights | P6.1 |
| F17 | Embedding model fixed by env; changing it requires dropping tables | P6.2 |
| F18 | Frontend has no unit tests, no type-check/lint gate, build ships sourcemaps | P7 |
| F19 | `start_c.sh` waits for Redis that compose removed; colours broken; quick start cannot succeed | P8 |
| F20 | Alignment review marks graph indexing "Exists" though it was not wired | P8.3 |

---

## 2. Non-negotiable constraints

1. **Do not break the running deployment.** Every schema change is additive and
   idempotent. There is no destructive migration in this plan.
2. **Backward-compatible auth.** The existing `X-API-Key` service credential keeps
   working on every route. Session auth is additive.
3. **Isolation stays structural.** One database and one MCP process per knowledge
   base. Nothing here merges instance data into a shared schema.
4. **The graph remains the source of truth; vectors stay derived.**
5. **No feature without a test that fails when it regresses.**

---

## 3. Phase 1 — Make the pipeline true

**Goal:** crawl → validate → ingest → extract → index produces entities,
relationships and property facts from real text, with no LLM required.

### P1.1 Extraction service
- New `backend/app/services/kb/extraction.py`.
- Deterministic passes over markdown/plain text:
  - markdown tables → property facts, header mapped to ontology property labels;
  - definition sentences (`X is a Y`, `X is a type of Y`) → typed entity;
  - ontology relationship verbs (`funds`, `implements`, `governs`, …) → triples
    whose subject/object types come from the ontology domain/range;
  - `Key: value` lines under a typed heading → property facts.
- Output contract (single shape, used everywhere):
  ```json
  {"method": "rules|llm|rules+llm", "triples": [...], "properties": [...],
   "unmapped": [...], "degraded": null|"reason", "ontology_version": 3}
  ```
- Optional LLM pass behind `KB_EXTRACTION_MODE=auto|rules|llm`, using the same
  OpenAI-compatible `/chat/completions` call as `narrative.py`, strict JSON,
  bounded evidence, graceful degradation to rules.
- Unmapped entity types/properties are collected for the existing
  `KBUnmappedSignal` refinement loop.

**Acceptance:** unit tests cover table, definition, relation and `Key: value`
extraction, unknown labels land in `unmapped`, and a malformed LLM response
degrades to rules.

### P1.2 Wire extraction into ingest
- `ingest_document` runs extraction after chunking and stores
  `triples`, `properties`, `unmapped`, `extraction` in `crawl_metadata`, plus
  `kb_registry_documents.extraction_state` (`pending|extracted|failed`).
- `ingest_and_index_document` and `run_pipeline` therefore produce a populated
  graph in one call.
- New endpoint `POST /api/v1/instances/{id}/documents/{doc_id}/extract` for
  re-extraction after a content edit or an ontology change.

### P1.3 Index existing documents
- `index_ingested` extracts on demand when a document is ingested but not yet
  extracted, so pre-existing registries heal on the next pipeline run.
- `extraction_state` is reset to `pending` when a document's content version
  changes, so new bytes are re-extracted.

**Acceptance:** an integration test provisions a scratch instance database,
ingests a document containing a table and a definition, indexes it, and asserts
≥1 entity, ≥1 relationship, ≥1 property fact, and a non-zero `unmapped` list for
an unknown label.

---

## 4. Phase 2 — Engineering substrate

### P2.1 Migrations (replaces `create_all`-only evolution)
- New `backend/app/db/migrations.py`: ordered, checksummed, idempotent SQL
  migrations, recorded in `schema_migrations`, serialised by a PostgreSQL
  advisory lock, applied per scope (`control`, `instance`).
- `0001_baseline` is created by `create_all` and recorded, so an existing
  database is adopted without DDL.
- `init_db()` and `provision_database()` call the runner; `upgrade_all_instances`
  keeps working for legacy columns.
- New CLI `python -m app.db.migrate` (`make migrate`).
- `DATABASE_URL` default becomes `postgresql+psycopg2://…` so SQLAlchemy never
  selects an uninstalled driver (F4).

**Acceptance:** a test applies the runner twice to a scratch database (idempotent),
asserts `schema_migrations` rows, and asserts the checksum mismatch path raises.

### P2.2 RFC 9457 errors
- `backend/app/core/errors.py`: `ProblemDetail` model, error-code registry,
  handlers for `HTTPException`, `RequestValidationError` and unhandled exceptions.
- Responses are `application/problem+json` with `type`, `title`, `status`,
  `detail`, `code`, `request_id`, `instance`.

**Acceptance:** tests assert the media type, the `code` for 401/404/422, that a
validation error lists field paths, and that an unhandled exception does not leak
its message.

### P2.3 Configuration discipline
- `Settings` gains `environment` (`development|staging|production`), `cors_origins`,
  `trusted_proxies`, `outbound_allowed_cidrs`, `session_ttl_hours`,
  `rate_limit_per_minute`, `kb_extraction_mode`.
- Production refuses to boot with `SECRET_KEY`/`MCP_API_KEY` at their defaults.
- `main.py`: one `FastAPI()`, lifespan instead of `on_event`, CORS from settings,
  `TrustedHostMiddleware`, proxy-aware client IP.

### P2.4 Observability
- `backend/app/core/observability.py`: request-id middleware (`X-Request-ID`
  honoured/generated), structured JSON logging, duration header.
- Request id appears in problem+json and in log lines.

**Acceptance:** a test asserts the header round-trips and that logs carry it.

### P2.5 CI and quality gates
- `.github/workflows/` rewritten: ruff, black --check, mypy (non-blocking report),
  pytest unit with coverage floor, frontend `tsc -b` + lint + build, gitleaks.
- `.pre-commit-config.yaml` mirrors the same commands.
- `pyproject.toml` holds ruff/pytest/coverage config; `pytest.ini` keeps only
  pytest-specific options.

**Acceptance:** `ruff check`, `black --check`, `pytest` run locally via the same
commands CI uses.

---

## 5. Phase 3 — Perimeter

### P3.1 Identity: sessions alongside the service key
- New tables (control scope): `kb_users_sessions`, `kb_instance_members`.
- `POST /api/v1/auth/session` (email+password) sets an HttpOnly, SameSite=Lax,
  signed session cookie; `DELETE` revokes; `GET /api/v1/auth/me` returns the
  principal.
- `get_api_key` becomes `get_principal`: accepts the service key **or** a session
  cookie, returning a `Principal` that is a `str` subclass (so every existing
  `actor=...` call site keeps working) with `.kind`, `.user_id`, `.email`, `.role`.
- Password hashing reuses `app.core.security` (bcrypt).

### P3.2 Authorization matrix
- `backend/app/core/authz.py`: roles `owner|admin|editor|viewer`, a permission
  table, and a test that asserts every cell.
- `require_permission("…")` dependency; applied to destructive operations
  (instance delete, page approve, suggestion resolve, lock/unlock, reindex).
- A service-key principal is `owner`. A session principal with no membership is
  denied on instance-scoped actions; membership rows are managed through
  `POST/GET/DELETE /api/v1/instances/{id}/members`.

### P3.3 Rate limiting
- `backend/app/core/rate_limit.py`: in-memory token bucket keyed by client IP,
  proxy-aware (only trusted proxies may assert `X-Forwarded-For`), applied to
  `/api/v1` except health.
- `429` carries `Retry-After` and a problem+json body.

### P3.4 SSRF guard
- `backend/app/services/net_guard.py`: host resolution + `ipaddress` policy;
  loopback/private/link-local/multicast/reserved blocked unless listed in
  `OUTBOUND_ALLOWED_CIDRS`; link-local can never be allowlisted; metadata
  hostnames blocked.
- `GuardedTransport` validates **every hop** (redirects included) and is used by
  discovery page fetches, `robots.txt`, sitemaps and the Cloudflare token call.

**Acceptance:** tests cover allowed public host, blocked loopback, blocked
metadata IP, allowlist override, and a redirect from public → private being
refused. Rate-limit tests cover burst/refill and untrusted `X-Forwarded-For`.

---

## 6. Phase 4 — MCP hardening

- Server-level instructions at initialize: what the KB is, that cards are curated,
  that `draft` is not authoritative, that `degraded`/`coverage gap` are honest
  states.
- Pagination contract: out-of-range `limit` returns a structured error naming the
  allowed range (no silent clamp).
- New read tools: `kb_list_entities`, `kb_get_entity`, `kb_list_documents`,
  `kb_list_statuses`, `kb_coverage`, `kb_stats`.
- `degraded` reported on every search response; `coverage` distinguishes "no
  knowledge" from "not yet ingested".
- Optional bearer-token gate (`KB_MCP_AUTH_TOKEN`); provisioning writes the token
  to the instance spec with mode `0600`. Unset ⇒ current loopback-only behaviour.
- Contract tests: tool set, descriptions, error shapes, and a static test that
  `queries.py` contains no `INSERT|UPDATE|DELETE` (read-only guarantee).

**Deliberate exclusion:** write tools. The server's read-only guarantee is a
structural property; agent-initiated writes stay proposals through the HTTP API,
not the MCP surface (see ADR-0001).

---

## 7. Phase 5 — Knowledge mechanics

### P5.1 Resource locks on cards
`locked_by`, `locked_at`, `lock_comment` + CHECK on `kb_wiki_pages`; lock/unlock
service and endpoints; rename/archive refused while locked; unlock requires the
locker or owner/admin; every transition audited.

### P5.2 Typed resource relations
`kb_resource_relations` with `from_type/from_id`, `relation_type` in
`governed-by|supersedes|built-from|explained-by`, `to_type/to_id`, `origin`
(`ai|human`), `status` (`suggested|confirmed`), a type matrix validated in the
service, dedupe on the tuple, endpoints to link/list/confirm.

### P5.3 Freshness rules
`kb_freshness_rules` (`max_age_days`, `scope_entity_type`) and evaluation that
marks cards stale with a reason and audit event; approval clears it; the existing
scheduler tick evaluates due instances.

### P5.4 Knowledge pulse
`GET /api/v1/instances/{id}/pulse` aggregates `kb_audit_events` into a feed with
actor classification (`service`, `human:<email>`, `agent:<name>`), counts by
event type, and a window parameter.

**Acceptance:** service tests for lock conflict, relation type matrix, freshness
mark/clear, and actor classification.

---

## 8. Phase 6 — Search and embedding lifecycle

### P6.1 Hybrid search with fusion
- `backend/app/services/kb/search.py`: lexical (term-OR over card titles/sections
  and document titles/content), semantic (cosine over the instance vector table),
  fused with weighted reciprocal-rank fusion.
- Per-instance weights stored in `kb_instance_settings.search` (JSON), defaults
  `{lexical: 0.4, semantic: 0.6, rrf_k: 60}`; mode `lexical|semantic|hybrid`.
- Response keeps `results` plus `sources` per hit, `degraded` reason, and the
  resolved weights. The old keys remain present for the current UI.
- Cosine HNSW index added alongside the existing L2 index (`IF NOT EXISTS`).

### P6.2 Embedding lifecycle
- Provider configuration validated at startup: model, dimensions, base URL.
- `POST /api/v1/instances/{id}/embeddings/reindex` requires
  `{"confirm": "<slug>"}`, wipes the instance's vector rows and re-embeds
  ingested documents; audited; returns counts.
- `GET /api/v1/instances/{id}/embeddings/coverage` reports embedded vs pending
  chunks.

**Acceptance:** fusion ranking test with synthetic hits (weight-sensitive),
degradation test with the embedding server unavailable, reindex test with a fake
embedder.

---

## 9. Phase 7 — Frontend assurance and runtime config

- `vitest` + Testing Library, jsdom config, coverage; unit tests for
  `pages/kb/diff.ts`, `pages/kb/activeInstance.ts`, `utils/runtimeEnv.ts`.
- Scripts: `typecheck` (`tsc -b`), `lint` (ESLint flat config with jsx-a11y),
  `test:unit`, `test:e2e`; CI runs all four.
- `sourcemap: false` in production builds.
- Runtime config: backend serves `GET /config.js` with
  `window.__METAMORPH_CONFIG__ = {apiBaseUrl, mcpBaseUrl, environment}`;
  `index.html` loads it before the bundle; the API helper reads it with a
  build-time fallback. No rebuild to repoint an environment.
- Accessibility pass on the KB workspace: labelled controls, focus-visible
  styles, `aria-live` for async status (documented, not a redesign).

---

## 10. Phase 8 — Ops and documentation truth

### P8.1 `start_c.sh`
Remove the Redis wait (compose has no Redis), fix ANSI escapes, detect
`podman compose` vs `docker compose`, fail fast with an actionable message.

### P8.2 Makefile and README
`make migrate` runs the real migration CLI; README service list matches the
compose file; remove dead Neo4j/MinIO/Redis instructions or mark them optional.

### P8.3 Correct the record
Update `docs/knowledge-base-builder-alignment-review.md` requirement #8 from
**Exists** to the accurate status, with a link to this plan.

### P8.4 ADR
`docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md` records the
tenancy decision, the per-instance MCP model, and why OIDC/AS/gateway are their
own increments.

---

## 11. Deferred (explicit, with design recorded)

| Item | Why deferred | Next step |
|---|---|---|
| Full OIDC/SSO provider | needs provider registration, redirect URIs, and a UI; cannot be verified in this environment | implement against `Principal`; add `kb_identity_providers` and a callback route |
| Embedded OAuth 2.1 AS for MCP | protocol surface with key rotation and PKCE; a separate security review | adopt `authlib`; expose RFC 9728 metadata |
| Multi-KB MCP gateway | depends on both of the above | one endpoint, fan-out by `kb_instance_id`, per-instance scope |
| Agent-initiated MCP writes | would break the read-only structural guarantee | route proposals through the HTTP suggestion queue |
| Full-text `tsvector` columns per entity | requires backfill and language config per instance | add generated columns + GIN indexes in a later migration |

---

## 12. Verification protocol

Every phase ends with:

```bash
# backend (inside the built image, source bind-mounted)
podman run --rm --network host \
  -e DATABASE_URL=postgresql+psycopg2://metamorph:<pw>@127.0.0.1:5432/<scratch> \
  -v "$PWD/backend:/app:ro" -w /app localhost/metamorph-backend:latest \
  python -m pytest tests/unit tests/integration -q

# lint / format
python -m ruff check app tests && python -m black --check app tests

# frontend
cd frontend && npm run typecheck && npm run lint && npm run test:unit && npm run build
```

A phase is `done` only when its own tests pass **and** the pre-existing suite has
not regressed.

---

## 13. Status board

| Phase | Item | Status | Evidence |
|---|---|---|---|
| P1 | extraction service + wiring + re-extract endpoint | done | 9 unit + 3 integration tests pass (`tests/unit/test_kb_extraction.py`, `tests/integration/test_kb_pipeline.py`) |
| P2.1 | migration runner + driver fix | done | 5 migration-runner tests; idempotent, adopts create_all baseline, refuses a mutated step, bounded lock wait |
| P2.2 | RFC 9457 errors | done | 4 problem-details tests (media type, code, field paths, no leak); mapped instance errors to 404/503 |
| P2.3 | config discipline | done | single base registry, comma-list env parsing, production guards; verified by a live boot |
| P2.4 | request id + structured logs | done | X-Request-ID round-trip + hostile-id replacement tests; access log handler that survives gunicorn |
| P2.5 | CI + pre-commit + lint config | done | ruff (E9/F) clean on app+tests; CI workflow; pre-commit; 148 unused imports removed |
| P3.1 | session identity | done | live: cookie login, /auth/me, wrong-password 401; service key still works |
| P3.2 | authz matrix + members | done | 11 matrix tests; members endpoints; require_permission on KB routes |
| P3.3 | rate limiting | done | 6 limiter tests incl. 429+Retry-After and health exemption |
| P3.4 | SSRF guard | done | SSRF guard wired through discovery+CF token; 7 blocked-destination tests, never-allowlist rule |
| P4 | MCP hardening | done | 13 contract tests + live: 14 tools, instructions, structured errors, bearer gate 401/200 |
| P5.1 | card locks | done | 12 governance tests + live lock/relock/unlock with 400s |
| P5.2 | typed relations | done | type matrix enforced; idempotent; agent-origin visible |
| P5.3 | freshness rules | done | marks old approved cards stale, idempotent, clears on read |
| P5.4 | knowledge pulse | done | actor classification; live pulse 62 events across service/system |
| P6.1 | hybrid search | done | 9 fusion tests + live hybrid search with sources and weights |
| P6.2 | embedding lifecycle | done | coverage + slug-confirmed reindex; live 400 without confirmation |
| P7 | frontend tests + runtime config | done | 23 vitest tests, tsc clean (24 pre-existing errors fixed), build ok, sourcemaps off, /config.js live |
| P8 | ops + docs truth | done | start_c.sh rewritten and syntax-checked; Makefile migrate real; ADR written |

---

## 14. Defects found while implementing (not in the original review)

Running the system — not only the tests — surfaced six defects the static review
missed. Each is fixed and has a regression test; they are recorded here because
they were the highest-value output of the verification work.

| # | Defect | Why it mattered | Fix |
|---|---|---|---|
| D1 | `app.database.Base` and `app.models.sql.base.Base` were two separate declarative bases | `create_all` on one created nothing; a fresh database came up missing every table and the failure was silent until the first query | one base, imported everywhere (`app/database.py`) |
| D2 | The baseline migration did not import the new auth models | fresh deployment had no `app_users`; bootstrap admin failed with "relation does not exist" | models registered in the migration's baseline callable |
| D3 | `pg_advisory_lock` had no timeout | a process killed while holding the migration lock made **every** subsequent boot hang forever with no diagnostic | bounded wait (`lock_timeout`), then a `MigrationError` naming `pg_locks`/`pg_stat_activity` |
| D4 | `drop_database` disposed the instance engine **after** the DROP | a pooled connection blocked the drop, which then failed; the database leaked and collided with the next instance reusing the slug | dispose first; `DROP … WITH (FORCE)`; regression test asserts non-existence |
| D5 | A `provisioning_failed` row kept its slug | a transient failure burned the name forever; retries silently became `-2`, `-3`, while the UI showed an unfixable broken instance | the failed row is removed and the slug reused |
| D6 | `logging.basicConfig` is a no-op under gunicorn | unhandled exceptions became a 500 with **no traceback anywhere**, and access lines vanished | explicit root handler + dedicated access handler |
| D7 | `MCP` server read `AUTH_TOKEN` without defining it | server exited at startup with `NameError` the moment a token was configured | constant restored; regression test asserts the binding exists |
| D8 | Instance routes raised `KeyError`/`RuntimeError` for a missing instance | a bad id returned 500 instead of 404; a dropped database returned 500 instead of 503 | typed `InstanceNotFound`/`InstanceUnavailable`, mapped centrally |

## 15. Verification log (final run)

```
backend        483 passed            (tests/unit + tests/integration + tests/contract)
mcp kb          14 passed            (contract tests, incl. bearer gate)
mcp wiki        30 passed            (pre-existing suite, unchanged)
frontend        23 passed            (vitest: diff, activeInstance, runtimeEnv)
frontend        tsc --noEmit         clean (24 pre-existing type errors fixed)
frontend        vite build           ok, no sourcemaps
lint            ruff E9/F            clean on app/ and tests/ (0 findings)
live            /health              200 {"status":"ok","vector_store":"ready"}
live            /config.js           200 window.__METAMORPH_CONFIG__ present
live            session login        200 + cookie; /auth/me reports owner + permissions
live            service key          200; missing/wrong key → 401 problem+json
live            seed-demo            201, 21 entities / 19 relationships / 3 cards
live            hybrid search        200, lexical+semantic sources, weights echoed
live            extraction           200, method=rules, real typed facts
live            locks/relations      400 on violation, 200 on success, unlock ok
live            freshness/pulse      200; 62 events, actor kinds service+system
live            coverage/reindex     200; 400 without slug confirmation
live MCP        tools/list           14 tools; tools/call returns structured errors
live MCP        bearer gate          401 without token, 200 with
leak check      after full suite     no leftover instance databases
```

---

## 16. What a reader should check first

If you are reviewing this work rather than continuing it, these are the load-
bearing files, in order of how much they change behaviour:

1. `backend/app/services/kb/extraction.py` — the module that makes a document
   produce graph facts. Start with `extract_document`.
2. `backend/app/db/migrations.py` — how the schema now evolves, and the three
   invariants (idempotence, baseline adoption, checksum refusal).
3. `backend/app/core/authz.py` — the permission specification, plus
   `backend/tests/unit/test_authz.py` which asserts every cell.
4. `backend/app/services/kb/governance.py` — locks, typed relations, freshness,
   pulse. This is where "curated knowledge" becomes enforceable.
5. `backend/app/services/kb/search.py` — hybrid retrieval and the fusion.
6. `mcp/kb/server.py` — the agent-facing contract, including the instructions
   blob and the read-only guarantee.
7. `docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md` — why the
   tenancy and MCP decisions went the way they did.

Run, in this order:

```bash
python -m app.db.migrate list                    # the schema's shape
python -m pytest tests -q                        # 483 tests
python -m ruff check app tests                   # 0 findings
cd ../frontend && npm run typecheck && npm run test:unit && npm run build
```
