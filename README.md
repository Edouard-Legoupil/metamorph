# Humanitarian Knowledge Pipeline

A document-to-knowledge intelligence system for UN and international humanitarian organisations.


![alt text](docs/blueprint.png)
---

## Quick Start with start_c.sh

The project includes a convenient `start_c.sh` script that builds and runs all services in containers:

```bash
# Show help
./start_c.sh --help

# Start all services (builds containers)
./start_c.sh

# Start with existing containers (skip build)
./start_c.sh --skip-build

# Start with debug output
./start_c.sh --debug

# Combine flags
./start_c.sh --debug --skip-build
```

The script:
- Builds Docker containers for all services
- Starts PostgreSQL, Neo4j, MinIO, Redis, FastAPI, and Vite frontend
- Performs comprehensive health checks
- Provides color-coded logging
- Handles graceful shutdown on Ctrl+C

**Prerequisites:**
- Docker and docker-compose installed
- Environment variables configured in .env files

**Services started:**
- **FastAPI Backend**: http://localhost:8000
- **Vite Frontend**: http://localhost:3000  
- **MinIO Console**: http://localhost:9001
- **PostgreSQL**: localhost:5433
- **Neo4j**: localhost:7687
- **Redis**: localhost:6379

**Environment Files:**
The script automatically sources variables from:
- `.env` (main environment)
- `.env.production` (production overrides)
- `backend/.env` (backend-specific variables)

**Required Variables:**
```
POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD
NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD
REDIS_URL
S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET
SECRET_KEY
```

---

## Knowledge Base Builder

The application's primary journey is the **Knowledge Base Builder**, reached at
`/kb`. It lets you create multiple isolated knowledge-base instances and walk the
full specification: create an instance, define or load a seed ontology, define
card templates, declare reference sites, validate candidates, ingest, index into
the knowledge graph, review suggestions, and read the resulting wiki.

Every knowledge base is a **dedicated PostgreSQL database** (`kb_<slug>`) and a
**dedicated MCP server** on its own loopback port (`http://127.0.0.1:85xx/mcp`).
The control database holds only the instance registry.

### The interface has four layers

- **Consult** — Cards (`/cards`), Search (`/search`), and the workspace's Cards
  tab. Read-only. Scoped to the instance selected in the top-menu switcher. Card
  sections are summarised prose with per-claim citations, not graph dumps; each
  section discloses the evidence behind it and is labelled `narrative`,
  `facts only` (model unavailable) or `coverage gap`. Every card has a
  diff-style **History** and a section-anchored **Discussion**, and each card is
  addressable: `/kb/<instance>?tab=wiki&page=<card>&section=<section>`.

  Both side panes collapse — the section menu to an icon rail or away entirely
  (`Full` / `Compact menu` / `Focus`, remembered per browser), the card list to
  a `Show cards` toggle that becomes a selector below 1200px — so the card keeps
  the design system's 65–75 character measure. Measured: no horizontal overflow
  from 360px to 1920px, 14px minimum font.
- **Manage** — Registry, Candidate review, and the Suggestion queue, inside the
  instance workspace (`/kb/:id?tab=…`). Curating changes knowledge and is audited.
  A document's source text can be corrected there: the edit becomes a new
  version with a diff. Validated documents return to `validated` for
  re-ingestion; rejected or failed ones re-open as `candidate`, back in the
  review queue.
- **Configure** — Reference sites, Ontology, Card templates, and Settings inside
  the workspace. Everything here is editable in place: a site's name, URL, scope,
  schedule and Cloudflare Access credentials; the instance's name and description;
  the ontology and templates. Changes are versioned and can mark cards stale.

  Card templates are edited under **compliance control**: every section is
  validated against the ontology (unknown fields and duplicate keys are refused),
  weak sections are flagged (missing guidance, nothing to ground them, near-duplicate
  names), and an edit that would change existing cards must be acknowledged — which
  marks those cards stale rather than letting the change pass silently.

  **Refresh discovery** crawls a site (depth 0–2, `robots.txt` respected,
  sitemaps read) and stores each candidate with its real text and metadata —
  title, description, content type, publication date, language — hashing that
  text, so a changed page becomes a new version while an unchanged one is a
  duplicate. Scanned PDFs are OCR'd. A protected site is reported as blocked
  rather than silently returning nothing.

  Documents are collected as **leaves**: found however the page references them
  (`<a>`, `<iframe>`, `<object>`, `<embed>`, `link rel=alternate`, query-string or
  extensionless download links) and at any page depth, so a PDF three pages in is
  still found. Documents on the site's own subdomains are collected
  automatically; other hosts (a CDN or data portal) go in the site's
  **Document hosts** field, and a document that cannot be collected is reported
  rather than dropped.

  Discovery is a **background job**: the request returns immediately with a run
  id, and the crawl continues after you navigate away. The run is drained in
  chunks that carry their frontier, so a large site is worked through rather than
  restarted, and the run log shows status, chunks and remaining URLs live.
  Crawling is paced: a minimum interval between requests (seeded from `robots.txt`
  `Crawl-delay`), slower on HTTP 429/503.

  Sites set to **recurring** are refreshed automatically by an in-process
  scheduler; a per-site PostgreSQL advisory lock keeps concurrent workers from
  duplicating a crawl. Disable with `KB_DISCOVERY_SCHEDULER=off`.

  Every discovery run is logged with an outcome — `ok`, `empty`, `blocked` or
  `error` — and its full report, so "nothing appeared" can be told apart from
  "the site refused us". Discovery never ingests: what it surfaces enters the
  registry as **candidates** and waits for review.
- **Administer** — `/admin`: users, teams, taxonomy, and system status.

The former single-tenant pipeline screens (websites, scraping, ingestion) have
been removed; declaring a source, discovering candidates and ingesting now happen
inside a knowledge base. Their old URLs redirect to `/kb`. See
[the UI architecture review](docs/ui-information-architecture-review.md) for the
findings behind this split, the full route contract, and what backend surface
remains.

### Host prerequisites (once)

```bash
# The application role provisions databases on instance creation.
psql -U parcimonie -d metamorph -c 'ALTER ROLE metamorph CREATEDB;'
# Every new database inherits pgvector from template1.
psql -U parcimonie -d template1 -c 'CREATE EXTENSION IF NOT EXISTS vector;'
```

The per-instance MCP servers are templated systemd units reconciled by
`scripts/sync_kb_mcp.sh` through `metamorph-kb-mcp-sync.path`. The backend only
writes `instances/<slug>.env` (port and database name — never credentials); the
path unit starts or stops `metamorph-kb-mcp@<slug>.service`.

## What This Is

Humanitarian organisations produce and consume enormous volumes of documents — policy frameworks, field assessments, evaluation reports, situation reports, funding agreements, SOPs. This knowledge exists, but it is buried, siloed, and inaccessible at the moment it is most needed: when a proposal deadline is approaching, when a new staff member needs to understand a context, when a programme team needs to know what the evidence says about a specific intervention.

This project defines the architecture of a system that changes that. It transforms a passive document library into a living, queryable knowledge base — and connects that knowledge base directly to the generation of high-quality project proposals.

---

## How It Works

The pipeline has three stages.

**Ingestion & Extraction.** Documents are parsed into structured knowledge using Docling (standard documents) and MinerU (complex layouts). Each document is decomposed into semantic triplets — Subject → Predicate → Object — and stored in a Labeled Property Graph. The graph covers eight domains: geographic and administrative context, crisis and conflict dynamics, population and demographics, operational programming, policy and legal frameworks, finance and funding, human resources and stakeholders, and knowledge assets.

**Knowledge Reconciliation.** As new documents arrive, the graph detects what has changed, what confirms existing knowledge, and what contradicts it. Contradictions are surfaced explicitly rather than silently overwritten. A delta alerting system notifies human curators when new data affects existing knowledge assets.

**Human-Curated Knowledge Cards.** The primary output of the system is a wiki showing key knowledge entitities and organised through six structured Knowledge Cards Templates — the single curated layer between the graph and any downstream use. The graph assists curation by pre-populating drafts; human judgment provides interpretation, synthesis, and sign-off.

---

## The Resulting Knowledge Cards

Six card types templates, each scoped to a specific intelligence and agentic interaction needs:

| Card | Answers |
|---|---|
| **KC-1 Donor Intelligence** | For each donor: Who is this funder, how do they think, what does the current instrument require |
| **KC-2 Field Context** | For each field context: What is the situation, who is affected, what are the needs and risks |
| **KC-3 Outcome Evidence** | For each outcome: What interventions work, at what cost, measured how, implemented how |
| **KC-4 Partner Capacity** | For each partner: Can this partner deliver, at this scale, with acceptable risk |
| **KC-5 Institutional Track Record** | For each operation: Why UNHCR — credibility, past performance, relationship capital |
| **KC-6 Crisis Political Economy** | For each crisis: Why this crisis, why now, what is the strategic framing |

Each card carries a validity period. Expired cards revert to draft automatically. Proposals cannot be generated against an expired or unapproved card.

---

## Building for Agentic system

For instance, when a proposal needs to be drafted, an agentic system assembles the relevant cards, scores candidate interventions against the field context, constructs a cost-justified budget from historical expenditure data, and generates a structured draft. Every claim in the output is traceable to a specific source node in the graph.

Cards are read in a defined order: field context first to establish the situation, outcome evidence to select and justify interventions, partner and track record to ground the implementation case, and the donor card last — because the donor card sets the tone, language, and framing for the entire document.

---


## Design Principles

**Human judgment is not optional.** The system assists curators — it drafts, alerts, and flags. It does not replace the judgment required to interpret a political context, assess a partner relationship, or decide whether evidence from one setting transfers to another.

**Every claim is traceable.** No figure enters a proposal without a source node. The graph stores provenance for every piece of knowledge: the document it came from, the date it was extracted, the curator who approved it.

**Expiry is a feature.** Knowledge cards have validity periods. A six-month-old field context card is not the same as a current one. The system makes staleness explicit and enforces re-curation before cards can be used.

**Honesty over presentation.** Cards are designed to surface difficulties — partner compliance issues, evidence gaps, contested findings, scenario deterioration — not to produce polished narrative that obscures operational realities. Proposals that hide problems lose donor trust. Proposals that acknowledge them and explain mitigations build it.


---

## Engineering notes (current)

**Schema changes go through the migration runner**, not `create_all`:

```bash
python -m app.db.migrate list        # what exists
python -m app.db.migrate status      # current version per database
python -m app.db.migrate upgrade     # apply (control + every instance)
```

It is idempotent, adopts a `create_all`-built database as its baseline, records
what ran in `schema_migrations`, refuses a migration whose file changed after it
shipped, and fails with a clear message (rather than hanging) if another process
holds the lock.

**Errors are `application/problem+json`** with a stable `code` and a
`request_id`; see `app/core/errors.py`.

**Authentication is two credentials, one dependency**: the service key
(`X-API-Key`) and a signed session cookie (`POST /api/v1/auth/session`). Roles
and permissions are in `app/core/authz.py`, which is the specification; the
tests assert every cell of it. See
[ADR-0001](docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md).

**Extraction is part of ingestion.** A validated document is chunked, embedded,
and extracted into ontology-bound facts; unknown labels become
`KBUnmappedSignal` rows for the refinement loop rather than invented graph
nodes. `KB_EXTRACTION_MODE=rules` (default) needs no model server.

**Search is hybrid** — lexical and semantic, fused by reciprocal rank, with
per-instance weights (`GET/PUT /api/v1/kb/instances/{id}/settings/search`). The
response reports which retriever found each hit and whether the semantic arm was
degraded.

**Verification** (the commands CI runs):

```bash
cd backend && python -m ruff check app tests && python -m pytest tests
cd frontend && npm run typecheck && npm run test:unit && npm run build
cd mcp/kb   && python -m pytest tests
```

The full comparison that produced this work, with every finding traced to a fix,
is in
[the alignment implementation plan](docs/plans/2026-12-09-vibexp-alignment-implementation-plan.md).

---

## Vibe coding

This project follows an approach where  detailed specifications prompts are used to guide the development of the target functional software. It is assumed that the AI codng agent that transform those prompts into code is infinitely faster and more consistent than any human counterpart. 

During the development of the solution, code is retro-engineered to understand the logic of the code and to retroactively improve the prompt accuracy. Different coding models are used in rotation to avoid model lock-in and to enforce robustness of the solution. The system is developed in a test-driven manner, where tests are written before the code. This approach shall enforce maintainability acrosss potential future evolutions of the system.

See [AGENT.md](AGENT.md) and the [prompt](docs/prompt) directory for more details.


