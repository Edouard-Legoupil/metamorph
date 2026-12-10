# ADR-0001 — Tenancy, MCP topology, and the identity boundary

**Status:** accepted
**Date:** 2026-12-09
**Context:** alignment of Metamorph with the engineering patterns proven in
VibeXP (`vibexp/`), recorded in
`docs/plans/2026-12-09-vibexp-alignment-implementation-plan.md`.

---

## Decision

1. **The knowledge base remains the tenancy boundary, and it is a database.**
   One instance = one PostgreSQL database (`kb_<slug>`) + one MCP process.
   Nothing in this work merges instance data into a shared, row-filtered schema.

2. **The MCP surface stays per-instance and read-only.** No tool writes. A
   curator's decisions reach the system through the HTTP suggestion queue,
   where they are attributed to a person.

3. **Identity is additive.** The service key (`X-API-Key`) keeps working on
   every route; sessions (`POST /auth/session`) are layered on top. An
   authorization matrix (`app/core/authz.py`) decides what a role may do, and a
   principal carries its own role.

4. **Full SSO/OIDC, an embedded OAuth 2.1 Authorization Server, and a multi-KB
   MCP gateway are deferred** — see "Deferred" below for the design.

---

## Why the tenancy decision is the one that matters

VibeXP's model is one shared schema with `team_id` on every row and a single
multi-tenant MCP endpoint. Adopting it wholesale would mean:

- a migration that moves every `kb_*` table's data into one database, and
- a rewrite of every query to carry a tenant filter that a future query can
  forget.

Metamorph's existing model — a database per knowledge base — makes a
cross-tenant read *structurally impossible*: the MCP process is started with one
database name and has no parameter that selects another. That property is worth
more than the operational convenience of a shared schema, and it is what the
humanitarian deployment's data-handling posture depends on.

What VibeXP had that Metamorph lacked was not tenancy, it was **identity**:
sessions, a permission matrix, audit attribution, rate limiting, SSRF defence.
Those port cleanly onto the database-per-instance model, and that is what this
work does.

## Why the MCP surface stays read-only

The per-instance MCP server's strongest guarantee is that it contains no code
that could write (`queries.py` issues SELECTs only and opens `readonly=True`
sessions). Adding agent-initiated writes would trade a structural guarantee for
a policy one. Instead:

- agents read: cards, graph, registry, coverage, governance edges;
- agents *propose* through the same suggestion queue a human uses, over HTTP,
  where the proposal carries `origin: ai` and `status: suggested`.

This keeps "who decided this" answerable, which is the whole point of curation.

## Consequences

- Two credentials coexist. A caller may authenticate with the service key or a
  session cookie; the principal type is visible in `/auth/me` and in audit rows
  (`service`, `user:<email>`, `agent:<name>`, `system`).
- Each instance has its own membership list (`kb_instance_members`) in addition
  to a deployment-wide role on `app_users`. Effective role is the stronger of
  the two.
- A destructive operation (re-embedding) requires the instance slug as
  confirmation, because it cannot be undone without a full re-embed.

## Deferred, with the shape recorded

| Item | Why deferred | How it lands |
|---|---|---|
| OIDC/SSO login | needs provider registration, callback URLs and an admin UI; cannot be verified in this environment | add `kb_identity_providers` (control DB), a `/auth/callback`, and map the IdP subject to `app_users`; `Principal` already carries the fields |
| Embedded OAuth 2.1 AS for MCP | a protocol surface (PKCE, DCR, key rotation, RFC 8707 audiences) that deserves its own security review | `authlib`; expose `/.well-known/oauth-protected-resource` and require an audience-bound token |
| Multi-KB MCP gateway | depends on the two above | one `/mcp` endpoint authenticates the caller, resolves which KBs they may read, and proxies to the per-instance server with a short-lived internal token |
| Agent-initiated writes | would break the read-only guarantee | route through `POST /suggestions` with `origin: ai` |

## Alternatives considered

- **One multi-tenant MCP server with `instance_id` per call.** Rejected: it
  reintroduces the "forgot the filter" failure mode and makes the isolation
  property a code-review obligation.
- **Keep the shared API key and skip identity.** Rejected: it makes every audit
  row say "service", which defeats the review queue this product is built
  around.
- **Adopt VibeXP's Go codebase.** Rejected: no shared runtime, and the domain
  model (ontology-bound cards, curated suggestions, provenance) does not exist
  there.
