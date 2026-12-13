# Metamorph — Knowledge Base Factory for Agents and Humans Alike

A document-to-knowledge intelligence system for any organisation with a document
corpus and a decision to make from it.

![System blueprint](docs/blueprint.png)

Metamorph turns a passive document library into a curated, queryable knowledge
base, and exposes it to both people and agents. It ingests the documents an
organisation already has, extracts ontology-bound facts into a knowledge graph,
classifies each document against strategic frameworks, and lets curators turn
that into knowledge cards with per-claim citations.

> **Developed in a humanitarian context; not limited to one.**
>
> Metamorph was built for and with humanitarian organisations, and that is where
> its defaults were tested: the demo corpus, the worked examples and the vocabulary
> in the starter ontology all come from that setting.
>
> Nothing in the system depends on it. The code has no humanitarian branch: the
> extraction and narrative prompts name no domain, and the schema has no
> humanitarian-only column or entity type. A knowledge base is defined by **the
> ontology you give it and the framework you score against** — both yours to
> author, and the starter vocabulary is deliberately general (agents, places,
> activities, documents, policy, indicators, context).
>
> Two things still lean humanitarian, and they are content rather than
> architecture: the starter ontology's **sector list** (water, health, education,
> protection…, aligned to the IATI vocabulary) and the **demo corpus**. Both are
> editable or replaceable, and a domain that does not fit them should change them
> rather than work around them.
>
> The same pipeline serves a research institute tracking its publications, a
> law firm mapping case law to practice areas, a consultancy curating its bid
> evidence, a public body answering parliamentary questions, or a company
> organising its technical documentation. What changes is the ontology, the card
> templates and the framework; what stays is the method: ingest, extract against a
> closed vocabulary, score against a framework, curate with provenance.
>
> Where a default is humanitarian, it is a **default, not a constraint** — say so
> if you find one that is not configurable, because that is a bug rather than a
> design decision.

---

## What it does

**Ingest.** Declare a reference site and Metamorph crawls it (respecting
`robots.txt`, reading sitemaps, pacing requests) — or upload the files you
already hold, singly or as a zip. Either way the text is extracted from HTML, PDF,
Office and structured data (XML, spreadsheets, CSV, feeds — one section per
record, so a 124-record IATI activity file stays 124 records), OCR included for
scans, and each candidate is recorded with its real metadata and a content hash,
so a changed page becomes a new version while an unchanged one is a duplicate.

**Extract.** Each ingested document is chunked, embedded, and decomposed into
ontology-bound facts. Extraction uses a closed vocabulary: a label the ontology
does not know becomes an *unmapped signal* for a curator to review, never an
invented graph node. Deterministic rules run by default, so the pipeline needs no
model server; a model is an enhancement, not a dependency.

The graph has three tiers, and the difference is the point. A **proposed** node
is an assertion the extractor made, or a name wide enough attestation has
promoted from the tier below. A **mentioned** node is a known name found in the
text by a vocabulary scan — searchable, useful for coverage, and explicitly not
something a card can be built on, because a document naming Afghanistan has not
claimed anything about it. A **rejected** node is a name that cannot be a thing
of its assigned type; it stays in the table, with its provenance and a reason, so
the judgement is auditable and reversible. Three passes keep the first tier
honest: every name is checked against the shape its type actually takes, the
deterministic passes read structure, and a vocabulary scan runs over the prose
that has none.

Relationships are the part that is deliberately thin. A rule that looks for "X
<verb> Y" cannot tell a statement from a sentence fragment — on 1,851 documents it
produced 139 edges of which about four were true ("Due to the increase comparedTo
Class I systems"). That pass ships off. Edges come from the model-assisted pass
(`KB_EXTRACTION_MODE=llm`) or from structured input, and a graph with a hundred
true edges is worth more than one with ten thousand plausible ones.

**Classify.** Documents are scored against a **strategic framework** — a versioned
vocabulary such as the GCM objectives or the IOM Strategic Results Framework. Every
score carries a relevance band and, above a threshold, the passage it rests on,
verified against the text the model actually read. This answers the question
Metamorph was previously unable to: *which of our documents are evidence for
objective X, and how strongly?*

**Curate.** The curated layer is a wiki of knowledge cards built from six
templates (donor intelligence, field context, outcome evidence, partner capacity,
institutional track record, crisis political economy). Cards are prose with
per-claim citations, a diff-style history and section-anchored discussion.

The graph proposes; a person approves. That is a real gate, not a slogan: the
graph is built for recall, so a node can be wrong, while a card is published to a
reader. A card is only proposed when the entity's name fits its assigned type, it
carries facts from more than one document, and it satisfies its template's own
contract (an outcome-evidence card needs an intervention category, not any node
typed as one). Creating a card is never automatic — only updates to a card that
already exists are. Cards can be deleted singly or as a set, and every card can be
rewritten in one job after the corpus or the ontology changes; a deletion is
remembered, so the engine does not propose the same card again.

**Scale.** Long work runs as a job, and jobs run where capacity is. The job row
in PostgreSQL is the progress record; the executor is either a thread in the web
process or a worker container over Redis. Model work gets its own queue with a
concurrency of one — six concurrent model requests are enough to kill a vLLM
server on a shared-memory host, and a dead model server does not fail one request,
it silently turns every card in flight into a list of facts. Ingestion gets a
second queue so uploads do not wait behind a card regeneration. Everything
degrades: if Redis is unreachable, submission falls back to the in-process
executor and records why.

**Serve.** Every knowledge base is also an MCP server. An agent connected to one
instance can search, read cards, traverse the graph — and ask which documents are
evidence for a framework component — without write access of any kind.

---

## Quick start

```bash
./start_c.sh              # build and start
./start_c.sh --skip-build # reuse existing images
./start_c.sh --logs       # follow logs after the health checks pass
./start_c.sh --help
```

That starts the stack: the backend image (which builds the React bundle and
serves it from FastAPI), Redis, and two Celery workers — and reads PostgreSQL and
the model endpoints from the host.

The three queue services are optional. Set `KB_JOB_BACKEND=thread` in `.env` and
jobs run in the backend process, needing no broker; that is also the default in
`.env.example`. They are in the compose file and in `deploy/` because the
reference deployment runs them, and because model work needs a lane of its own:
six concurrent model requests are enough to OOM the reasoning server on a
shared-memory host.

| Surface | URL |
|---|---|
| API + SPA | http://127.0.0.1:8000 |
| Health | http://127.0.0.1:8000/health |
| Runtime config | http://127.0.0.1:8000/config.js |
| OpenAPI docs | http://127.0.0.1:8000/docs |

**Prerequisites:** a compose runtime (Podman or Docker with `compose`), a
PostgreSQL with `pgvector`, and — for narrative generation and mapping — an
OpenAI-compatible model endpoint. Without a model, extraction still runs in rules
mode and every screen says so rather than failing.

**Required environment** (see `.env.example`): `DATABASE_URL`, `MCP_API_KEY`,
`SECRET_KEY`, and optionally `LLM_BASE_URL`, `EMBED_BASE_URL`,
`RERANK_BASE_URL`.

### The starting vocabulary

A new knowledge base is created with an **ontology preset**, and the default is a
general-purpose starter rather than a domain taxonomy:

- **`core`** (default) — 24 classes: agents, places, activities, information
  resources, policy, indicators and context, with twelve typed relationships and
  a card template for each card-worthy type. Small enough to read, broad enough
  to extract.
- **`unhcr`** — the 83-class UNHCR Knowledge Ontology and its six authored card
  templates. Still selectable through the API and used by the demo, but no longer
  offered in the creation screen: a new knowledge base starts from the general
  vocabulary unless someone asks otherwise.

An empty ontology is deliberately not offered: extraction can map nothing without
declared types, so "empty" is a broken start rather than a neutral one. The
vocabulary is editable in the ontology workspace, and a preset can be re-applied
or swapped later. See [docs/ontology/README.md](docs/ontology/README.md) for the
design rules the starter follows.

**Host prerequisites, once** — a knowledge base owns its own database, so the
application role must be allowed to create them:

```bash
psql -U parcimonie -d metamorph -c 'ALTER ROLE metamorph CREATEDB;'
psql -U parcimonie -d template1 -c 'CREATE EXTENSION IF NOT EXISTS vector;'
```

Note the stack is deliberately small: **there is no Neo4j, Redis, Celery, MinIO,
Wiki.js or nginx** in the default compose file. The knowledge graph is
PostgreSQL, the vector index is pgvector, and the SPA is served by the API. Those
components appear only in `docker-compose.open-source.yml`, which offers external
backends as an alternative profile.

---

## The knowledge base builder

The application's primary journey is reached at `/kb`. Each knowledge base is a
**dedicated PostgreSQL database** (`kb_<slug>`) plus a **dedicated MCP server** on
its own loopback port (`http://127.0.0.1:85xx/mcp`). The control database holds
only the instance registry, so one instance's data cannot be read through
another's connection.

### One address per knowledge base

Each knowledge base has a single prefix on the application port, so a link can be
handed to a person or an agent without a port number:

```
/<slug>/api/v1/...      the instance-scoped API
/<slug>/mcp             its MCP server
/<slug>/redoc           ReDoc for that API
```

The API prefix is a rewrite to the instance route inside the same process — one
auth check, no second surface to keep in step. MCP is proxied to the instance's own
server, streamed so server-sent events survive. The vignette on `/kb` links to the
ReDoc page for that knowledge base.

### The interface has four layers

- **Consult** — Cards (`/cards`), Search (`/search`), and the workspace's Cards
  tab. Read-only. Scoped to the instance in the top-menu switcher. Card sections
  are summarised prose with per-claim citations, not graph dumps; each section
  discloses its evidence and is labelled `narrative`, `facts only` (model
  unavailable) or `coverage gap`. Every card has a diff-style **History** and a
  section-anchored **Discussion**, and is addressable:
  `/kb/<instance>?tab=wiki&page=<card>&section=<section>`.

  Both side panes collapse — the section menu to an icon rail or away entirely
  (`Full` / `Compact menu` / `Focus`, remembered per browser), the card list to a
  `Show cards` toggle that becomes a selector below 1200px — so the card keeps
  the design system's 65–75 character measure. Measured: no horizontal overflow
  from 360px to 1920px, 14px minimum font.

- **Manage** — Registry, Candidate review, and the Suggestion queue
  (`/kb/:id?tab=…`). Curating changes knowledge and is audited. The candidate
  table sorts by title, type, status, publication or discovery date, shows a
  short document-type label, and filters by **source** as well as by status, so
  "what did this source give us?" is one selection. A document's
  source text can be corrected: the edit becomes a new version with a diff.
  Validated documents return to `validated` for re-ingestion; rejected or failed
  ones re-open as `candidate`, back in the review queue.

- **Configure** — Reference sites, Ontology, Card templates, Frameworks and
  Settings inside the workspace. Everything is editable in place. Card templates
  are edited under **compliance control**: every section is validated against the
  ontology, weak sections are flagged, and an edit that would change existing
  cards must be acknowledged — which marks those cards stale.

- **Administer** — `/admin`: users, teams, taxonomy, and system status.

The former single-tenant pipeline screens (websites, scraping, ingestion) have
been removed; declaring a source, discovering candidates and ingesting now happen
inside a knowledge base. Their old URLs redirect to `/kb`. See
[the UI architecture review](docs/ui-information-architecture-review.md) for the
findings behind this split and the full route contract.

### Discovery

**Refresh discovery** crawls a site (depth 0–2, `robots.txt` respected, sitemaps
read) and stores each candidate with its real text, title, description, type,
publication date and language, hashing the text. Documents are collected as
**leaves**: found however the page references them (`<a>`, `<iframe>`,
`<object>`, `<embed>`, `link rel=alternate`, query-string or extensionless
download links) and at any page depth, so a PDF three pages in is still found.

Discovery is a **background job** drained in chunks that carry their frontier, so
a large site is worked through rather than restarted. Crawling is paced: a minimum
interval seeded from `robots.txt` `Crawl-delay`, slower on HTTP 429/503. Sites set
to **recurring** are refreshed by an in-process scheduler, with a per-site
PostgreSQL advisory lock so concurrent workers cannot duplicate a crawl.

Every run is logged with an outcome — `ok`, `empty`, `blocked` or `error` — and its
full report. Discovery never ingests: what it surfaces enters the registry as
**candidates** and waits for review.

Duplicates are detected by **content hash**, so the same PDF found by two sites is
one document — one set of chunks, one set of embeddings, one extraction — with
both sources recorded against it. Filtering by source uses that membership, so a
document found twice appears under both rather than the second source looking as
though its crawl found nothing.

### Or upload the files instead

Registering a source assumes the documents live somewhere a crawler can reach.
When a curator already holds them — a download bundle, a partner's zip of
evaluations, one report someone emailed — **upload** is the alternative, not a
workaround.

An upload creates an *upload source* (URL `upload:<name>`), so its documents carry
a real `site_id`: they appear beside crawled ones in the same candidate table,
filter by the same source selector, and are reviewed by the same rules. A zip is
expanded on the server; macOS junk and unsupported files are skipped and
**reported by name**, because a curator who uploaded forty files and got
thirty-six has no way to know which four are missing. Archives are bounded in
member count and expanded size, and nothing is extracted to disk.

`POST …/documents/upload` takes `files` (multipart), plus optional `source_name`
or `source_id` to add to an existing batch. It returns a **job id**: files are
streamed to disk and the extraction runs in the background, because a large archive
takes minutes to transfer and longer to expand. The screen shows two kinds of
progress — bytes sent, then the server's stage — and the configured ceilings are
published so an oversized upload is refused before it is transferred.

### Reaching protected sources

Two problems share one implementation
([ADR-0002](docs/adr/0002-document-access-cloudflare-and-viewers.md)):

- **Cloudflare Access.** A service token is presented as
  `CF-Access-Client-Id` / `CF-Access-Client-Secret` on every request — the pair is
  the credential, with no token exchange. A site's own credential wins; the
  deployment's (`cfAccessClientId` / `cfAccessClientSecret` in the environment, the
  same names proposal-drafter uses) is the fallback, so a deployment can be
  configured once.
- **PDF.js viewer URLs.** `…/viewer.html?file=/a.pdf` is a shell, not a document.
  The `file` parameter is resolved before fetching, so a crawl collects the report
  rather than the viewer's toolbar.

A refusal is **classified**, and the remedy follows from the classification:
`challenge` (bot management — a browser, not a credential), `access` (a service
token), `throttled` (slow down). Telling an operator to configure credentials for
a bot challenge sends them to fix the wrong thing, so the report names which one
it was.

Each site also carries a **crawl profile**, because how hard to try is a property
of the site's terms, not of the deployment:

| Profile | What it does |
|---|---|
| `polite` (default) | Identifies itself as a bot, low concurrency, `robots.txt` respected |
| `standard` | Coherent browser headers and a session cookie for the run |
| `aggressive` | Adds HTTP/2, a referer chain, one retry on a transient 403, and mines **feeds, sitemaps and JSON-LD first** — asking the way the site advertises rather than fighting the front door |

What no profile does is defeat a block. There is no CAPTCHA solving, no proxy or
IP rotation, and no user-agent cycling — a test asserts those strings never enter
the crawl implementation. When even `aggressive` is refused, the run says so and
names the routes that work: a service token, an official API, or an arrangement
with the publisher.

---

## What this is for

Every organisation with a serious document corpus runs into the same wall. Policy
frameworks, programme assessments, evaluation reports, legal opinions, technical
manuals, funding agreements, SOPs — the material is voluminous, and it is buried,
siloed, and inaccessible at the moment it matters most: when a proposal deadline
approaches, when a new staff member needs the context, when a team needs to know
what the evidence says before committing to a course of action.

This project changes that. It turns a passive document library into a living,
queryable knowledge base — and connects that knowledge base to the generation of
higher-quality project proposals.

The worked examples in this README are humanitarian, and the demo corpus is a real
humanitarian library, because that is the setting the project was built in and
tested against. Everything below describes the *method*; substitute your own
ontology, card templates and framework and it applies just as well to a research
institute tracking its publications, a law firm mapping case law to practice
areas, a consultancy curating its bid evidence, or a public body answering
parliamentary questions.

### The pipeline, in three stages

**Ingestion & extraction.** Documents are parsed into structured knowledge and
decomposed into semantic triplets — Subject → Predicate → Object — stored in a
labelled property graph covering eight domains: geographic and administrative
context, crisis and conflict dynamics, population and demographics, operational
programming, policy and legal frameworks, finance and funding, human resources and
stakeholders, and knowledge assets.

**Knowledge reconciliation.** As documents arrive, the graph detects what changed,
what confirms existing knowledge, and what contradicts it. Contradictions are
surfaced rather than silently overwritten, and delta alerts tell curators when new
data affects an existing card.

**Human-curated knowledge cards.** The primary output is a wiki of knowledge
entities organised through card templates — the single curated layer between the
graph and any downstream use. The graph pre-populates drafts; human judgement
provides interpretation, synthesis and sign-off.

### The six card types in the worked example

Card templates are authored, not fixed: a preset supplies a starting set, and a
knowledge base may add, edit or drop templates. The humanitarian preset used
throughout this README supplies six.

| Card | Answers |
|---|---|
| **KC-1 Donor Intelligence** | For each donor: who is this funder, how do they think, what does the current instrument require |
| **KC-2 Field Context** | For each context: what is the situation, who is affected, what are the needs and risks |
| **KC-3 Outcome Evidence** | For each outcome: what interventions work, at what cost, measured how, implemented how |
| **KC-4 Partner Capacity** | For each partner: can they deliver, at this scale, with acceptable risk |
| **KC-5 Institutional Track Record** | For each operation: why UNHCR — credibility, past performance, relationship capital |
| **KC-6 Crisis Political Economy** | For each crisis: why this crisis, why now, what is the strategic framing |

Each card carries a validity period. Expired cards revert to draft automatically,
and a proposal cannot be generated against an expired or unapproved card.

Cards are read in a defined order: field context first to establish the situation,
outcome evidence to select and justify interventions, partner and track record to
ground the implementation case, and the donor card last — because the donor card
sets the tone, language and framing for the whole document.

---

## Design principles

**Human judgement is not optional.** The system drafts, alerts and flags. It does
not replace the judgement required to interpret a political context, assess a
partner relationship, or decide whether evidence from one setting transfers to
another.

**Every claim is traceable.** No figure enters a proposal without a source. The
graph stores provenance for every piece of knowledge: the document it came from,
when it was extracted, who approved it. A mapping score carries the passage it
rests on, checked against the text the model actually read.

**Expiry is a feature.** A six-month-old field-context card is not the same as a
current one. The system makes staleness explicit and enforces re-curation.

**Honesty over presentation.** Cards surface difficulties — compliance issues,
evidence gaps, contested findings, deteriorating scenarios — rather than producing
polished narrative that obscures operational reality. Proposals that hide problems
lose donor trust; proposals that name them and explain mitigations build it.

**A failure is reported as a failure.** A model that is unreachable, a reply that
does not parse, a site that refuses us — each is recorded with its reason. None of
them becomes a zero, an empty list, or a silently missing document, because all
three read as *"there is nothing here"* and would be wrong.

---

## Engineering notes

**Schema changes go through the migration runner**, not `create_all`:

```bash
python -m app.db.migrate list        # what exists
python -m app.db.migrate status      # current version per database
python -m app.db.migrate upgrade     # apply (control + every instance)
```

It is idempotent, adopts a `create_all`-built database as its baseline, records
what ran in `schema_migrations`, refuses a migration whose file changed after it
shipped, and fails with a clear message (rather than hanging) if another process
holds the lock. The lock is transaction-scoped and keyed per database, so a stuck
crawl in one knowledge base cannot stall another's boot.

**Errors are `application/problem+json`** with a stable `code` and a `request_id`;
see `app/core/errors.py`.

**Authentication is two credentials, one dependency**: the service key
(`X-API-Key`) and a signed session cookie (`POST /api/v1/auth/session`). Roles and
permissions live in `app/core/authz.py`, which is the specification; the tests
assert every cell of it. See
[ADR-0001](docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md).

**Extraction is part of ingestion.** A validated document is chunked, embedded and
extracted into ontology-bound facts; unknown labels become `KBUnmappedSignal` rows
for the refinement loop. `KB_EXTRACTION_MODE=rules` (default) needs no model
server.

**Search is hybrid** — lexical and semantic, fused by reciprocal rank, with
per-instance weights (`GET/PUT …/settings/search`). The response reports which
retriever found each hit and whether the semantic arm was degraded.

**Every model call goes through one seam** (`services/kb/llm.py`), so usage and
cost are recorded per instance, the model is chosen per instance, and tests can
record and replay real responses (`KB_LLM_REPLAY_DIR`) instead of stubbing them.

**Extraction reads French and Spanish too**, not only English: one shared prompt
rule governs every model call that reads a document, and French/Spanish definition
forms are recognised by the deterministic pass. A document in a language outside
`KB_EXTRACTION_LANGUAGES` is flagged rather than silently yielding nothing.

### Verification

These are the commands CI runs on every push:

```bash
cd backend && python -m ruff check app tests \
  && python -m pytest tests/unit tests/integration
cd frontend && npm run typecheck && npm run test:unit && npm run build
cd mcp && pip install -r kb/requirements.txt pytest pytest-asyncio \
  && python -m pytest kb/tests wiki/tests
```

The backend suite provisions its own schema when `DATABASE_URL` points at
PostgreSQL, so a fresh database works without a manual migration step first.
`KB_DOCS_DIR` must point at the repository's `docs/` when the backend runs outside
the image — the ontology and card templates are authored artefacts, and several
tests read them.

Current state: **1,068 backend tests pass** (unit and integration, against a
PostgreSQL test database), **16 KB MCP contract tests** and **32 wiki MCP contract
tests**. The MCP suites must run from the repository root layout — they resolve
`registry/sources.yaml` by walking up from their own module — and they need the
MCP SDK, which is why CI installs `mcp/kb/requirements.txt` before running them.

Without a `DATABASE_URL` the backend suite still runs, but the tests that touch the
legacy ingestion pipeline fail to connect rather than skip; set one when you want
the number above.

### Documentation

- [Documentation index](docs/guide/README.md) — getting started, architecture,
  pipeline, database, curation, API, security, operations
- [Architecture Decision Records](docs/adr/) — tenancy and MCP topology;
  document access, Cloudflare and viewers
- [Alignment plans](docs/plans/) — what was compared against VibeXP, Evidence Lab
  and iomeval, and what landed from each
- [Ontology reference](docs/ontology/README.md) — the UNHCR Knowledge Ontology
- [Overview page](docs/index.html) — a single-page introduction, suitable for sharing

---

## Vibe coding

This project follows an approach where detailed specification prompts guide the
development of the target software. It assumes the AI coding agent that transforms
those prompts into code is dramatically faster and more consistent than its human
counterpart.

During development, code is retro-engineered to understand its logic and to
retroactively improve prompt accuracy. Different coding models are used in
rotation to avoid model lock-in and to enforce robustness. The system is developed
test-first, which is what keeps it maintainable across future evolutions.

See the [prompt directory](docs/prompt) for the specifications.
