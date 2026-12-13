# Metamorph — documentation guide

Six pages describe the system as it runs. Each one names the modules that
implement what it describes, so a discrepancy between a page and the code is a
bug in the page — and one worth reporting.

## Read in this order

1. **[get-started.md](./get-started.md)** — run it, ingest a document, read the
   card that comes out. Start here if you have not used Metamorph.
2. **[ARCHITECTURE.md](./ARCHITECTURE.md)** — the processes, the two databases,
   the job queues, and the boundaries between them.
3. **[PIPELINE.md](./PIPELINE.md)** — the seven stages from a URL to a card, and
   the three checks that can stop a document or a card between them.
4. **[DATABASE.md](./DATABASE.md)** — the control database and the per-instance
   schema, the lifecycle statuses, and the migration ledger.
5. **[CURATION.md](./CURATION.md)** — the review loop: the suggestion queue, the
   card, approval, citations and freshness.
6. **[graph-and-vectors.md](./graph-and-vectors.md)** — the relational graph and
   the pgvector index: what the storage can express, what the three tiers mean,
   and how search fuses and reranks.

## Reference

- **[API.md](./API.md)** — the HTTP surface, the MCP tools, and the response
  shapes an integration depends on.
- **[OPS.md](./OPS.md)** — deployment, configuration, backup, and the failure
  modes worth knowing before they happen.
- **[SECURITY.md](./SECURITY.md)** — the threat model, authentication, the
  permission matrix, SSRF policy and secret handling.

## Working notes

- **[IMPLEMENTATION_BACKLOG.md](./IMPLEMENTATION_BACKLOG.md)** — what is open,
  ordered by impact, with the measurement behind each entry.
- **[archive/](./archive/)** — superseded design documents and one partially
  implemented one, each with a banner saying what landed and what did not:
  - `graph-vectorstore-design-2026-05.md` — the Neo4j graph proposal
  - `curation-and-review-design.md` — validation cards, trust routing, consensus
    workflows; the mapping table says which of them exist today

## Elsewhere

- [`../adr/`](../adr/) — decision records: what was chosen, what was rejected, why.
- [`../ontology/`](../ontology/) — the starter and organisational ontologies.
- [`../plans/`](../plans/) — scoped plans for work not yet done.

---

If a page here contradicts the code, the code wins. The pages that make claims
about counts or lists say so in a form that can be checked — e.g. "43 modules in
`app/services/kb/`" — and should be corrected rather than annotated.
