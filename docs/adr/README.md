# Architecture Decision Records

Each record states a decision, the evidence behind it, and what it costs — so a
later reader can tell *why* something is the way it is, and what would have to
change to revisit it.

| Record |
|---|
| [ADR-0001 — Tenancy, MCP topology, and the identity boundary](0001-tenancy-mcp-topology-and-deferred-identity.md) |
| [ADR-0002 — Reaching a protected document: service tokens, viewers, and block classification](0002-document-access-cloudflare-and-viewers.md) |
| [ADR-0003 — Background jobs: Redis and Celery, with a serial model lane](0003-background-jobs-redis-and-celery.md) |

Format: context, decision, why, consequences. A record is immutable once
accepted; a reversal is a new record that supersedes it.
