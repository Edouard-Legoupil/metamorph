# Metamorph — curation and review

Metamorph never publishes on its own. The graph proposes, a person decides, and the
decision is recorded. This page describes the loop a curator actually works in —
the queue, the card, and the rules that protect their judgement from being
overwritten.

---

## 1. Who can do what

Four roles, eighteen permissions (`backend/app/core/authz.py`). The matrix is
asserted by tests, not by this page.

| | viewer | editor | admin | owner |
|---|---|---|---|---|
| Read, search, see activity | ● | ● | ● | ● |
| Review / ingest / extract documents | | ● | ● | ● |
| Edit card text, lock a card | | ● | ● | ● |
| Manage typed relations | | ● | ● | ● |
| **Approve a card**, resolve a suggestion | | | ● | ● |
| Edit the ontology, manage sources and members | | | ● | ● |
| Delete the instance | | | | ● |

The line that matters: **an editor may write a card but not approve it.** Approval
is what a card's signature means, so it sits with the roles that own the
vocabulary and the sources. If that is the wrong line for an organisation, it is
one table in `authz.py` — say so, because it is a policy decision, not a detail.

---

## 2. The queue

Everything the system wants to change arrives as a suggestion (`kb_suggestions`).
Six kinds, all reviewed the same way — accept, dismiss, or (after the fact) revert:

| Kind | What accepting does |
|---|---|
| `new_card` | Creates a card for an entity from its template |
| `card_update` | Regenerates a card from evidence it does not yet cite |
| `entity_merge` | Folds one node into another, keeping both provenances |
| `ontology_refinement` | Publishes a new ontology version adding a property or type |
| `contradiction` | Records which of two conflicting values a curator accepts |
| `citation_issue` | Flags a card section that states what its sources do not support |

The queue is ordered by confidence, and confidence is an **evidence score**, not a
popularity count: a log-scaled function of document attestation, properties and
typed relationships, capped below the auto-accept threshold.

### Why a suggestion was not made

An empty queue is a claim. `generate_suggestions` audits the reasons it withheld
proposals (`suggestion_withheld_summary`), so "nothing to review" is never
indistinguishable from "the gate is misconfigured". The reasons are ordinary
sentences:

- *"name does not fit Settlement: a person is not a place"*
- *"supported by 1 document(s); 2 required"*
- *"no populated property and fewer than 2 typed relationships; a name-only entity
  needs 50 supporting documents, found 12"*
- *"template requires one of the relationships: funds, fundedBy, allocatedTo"*

That last one is the pattern worth understanding: a template can declare what a
card of its kind must rest on. An *Outcome Evidence* card is a synthesis for an
intervention category, so a node that is not one cannot be its subject — however
many documents mention it.

### Decisions stick

- **Dismissal is final** for that entity. The engine treats `dismissed` as
  answered, so a card a curator turned down is not re-proposed on the next run.
- **Deletion is a decision too.** Deleting a card records a dismissal, so the next
  suggestion run does not recreate what someone removed on purpose.
- **Auto-accept never creates a card.** `POST /suggestions/auto-accept` applies
  `card_update` only. A new card asserts that a concept exists and that the corpus
  has something to say about it; that is a person's call.
- **Re-ingestion and re-extraction are watched jobs with an ingestion report.**
  Clicking *Re-ingest & re-index* or *Save & re-extract* in a document's modal
  queues a background job and opens a progress modal (stage text and percentage:
  chunking, embedding each chunk, model-read chunks, graph indexing). Closing the
  page does not stop the job. On completion the modal shows the extraction
  summary plus an ingestion report: checks (`ok`/`warning`/`attention`),
  prioritised recommendations (for example raise `llm_max_chunks` or
  `llm_budget_seconds` when coverage was truncated, switch `mode` to `auto`/`llm`
  when rules produced no fact, widen `KB_EXTRACTION_LANGUAGES` when the language
  is unsupported), and an ordered *What to look at* list (coverage line, rejected
  candidates and their reasons, unmapped signals, per-chunk reads, the extracted
  Markdown). Parameter recommendations can be loaded into the per-document form
  with one click and re-run. The same report is always available in the document
  modal and from `GET …/documents/{id}/ingestion-advice`.
- **Contradictions carry a stable conflict kind.** Beyond the detection basis
  (`same_date`, `overlapping_intervals`, `single_valued_relation`, `undated`),
  every contradiction suggestion payload has a `conflict_kind`:
  `numerical_discrepancy` (both values numeric and different),
  `temporal_inconsistency` (overlapping validity periods disagree),
  `single_valued_conflict`, or `source_contradiction`. The suggestion detail and
  summary use it, and API consumers can filter/group on it without parsing
  prose. Disjoint validity periods are change over time, not contradictions.
- **A contradiction needs two sources.** The indexing-time recorder skips a
  disagreement whose facts come from the same document; the scan suppresses
  single-document disagreement (and set-valued properties). Disjoint validity
  periods are change over time, not a contradiction.
- **A merge candidate needs a second model turn.** Similarity nominates a
  candidate but never confirms one: a model is asked `merge`, `distinct` or
  `uncertain` on the two names and type before a proposal is queued. A candidate
  the review does not confirm — or that cannot be reviewed because no model is
  configured — is withheld, audited as `merge_proposal_withheld` with the verdict
  and rationale, and the new node keeps its `low_confidence_merge` flag.
  `KB_MERGE_REVIEW=false` reverts to similarity-only proposals; a suggestion
  created earlier than this review shows its review status as `unreviewed` in
  `GET /suggestions`. Tool: `scripts/withdraw_merge_suggestions.py`.
- **Merge proposals ignore generated record names.** Two names that differ only
  by an ordinal suffix or by an identifier-like token (a token with a digit or a
  separator: `24-GOV-US-013`, `AME-RB`, `2025`) name different rows and are not
  proposed as aliases; a paraphrase that changes at most one ordinary word per
  side still is. `scripts/withdraw_merge_suggestions.py --instance kbi_...`
  reports pending merges whose nodes no longer exist, whose names the guard now
  rejects, or that never passed the second-turn review (a pending suggestion
  whose `payload.review.verdict` is not `merge`), and `--apply` dismisses them
  (dismissed, not deleted, and audited).
- **Evidence quotes are verified before a model fact enters the graph.** Every
  model-extracted fact carries its quote and verification status; a quote not
  found in the source chunk is held as `evidence_not_found`, and the modal shows
  the status and quote beside each triple/property fact. Switch the per-document
  `evidence_policy` to `require` to hold facts the model returned without a
  quote, or to `off` to disable the check. A fact from a structured XML source
  has no prose quote: its evidence snippet is the rendered element it was read
  from, marked `evidence_status="unchecked"` and `evidence_method="xml"`, and
  the document detail shows it as a neutral `structured source` badge rather
  than an `unchecked` warning.
- **A rejected candidate can be restored.** Extraction validation rejects names
  that cannot be things of their type; the document modal lists them under
  *Rejected candidates* with a **Restore** button. Restoring moves the candidate
  into the accepted facts, writes it into the graph (entity, relationship or
  property fact), records an audit event, and stores an override on the
  document (`crawl_metadata.restored_rejections`) so later re-extraction or
  re-ingestion does not reject it again. The original rejection reason is kept
  in the override record. Older records without a stored candidate can still
  restore entity rejections; triples and properties require one re-extraction
  first so the candidate payload is recorded.
- **A contradiction decision is written to the graph, not only to the queue.**
  Accepting a `contradiction` marks the chosen fact `arbitration="chosen"` and the
  others `arbitration="rejected"` — in the entity's property history and in the
  indexed `kb_facts` rows (`arbitration_suggestion_id`, `arbitrated_at`,
  `arbitrated_by`, indexed by `ix_kb_facts_arbitration`). For a single-valued
  relation contradiction, the winning edge is `confirmed` and the losing edge(s)
  `rejected`, with the decision recorded in their `provenance.arbitration`.
  Rejected facts and rejected edges are excluded from cards, narratives,
  eligibility checks, graph views, MCP queries and subsequent contradiction
  scans; reverting the suggestion restores the previous arbitration and edge
  states. The decision and its reason are stored in the suggestion payload and
  the audit log.

---

## 3. The card

A card is a set of named sections (from its template), each with prose, citations,
and a `mode`:

| Mode | Means |
|---|---|
| `narrative` | Generated prose, grounded in the cited evidence |
| `evidence` | Deterministic fallback: the extracted facts, because no summary was produced |
| `gap` | No indexed evidence supports this section yet |

`mode` travels with the content on purpose. An empty string would read as *"there
is nothing on this subject"* when the truth may be that the model was unreachable.

### Graph nodes and section links

A card is built on one or more graph nodes: its **primary node** (the entity the
card is about) plus any additional linked nodes (a country card supported by its
settlements and operations). In the card editor you add or remove linked nodes
from the node bar.

Each section can be linked to specific graph nodes and properties. A link is
either a whole node (all its recorded properties and direct relationships) or a
single property on a node. When links are set, the section draws its evidence —
for both the narrative summary and the facts-only fallback — from exactly those
links; an unlinked section keeps the automatic topic-matching selection. Links
are saved immediately when edited; regenerate the section to rewrite its text
from the new links.

### Editing a template: graph sources and ontology fields

A template section's **graph sources** and **ontology fields** are multi-select
pickers built from the knowledge base's current ontology — no free-text typing
required:

- *Graph sources*: tick one or more ontology entity types (each adds a
  “`<Type> nodes`” source, and an existing phrase that mentions a type shows as
  ticked), or add custom sources such as `entity properties`.
- *Ontology fields*: tick several properties of the selected entity type and
  relationships declared by the ontology in the same section; selected fields
  appear as removable chips, and a field not declared for the type is flagged
  in red so it can be removed or the entity type changed.

Both pickers support filtering. The same pickers are used in the guided AI
template creation flow.

### Exporting and importing a card definition

A card template can be downloaded as a YAML file (`.yaml`) and imported into
another knowledge base. YAML is the format because a definition is mostly prose
(section instructions and curation notes), the authored knowledge-card
definition is already YAML, and the file stays readable in a diff or a review;
JSON is accepted too since YAML parses it.

One definition:

```yaml
kind: metamorph.card-template
apiVersion: metamorph/v1
template:
  entity_type: Country
  card_code: KC-COUNTRY
  name: Country Profile Card
  description: A concise profile of a country.
  sections:
    - key: overview
      name: Overview
      word_limit: 300
      instructions: |
        Summarise the country's identity in two paragraphs...
      graph_sources: [entity properties]
      fields: [iso3, population]
      curation_note: Check the figures against the latest source.
      live: false
  eligibility:
    min_documents: 1
    required_any_properties: [iso3]
```

A bundle of every template uses `kind: metamorph.card-template-list` with a
`templates:` list. `is_default`, row ids and timestamps are deliberately not
part of the file: an imported template is created as a new custom template.

In **Card templates**, **Export all (.yaml)** downloads the bundle, each
template card has **Export .yaml**, and **Import (.yaml)** validates a file
against the target instance's ontology and compliance rules before showing a
preview; a real import is all-or-nothing and creates nothing while any
definition has an error. Eligibility names (required properties/relationships)
are checked against the ontology as well.

### Editing

A section can be replaced by hand. The edit is recorded as `generated: false` with
`edited_by`, and the section is **protected**: later regeneration skips it unless
forced. That protection is the difference between a tool a curator will invest in
and one that will overwrite their work at 3 a.m.

### Versions and discussion

Every change — generation, edit, approval, revert — writes a revision with a
change type and a summary (`kb_page_revisions`), and a version can be restored.
Discussion (`kb_page_comments`) can be anchored to a section, so a remark about a
claim sits next to the claim.

### Locking

A card can be locked with a required comment, so two curators do not edit the same
card blind. The lock does not expire and does not block anyone: unlocking takes a
`force` flag, and locking takes `card.lock`, which an editor has. It is a signal
recorded in the audit log, not a permission — which is deliberate, because a lock
that actually stops an admin is a lock that will be broken by a database edit.

### Approval

Approval is a separate decision from writing. Once approved:

- the card is not rewritten by a background refresh; it is reported as **needing
  review**;
- any ontology change that affects it marks it **stale**, with the impact listed;
- regeneration can still replace it, but only when a person asks for it
  explicitly.

---

## 4. Claims and citations

A card section is grounded: every factual sentence carries the evidence marker it
came from, and a sentence that cites nothing is dropped before the card is saved.
The three checks, in increasing strictness:

1. **Markers present.** The prose must reference the numbered evidence it was
   given.
2. **Quotes verified.** When a framework score carries a passage, or a section
   claims a quote, the quote is checked against the text the model actually read
   (`citation_check.quote_in_excerpt`). An unverifiable quote keeps the score and
   loses its trust — it is marked, not deleted.
3. **A second reading, on request.** `POST …/sections/{key}/verify` re-reads a
   section against its sources and raises a `citation_issue` suggestion when it
   finds a claim the evidence does not support.

The third is deliberately a suggestion and not an automatic edit. A checker that
rewrites prose is a checker nobody trusts twice.

---

## 5. Freshness

Two clocks, both explicit:

- **Evidence freshness.** A card is stale when the documents informing its entity
  are a superset of the ones it cites. Drafts can be regenerated automatically;
  approved cards are named, not rewritten.
- **Rule freshness.** A rule says *"a card of this type older than N days is
  stale"*, and a run marks the cards it catches (`kb_resource_freshness`). The
  rule is data, so a population card can expire in six months while an
  institutional profile runs for two years.

A fact superseded by a newer dated source stays in the entity's property history,
marked `stale`, rather than being replaced. A reader is entitled to know the
figure changed, not just what it changed to.

---

## 6. The ontology loop

Unmapped signals are the raw material: a table column, a key, or a relationship
the ontology does not declare. A signal that recurs above a threshold becomes an
`ontology_refinement` suggestion, which is a patch to the ontology — and accepting
it **publishes a new ontology version**.

Three rules make that safe:

- A version is immutable. Editing publishes; it never rewrites a version a card
  was built against.
- A refinement names the type its evidence came from. A label with no type context
  is not proposed at all, because "add *Reviewer Comments* to every Entity" is a
  schema change nobody can judge.
- Publishing reports the impact: which templates and cards are affected, and how
  many are now stale.

---

## 7. Frameworks and document mapping

A strategic framework is a versioned vocabulary of objectives used to classify
documents — separate from the ontology, which describes entities and facts. The
workspace's **Manage → Frameworks** tab is the interface for it: list or create a
framework (or import an iomeval-style vocabulary directory, or import a framework
definition file exported from another knowledge base), add nested components,
publish the version (immutable once published), then select ingested documents
and run a scoring pass. Components can be pasted in bulk, one per line as
`code | title | description | level | parent code`: `None`, `null`, `-`, `—` or a
blank cell means no parent / no level, a non-numeric level cell (such as
`Impact` or `Outcome`) is kept as the component's `metadata.kind` and the level
is inferred from the parent chain, and a parent code not present in the rows or
the framework is refused with the row named. Each score carries a relevance band
derived by code
(`NOT_RELEVANT` → `FUNDAMENTAL`) and, above `PERIPHERAL`, the quoted passage it
rests on, marked verified or unverified against the text the model read. The run
summary reports per-document top components, the band distribution and whether
inflation is suspected; clicking **Which documents?** on a component lists the
documents scored against it, strongest first.

Several frameworks can coexist in one knowledge base. Tick more than one
published framework in the framework list (or in the scoring card) to score the
same documents against all of them in one pass — each framework gets its own
mapping run and its own scores, never blended. A framework is edited as a draft:
**Edit details** renames or describes it, component rows can be edited inline
(code, title, description, level, parent) or deleted with their descendants, and
a published version stays immutable — **New version to edit** clones it into the
next draft version (components, parents and crosswalk links included) for the
next round of edits. **Export JSON** / **Export YAML** download a portable
`metamorph.framework/v1` definition keyed by component code (no database ids);
**Import framework → Import as draft** reads that file back in any knowledge
base, landing as an editable draft and creating the next version when the slug
already exists.

## 8. What is audited

`kb_audit_events` is append-only and records every state transition with an actor,
a target and structured detail — document status changes, extractions, index runs,
suggestion creation and resolution, card creation, edits, approvals, regenerations,
ontology publications, member changes.

It is the record to read when the question is *who decided this, and on what
evidence*. `GET /instances/{id}/pulse` surfaces the recent and the notable
without paginating the whole log.

---

## 9. What curation is not

- **It is not moderation of a feed.** Nothing arrives in a stream to be approved;
  the corpus is finite and the queue is derived from it.
- **It is not a merge queue you can rubber-stamp.** Merging two nodes changes the
  provenance of both, and a bad merge is not undone by a later suggestion.
- **It is not optional for publication.** There is no setting that lets cards be
  created without a person. `auto_accept` covers updates to cards that already
  exist.

---

For the schema behind all of this, see [DATABASE.md](./DATABASE.md). For the
stages that produce the queue, see [PIPELINE.md](./PIPELINE.md).

---

## Reading an extraction and tuning it per document

Every document's details view (Registry → **Details**) opens the ingestion
record in a modal:

- **Extraction record** — method, version, coverage (chunks/characters read,
  truncation, time-budget stop), per-chunk yields, the actual **triples**
  recorded (subject, predicate, object, types, confidence), property facts,
  declared entities, rejected candidates with their reasons, unmapped signals,
  graph-registration counts and the extraction history.
- **Per-document extraction parameters** — the deployment defaults are shown;
  overriding a value applies to this document only. **Save & re-extract** saves
  the overrides, runs extraction with them, re-indexes the document and records
  a new extraction version. **Re-extract with saved parameters** does the same
  without changing the overrides.

The curated loop is: run with defaults, open the extracted Markdown and the
recorded triples, then tune only the document that needs a deeper or cheaper
read. The detailed parameter list and defaults are served by
`GET /api/v1/kb/extraction/params`.
