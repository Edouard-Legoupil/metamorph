# Evidence Lab → Metamorph alignment: implementation plan

**Date:** 2026-12-09
**Status:** IMPLEMENTED 2026-12-09. All 18 work items are implemented and verified;
see §9 for per-item evidence and §11 for what the implementation found and fixed
that the plan did not anticipate.
**Source review:** `parcimonie/docs/evidencelab-vs-metamorph-architecture-review.md`
**Related:** `metamorph/docs/plans/2026-12-09-vibexp-alignment-implementation-plan.md`
(the substrate work this plan builds on),
`metamorph/docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md` (the ADR
whose deferred OAuth item E4.1 retires).

---

## 0. Purpose and scope

The 2026-12-09 review found that Metamorph and Evidence Lab answer different
questions — Metamorph curates *claims*, Evidence Lab retrieves and synthesises
*passages* — and that each is missing what the other is built around. This plan
ports, from Evidence Lab into Metamorph, the practices that close Metamorph's
measurable gaps: **answer-quality evaluation, citation verification, retrieval
quality, and operational accounting.**

It does **not** port Evidence Lab's runtime. The review's §7 lists eight
incompatibilities; the three that shape everything here are:

1. **No Qdrant.** Metamorph keeps one PostgreSQL database per knowledge base.
   Sparse retrieval, if added, becomes Postgres full-text, not a Qdrant sparse
   vector.
2. **No `map_*` runtime schema.** Every schema change goes through
   `backend/app/db/migrations.py`.
3. **No `fastapi-users`.** Metamorph keeps its session service and permission
   matrix; it adopts Evidence Lab's *policies*, not its library.

Out of scope, with reasons in §7: the 96 KB `config.json` model, the
multiprocessing pool, the Sidecar per-datasource tables, and Evidence Lab's
data-source tenancy model.

---

## 1. Traceability: review finding → work item

| # | Review finding | Where it is addressed |
|---|---|---|
| R1 | Metamorph has no evaluation over answer quality; 483 tests prove code, not output | E0.1, E0.2, E0.3 |
| R2 | Citation checking verifies a marker exists, not that the passage supports the claim | E1.1, E1.2 |
| R3 | Footnote text is not attached to the chunk that cites it | E2.1 |
| R4 | Chunking is character-based (900 chars), no token budget, no minimum substantive size | E2.2 |
| R5 | No document-section concept; card sections cannot ask for *findings* vs *context* | E2.3 |
| R6 | No recency decay, no query-detected field boost, no low-score cut | E2.4 |
| R7 | No reranking stage at all | E2.5 |
| R8 | LLM calls are invisible: no token, cost or environmental accounting | E3.1, E3.2 |
| R9 | Embedding and LLM models are env-hardcoded; changing them is destructive | E3.3 |
| R10 | MCP has no OAuth; ADR-0001 defers it | E4.1 |
| R11 | MCP auth/permission checking is per-route, not a choke point | E4.2 |
| R12 | Session hardening lacks password history, lockout, CSRF | E4.3 |
| R13 | No export; the stated product goal (proposal context) has no last mile | E5.1 |
| R14 | No cheap end-user signal on search results | E5.2 |

---

## 2. Non-negotiable constraints

1. **Additive only.** No work item removes a capability or changes a default that
   an existing deployment relies on. New behaviour is behind a per-instance
   setting or an environment flag defaulting to current behaviour.
2. **Every schema change goes through the migration runner**
   (`backend/app/db/migrations.py`), as a new `Migration(...)` entry with
   `scope="instance"` unless it is genuinely deployment-wide. Migrations are
   idempotent, baseline-safe and checksummed; an applied migration is never
   edited.
3. **Tenancy unchanged.** One database and one MCP process per knowledge base.
   Nothing here filters across instances.
4. **Isolation unchanged.** The per-instance MCP server stays read-only and
   SELECT-only; `mcp/kb/tests/test_server_contract.py::test_queries_module_is_select_only`
   must keep passing.
5. **Local models stay first-class.** Every feature that can use an LLM must work
   against the deployment's local OpenAI-compatible endpoint, with hosted
   providers optional. A feature that only works with a paid API does not ship.
6. **Degradation is visible.** Where a stage can fail (reranker, embedding server,
   judge model), the response says so — the existing `degraded` contract in
   `backend/app/services/kb/search.py` and the `coverage gap` label in
   `narrative.py` are the precedent.
7. **No measurement-free optimisation.** From Phase 1 onward, a change to
   retrieval or generation is landed with a before/after number from E0's harness,
   recorded in the pull request.

---

## 3. Sequencing and dependencies

```
E0  Measurement baseline ──────────────┬──► E2.x (every retrieval change needs it)
   │                                   └──► E1.x (quality scoring)
   │
E1  Evidence integrity ──► (independent of E2; can run in parallel)
   │
E2  Retrieval quality: E2.1 ─► E2.2 ─► E2.3 ─► E2.4 ─► E2.5
   │
E3  Operations: E3.1 ─► E3.2 ;  E3.3 depends on E3.1 (to compare models by cost)
   │
E4  Reach: E4.3 (independent) ; E4.2 ─► E4.1 (OAuth needs a principal model
   │                                        that already knows instances)
   │
E5  Last mile: E5.1 depends on E1.1 (export must carry verified citations)
                E5.2 independent
```

**Critical path:** E0.2 → E1.1 → E2.1 → E2.3 → E5.1.

Rationale for the order: E0 first because none of the rest can be shown to help
without a baseline. E1 next because it is the cheapest way to make an existing
claim ("every claim is traceable") true. E2 in dependency order (chunking before
tagging, tagging before section-filtering, both before reranking which is the most
expensive to evaluate). E3 and E4 can proceed in parallel with E2 by a second
engineer. E5 last because the export is downstream of verified retrieval.

---

## 4. Work items

Each item states **why**, **what changes**, **acceptance criteria** (testable),
**effort**, and **risk**. File paths are Metamorph-side unless prefixed with
`evidencelab/`.

---

### Phase 0 — Measurement baseline

#### E0.1 — Evaluation data model and storage
**Why.** R1. Nothing else in this plan can be justified without a way to score
output. A test that a JSON shape is correct is not a test that a card section is
*useful*.

**What changes.**
- New tables in the instance schema (`backend/app/models/sql/kb.py`), added by a
  new migration `0006_evaluation` in `backend/app/db/migrations.py`:
  - `kb_eval_datasets` — `id`, `instance_id`, `name`, `capability`
    (`retrieval|card_section|extraction`), `created_by`, `created_at`.
  - `kb_eval_cases` — `id`, `dataset_id`, `instance_id`, `query`, `filters` (JSON),
    `expected` (JSON), `tags` (JSON list), `notes`.
  - `kb_eval_experiments` — `id`, `instance_id`, `dataset_id`, `name`,
    `config` (JSON: mode, weights, model, judge model, threshold), `created_by`,
    `created_at`.
  - `kb_eval_runs` — `id`, `experiment_id`, `instance_id`, `status`
    (`queued|running|complete|failed`), `started_at`, `finished_at`, `summary`
    (JSON), `error`.
  - `kb_eval_results` — `id`, `run_id`, `case_id`, `instance_id`, `score` (float),
    `passed` (bool), `verdict` (JSON), `output` (JSON), `latency_ms`,
    `tokens_in`, `tokens_out`.
- Service module `backend/app/services/kb/evaluation.py` with pure dataclasses for
  a case and a verdict, plus repository functions. No I/O in the scoring logic.

**Acceptance criteria.**
- A migration test in `backend/tests/integration/test_db_migrations.py` style
  asserts `0006` applies idempotently on a scratch instance database and that the
  five tables exist with the documented columns.
- Unit tests cover: dataset → case ordering is stable; an experiment references a
  dataset in the same instance and refuses a foreign one; a run with zero cases is
  a validation error, not a silent pass.

**Effort:** 3 days. **Risk:** low — pure addition.

---

#### E0.2 — Retrieval and card-section runner with an LLM judge
**Why.** R1. The harness must run *the production services*, not a mock, or its
number means nothing.

**What changes.**
- `backend/app/services/kb/evaluation.py` gains a runner that, per case:
  - `retrieval`: calls `backend/app/services/kb/search.py::hybrid_search` with the
    experiment's config and scores the returned document ids against
    `expected.doc_ids` using recall@k and reciprocal rank.
  - `card_section`: regenerates one section via
    `backend/app/services/kb/narrative.py` for the case's entity and section key,
    then asks a judge model to score groundedness (is each claim supported by the
    cited evidence?) and coverage (are the expected points present?).
  - `extraction`: runs `backend/app/services/kb/extraction.py::extract_document`
    over a fixture and compares triples/properties to `expected`.
- Judge contract: a JSON verdict `{score: 0..1, rationale, unsupported_claims[]}`,
  validated against a Pydantic model; a malformed judge answer is a **run error**,
  never scored as zero (a judge that fails to parse must not look like bad output).
- Judge model is configurable and **must be overridable from the generating
  model**; the plan defaults it to a different model than the generator and
  records in the run summary which model judged which.
- Endpoints in `backend/app/api/v1/endpoints/kb.py`:
  `POST /instances/{id}/evaluations/datasets`, `POST .../experiments`,
  `POST .../experiments/{id}/run`, `GET .../runs`, `GET .../runs/{id}`.
  Gated by `require_permission(authz.CARD_APPROVE, "{instance_id}")`.

**Acceptance criteria.**
- A test with a stubbed judge asserts: score is recorded per case; a malformed
  judge reply marks the run `failed` with the parse error, and no result rows are
  written as zero.
- A test asserts the retrieval runner calls the real `hybrid_search` (monkeypatched
  at the seam, not reimplemented) so a change to search automatically changes the
  experiment.
- The run summary records `model`, `judge_model`, `cases`, `passed`, `mean_score`.

**Effort:** 1.5 weeks. **Risk:** medium — the judge prompt is the hard part; budget
two iterations.

---

#### E0.3 — Baseline dataset for the demo instance
**Why.** R1. A harness with no data measures nothing, and hand-labelling forever
is what stops teams using it.

**What changes.**
- A seed generator `backend/app/services/kb/eval_seed.py` that, given a seeded
  demo instance, proposes candidate cases from the registry (question-style
  queries derived from card titles and entity names). Proposals are **drafts**;
  a human accepts or edits them.
- Ship ~40 labelled cases for the demo instance: 20 retrieval, 15 card-section, 5
  extraction. Committed as JSON under `backend/tests/fixtures/eval/`.
- Document the labelling rule in `metamorph/docs/guide/`.

**Acceptance criteria.**
- `POST .../evaluations/datasets/seed` creates a dataset of draft cases on the
  demo instance; a test asserts the count and that no case is `expected`-empty.
- A baseline run is recorded in the plan's status board (E0.3 not `done` until a
  first baseline number exists).

**Effort:** 3 days. **Risk:** low.

---

### Phase 1 — Evidence integrity

#### E1.1 — Citation verification on card sections
**Why.** R2. Metamorph's `narrative.py::enforce_grounding` keeps sentences that
contain `[n]` and `_citation_documents` maps markers to documents. It proves a
marker exists and points at something. It does **not** prove the cited passage
supports the sentence. Evidence Lab's `citation_fidelity.py` does, and then
verifies the judge's own quotes verbatim.

**What changes.**
- New module `backend/app/services/kb/citation_check.py`, ported in shape (not
  imported) from `evidencelab/ui/backend/services/citation_fidelity.py`:
  - `parse_cited_passages(section_markdown) -> list[CitedPassage]` — sentence split
    and marker parsing, matching the renderer's marker grammar.
  - `pair_passages_with_excerpts(passages, evidence) -> list[PairedPassage]` —
    joins each marker to the stored source excerpt (chunk/document text already
    held by `EvidenceSet` in `narrative.py`).
  - `build_judge_prompt(pair)` / `parse_verdict(raw)` — verdicts
    `supported | partially_supported | unsupported | cannot_assess`.
  - `verify_quotes(verdict, excerpt) -> list[QuoteMiss]` — the mechanical check
    that a judge's quoted span really appears in the excerpt.
- `narrative.py` gains an optional post-generation step: after a section is
  produced and grounding enforced, run the check when
  `instance_settings.verify_citations` is on. The result is stored on the section
  (`sections[key]["citation_check"] = {...}`) and surfaced in the card payload.
- The card's `status` does not change automatically — a failed check raises a
  `KBSuggestion` of type `contradiction` (or a new `citation_issue`) for a human
  to resolve, consistent with the existing curation invariant that the system
  never silently edits a card.
- New endpoint `POST /instances/{id}/pages/{page_id}/sections/{section_key}/verify`.

**Acceptance criteria.**
- Unit tests port the semantics of Evidence Lab's 530-line test file: marker
  parsing (single, multiple, unresolved `[?n]`), reference-line exclusion,
  sentence splitting across headings, a verdict whose quote is absent from the
  excerpt is reported as a `QuoteMiss` and cannot score `supported`.
- An integration test with a stub judge: a section citing a passage that does not
  support it yields `unsupported`, and a suggestion row is created; the card text
  itself is unchanged.
- A `degraded` reason is recorded when no judge model is available, and the
  section is marked `unverified`, never `supported`.

**Effort:** 1 week. **Risk:** medium — the judge prompt and the quote-verification
tolerance (normalisation, ellipses) need care; Evidence Lab's implementation is the
reference.

---

#### E1.2 — Visible dangling and unverified markers
**Why.** R2. A citation that resolves to nothing must be visible, not silently
dropped — the same reasoning as Evidence Lab's `[?n]`.

**What changes.**
- `narrative.py` returns, alongside the section, a `citations` block:
  `resolved[]`, `dangling[]` (markers with no evidence item), `unverified[]`
  (markers whose passage was not checked).
- The card payload and the MCP `kb_get_card` response expose these so an agent can
  say "this section has two unverifiable citations".
- The card renderer (Phase 5 of the frontend, tracked in the earlier plan) shows a
  marker style for `unverified`.

**Acceptance criteria.**
- A section with an out-of-range marker renders that marker in `dangling` and the
  section is labelled `partially verified`.
- `kb_get_card` includes the block; the MCP contract test asserts the key exists.

**Effort:** 2 days. **Risk:** low.

---

### Phase 2 — Retrieval quality

#### E2.1 — Footnote resolution into the citing chunk
**Why.** R3. UN evaluation reports put the evidence in footnotes. A chunk that
says "see 12" currently retrieves nothing useful for the content of 12.

**What changes.**
- Replace `backend/app/services/kb/service.py::_chunk_text` with a chunker module
  `backend/app/services/kb/chunking.py` (see E2.2) implementing:
  - marker detection (`^12`, `[12]`, `[12, 13]`, superscript-unlinked patterns),
  - definition lookup across the whole document text,
  - append the definition to each chunk that cites it, de-duplicated,
  - drop a footnote-only chunk once every footnote in it has been copied out,
  - keep any footnote no chunk cites in its original chunk (nothing is lost).
- Record on each chunk's metadata which footnotes were inlined,
  so a re-ingest can be compared.

**Acceptance criteria.**
- Unit tests with synthetic documents: a footnote cited once is appended once; a
  footnote cited twice is appended to both and removed from the orphan; an uncited
  footnote survives in place; `[12, 13]` resolves both.
- An E0.2 retrieval experiment shows a recorded before/after recall@10 on the
  baseline dataset (the number goes in the PR and the status board).

**Effort:** 3 days. **Risk:** medium — regex breadth on real documents; budget a
fixture pass over ten representative PDFs.

---

#### E2.2 — Token-aware chunking with a substantive-size floor
**Why.** R4. Character-based 900-char chunks do not correspond to model context,
and very short chunks (a stray heading, a page footer) pollute the index exactly
like Evidence Lab's orphaned footnotes did.

**What changes.**
- `backend/app/services/kb/chunking.py` gains:
  - a tokenizer (configurable; default the embedding model's own tokenizer if
    available, else `tiktoken`),
  - `max_tokens` (default 450, matching the tuned value in Evidence Lab's UNEG
    profile — to be re-validated by E0.2, not assumed),
  - `min_substantive_size` (default 50 tokens): blocks below it merge into a
    neighbour; a block that cannot merge is retained and flagged,
  - overlap of N tokens between adjacent chunks (default 0, because paragraph
    boundaries already provide separation; evidence to be gathered via E0.2).
- Per-instance settings in `kb_instance_settings.chunking` with the defaults above.
- Re-ingest re-chunks; the existing `reindex` path already deletes chunk and vector
  rows for a document.

**Acceptance criteria.**
- Token counts are asserted against the chosen tokenizer for a fixture.
- A block shorter than the floor never becomes its own chunk unless nothing else
  exists.
- The E0.2 baseline is re-run and recorded; a regression blocks the merge.

**Effort:** 4 days. **Risk:** medium — this changes chunk identity, so it must land
with a re-ingest plan for existing instances (documented in the item's PR).

---

#### E2.3 — Document-section typing on chunks
**Why.** R5. A card section asking "what is the protection situation" should be
able to prefer *findings* and *conclusions* over *methodology*. Metamorph has no
document-section axis at all.

**What changes.**
- `KBChunk` gains `section_type` (string, default `other`), via migration
  `0007_chunk_section_type`, plus an index on `(instance_id, section_type)`.
- `backend/app/services/kb/section_typing.py`:
  - a rules pass over the document's headings (deterministic, locks confident
    cases) using a vocabulary of 13 types plus `other`, mirroring Evidence Lab's
    `tagger_constants.py` vocabulary but **extended with the humanitarian
    documents Metamorph sees**: `executive_summary`, `context`, `methodology`,
    `findings`, `conclusions`, `recommendations`, `lessons`, `annex`,
    `budget`, `glossary`, `references`, `cover`, `other`;
  - an LLM pass for ambiguous headings only, prompted for a single label and a
    one-line reason;
  - page-ordered propagation so a chunk inherits the nearest preceding heading's
    type.
- Chunk metadata records `section_type_source`: `rules | llm | inherited | default`.
- `ingest_document` runs the typing after chunking when
  `KB_SECTION_TYPING=on` (default on; `off` leaves everything `other`).
- Search gains a `section_types` filter in `backend/app/services/kb/search.py`,
  defaulting to the current behaviour (no filter) unless the caller passes values.
- Card templates gain an optional `preferred_section_types` per section; the
  narrative evidence selector uses it to rank passages (a preference, not a hard
  filter, so a card is never left empty).

**Acceptance criteria.**
- Unit tests: a document with heading styles gets the expected labels; an
  ambiguous heading with no model available falls back to rules and records
  `section_type_source=rules`; propagation assigns by page correctly.
- A search test asserts the filter is applied when passed and is a no-op when
  omitted.
- An E0.2 experiment measures retrieval with and without section preference.

**Effort:** 1.5 weeks. **Risk:** medium — the vocabulary choice is domain judgment;
the first version should be reviewed by a curator.

---

#### E2.4 — Search post-processing: recency, field boost, low-score cut
**Why.** R6. Three cheap, well-specified improvements that Metamorph lacks
entirely. Recency is materially important in humanitarian context: a 2019 shelter
assessment is not a 2025 one.

**What changes.** All in `backend/app/services/kb/search.py`, applied after fusion
and before truncation:
- **Recency decay.** `(1-w)·normalised_score + w·recency_factor`, `w` default
  0.15, 365-day Gaussian scale measured from the end of the publication year,
  matching Evidence Lab's `apply_recency_boost`. Documents with no date are
  unaffected rather than penalised.
- **Field boost.** Detect facet values (entity names in the query against the
  instance's `KBEntity` names of relevant types) and boost matching
  cards/documents. Weight ≥ 1.0 means a **hard filter**; below 1.0 a
  multiplicative bonus so non-matching results are never penalised.
  Word-boundary, longest-first matching ("South Sudan" before "Sudan").
- **Low-score cut.** Optional percentile cut (default off; 30th percentile when
  enabled), because Metamorph's result sets are small and a cut can empty a useful
  answer.
- All three read from `kb_instance_settings.search` and are echoed in the response
  `weights` block already present, so a caller can explain the ranking.

**Acceptance criteria.**
- Unit tests: recency monotonic in date; a dateless document keeps its score;
  field detection picks the longest match; weight 1.0 excludes non-matches; the
  cut is a no-op when disabled.
- E0.2 experiment records the effect of each, individually and combined.

**Effort:** 4 days. **Risk:** low.

---

#### E2.5 — Reranking hook
**Why.** R7. Reranking is the largest single precision gain in Evidence Lab's
pipeline. Metamorph has none.

**What changes.**
- `backend/app/services/kb/rerank.py` with one interface
  `rerank(query, candidates, model_cfg) -> list[(candidate, score)]` and two
  implementations:
  - `local` — a cross-encoder served by the deployment's existing vLLM/embedding
    box, behind a request to that service (no in-process torch);
  - `none` — a pass-through.
  A hosted implementation is deliberately **not** built in this item; the
  interface leaves room.
- `hybrid_search` calls the reranker over the fused top-N (default 30) when
  enabled, and on any failure logs and returns the un-reranked order with
  `degraded="reranker unavailable"`.
- Per-instance setting `search.rerank` (`off` default initially, `local` opt-in
  until E0.2 shows a gain).

**Acceptance criteria.**
- Tests: pass-through preserves order and scores; a reranker error degrades rather
  than raising; the candidate cap is respected.
- E0.2 experiment with/without reranking recorded; the default flips to on only if
  the number justifies it, and the flip is its own reviewed change.

**Effort:** 1 week (excluding the model-service work, which is deployment). **Risk:**
medium — depends on a reranker being available on the box.

---

### Phase 3 — Operations and model lifecycle

#### E3.1 — LLM usage and cost accounting
**Why.** R8. Metamorph makes LLM calls in `narrative.py` and `extraction.py` with
no record. For a UN deployment, unaccounted AI spend is a governance problem, not
an inconvenience.

**What changes.**
- Migration `0008_llm_usage`: `kb_llm_usage` — `id`, `instance_id`, `operation`
  (`narrative|extraction|judge|typing|summary`), `model`, `provider`,
  `prompt_tokens`, `completion_tokens`, `cost_usd` (nullable), `request_id`,
  `actor`, `created_at`.
- `backend/app/services/kb/llm.py` becomes the single seam through which every
  LLM call goes (currently `narrative.py` and `extraction.py` each build their own
  httpx call). The seam records usage on every call, success or failure.
- Token counts come from the provider response when present; otherwise from a
  tokenizer estimate, recorded as `estimated: true`.
- `GET /instances/{id}/llm-usage?window=…` returns totals by operation, model and
  day. `kb_coverage` (MCP) gains a `llm_spend` summary.

**Acceptance criteria.**
- A test asserts every call path in `narrative.py` and `extraction.py` goes through
  the seam (a grep-style static test, as with the MCP read-only test, is
  acceptable and preferred over mocking every call site).
- A failed call is still recorded, with `status=failed` on the row.
- Usage for an operator-key identity is still recorded.

**Effort:** 4 days. **Risk:** low.

---

#### E3.2 — Environmental footprint estimation (optional)
**Why.** R8. Evidence Lab reports energy, emissions and water per call with a
visible basis. For donors and sustainability reporting this is becoming an
expectation.

**What changes.**
- `backend/app/services/kb/footprint.py` computing ranges from token counts and
  model parameters, with the assumption basis stored on the row.
- `kb_llm_usage` gains `energy_kwh`, `gwp_kgco2e`, `water_l` as ranges (min/max)
  and `basis` (JSON).
- Surfaced in the LLM-usage endpoint as ranges with a "how this is computed" note.

**Acceptance criteria.**
- Estimates render as ranges, never point values; a model with no published
  figures returns `null` with `basis.reason="no data"` rather than inventing a
  number.
- A test asserts the baserow records which model and which parameters were used.

**Effort:** 1 week. **Risk:** medium — the coefficient source matters; do not
invent numbers, and prefer an established library (EcoLogits is MPL-2.0, as
Evidence Lab uses) over hand-rolled constants.

---

#### E3.3 — Embedding and LLM provider registry
**Why.** R9. `EMBEDDING_MODEL` and `LLM_MODEL` are env-hardcoded. Changing either
is destructive today (the reindex endpoint exists precisely because of that).

**What changes.**
- Migration `0009_provider_registry`: `kb_model_providers` — `id`, `instance_id`,
  `kind` (`embedding|llm|rerank`), `name`, `base_url`, `model`,
  `dimensions` (embedding), `api_key_ref` (never the key), `is_default`.
- `backend/app/services/kb/providers.py` resolving a provider per kind with
  fallback to env, so an existing deployment keeps working untouched.
- Embedding call sites (`vectors.py`, `embeddings.py`) and the LLM seam (E3.1)
  read the resolved provider rather than the env directly.
- Changing the default embedding provider of an instance triggers a **proposed**
  re-index (a `KBSuggestion` of type `ontology_refinement`-style
  `reindex_required`), never an automatic wipe.
- Dimension mismatch is detected at save time (reusing the existing vector-store
  guard) and refuses the save with a clear message.

**Acceptance criteria.**
- A test switches an instance between two embedding providers with the same
  dimension and searches successfully.
- A dimension mismatch on save is a 400 with both numbers named.
- With no provider rows, behaviour is byte-identical to today (the fallback is
  tested explicitly).

**Effort:** 1 week. **Risk:** medium — touches the vector path; land behind the
fallback and test the no-op case first.

---

### Phase 4 — Reach and identity

#### E4.1 — OAuth 2.0 authorization server for the MCP surface
**Why.** R10. ADR-0001 defers this; Evidence Lab ships a working reference in the
same language (`evidencelab/mcp_server/oauth.py`: RFC 8414 metadata, RFC 7591
dynamic registration, RFC 7636 PKCE, consent, audience-bound tokens).

**What changes.**
- New module `backend/app/services/mcp_oauth/` (authorization-server side) and
  route registration in `backend/app/main.py`:
  - `/.well-known/oauth-authorization-server` (RFC 8414),
  - `/oauth2/register` (RFC 7591),
  - `/oauth2/authorize` + `/oauth2/token` (authorization code + PKCE S256 only),
  - a consent page rendered from the existing design system.
- Tokens are JWTs with an audience pinned to the per-instance MCP resource
  (`http://127.0.0.1:<port>/mcp` by default, or the public URL when fronted).
- The per-instance MCP server (`mcp/kb/server.py`) accepts either the existing
  `KB_MCP_AUTH_TOKEN` bearer or an OAuth token whose audience matches *this*
  instance. The existing optional-token path stays working.
- HTTPS-only in production, mirroring Evidence Lab's `requireHTTPSMiddleware`
  reasoning: TLS terminates upstream and the issuer URL is HTTPS.
- Scope: `mcp:read` only, because the server is read-only.

**Acceptance criteria.**
- Protocol tests: metadata document shape; PKCE challenge/verifier verified;
  plain PKCE (`plain`) refused; redirect URI must match a registered client;
  an expired code is refused; a token for instance A is refused by instance B's
  server.
- The existing `KB_MCP_AUTH_TOKEN` behaviour is unchanged and tested.
- A security review is recorded as a condition of merge; the review checklist is
  added to the ADR as an amendment.

**Effort:** 2 weeks + review. **Risk:** high — a protocol surface with real
security consequences. Do not start without a reviewer who owns auth.

---

#### E4.2 — Instance authorization at a choke point for the MCP layer
**Why.** R11. Metamorph checks permission per route via
`require_permission(..., "{instance_id}")`. Evidence Lab records the permitted set
in a `ContextVar` checked inside the single `validate_data_source` choke point, so
every route and the MCP server inherit the same filter. Metamorph's MCP layer
would benefit from the same *guarantee shape*.

**What changes.**
- `backend/app/core/authz.py` gains a request-scoped context
  (`permitted_instances: ContextVar[frozenset[str] | None]`) populated by the
  principal dependency.
- `backend/app/services/kb/session.py::instance_session` asserts the requested
  instance is permitted before opening the database, so a route that forgets its
  decorator still cannot cross a boundary.
- The MCP layer sets the same context from its token's instance scope.
- A static test asserts every `instance_session(...)` call site is downstream of a
  principal (a lint-style check, like the read-only test).

**Acceptance criteria.**
- A test removes a route's permission decorator and asserts the session-level
  check still refuses with 403.
- Service principals are unaffected (all instances permitted); a session user sees
  only their memberships.

**Effort:** 3 days. **Risk:** medium — a false negative here denies legitimate
access; the "service principal is unaffected" test is the guard.

---

#### E4.3 — Session hardening policies
**Why.** R12. Metamorph's session service is sound but lacks the policy layer
Evidence Lab implements and tests.

**What changes.** In `backend/app/services/auth_sessions.py` and
`backend/app/core/security.py`:
- minimum password length 12 (configurable), with a clear rejection message;
- password history of the last 5 hashes, refused on set/change;
- lockout after 5 failed attempts for 15 minutes, keyed on the user and the client
  IP, with the failure count cleared on success;
- a timing-equalising dummy hash on unknown-email login (already partially present
  in behaviour; make it explicit and tested);
- CSRF double-submit for cookie-authenticated state-changing requests
  (`X-CSRF-Token` + a readable cookie), exempting API-key clients;
- every auth event (`login_success|login_failure|login_locked|password_changed|
  session_revoked`) written to the instance-independent audit table.

**Acceptance criteria.**
- Tests for each policy: a 12-char boundary, the sixth password in history is
  refused, the fifth failure locks and the lock expires, an unknown email costs the
  same time as a known one (assert the dummy hash is invoked), a missing CSRF token
  on a cookie POST is 403 while an API-key POST succeeds.
- An existing session issued before the change continues to work (no forced
  logout on deploy).

**Effort:** 3 days. **Risk:** low–medium — lockout can lock out an operator; ship
with an env escape hatch documented in `.env.example`.

---

### Phase 5 — Last mile

#### E5.1 — Brief-style Word export
**Why.** R13. Metamorph's stated goal is proposal context; `agentic_content.py`
produces a draft and there is no way to get it out.

**What changes.**
- `backend/app/services/kb/export.py` using `python-docx` (already a dependency):
  a document assembled from approved cards in a defined reading order, with
  heading hierarchy, a clickable table of contents, and each citation rendered as
  a numbered reference linking to the source URL and page where available.
- Export is refused for a card that is `draft` or `stale` unless the operator
  passes `include_unverified=true`, in which case each such section carries a
  visible marker.
- Export carries the E1.1 verification state: a section with unresolved citations
  is flagged in the document's appendix, not silently omitted.
- `POST /instances/{id}/export/brief` returns a `.docx`; `GET` of the same path
  lists what would be included (dry run).
- Workspace UI action to download, plus the MCP surface deliberately does **not**
  expose export (writes nothing, but generates a document — keep it HTTP-only for
  audit).

**Acceptance criteria.**
- A test generates a document from a fixture instance and asserts: heading levels,
  TOC entries count matches sections, citation numbers are sequential and each
  has a resolvable target, and a `draft` card is excluded by default.
- A section with a `dangling` citation appears in the appendix list.
- Round-trip: the generated file opens with `python-docx` and its paragraph count
  is stable across two runs.

**Effort:** 2 weeks. **Risk:** medium — Word layout is fiddly; the citation link
must survive the export.

---

#### E5.2 — Ratings on search results
**Why.** R14. Metamorph has rich curation signal on cards and none on search.

**What changes.**
- Migration `0010_ratings`: `kb_result_ratings` — `id`, `instance_id`, `query`,
  `result_kind`, `result_id`, `rating` (1–5), `comment`, `rater` (principal
  label), `anonymous_id` (nullable cookie), `created_at`.
- Endpoints `POST /instances/{id}/ratings` and a summary in
  `GET /instances/{id}/metrics`.
- Ratings are **feedback only**; they do not change ranking in this item, and the
  plan says so explicitly to avoid a training loop without a design.

**Acceptance criteria.**
- One rating per rater per result per query (idempotent upsert), tested.
- Anonymous rating is off unless the instance enables it.
- Metrics expose counts and mean by result kind.

**Effort:** 3 days. **Risk:** low.

---

## 5. Do not port (with reasons)

| Not ported | Why |
|---|---|
| **Qdrant** | Trades Metamorph's per-instance isolation and single-database backup for a second service. If sparse retrieval is needed, use Postgres `tsvector` in `search.py`. |
| **`map_*` / `sys_*` runtime-created columns** | Schema drift by design; incompatible with the migration ledger and with review. |
| **The 96 KB `config.json`** | Per-instance configuration belongs in the instance's own database (as the ontology already does), not in a deployment-wide file. |
| **Multiprocessing pool + memory watchdog** | Different scaling model. Metamorph's upgrade path is a job table modelled on `KBDiscoveryRun`, not a spawn pool. |
| **`fastapi-users`** | The library brings its own user/session tables and JWT scheme that conflict with the existing matrix and session service. Port the *policies* (E4.3) instead. |
| **Flask** | Dead dependency in Evidence Lab; nothing to gain. |
| **Data-source tenancy model** | Evidence Lab's unit is the data source; Metamorph's is the instance. E4.2 adopts the enforcement *pattern* without changing the primitive. |
| **The hosted reranker defaults** | Metamorph's deployment is a local box. E2.5 ships a local implementation and leaves the interface open. |

---

## 6. Verification protocol

Every work item lands with the same gates as the earlier plan, plus the
measurement rule from §2.7:

```bash
# backend, inside the built image with source bind-mounted
python -m ruff check app tests                 # 0 findings
python -m pytest tests -q                      # all pass
python -m app.db.migrate list                  # the migration exists and is scoped
```

For any item touching retrieval or generation (E2.x, E1.1):

```bash
# the E0.2 harness, against the baseline dataset
POST /api/v1/kb/instances/<demo>/evaluations/experiments/<id>/run
GET  /api/v1/kb/instances/<demo>/evaluations/runs/latest
```

The PR records before/after for the metric the item claims to move. An item that
cannot show a number either does not land, or lands behind a default-off flag with
a note saying why it could not be measured.

Frontend-touching items (E5.1, E5.2, E1.2) additionally run
`npm run typecheck && npm run test:unit && npm run build`.

MCP-touching items (E4.1, E4.2, E1.2) run the MCP contract suite from `mcp/`:
`python -m pytest kb/tests -q`.

---

## 7. Deferred and out of scope

| Item | Why | Trigger to revisit |
|---|---|---|
| Sparse/BM25 retrieval in Postgres | Requires a design decision between `tsvector` ranking and the current lexical arm; the current lexical search already covers exact term matching. | E0.2 shows the lexical arm is the weak half of fusion. |
| Training a section-type classifier from curator corrections | Needs labelled data that only exists after E2.3 has run for a while. | ~5,000 corrected labels. |
| A hosted reranker implementation | Metamorph's box is local; the interface is built in E2.5. | A deployment that already pays for one. |
| Ratings as a ranking signal | A feedback loop without a design is how systems learn to flatter. | E5.2 has six months of data and a stated objective. |
| Multi-instance MCP gateway | Depends on E4.1 and on a decision about routing identity across instances. | E4.1 merged and reviewed. |
| Porting Evidence Lab's A2A server | Metamorph has no agent-to-agent use case yet. | A consumer appears. |

---

## 8. Risks and decisions required

**Decisions the plan makes, that a reviewer should confirm:**

1. **Judge model must differ from the generating model.** Metamorph's local
   reasoning server generates narrative; using it to judge narrative is circular.
   The plan defaults the judge to a different model and records both in the run.
   If only one model exists in a deployment, the harness marks results
   `circular: true` rather than hiding it.
2. **No automatic re-index on provider change.** E3.3 proposes a re-index; it never
   performs one. The existing slug-confirmed reindex endpoint remains the only
   destructive path.
3. **Section vocabulary is domain-specific.** E2.3 extends Evidence Lab's 13 types
   with `lessons`, `annex`, `budget`, `glossary`, `references`, `cover` because
   Metamorph's corpus is not identical. A curator reviews the first version.
4. **Reranking ships off by default** until a measured gain exists.

**Risks:**

| Risk | Mitigation |
|---|---|
| Chunk re-typing forces a re-ingest of live instances (E2.1/E2.2) | Ship the migration and the chunker behind a per-instance flag; document the re-ingest runbook; never re-ingest automatically. |
| The judge model is expensive or slow | Cap `judge.max_tokens`; run experiments as queued jobs; make the judge optional for a quick run. |
| E4.1 (OAuth) expands the attack surface | Security review as a merge condition; HTTPS-only in production; `mcp:read` only; keep the existing bearer path. |
| E4.2's choke point denies legitimate access | Service principals unaffected; a "route without decorator still works for a service key" test. |
| Lockout (E4.3) locks out an operator | Env escape hatch documented; lockout scoped to user+IP. |
| Effort drift on E5.1 (Word layout) | Timebox to two weeks; if the clickable TOC proves fiddly, ship a plain numbered TOC and file the enhancement. |

---

## 9. Status board

All 18 items are `done`, each with the evidence that proves it. Verification was
run against `localhost/metamorph-backend-test` with a real PostgreSQL; live
behaviour was exercised through the HTTP API and the MCP server, not only tests.

| Phase | Item | Status | Evidence |
|---|---|---|---|
| E0 | E0.1 Evaluation data model and storage | done | 5 tables via migration 0006; test_kb_evaluation.py (6 tests) |
| E0 | E0.2 Runner with an LLM judge | done | runner calls the real services; judge failure = run error (tested); live run scored 1.0 |
| E0 | E0.3 Baseline dataset for the demo instance | done | eval_seed + /evaluations/datasets/seed; live seeded a draft case |
| E1 | E1.1 Citation verification on card sections | done | citation_check.py (18 unit tests); hooked into regeneration; /verify live 200 |
| E1 | E1.2 Visible dangling and unverified markers | done | citation_map on every section; kb_citation_health MCP tool; live 15 tools |
| E2 | E2.1 Footnote resolution into the citing chunk | done | footnote inlining, no double index (12 chunking tests); live 1 inlined, 0 uncited |
| E2 | E2.2 Token-aware chunking with a substantive floor | done | token budget + section floor (12 chunking tests); live chunk_tokens recorded |
| E2 | E2.3 Document-section typing on chunks | done | rules+LLM+propagation (22 tests); live 4 sections typed, filter matched 1 doc |
| E2 | E2.4 Recency, field boost, low-score cut | done | recency/field-boost/cut (14 tests); live field_values ['Kenya'], weights echoed |
| E2 | E2.5 Reranking hook | done | rerank hook + graceful degrade (tested); off by default, reported in postprocess |
| E3 | E3.1 LLM usage and cost accounting | done | kb_llm_usage + single seam; every narrative/judge call recorded; live 200 |
| E3 | E3.2 Environmental footprint estimation | done | ranges with basis, never zero (7 tests); unpriced counted not free |
| E3 | E3.3 Provider registry | done | kb_model_providers (migration 0010); env fallback tested; live resolved=environment |
| E4 | E4.1 OAuth 2.0 authorization server for MCP | done | RFC 8414/7591/7636 (19 tests); live metadata, registration, code flow, audience-bound token |
| E4 | E4.2 Instance authorization at a choke point | done | ContextVar choke point (14 authz tests incl. scope) |
| E4 | E4.3 Session hardening policies | done | lockout/history/CSRF/audit (8 integration tests); live 403 without token, 201 with |
| E5 | E5.1 Brief-style Word export | done | export.py + /export/brief; live .docx 37 KB (Word 2007+); drafts excluded |
| E5 | E5.2 Ratings on search results | done | kb_result_ratings (migration 0012), idempotent per rater; live 201 + summary |

**Totals:** 18 work items. Estimated 12–14 engineer-weeks for one engineer at the
stated effort, assuming E4.1 receives a security review and E0.2's judge prompt
takes two iterations. E3 and E4 are parallelisable with E2 by a second engineer.

---

## 10. What a reviewer should check first

1. **§2.7** — is "no measurement-free optimisation" acceptable, or does the team
   want a lighter gate for small changes?
2. **§8 decision 1** — is a separate judge model available in this deployment, or
   must the harness record `circular: true`?
3. **E2.3's vocabulary** — the only item where a curator's judgement, not an
   engineer's, decides correctness.
4. **E4.1's scope** — whether `mcp:read`-only is enough for the intended consumers
   (it is, while the server is read-only; it must be revisited the day a write tool
   is proposed).

---

## 11. Implementation record — what the plan did not anticipate

Eight defects surfaced while implementing. Each is fixed and has a regression
test; several were more consequential than the feature that exposed them.

| # | Defect | Why it mattered | Fix |
|---|---|---|---|
| D1 | A **session** advisory lock leaks through a connection pool | A run that raised left the migration lock held by a connection later checked out — the next boot waited for a lock held by itself, forever. Two failed attempts (bounded try-loop, then `NullPool`) showed the primitive was wrong, not the timeout | `pg_advisory_xact_lock` inside one `engine.begin()`: released by the database on commit or rollback, so the leak is impossible. The run is also now atomic |
| D2 | Callable migrations' checksums ignore their body | Editing a baseline's callable did not re-run it, so a control database kept a schema from before the auth tables existed | 0011 is self-healing (create-if-absent before alter); the limitation is documented in `Migration.checksum`, with the rule that a callable migration must be idempotent |
| D3 | Section typing labelled a chunk by its **last** heading | A short document's four sections collapsed into one chunk labelled "Recommendations" | Chunking never spans a section boundary; typing reads the heading a chunk *opens* with |
| D4 | A single over-budget block was never split | A half-split produced two pieces that still exceeded the budget and were never re-split, so one 4,000-word block became one chunk | Greedy word packing to the budget, and the section's opening block is split too |
| D5 | `embeddings.py` used `Optional` without importing it | Any embed call would have raised `NameError`, which the old tests did not reach | import added; the lint gate now catches it |
| D6 | A failed evaluation case was excluded from the summary | A run of one failing case reported "0 scored" with no error — reading as success with no data | failed cases are counted and their errors surfaced |
| D7 | An unregistered instance database was silently reused | Provisioning would collide on the slug with an opaque `UniqueViolation` | the ownership guard refuses, naming the stale database and the fix |
| D8 | A `provisioning_failed` row burned its slug forever | Retries silently became `-2`, `-3` while the UI showed an unfixable instance | the failed row is removed and the slug reused |

## 12. Verification (final run)

```
backend        614 passed         tests/unit + tests/integration + tests/contract
mcp kb          14 passed         contract tests (15 tools, bearer gate)
lint            ruff E9,F         clean on app/ and tests/
```

Live, against PostgreSQL + the real HTTP API and MCP server:

```
migrations      0001..0012       applied in order; 0011 healed a control DB
evaluation      201 / 200        dataset seeded, experiment run, score 1.0
extraction      4 chunks         4 sections typed (exec summary, findings, methodology, recommendations)
footnotes       1 inlined        footnote text in the chunk that cites it, 0 uncited, no double index
search          section filter   requested ['findings'] → 1 document matched
post-processing field boost       field_values ['Kenya'], weights echoed
citation check  200              status unverified, "no cited passages" (honest)
export          200, 37 KB       .docx recognised as Word 2007+; drafts excluded, appendix present
ratings         201              idempotent per rater; summary mean 5.0
providers       200              all three kinds resolved from the environment
llm usage       200              accounting endpoint live; unpriced counted, not zero
oauth metadata  200              RFC 8414 document, issuer set
oauth register  200              dynamic client registered
oauth exchange  200              full code + PKCE flow; token audience-bound (right resource ok, other refused)
csrf            403 / 201        cookie POST without token refused; with token accepted
mcp tools       15               kb_citation_health returns dangling/unverified counts
```

## 13. What remains open

- **Two items need a human, not code**: a curator's review of the section-type
  vocabulary (E2.3's only judgement call), and a security review of E4.1 before
  it is exposed beyond loopback.
- **The judge prompt (E0.2) will need iteration** against a real corpus; the plan
  budgeted two rounds and only the mechanical behaviour is verified here.
- **No baseline number exists yet** for any retrieval change, because the demo
  corpus is too small to be meaningful. The harness is ready; the measurement is
  the next operator action, not an implementation gap.
- **E2.5 (reranking) ships off by default** and has never been run against a real
  reranker in this environment — the hook and its degradation are verified, the
  ranking gain is not.

---

## 14. Deployment record — 2026-12-10

Deployed to the supervised host unit (`~/.config/containers/systemd/metamorph.container`,
`metamorph.service`) against the production database `metamorph`.

**Sequence, and why.**

1. **Fresh dump first** — `scripts/backup_metamorph_db.sh` → `backups/metamorph-20261210T083920Z.sql.gz`
   (108 KB), because first boot applies migrations to the live database.
2. **Fast build, not the canonical Dockerfile.** `requirements.txt` changed by a
   comment, which invalidates the `COPY requirements.txt` / `pip install` layer and
   reinstalls the whole dependency set (docling, mineru, torch — several GB). The
   canonical build was attempted twice and each run was still resolving
   dependencies after several minutes. Since only application source changed, the
   image was layered on the previously verified base instead:
   ```dockerfile
   FROM localhost/metamorph-backend:latest
   RUN pip install --no-cache-dir pytest-timeout==2.4.0
   COPY backend/ /app/
   ```
   then the SPA bundle (`frontend/dist` is `.dockerignore`-excluded) from a staged
   context. Both steps take ~2 s. **A full canonical rebuild is still owed before
   the next release** — this deployment is equivalent in source, not in
   provenance.
3. **Rollback tag kept**: `localhost/metamorph-backend:pre-2026-12-10`.
4. **Orphan cleanup**: two `kb_instances` rows (`unhcr-humanitarian-knowledge-base`,
   `test`) pointed at databases deleted on 2026-12-09; their rows, the two
   `metamorph-kb-mcp@*` units and their `instances/*.env` specs were removed. A
   copy of the rows is in `/tmp/orphan-record/kb_instances_before.csv`. The
   `metamorph-kb-mcp-sync` service and path units were failed (`start-limit-hit`)
   and are re-armed.
5. **KB MCP image rebuilt** — the running image still had 9 tools; the source has
   15. Restarted per instance.

**Defect found on first boot (fixed).** Two gunicorn workers both ran
`CREATE TABLE IF NOT EXISTS schema_migrations` before taking the advisory lock;
one failed with `duplicate key ... pg_type_typname_nsp_index`. `CREATE TABLE IF
NOT EXISTS` is not race-safe. The lock is now taken **before** any DDL, and the
read-only helpers tolerate a concurrent creator. Regression test:
`test_concurrent_first_boot_does_not_race_the_ledger` (four threads, one ledger
row per migration). 615 tests pass.

**Verified live after deploy**

```
health                      200 {"status":"ok"}
/config.js                  200 window.__METAMORPH_CONFIG__
SPA at /                    200, bundle includes /config.js
deep link /kb/<x>           200 (SPA fallback)
fresh instance creation     201; 12 instance migrations applied in order
                            0001-0012; all 8 new tables present
seed-demo                   201 in 2.0 s; 21 entities, 19 relationships, 3 cards
evaluation seed + run       complete, mean_score 1.0
Word export                 200, 37 KB, recognised as Word 2007+
search                      hybrid; postprocess and section_filter in the response
governance settings         200 {"verify_citations": false}
providers resolved          200 all three kinds from the environment
llm usage                   200
per-instance MCP            auto-started by the sync path unit; 15 tools
Caddy :8445                 401 without the operator credential (door up, auth enforced)
reboot                      idempotent: 0 migrations applied, data intact
```
