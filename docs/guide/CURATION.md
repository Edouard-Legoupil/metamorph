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

## 7. What is audited

`kb_audit_events` is append-only and records every state transition with an actor,
a target and structured detail — document status changes, extractions, index runs,
suggestion creation and resolution, card creation, edits, approvals, regenerations,
ontology publications, member changes.

It is the record to read when the question is *who decided this, and on what
evidence*. `GET /instances/{id}/pulse` surfaces the recent and the notable
without paginating the whole log.

---

## 8. What curation is not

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
