# Metamorph documentation

An open-source, trustworthy, operational knowledge platform for evidence-based
knowledge graphs — supporting hybrid retrieval, curator workflows, and agentic
consumption.

This index is the canonical entry point. Every page below exists; if a link here
is broken, that is a bug in this file.

## Start here

- [Get started](./get-started.md) — prerequisites, first run, first knowledge base
- [System architecture](./ARCHITECTURE.md) — the layers, and the diagrams behind them

## How it works

- [Knowledge pipeline](./PIPELINE.md) — ingest → extract → reconcile → curate
- [Database and data model](./DATABASE.md) — one database per knowledge base, the migration ledger
- [Curation and review](./CURATION.md) — the queue, the audit trail, the retroaction loop
- [Graph and vector store](./graph-vectorstore.md) — PostgreSQL-backed graph, pgvector index

## Interfaces

- [API, CLI and MCP](./API.md) — every surface, the auth model, and the agent tools
- [Security and governance](./SECURITY.md) — authentication, authorisation, secrets, outbound policy
- [Operations](./OPS.md) — deployment, systemd units, backup, migrations, troubleshooting

## Reference

- [Ontology](../ontology/README.md) — the UNHCR Knowledge Ontology (HKO)
- [Architecture Decision Records](../adr/) — the decisions, with their reasoning
- [Alignment plans](../plans/) — comparisons against VibeXP, Evidence Lab and iomeval

## Project state

- [Implementation backlog](./IMPLEMENTATION_BACKLOG.md) — what is done, what is
  deferred and why, and the known gaps

## Reading order by role

**Evaluating the project** — start with the
[promotion page](../promotion.html), then [ARCHITECTURE.md](./ARCHITECTURE.md).

**Running it** — [get-started.md](./get-started.md), then [OPS.md](./OPS.md).

**Curating** — [CURATION.md](./CURATION.md), then the workspace panels described
in the [frontend README](../../frontend/README.md).

**Building an agent against it** — [API.md](./API.md) for the MCP tools and the
HTTP surface.
