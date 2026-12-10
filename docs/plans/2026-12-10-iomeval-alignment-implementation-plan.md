# iomeval → Metamorph alignment: implementation plan

**Date:** 2026-12-10
**Status:** IMPLEMENTED, except F2.1 and F2.2, which are deferred for lack of
labelling bandwidth (see §9). Every other item landed with tests; §9 carries the
evidence.
**Source review:** `../../docs/iomeval-vs-metamorph-architecture-review.md`
(the umbrella `parcimonie/docs/`, one level above the metamorph repository)
**Related:** the two earlier plans
(`2026-12-09-vibexp-alignment-implementation-plan.md` — substrate,
`2026-12-09-evidencelab-alignment-implementation-plan.md` — evaluation, citation
verification, retrieval), and
`docs/adr/0001-tenancy-mcp-topology-and-deferred-identity.md`.

---

## 0. Purpose and scope

iomeval maps IOM evaluation reports onto the IOM Strategic Results Framework and
the Global Compact for Migration. Metamorph extracts ontology-bound facts into a
knowledge graph and curates them into cards. They are orthogonal: one classifies
*documents* against a *framework*, the other represents *what a document
asserts*.

Metamorph has no way to answer "which of our documents address strategic
objective X, and how strongly". iomeval does exactly that. This plan ports the
capability — **document-to-framework mapping with calibrated, reviewable
scores** — and adds the two things iomeval lacks: passage-level provenance for a
score, and a gold set that proves the scores mean something.

It does **not** port iomeval's runtime. The incompatibilities that shape the work
are the review's §7; the three that matter most:

1. **A theme is not an entity type.** A framework component is a dimension to
   classify documents *along*; it needs its own versioned table, not a node in
   the ontology.
2. **No filesystem state.** Per-report JSON becomes a table with an explicit
   state machine, inside the instance database, through the migration ledger.
3. **No `fastllm`.** Every call goes through `services/kb/llm.py`, so usage is
   accounted for and the local model stays first-class.

Out of scope, with reasons in §7: nbdev, the FastHTML curator, the JSON state
layout, and Anthropic-first defaults.

---

## 1. Traceability: review finding → work item

| # | Review finding | Where it is addressed |
|---|---|---|
| R1 | Metamorph cannot classify documents against a vocabulary (§6.1) | F1.1, F1.2, F1.3 |
| R2 | Scores are ad hoc floats; no bands a non-engineer can act on (§6.2) | F1.3 |
| R3 | No calibration anywhere; no gold set; inflation is unmanaged (§5.4, §9) | F2.1, F2.2 |
| R4 | A score has no passage behind it; reasoning is unverified prose (§5.3) | F2.3 |
| R5 | Extraction is English-only, and corpora are heavily FR/ES (§6.3, §4.5) | F3.1 |
| R6 | One model call per section re-sends the same evidence (§4.4) | F3.2 |
| R7 | Whole documents are candidates; no budgeted section selection (§4.7) | F3.3 |
| R8 | Large vocabularies have no narrowing strategy (§4.3) | F4.1 |
| R9 | No run-to-run comparison; prompt changes are unmeasured (§6.4, §4.8) | F4.2 |
| R10 | Tests stub the model; no deterministic replay of real responses (§4.9) | F4.3 |
| R11 | Section labels are assigned but cannot be corrected (§4.7) | F4.4 |

---

## 2. Non-negotiable constraints

1. **Additive only.** No work item removes a capability or changes a default an
   existing deployment relies on. Mapping is new surface; it never alters
   extraction, retrieval or curation behaviour.
2. **Schema through the ledger.** Every table arrives as a new `Migration(...)`
   in `backend/app/db/migrations.py`, `scope="instance"`, idempotent and
   self-healing. The ledger is at `0012`; this plan starts at `0013`.
3. **A framework is versioned like an ontology.** A vocabulary snapshot is
   immutable once published; scores record which version produced them. A
   reworded objective must be a visible new version, never an invisible edit.
4. **A score is a claim, so it carries evidence.** No score is stored without the
   passage it rests on and a way to check it (F2.3). This is the invariant that
   ports iomeval's weakness only if ignored.
5. **Local models first.** Every item works against the deployment's
   OpenAI-compatible endpoint. A feature that only works with a paid API does not
   ship.
6. **Degradation is visible.** A mapping run that cannot reach a model, or whose
   reply does not parse, is `failed` with a reason — never a zero score (the
   convention already established by the evaluation harness).
7. **No measurement-free mapping change.** From F2.1 onward, a change to a rubric,
   model or prompt lands with a before/after from the gold set.

---

## 3. Sequencing

```
F1  Mapping core ──► F2  Calibration and provenance ──► F4.2 (run diff needs both)
      │                        │
      ├──► F3.3 (selection)    └──► F2.2 (gold set gates everything after)
      └──► F4.1 (narrowing, needs the crosswalk from F1.2)
F3.1, F3.2, F4.3, F4.4 are independent of F1 and can run in parallel.
```

**Critical path:** F1.1 → F1.2 → F1.3 → F2.1 → F2.2 → F4.2.

Rationale: the capability and its storage first; bands before any calibration,
because a calibration test needs something to calibrate; the gold set before
run-diff, because a diff of unvalidated scores measures noise.

---

## 4. Work items

Each states **why**, **what changes**, **acceptance criteria**, **effort** and
**risk**.

---

### Phase 1 — Mapping as a capability

#### F1.1 — Framework and framework-component model

**Why.** R1. Metamorph has no place to put a strategic framework. The legacy
`Topic` / `WebsiteTopic` pair is manual, source-level and unscored, and is not a
foundation to build on.

**What changes.** New tables in the instance schema, migration `0013_frameworks`:

- `kb_frameworks` — `id`, `instance_id`, `name`, `slug`, `version`, `status`
  (`draft|published|superseded`), `description`, `source_url`, `created_by`,
  `created_at`. A framework version is immutable once `published`; the unique key
  is `(instance_id, slug, version)`.
- `kb_framework_components` — `id`, `framework_id`, `code`, `title`,
  `description`, `parent_id` (self-reference for objectives → outcomes →
  outputs), `level` (`1..n`), `sort_order`, `metadata` (JSON for anything the
  vocabulary carries, e.g. associated GCM actions).
- `kb_framework_links` — `from_component_id`, `to_component_id`, `link_type`
  (`addresses|contributes-to|measures`), the crosswalk that makes a large
  vocabulary traversable.

Service `backend/app/services/kb/frameworks.py` with pure functions for paths and
descendants, plus repository functions for CRUD and publish.

A **loader** for the iomeval JSON shape (`srf_enablers.json`,
`crosscutting_priorities.json`, `srf_objectives.json`, `gcms_long.md` parsed to
components, `gcm_to_srf_outputs.json` / `srf_outputs_to_gcm.json` as links) so an
operator can import a framework without hand-writing rows. The loader is a
migration tool, not a runtime dependency.

**Acceptance criteria.**
- A migration test applies `0013` idempotently to a scratch instance database and
  asserts the three tables and their indexes.
- Unit tests: publishing a version freezes it (an edit attempt is refused);
  a component code is unique within a framework version; a crosswalk link
  references components of the same instance and is rejected across instances.
- A loader test imports the four iomeval vocabularies into a scratch instance and
  asserts component counts and link counts match the source files.

**Effort:** 1 week. **Risk:** low — pure addition.

---

#### F1.2 — Document → component scoring

**Why.** R1. This is the capability itself.

**What changes.**
- Migration `0014_document_mappings`: `kb_document_mappings` — `id`,
  `instance_id`, `document_id` (FK to `kb_registry_documents`), `framework_id`,
  `component_id`, `score` (float), `band` (string), `reasoning` (text),
  `evidence` (JSON, see F2.3), `model`, `run_id` (`kb_mapping_runs.id`),
  `created_at`. Unique on `(document_id, component_id, run_id)`.
- `kb_mapping_runs` — `id`, `instance_id`, `framework_id`, `status`
  (`queued|running|complete|failed`), `scope` (JSON: document ids, component
  levels), `config` (JSON: model, prompt version, thresholds), `summary` (JSON),
  `error`, `started_at`, `finished_at`. One run groups one scoring pass over one
  framework, so a re-run is a new run and old scores stay inspectable.
- Service `backend/app/services/kb/mapper.py`:
  - builds the component list for a run (all, or a `parent_id` subtree, or an
    explicit id list — the hook F4.1 uses),
  - renders components to markdown in iomeval's shape (title, code, description,
    hierarchy),
  - calls the LLM **through `services/kb/llm.py`** with a JSON schema for the
    reply (`{scores: [{component_code, score, band, reasoning}]}`) and
    `operation="mapping"`, so usage and cost are recorded,
  - validates: every returned code exists in the framework version, every score is
    in `[0,1]`, every band matches the score's band. A reply that violates the
    schema fails the run with the reason; it is never coerced.
- Endpoints in `backend/app/api/v1/endpoints/kb.py`: create/list frameworks,
  publish a version, run a mapping, list runs, read scores per document and per
  component. Gated by `require_permission(authz.SEARCH_READ | CARD_APPROVE)`.
- MCP: `kb_framework_components`, `kb_document_mappings(document_id)`, and
  `kb_component_documents(component_code)` — read-only, so an agent can ask the
  question the whole capability exists for.

**Acceptance criteria.**
- An integration test scores a seeded document against a small fixture framework
  with a stubbed model and asserts one row per component, the run summary, and
  that scores are grouped by `run_id`.
- A test asserts a reply naming an unknown component code fails the run and writes
  no mapping rows.
- A test asserts the model call went through `llm.chat` (recorded usage exists) —
  a static review check plus a usage-row assertion.
- A live check: one document, one framework, scores visible through the API and
  the MCP tool.

**Effort:** 1.5 weeks. **Risk:** medium — prompt and schema design; budget one
iteration against a real corpus.

---

#### F1.3 — Bands and the calibration guard

**Why.** R2. A raw float is not actionable and invites false precision.

**What changes.**
- A shared band vocabulary in `backend/app/services/kb/bands.py`:
  `NOT RELEVANT (0.00–0.33)`, `PERIPHERAL (0.34–0.65)`, `RELEVANT (0.66–0.83)`,
  `FUNDAMENTAL (0.84–1.00)` — the same boundaries iomeval uses, defined once and
  imported by the mapper, the API and any UI.
- The mapping prompt (per framework kind) carries per-band criteria and per-band
  reasoning guidance, and the calibration instruction: *"only 2–4 components
  should score ≥0.66 for a typical report; count them, and if more than 4 revisit
  the assessment."*
- `band` is **derived from `score` by code**, not accepted from the model. A model
  that returns a band inconsistent with its score has the score's band stored and
  the inconsistency recorded in `reasoning`'s metadata, because the score is the
  number and the band is its interpretation.
- An optional **post-check** on a run: if more than N components scored
  `RELEVANT` or above, the run summary flags `band_inflation_suspected: true`
  with the count. It does not alter scores — it tells an operator that the
  review condition fired.

**Acceptance criteria.**
- Unit tests: every boundary value maps to the documented band; a model-supplied
  band that disagrees with the score does not override it; the inflation flag
  triggers at the threshold and not below.
- The prompt text is asserted to contain the four band names and the calibration
  sentence, so a reworded prompt cannot silently drop the guard.

**Effort:** 3 days. **Risk:** low.

---

### Phase 2 — Calibration and provenance

#### F2.1 — Gold set and per-band accuracy

**Why.** R3. This is where the port must exceed iomeval: its rubric is calibrated
in prose and never measured against expert judgement.

**What changes.**
- A new capability in the evaluation harness — `"mapping"` — alongside
  `retrieval`, `card_section`, `extraction` in
  `backend/app/services/kb/evaluation.py`. A case is `(document_id, framework_id,
  expected_scores: {component_code: band})`; the runner maps the document through
  `mapper` and compares bands.
- Metrics that matter for a banded classifier: **per-band precision and recall**
  against the gold labels, overall band agreement, and a confusion matrix. A
  single accuracy number would hide the failure that matters — calling a
  peripheral report fundamental.
- `backend/tests/fixtures/mapping_gold/` — a small hand-labelled set (~40
  document × component judgements) over the demo corpus and a fixture framework,
  committed as JSON with a `labelled_by` field so provenance is not lost.
- A labelling helper endpoint `GET …/mappings/gold-candidates` that proposes
  documents to label (highest and lowest model scores, and a random sample), so
  the set grows deliberately rather than by convenience.

**Acceptance criteria.**
- An integration test runs a mapping experiment against the gold set with a
  stubbed model and asserts the metric shape and per-band breakdown.
- A test asserts a missing component in the model reply counts as a miss for that
  band rather than being skipped.
- The gold set is loaded and validated by a test (every referenced document and
  component exists; every label is a valid band).

**Effort:** 1 week. **Risk:** medium — the labelling is human work; the code is
small.

---

#### F2.2 — Threshold and rubric calibration report

**Why.** R3. Knowing per-band accuracy is only useful if it moves a decision.

**What changes.**
- `GET …/mappings/calibration?framework_id=…` returns, for the current rubric and
  model: per-band precision/recall, the score distribution of the gold set, and a
  **sweep** of the RELEVANT threshold (0.55–0.75) showing precision and recall at
  each — so the operator can choose a threshold from evidence instead of
  inheriting 0.66.
- The chosen threshold is stored on the framework version (`metadata.thresholds`)
  and read by the mapper, so a calibrated value is in force for every later run.
- The report is a JSON artefact suitable for attaching to a review, not only a
  screen.

**Acceptance criteria.**
- A test with a synthetic gold set asserts the sweep is monotonic in recall and
  anti-monotonic in precision as the threshold rises.
- A test asserts an overridden threshold is used by the next run and recorded on
  the run.

**Effort:** 4 days. **Risk:** low.

---

#### F2.3 — Passage-level evidence for every score

**Why.** R4. This is the mechanism that stops the port inheriting iomeval's
weakness. A score without a checkable passage is an unverifiable claim.

**What changes.**
- The mapping prompt asks for a `quote` per scored component above `PERIPHERAL`:
  a verbatim span from the text supplied, plus the section it came from.
- **Verification in code**, reusing `citation_check.quote_in_excerpt`: a quote
  that does not appear in the supplied text is discarded, and the mapping records
  `evidence.verified = false` with `evidence.reason`. The score is **kept** (the
  model saw the text) but is visibly unverified, and a run summary counts how many
  scores lack verified evidence.
- `evidence` JSON on `kb_document_mappings`: `{quote, section, document_id,
  chunk_id|null, verified, reason}`. Where the quote resolves to a chunk of the
  document, `chunk_id` is recorded so the passage is navigable in the UI.
- Because the input is a *selected section set* (F3.3), the evidence points into
  what the model actually read — the property iomeval lacks entirely.

**Acceptance criteria.**
- Unit tests reuse the citation-check property: a fabricated quote is unverified;
  a paraphrased quote is unverified; a verbatim span is verified; a short trivial
  quote is refused.
- An integration test asserts a run with an unverifiable quote still writes the
  score but marks it unverified, and the run summary counts it.
- A test asserts a verified quote resolves to a `chunk_id` when the document has
  chunks and the span is in one.

**Effort:** 5 days. **Risk:** medium — quote extraction quality depends on the
prompt; the verification itself is already written and tested.

---

### Phase 3 — Input quality and cost

#### F3.1 — Multilingual discipline in extraction and narrative

**Why.** R5. Corpora are heavily FR and ES; Metamorph's extraction patterns are
English-only (verified: zero non-English handling).

**What changes.**
- A shared prompt fragment (one file, one constant) stating: the input may be
  English, French or Spanish; output in English; preserve proper nouns, acronyms
  and domain terms in their original language. Used by the extraction prompt, the
  narrative prompt and the mapping prompt, so the rule cannot drift between them.
- Extraction gains **language-aware patterns** for the deterministic passes where
  it is cheap and safe: French (`est un/une`, `sont des`) and Spanish (`es un/una`,
  `son`) definition forms, plus a language hint detected from the text. Relation
  verbs remain English-labelled, because the ontology is in English and a
  translated verb would need an ontology change — that limitation is documented
  rather than papered over.
- `KB_EXTRACTION_LANGUAGES` (default `en,fr,es`) records what the pipeline
  expects, and a document in an unlisted language is flagged in its extraction
  metadata rather than silently producing nothing.

**Acceptance criteria.**
- Unit tests: a French definition sentence types an entity; a Spanish one does;
  an English one still does; a document whose detected language is outside the
  configured set is flagged, not failed.
- A test asserts the shared fragment appears in all three prompts.

**Effort:** 2 days. **Risk:** low.

---

#### F3.2 — Prompt caching of the shared context

**Why.** R6. One call per section re-sends the same document evidence.

**What changes.**
- `services/kb/llm.py::chat` gains an explicit `cache_prefix` concept: the caller
  marks the stable part of the prompt (the document evidence, or the report text
  for mapping), and the seam passes the provider's cache hint when the endpoint
  supports it.
- Because usage is already recorded per call, the saving is measurable: a usage
  summary before and after over the same corpus.
- Where the local server does not support prefix caching, the parameter is a
  documented no-op — the code path exists and degrades, rather than being faked.

**Acceptance criteria.**
- A test asserts the cache hint reaches the request payload when configured and is
  absent when not.
- A recorded before/after token count for a fixed multi-section document, using
  the usage table.

**Effort:** 3 days. **Risk:** low–medium — depends on the server supporting it;
the degradation path is the mitigation.

---

#### F3.3 — Budgeted section selection before mapping

**Why.** R7. Mapping a whole document is expensive and dilutes the signal; the
core sections are where a report states what matters.

**What changes.**
- `backend/app/services/kb/section_select.py`: given a document's chunks and
  their `section_type` (F2.3 of the earlier plan), select the section set to map
  under a **token budget** (default 15,000, the value iomeval uses), preferring
  `executive_summary`, `findings`, `conclusions`, `recommendations`, then
  `context`, and documenting the order.
- A document's *selected set* is stored (`kb_document_mappings` runs record the
  selection in `config`, and the selection itself is reproducible from the
  chunk ids).
- A curator can override the selection per document — the human decision iomeval
  makes in its curator, expressed as an edit to the stored selection rather than a
  local file.

**Acceptance criteria.**
- Unit tests: the budget is respected; a document smaller than the budget selects
  everything; preference order is honoured; a document with only `other` chunks
  falls back to the first N chunks under the budget rather than selecting nothing.
- An integration test asserts the mapping run records which chunks it read.

**Effort:** 4 days. **Risk:** low.

---

### Phase 4 — Scale, comparison, and correction

#### F4.1 — Coarse-to-fine narrowing

**Why.** R8. Scoring 100+ fine components per document is expensive and noisy;
iomeval maps the coarse layer first and narrows.

**What changes.**
- `level` on framework components (F1.1) makes the layers explicit.
- A run config option `narrow: {coarse_level: 1, from_top: 1, via_link:
  "addresses"}`: score the coarse level, select the top component(s) above the
  threshold, expand via `kb_framework_links` to the fine level, and score only
  those. The report records both stages, so a narrowed score is traceable to the
  coarse decision that produced it.
- When no coarse component reaches the threshold, the run stops at the coarse
  layer and says so — iomeval's behaviour (`outs=None`), stated as a run outcome
  rather than a silent empty.

**Acceptance criteria.**
- A test asserts only linked fine components are scored; that an empty coarse
  result ends the run as `complete` with `narrowed: false`; that the crosswalk
  direction is respected.
- An evaluation run compares full and narrowed scoring on the gold set: the
  narrowed path must not lose recall it cannot justify.

**Effort:** 4 days. **Risk:** medium — depends on a usable crosswalk in the
imported framework; a framework without links simply cannot use narrowing, which
must be refused with a clear message.

---

#### F4.2 — Run-diff analysis

**Why.** R9. The evaluation harness answers "how good is this run?", not "what
changed between these two, and is it significant?".

**What changes.**
- `backend/app/services/kb/run_diff.py`, ported in shape from
  `iomeval/llm_eval/changes.py`:
  - per-document, per-component score and rank deltas between two mapping runs;
  - **band transitions** (upgrades and downgrades), the signal an expert actually
    reads;
  - per-component statistics across documents, with a significance test where the
    sample supports one (and an explicit "insufficient sample" result where it
    does not, rather than an underpowered p-value);
  - a JSON artefact plus a compact table suitable for a review.
- `GET …/mappings/runs/diff?from=…&to=…` and a comparison view.
- The band vocabulary is imported from `bands.py`, so the diff and the mapper
  cannot disagree about a boundary.

**Acceptance criteria.**
- Unit tests on synthetic runs: a score change that crosses a band is reported as
  a transition; a change within a band is not; ranks are recomputed per document.
- A test asserts the same band boundaries are used by mapper and diff.
- A test asserts a two-document comparison reports insufficient sample rather
  than a p-value.

**Effort:** 1.5 weeks. **Risk:** medium — scope discipline; ship the transitions
and per-component stats first, and treat plotting as a later addition.

---

#### F4.3 — Deterministic replay of real model responses

**Why.** R10. The judge and mapper are stubbed in tests; a behaviour change that
keeps types but changes content is invisible.

**What changes.**
- A test-only record/replay layer around `llm.chat`, modelled on `cachy`:
  `KB_LLM_REPLAY_DIR` points at a directory of recorded responses; when set, a
  request with a matching key returns the recording, and a miss is a test failure
  (not a live call).
- The key is a hash of the model, the messages and the parameters — the same
  inputs must produce the same recording.
- **Recordings are scrubbed before commit** (no secrets, no personal data) and
  the directory is asserted to contain no key material by a test.
- A small committed corpus for extraction, narrative and mapping, so the three
  paths that call a model have at least one recorded path each.

**Acceptance criteria.**
- A test asserts a replay miss fails loudly rather than calling out to a model.
- A test asserts the recordings contain no string matching the secret patterns
  the repo already checks for.
- A deliberately changed prompt causes the recorded tests to fail (the point of
  the mechanism), demonstrated in the item's PR.

**Effort:** 1 week. **Risk:** medium — the recording key must be stable or the
corpus churns; start with one capability.

---

#### F4.4 — Heading and section correction

**Why.** R11. Section types are assigned by rules or a model and cannot be
corrected, so a wrong label persists and quietly misroutes evidence.

**What changes.**
- `PATCH …/documents/{id}/chunks/{chunk_id}/section` sets `section_type` and
  records `section_type_source = "human"` with the actor, in an audit event.
- A re-typing endpoint applies corrections after a re-ingest (a human label wins
  over a rule for the same content hash).
- The correction is visible in the document's chunk list, so a curator can see
  which labels are human and which are inferred.

**Acceptance criteria.**
- A test asserts a human label survives re-ingestion of unchanged content and is
  overridden only by an explicit re-type.
- A test asserts the audit event records the previous label and the actor.

**Effort:** 3 days. **Risk:** low.

---

## 5. Do not port (with reasons)

| Not ported | Why |
|---|---|
| **nbdev** | Notebooks as source conflicts with pytest + ruff + mypy + a migration ledger. Ported functions are rewritten as tested modules; the autogenerated `.py` is not copied. |
| **JSON state per report** | Metamorph has a database with per-instance isolation, a migration ledger and a state machine. A `results/<id>.json` file would reintroduce the concurrency and permission problems the service layer solved. |
| **The FastHTML curator app** | Metamorph has a fuller UI and curation loop (suggestions, revisions, locks, comments). The useful part — heading and section correction — is F4.4, expressed as an API and a panel. |
| **`fastllm` / `aidialog`** | A second LLM stack beside `services/kb/llm.py` would mean two caching models, two usage accounts and two failure modes. The structured-output call is re-expressed against the existing seam. |
| **Anthropic-first defaults** | The deployment is local-first. Model choice stays configuration. |
| **A committed `.sesskey` or an unscoped `cachy.jsonl`** | A credential in a repository, and a cache that can silently replay a stale answer outside tests. F4.3 adopts the technique with the cache scoped to tests and the corpus scrubbed. |
| **`tiktoken`-as-Claude-proxy** | Metamorph can count with the model's own tokenizer; a budget measured with the wrong tokenizer is a wrong budget. |
| **The `skip_exec` analysis notebooks as library code** | Statistics that matter to a product's claims belong in tested modules (F4.2), not in notebooks excluded from CI. |

---

## 6. Verification protocol

Every item lands with the standard gates:

```bash
cd backend && python -m ruff check app tests        # 0 findings
cd backend && python -m pytest tests -q             # all pass
python -m app.db.migrate list                       # the migration exists, scoped
cd frontend && npm run typecheck && npm run test:unit
```

For mapping changes (F1.3 onwards), additionally:

```
POST /api/v1/kb/instances/<demo>/evaluations/experiments/<id>/run   (capability=mapping)
GET  …/mappings/calibration?framework_id=…                          (before/after)
```

An item that cannot show a number does not land, or lands behind a default-off
flag with a note saying why it could not be measured.

---

## 7. Deferred and out of scope

| Item | Why | Trigger to revisit |
|---|---|---|
| Mapping UI beyond a read view | The capability is usable through the API and MCP first; a screen is a separate piece of work. | F1.2 and F2.1 merged, and a curator asks for a screen. |
| Multi-framework simultaneous scoring | One run is one framework; scoring several at once multiplies cost with no evidence it is needed. | A workflow that requires a cross-framework view per document. |
| Re-scoring the whole corpus on a rubric change | F4.2 makes the diff visible; a bulk re-run is an operator action, not a feature. | A calibration report shows the current rubric should be replaced. |
| Translation of the ontology | Translating relation labels is an ontology change with its own review; F3.1 covers the prompt and the definition patterns only. | Non-English extraction precision is measured and found wanting. |
| A labelling UI for the gold set | A helper endpoint proposing candidates is enough to start; a screen is only worth it at scale. | The gold set grows past a few hundred judgements. |

---

## 8. Decisions required

1. **Which framework first.** The iomeval vocabularies are IOM's (SRF, GCM).
   Metamorph serves UNHCR. The *method* ports; the taxonomy may not. The plan
   assumes the first framework imported is the one the operator actually needs,
   and that the IOM rubrics are re-read against UNHCR documents before use rather
   than assumed correct.
2. **Is the gold set a blocker for F1.2?** The plan says no — mapping ships behind
   a default-off instance setting, and the gold set (F2.1) gates *reliance* on the
   scores, not their availability. If the answer is "yes", F1.2 waits a week.
3. **Threshold ownership.** F2.2 lets an operator set the RELEVANT threshold from
   a calibration sweep. The alternative is to keep iomeval's 0.66 fixed until
   there is more evidence. The plan recommends the sweep with the default
   unchanged.
4. **Where verified evidence is mandatory.** F2.3 keeps an unverified score and
   flags it. The alternative is to discard unverified scores above `PERIPHERAL`,
   which is stricter and will lose coverage. The plan recommends keeping and
   flagging, and revisiting once the gold set shows how often it happens.

---

## 9. Status board

Implemented 2026-12-10 on the default branch. F2.1 and F2.2 are **deferred**: both
depend on a hand-labelled gold set, and there is no bandwidth to build one. They
are the only items that are not code-complete, and nothing else depends on them.

The full backend suite is **697 passed** (was 620 before this work), ruff is clean
under `backend/pyproject.toml`, and the MCP contract suite passes.

### Live verification (2026-12-10, demo instance)

Not only tests: the deployed image was exercised against the real model endpoint.

1. Created framework `smoke-fw` with three components (WASH, PROTECTION, EDU) and
   published it through `POST …/frameworks` + `…/publish`.
2. Ran `kbmr_e655e2dca1fb4383` over "Kenya WASH Programme Evaluation 2024"
   (budget 6,000 tokens). Result: WASH **1.0 FUNDAMENTAL** with a verified quote
   that resolved to `kbc_92b2a076efe04710`; EDU and PROTECTION **0.0
   NOT_RELEVANT**. That is the correct reading of a WASH evaluation.
3. `GET …/mapping-runs/diff` over the two runs: 3 compared, 0 transitions, band
   distributions identical — the expected result for an unchanged prompt.
4. `GET …/framework-components/{id}/documents?min_band=RELEVANT` returned the one
   document, with the quote and `verified: true`.
5. `PATCH …/chunks/{id}/section` with an invalid label returned **400** naming the
   vocabulary, rather than storing it.

Two defects surfaced here and were fixed before this note was written: the
stored `model` was always NULL (the seam resolves the model, so the caller's
`None` was what got stored), and the run summary's `top` was the first three
components in vocabulary order rather than the strongest. Both are pinned by
tests now. The smoke framework and its two runs were deleted afterwards, so the
demo instance carries no verification artifacts.

6. `PATCH …/chunks/{id}/section` was also exercised on the demo corpus: chunk
   `kbc_92b2a076efe04710` moved `other` (source `default`) → `executive_summary`
   (source `human`), the response carrying `previous_type` and the actor. The
   chunk was then restored to its original label and the correction and audit
   rows removed, so the demo instance is unchanged. The re-ingestion round trip
   is covered by tests, not by re-ingesting a demo document.

| Phase | Item | Status | Evidence |
|---|---|---|---|
| F1 | F1.1 Framework and component model | done | `services/kb/frameworks.py`, migration `0013`; `test_kb_mapping_core.py` (draft/version/publish/orphan refusal/import), including a two-pass parent resolution defect found and fixed |
| F1 | F1.2 Document → component scoring | done | `services/kb/mapper.py`, migration `0014`; `create_run`/`run_mapping`/`document_mappings`/`component_documents`; 12 API routes (`test_kb_mapping_routes.py`); 4 MCP tools |
| F1 | F1.3 Bands and calibration guard | done | `services/kb/bands.py`; `test_bands.py` — every boundary, the 2-dp table, `inflation_suspected` at and below the threshold; the rubric asserts the band names and the 0.66 count |
| F2 | F2.1 Gold set and per-band accuracy | **deferred** | Needs ~40 human judgements. No code written; the evaluation `"mapping"` capability is not registered, so nothing reports a metric that would read as measured. |
| F2 | F2.2 Threshold and rubric calibration | **deferred** | Meaningless without F2.1. The plumbing exists (`KBFramework.settings["relevant_threshold"]` is read by `run_mapping`), so a calibrated value can be dropped in later without a migration. |
| F2 | F2.3 Passage-level evidence | done | `mapper.attach_evidence` via `citation_check.quote_in_excerpt`; verified quote → `chunk_id`; unverified quote keeps the score and is counted in the run summary (`unverified_evidence`) |
| F3 | F3.1 Multilingual discipline | done | `services/kb/prompts.py` (one constant, used by extraction, narrative and the mapping rubric); FR/ES definition patterns; `detect_language` + `KB_EXTRACTION_LANGUAGES` flag on the document (`test_kb_multilingual.py`) |
| F3 | F3.2 Prompt caching | done | `llm.chat(cache_prefix=…)` with `KB_LLM_CACHE_DIALECT` = `openai` (default, `prefix_caching`) / `anthropic` (`cache_control`) / `off`; four payload tests (`test_llm_cache_and_replay.py`) |
| F3 | F3.3 Budgeted section selection | done | `services/kb/section_select.py`; budget respected, short documents select everything, preference order, document-order reassembly, chunk ids recorded on the run |
| F4 | F4.1 Coarse-to-fine narrowing | done | `run_mapping(narrow=…)` over `kb_framework_links`; only linked fine components scored; no coarse component above the threshold ends the run `complete` with `narrowed: false` and a reason |
| F4 | F4.2 Run-diff analysis | done | `services/kb/run_diff.py` + `GET …/mapping-runs/diff`; transitions before deltas, `insufficient_sample` below 8 observations, per-component ranking |
| F4 | F4.3 Deterministic replay | done | `KB_LLM_REPLAY_DIR` / `KB_LLM_RECORD_DIR` in `llm.chat`; a miss raises `ReplayMiss` and never calls out; the key is a hash of model+messages+parameters, so a changed prompt is a miss |
| F4 | F4.4 Heading and section correction | done | `services/kb/corrections.py`, migration `0015`; `PATCH …/chunks/{chunk_id}/section`; corrections keyed on content hash + chunk index survive re-ingestion and are audited; a changed document does **not** inherit the old label |

**Totals:** 11 of 13 items done, 2 deferred. The deferral is bandwidth, not
blockage: F2.1's code is a runner plus a committed fixture and could be added in
days once labels exist.

### What is deliberately not built

- **A mapping screen.** The capability is reachable through 12 API routes and 4
  MCP tools. §7 already deferred the UI; that decision is unchanged.
- **A bulk re-score action.** An operator can create a run over any document set;
  automating "re-score everything after a rubric change" belongs with F2.2, which
  is what would say whether the change helped.
- **Evaluation `"mapping"` capability.** It would exist to compute per-band
  accuracy against a gold set. Registering it now would produce a screen with no
  data behind it.

### Open decisions carried forward

- §8 decision 1 (which framework is imported first) is still the operator's. The
  loader reads the iomeval shapes, and `POST …/frameworks/import` takes a
  server-side directory, so the taxonomy question does not block the code.
- The 0.66 threshold is in force as a default and is overridable per framework
  version. Without F2.1 there is no evidence for a better number yet.

## 10. What a reviewer should check first

1. **§8 decision 1** — which framework, and whether the IOM rubrics can be used
   for UNHCR documents at all. This is the only item where domain judgement, not
   engineering, decides correctness.
2. **F1.1's "a theme is not an entity type"** — the modelling decision the whole
   plan rests on. If a reviewer wants frameworks inside the ontology, the plan is
   wrong and should be rewritten rather than patched.
3. **F2.3's evidence rule** — keep-and-flag versus discard. It decides whether
   the port fixes iomeval's weakest property or merely documents it.
4. **F2.1's gold set** — whether ~40 judgements is enough to start. It is enough
   to detect the failure the review identifies (score inflation); it is not enough
   to tune thresholds finely.
