# Implementation backlog

An honest account of what is built, what is deliberately deferred, and what is
known to be weak. The detailed plans with evidence per item live in
[docs/plans/](../plans/).

---

## Built

### Knowledge base (the primary surface)

| Capability | State |
|---|---|
| Instance lifecycle — create, provision, archive, delete | Done. One database and one MCP server per instance |
| Ontology authoring, presets, versioning, unmapped-signal capture | Done. Schema changes are validated before save |
| Default starter ontology for every new knowledge base | Done. 24 classes, 12 relations, SKOS sectors; `core` is the default, `unhcr` remains available |
| Card templates under compliance control | Done. Unknown fields and duplicate keys refused; risky edits must be acknowledged |
| Reference sites, background discovery, chunked and resumable | Done. Paced, `robots.txt` aware, sitemap reading |
| Upload files or a zip as an alternative to a source | Done. Bounded archive expansion; unreadable and skipped files reported by name |
| Upload as a streaming job, with published limits and progress | Done. 1.07 GB verified at 359 MB peak memory |
| Pipeline (ingest → index → suggest) as a job with stage progress | Done. `kb_jobs`; stale jobs marked failed at startup |
| Candidate table: sortable columns, document type, filter by source, select-all | Done |
| Document registry, candidate review, versioning, content correction | Done. Content hash is identity |
| One document, many sources — no duplicate embeddings, full source lineage | Done. `kb_document_sources`; per-source filter uses membership |
| Per-knowledge-base address: `/<slug>/api`, `/<slug>/mcp`, `/<slug>/redoc` | Done. API is a rewrite, MCP a streamed proxy |
| Card sections as their own resources (list, read, replace) | Done |
| Duplicate a knowledge base (structure, not corpus) | Done |
| Disk size per knowledge base | Done. `pg_database_size`, shown in the vignette |
| Design review assistant for ontologies and templates | Done. Mechanical checks always; model commentary optional and labelled |
| Ingestion: parse, chunk, embed, extract | Done. Rules mode needs no model |
| Hybrid retrieval with per-instance weights | Done. Reports which retriever found each hit |
| Suggestion queue, accept / dismiss / revert | Done. Every decision audited |
| Wiki cards: generation, history, comments, approval, staleness | Done |
| Export to a Word brief | Done |
| Evaluation harness (retrieval, card section, extraction) | Done |
| Per-instance LLM usage and cost | Done |
| **Three-tier graph** — `proposed` / `mentioned` / `rejected`, with promotion and reversible rejection | Done. A name seen once is not a claim; a name attested in 50+ documents can carry a card |
| **Type validation at write time** — name shape checked against its assigned type | Done. Rejects dates, quantities, clauses, and people typed as places |
| **Document quality gate** — feeds, listing pages, site chrome, empty scans | Done. Applied at crawl, admission and rebuild, so all three agree |
| **Duplicate detection across upload channels**, keeping the better conversion | Done. Detects reversed RTL and letter-spaced text |
| **Card lifecycle** — delete one, bulk delete, regenerate every card as one job | Done. A deletion is remembered, so the card is not re-proposed |
| **Background job queue** — Redis + Celery, two lanes, in-process fallback | Done. See ADR-0003 |
| **Reranking** — cross-encoder on the top of a hybrid result list | Done. `search.rerank=auto`, per-result provenance |
| **Bounded, retried model extraction** with a stated output budget | Done. A truncated reply is detected and retried at half budget |

### Document → framework mapping

Ported from iomeval, with three properties iomeval does not have. See
[the alignment plan](../plans/2026-12-10-iomeval-alignment-implementation-plan.md).

| Item | State |
|---|---|
| Versioned framework, nested components, crosswalk links | Done |
| Import of iomeval-style vocabularies (SRF, GCM) | Done |
| Document scoring with bands derived by code | Done |
| Passage-level evidence, verified against the text read | Done |
| Budgeted section selection (15k tokens) | Done |
| Coarse-to-fine narrowing over the crosswalk | Done |
| Run diff with band transitions and honest significance | Done |
| Prompt caching with an explicit dialect | Done |
| Deterministic record/replay of model responses | Done |
| Multilingual extraction (English, French, Spanish) | Done |
| Human section-label correction that survives re-ingestion | Done |
| **Mapping screen in the workspace** (Manage → Frameworks) | Done — list/create/import frameworks, components, publish, score documents, run summary, per-component evidence documents |
| **Gold set and per-band accuracy** | **Deferred** — see below |
| **Threshold calibration from the gold set** | **Deferred** — see below |

### Document access

See [ADR-0002](../adr/0002-document-access-cloudflare-and-viewers.md).

| Item | State |
|---|---|
| Cloudflare Access service token, one implementation | Done |
| Deployment-wide credential with per-site override | Done |
| PDF.js viewer URL resolution | Done |
| Block classification (challenge / access / throttled) with a matching remedy | Done |
| Outbound SSRF guard on every hop | Done |
| Per-site crawl posture: `polite` / `standard` / `aggressive` | Done |
| Published-interface mining (feeds, sitemaps, JSON-LD) on `aggressive` | Done |

---

## Deferred, with reasons

### Gold set and per-band accuracy (plan F2.1, F2.2)

**What it is.** ~40 hand-labelled (document, component, band) judgements, a
`"mapping"` capability in the evaluation harness, per-band precision and recall,
and a threshold sweep that lets an operator choose the `RELEVANT` cut from
evidence rather than inheriting 0.66.

**Why deferred.** It needs human labelling time, not engineering. The rest of the
mapping capability does not depend on it.

**What is in place so it can land without a migration.** The threshold is already
read from `KBFramework.settings["relevant_threshold"]`, the bands and their
distributions are computed in one module, and the run diff already reports
transitions — so a calibration report adds a runner and a fixture, not schema.

**Consequence today.** No calibration screen exists, and no accuracy number is
displayed. That is deliberate: a metric computed against no gold set would look
measured while being invented.

### A mapping screen

Built: the **Frameworks** tab in a knowledge base's workspace (Manage group)
exposes the whole capability — list/create/import versioned frameworks, add
nested components, publish a version, select ingested documents and run a
scoring pass, read the run summary (band distribution, unverified quotes,
per-document top components) and open the documents scored for one component
with their quoted passage and verification status. The same capability remains
reachable through the HTTP routes and the four MCP tools.

### Bulk re-score on a rubric change

An operator can create a run over any document set. Automating "re-score
everything after a rubric change" belongs with calibration, which is what would
say whether the change helped.

---

## Known gaps

### Tracked environment templates

`.env.production` and `.env.staging` are committed and carry keys named
`SECRET_KEY`, `POSTGRES_PASSWORD`, `MCP_API_KEY` and `S3_SECRET_KEY`. Their values
are placeholders, not live credentials — verified — but tracked env files are the
wrong shape, and a placeholder that someone later fills in becomes a leaked
secret. They should be reduced to `.env.example`-style templates.

### Bot challenges cannot be solved — by design

A site behind Cloudflare bot management answers `403` with
`cf-mitigated: challenge`. The `aggressive` profile improves the *request* a great
deal — coherent browser headers, HTTP/2, a referer chain, a retry with a fresh
session, and the site's own feeds and structured data mined first — but it does
not defeat the challenge, and there is deliberately no code path that could.

Not implemented, on purpose, with the reasons in `services/kb/fetch_policy.py`:
CAPTCHA solving services, proxy/IP rotation to escape a block, headless-browser
challenge solving, and user-agent cycling. A test asserts those strings never
appear in the crawl implementation, so adding one is a visible, argued change
rather than a quiet import.

What works instead: a Cloudflare Access service token (if the publisher issues
one), an official API or bulk download, or an agreement with the publisher. Those
are the only honest routes past a deliberate block.

### Cloudflare Access is unproven against a live policy

The service-token path is covered by unit tests, header parity between both
crawlers, and an end-to-end run against a simulated Access application (403
without the headers, 200 with them, with a negative control). It has **not** been
exercised against a real Access application, because this deployment has no such
credential configured. Treat the first real configuration as the proof.

### The queue boundary is verified by hand, not by a test

Uploading a file goes API → staging directory → worker container. It works, and it
was checked by uploading a file and confirming from the *worker's* log that it
imported the document. That check is manual. An integration test that starts a
worker and asserts the import happened in a different process is open work, and it
is the one place in the job design where a mount mismatch would fail silently
until someone uploaded something.

### Stale-job recovery depends on a restart

A worker killed by `SIGKILL` leaves its job `running`, because the broker's
visibility timeout is 12 hours (long enough that a legitimate regenerate-all is
never re-delivered mid-run). `interrupt_stale` clears it at the next API startup.
A periodic reaper — mark any job `running` past a threshold whose worker no longer
holds it — would remove the dependency on a restart. Not done, because getting it
wrong means double-running a long job.

### One corpus has no extraction backfill

1,848 documents are ingested; the facts in the graph come from the deterministic
passes and the vocabulary scan. The model-assisted extractor (`llm` mode) has been
measured but not run over the corpus: ~60 seconds per document, ~30 hours serial,
and it must be serial because concurrent requests OOM the model server. The pilot
is `scripts/llm_extraction_pilot.py`; the decision to spend the 30 hours is open.

### Legacy surfaces (retired)

The single-tenant surfaces — `websites`, `scraping`, `ingestion`, legacy cards,
legacy graph, vector store, analytics, alerts, agentic content, sources, trust,
curation, legacy templates/blocks, and the legacy users/teams/topics admin
screens — have been removed from the backend, frontend, settings catalogue and
`mcp/wiki`. Migration `0027_drop_legacy_tables` drops the empty legacy tables
from the control database.

### Ontology translation

Extraction recognises English, French and Spanish *syntax*, but the ontology's
type and relation labels are English. A French definition types its subject
against an English type name; it does not produce French labels. Translating the
ontology is its own change with its own review.

### Evaluation coverage

The harness measures retrieval, card sections and extraction. It does not yet
measure mapping — see the gold set above.

---

## Where the evidence lives

Every item above is traced to a commit and a test in the plans under
[docs/plans/](../plans/). The three that produced most of the current system:

- [VibeXP alignment](../plans/2026-12-09-vibexp-alignment-implementation-plan.md) — substrate and tenancy
- [Evidence Lab alignment](../plans/2026-12-09-evidencelab-alignment-implementation-plan.md) — evaluation, citation verification, retrieval
- [iomeval alignment](../plans/2026-12-10-iomeval-alignment-implementation-plan.md) — framework mapping

Verification commands and current test counts are in the
[top-level README](../../README.md#verification).
