# Security and governance

What is protected, by what mechanism, and where the boundary actually sits. Every
claim here is enforced in code; the file that enforces it is named.

---

## Authentication

Two credentials are accepted, both resolved by one dependency
(`app/core/security.py`):

| Credential | Mechanism | Lifetime |
|---|---|---|
| Service key | `X-API-Key` header, matched against `MCP_API_KEY` (comma-separated, so keys can be rotated) | Until rotated in the environment |
| Session | `POST /api/v1/auth/session` sets a signed, `HttpOnly` cookie | Expires; revocable |

Passwords are stored as hashes with a history, so a password cannot be reused.
Repeated failures lock the account; every sign-in, failure and revocation is
appended to `app_auth_events`.

CSRF is enforced on cookie-authenticated state changes (a `403` with a stable
code when the token is missing or wrong) and not on service-key calls, which are
not vulnerable to it.

**No anonymous write exists.** Every mutating route requires one of the two
credentials.

---

## Authorisation

`app/core/authz.py` declares four roles and eighteen permissions, and the tests
assert the entire matrix — a role silently gaining a permission fails the suite.

| Role | Rank | Typical holder |
|---|---|---|
| `viewer` | 0 | Read-only access to one knowledge base |
| `editor` | 1 | Curation: review documents, edit cards, resolve suggestions |
| `admin` | 2 | Everything in the instance: sources, ontology, members |
| `owner` | 3 | Includes deletion |

Permissions are fine-grained: `instance.read`, `source.manage`,
`document.review`, `document.ingest`, `card.edit`, `card.approve`, `card.lock`,
`suggestion.resolve`, `relation.manage`, `ontology.update`, and so on. A route
declares the permission it needs; it never checks a role name directly.

**Membership is per instance.** A user's role on knowledge base A says nothing
about B. A document, run or component id belonging to another instance resolves
to a 404 rather than a cross-instance read — the filter is in the query, not left
to the caller.

---

## Secrets

- **Never returned.** A reference site's `cf_access_client_secret` is stored and
  reported only as a boolean (`has_cloudflare_credentials`). No route returns it.
- **Never written by the application.** The backend writes `instances/<slug>.env`
  with the database name and port only. Credentials come from the environment
  file the deployment owns.
- **Model keys may be referenced, not embedded.** A provider row stores an
  environment-variable *name*, and an attempt to store a literal key is refused —
  so a key never sits in a database that gets backed up and copied around.
- **Tracked env files hold placeholders.** `.env.production` and `.env.staging`
  are templates; real values belong in the deployment's own environment. Rotating
  a placeholder that leaked is cheap; that is the point of keeping them empty of
  real values.

---

## Outbound requests (SSRF)

The crawler fetches whatever URL a curator declares, and a site's Cloudflare token
URL is operator-supplied. Both are server-side-request-forgery surfaces, so every
outbound fetch goes through `app/services/net_guard.py`:

- **Every hop is checked**, not just the first. Redirects are followed by the
  guard, so a public host that `302`s to `http://169.254.169.254/` is refused at
  the second hop.
- **Loopback, private, link-local, multicast, reserved and unspecified ranges are
  refused.** Link-local (where cloud metadata lives) can never be allowlisted,
  whatever the configuration says.
- **`OUTBOUND_ALLOWED_CIDRS`** lists destinations that are genuinely the
  operator's own — a self-hosted internal site. An entry that overlaps a
  never-allowed range is a configuration error, reported at startup rather than
  silently ignored.
- **A refusal is a distinct outcome**, not a generic network error: the run report
  says "refused by outbound policy", because the operator's fix is different from
  "the network is down".

---

## Untrusted websites

- **`robots.txt` is honoured** by default (`KB_DISCOVERY_RESPECT_ROBOTS`), and a
  disallowed URL is counted rather than fetched.
- **Requests are paced** — a minimum interval seeded from `Crawl-delay`, slower
  on `429`/`503`, with the retry wait capped.
- **Fetched HTML is reduced to text** before storage: scripts, styles, navigation
  and forms are dropped, so a page's chrome cannot pollute retrieval.
- **A canonical tag is only adopted when it stays on-site.** Sites publish
  staging and CDN hosts in `<link rel=canonical>`; adopting one verbatim would
  write a foreign host into the registry and into every card's provenance.
- **A sign-in or challenge page served as 200 is detected** and reported as
  blocked, not stored as an empty document.

---

## Model use

- **Every call goes through one seam** (`services/kb/llm.py`), so usage and cost
  are recorded per instance and a call cannot bypass accounting.
- **A model reply is data, not instructions.** It is parsed against a schema;
  a reply that does not fit fails the operation with a reason rather than being
  coerced into one.
- **A score carries its evidence.** Above `PERIPHERAL` the model must quote the
  text it read, and that quote is verified against the text actually supplied.
  An unverifiable quote keeps the score but marks it unverified — the system does
  not claim more support than it can show.
- **Record/replay is test-only.** `KB_LLM_REPLAY_DIR` makes a miss fail loudly
  rather than call out, so a changed prompt surfaces in CI instead of silently
  depending on whatever model happens to be running.

---

## Agent access (MCP)

- **Read-only by construction.** The per-instance MCP server issues only `SELECT`s
  and opens connections `readonly=True`; a contract test asserts the query module
  contains no write verb.
- **Isolation is the connection.** One process, one database name, no parameter
  that selects another.
- **Optional bearer gate.** When `KB_MCP_AUTH_TOKEN` is set, every request must
  present it. OAuth tokens are also accepted, and the token's `aud` must name
  *this* instance's resource — a token for knowledge base A is refused by B.
  Unset, the server keeps the loopback-only trust model, which is why it binds
  `127.0.0.1`.

---

## Audit

Every state transition appends a `kb_audit_events` row: status change, ingestion,
indexing, suggestion resolution, card creation, correction, approval. The row
carries the actor, the target and a structured detail — including, for a section
correction, both the previous and the new label. The activity feed and the metrics
read this table; nothing edits it after the fact.

---

## Reporting a problem

If you find a vulnerability, do not open a public issue. Report it privately to
the maintainers, with the smallest reproduction you can manage and the version or
commit you tested.
