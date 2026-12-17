# Metamorph — the knowledge pipeline

From a URL or an upload to a card a person signs off. Each stage names what it
reads, what it writes, and the check that can stop it.

Extraction defaults to `KB_EXTRACTION_MODE=auto`: deterministic rules run first,
and the model is consulted only when the rules produced no fact, because prose
documents yield no triples from rules alone. A model endpoint improves two
stages — extraction and card prose. `KB_EXTRACTION_MODE=rules` runs without a
model at all.

---

## The stages

```mermaid
flowchart TB
  F[Fetch] --> C1{"document check<br/>is this a document at all?"}
  C1 --> T[Text]
  T --> S[Section]
  S --> FA[Facts]
  FA --> C2{"type check<br/>can this name be a thing of its type?"}
  C2 --> CS["Contradiction scan<br/>two sources · one property · different values"]
  CS -.->|review queue| RQ["Arbitration<br/>same date 0.95 · undated 0.70"]
  CS --> E[Evidence]
  E --> C3{"eligibility check<br/>has it evidence enough for a card?"}
  C3 --> CA[Cards]
  CA --> SV[Serve]
```

| # | Stage | Reads | Writes | Module |
|---|---|---|---|---|
| 1 | **Fetch** | a reference site or an upload | `kb_registry_documents` (`candidate`) | `discovery.py`, `uploads.py` |
| 2 | **Text** | the source bytes | `content_text`, `content_hash`, `crawl_metadata` | `ingestion/`, `uploads.py` |
| 3 | **Section** | the text | `kb_chunks` with `section_type` | `chunking.py`, `section_typing.py` |
| 4 | **Facts** | the text | `kb_entities`, `kb_relationships`, `kb_entity_mentions` | `extraction.py`, `entity_validation.py`, `gazetteer_discovery.py` |
| 5 | **Evidence** | the text (via a framework) | `kb_mapping_runs`, `kb_document_mappings` | `mapper.py`, `bands.py`, `citation_check.py` |
| 6 | **Cards** | graph + passages | `kb_wiki_pages`, `kb_suggestions` | `narrative.py`, `service.py` |
| 7 | **Serve** | cards, graph, chunks | — (reads) | `search.py`, `mcp/kb/` |

---

## 1. Fetch

Two doors into the same registry.

**Declared source.** A curator adds a reference site inside a knowledge base and
starts a discovery run. The crawler reads `robots.txt`, reads sitemaps and feeds,
paces requests from the site's `Crawl-delay`, and follows links within the site's
scope. Every URL is classified before it is fetched: a document URL (`.pdf`,
`.docx`, an attachment path) is queued; anything else is a page to follow at a
given depth.

**Upload.** Files a curator already holds arrive as candidates against an
`upload:<slug>` source, so the per-source filter and the review queue treat
uploads and crawls identically. A zip is expanded server-side, one member at a
time, and the response reports what was imported, duplicated, unreadable or
skipped — by name.

Discovery **never ingests on its own.** A crawl cannot silently fill the corpus;
every document is a candidate until a person accepts it.

The run's outcome is recorded (`kb_discovery_runs`) with counts per reason, so
"found nothing" is distinguishable from "refused by policy" or "blocked by a bot
challenge".

## 2. Text

Conversion produces the text everything downstream reads, plus the metadata a
reader will need later: the real title, content type, publication date if the
source states one, and the parser used.

`content_hash` is identity. The same PDF found on two sites, or uploaded twice
under different names, is one document with one set of chunks and one set of
embeddings. Re-ingesting unchanged content is skipped by comparing `ingested_hash`
against the content hash, so a document never pays for its embeddings twice.

**The document check.** Not every stored row is a document. Measured on one real
corpus: 22 RSS feeds (stored because `.xml` is a document extension), 226 listing
pages (`/country/kenya`, `/organization/fao`), site chrome and map scans with no
text layer. Each carried a chunk, an embedding and a mention of every country it
listed, so one navigation page manufactured hundreds of false "the corpus talks
about X" signals.

`document_quality.py` is the gate, and it is applied in three places — before
queueing, at admission, and in the rebuild script — so all three agree. When the
same file was ingested twice through two upload channels, it also chooses the
better conversion: reversed right-to-left text and letter-spaced text are detected
and ranked, not decided by length.

**A MIME type is not a shape.** The gate used to treat `text/xml` as "a feed",
which was true only while the corpus's XML was RSS. UNHCR serves its IATI record
files as `text/xml`, so a rebuild rejected both of them and deleted 8,956 chunks
of the only structured programme data in the corpus. The signal is now the feed
*dialect* (`application/rss+xml`, `atom+xml`, `rdf+xml`) plus the path suffixes
(`/rss.xml`, `/feed`, …); a generic XML type is a document. Measured before the
change: all 22 real feeds arrive as `application/rss+xml`, and the only
`text/xml` rows in the registry were the two IATI files.

**Structured data is converted to structure, not to prose.** An IATI activity file
(`text/xml`, 7.7 MB, 124 `<iati-activity>` records) used to fall through the
plain-text branch: the whole file became one paragraph of raw tags, the chunker
could not split it, extraction saw no sentences, and the 200 000-character prose
ceiling then dropped 97% of it without a word. XML now converts record by record:

- one `##` section per repeating record, named by the record's own title or
  identifier;
- every field as a bullet, every attribute kept (`currency: USD`, `code: 72010`),
  because a sector's code and a value's currency are the units of the fact;
- every language of a narrative — English is preferred only for the heading;
- repeated groups under one heading with a count, so twenty budgets read as twenty
  budgets, and the group heading repeats the record label so a chunk taken from the
  middle of a long record still says which record it belongs to;
- truncation stops at a record boundary and names how many records were kept.

The converted outline is then read against the **selected ontology**, not
against a hard-coded schema. The generic outline reader
(`services/kb/xml_outline.py`) matches record roots, child elements and
attributes to ontology classes, relationships and datatype properties. An
ontology term can declare its XML location with the optional `:xmlBinding`
annotation (`sector/@code`, `activity-date[type=1,2]/@iso-date`,
`:IndicatorObservation :xmlBinding "baseline || target || actual || period"`);
without one, normalized name matching is used. So uploading the UNHCR IATI
export into an instance carrying the UNHCR ontology produces
`IATIActivity`/`IATITransaction`/`Budget`/`Document`/`Indicator` facts, and the
same reader works for another ontology and another XML schema. An IATI
indicator record yields its `Indicator` node (full definition title, measure,
ascending, aggregation status, reference code/vocabulary/URI), its
`IndicatorObservation` records (baseline, target, actual with observation type,
value and reporting period), their `DisaggregationDimension` nodes, and the
edges to both the indicator and the activity. Indicator definitions have a
type-specific validation rule that accepts their statement-length names; the
other types keep the generic name guards.

**A keyed child is scoped to its record, and every XML fact keeps its source.**
A transaction reference is local to its activity — the same `transaction/@ref`
recurs across activities and even within one — so a transaction node is named
`Transaction <full activity reference> <ref>` (with an occurrence suffix only
when a ref repeats inside one activity) rather than collapsing every activity's
transaction into one node. The full reference is kept, not a shortened form:
a trailing-segment abbreviation drops the year and donor prefix, so a 2024 and
a 2025 report of the same country overlap collapse onto one node with stacked
single-valued facts. Each fact read from an element carries the rendered
element as its evidence snippet (`evidence_status="unchecked"`,
`evidence_method="xml"` — a structured source is not prose-verified), and takes
its `fact_date` and any `valid_from` / `valid_until` from the element's own date
or period children (`@iso-date`, `*-date`, `year`, `period-start`/`period-end`)
before falling back to the document's publication date.

**Identity keys give stable nodes and cross-document merges.** An ontology class
may declare `owl:hasKey` (or `:keys "a, b"`) on one or more of its properties.
During indexing, the document's property facts provide the key values before
entities are resolved: an entity whose complete key matches an existing node is
merged into it even when the document uses a different title (the alternate name
is recorded as an alias), and a new entity receives a deterministic id derived
from its type and key values. Incomplete keys fall back to name/alias matching.
This is what lets the same IATI activity, organisation or country reported by
two documents resolve to one node rather than two look-alikes.

**Validity intervals separate change over time from contradiction.** A property
fact may carry `valid_from` / `valid_until` (extracted when the text states a
reporting period or validity window, otherwise null). Two facts for the same
entity/property and different values conflict only when their validity windows
overlap (`basis=overlapping_intervals`, conflict kind `temporal_inconsistency`);
disjoint windows are supersession, so the earlier fact is marked stale instead.
Same-date and undated comparisons keep working as before when no interval is
present.

**Model chunks are cached by prompt.** Each model extraction call is cached in
`kb_llm_cache` under a SHA-256 of the model name and the full prompt (chunk
text, ontology vocabulary, budgets, evidence instructions). Re-extracting after
raising `llm_max_chunks` or the time budget reuses the chunks already read; an
ontology change or a different model changes the prompt and misses the cache.
`KB_LLM_CHUNK_CACHE` (default `on`) disables it deployment-wide.

**The model pass reads the whole document unless told otherwise.**
`llm_max_chunks` and `llm_budget_seconds` default to `0` (auto): the ceiling is
every chunk the document has, and the time budget is derived per document from
its chunk count and the measured median latency of recent extraction calls
(`usage.extraction_seconds_per_chunk`), with 25% headroom and capped by
`KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS` (default 7,200 s). A positive value
pins either setting. The resolved ceiling and budget are recorded in `coverage`
(`chunk_ceiling`, `budget_seconds`, `auto_resolved`), and `coverage.chunks_coverage`
reports the chunk share separately from the character share in `coverage.coverage`.
A budget stop is recorded as partial coverage (`degraded`), not as an extraction
failure.

**Ontology constraints are enforced at the extraction/index boundary.** See the
ontology guide for `owl:disjointWith`, irreflexive/asymmetric relationships,
allowed values and patterns, and required properties surfaced in the ingestion
report.

**Model facts need a quote found in the chunk.** The extraction prompt asks the
model for a short verbatim quote supporting every entity, triple and property.
The deterministic verifier (`services/kb/evidence_verifier.py`) checks that
quote against the chunk text: exact match after whitespace collapse, then a
fuzzy match after Unicode NFKC, case-folding and punctuation normalisation. A
relation's quote must name both ends (or both ends must sit within a short
window around the quote). A fact whose quote is not found is **held**: it is not
written to the graph and appears under *Rejected candidates* with code
`evidence_not_found` (or `evidence_relation_ends_missing`), carrying its
candidate payload so a curator can inspect or restore it. Accepted facts keep
`evidence` (the quote), `evidence_status` (`verified`, `verified_fuzzy`,
`missing`, `unchecked`), `evidence_method`, `chunk_index` and `origin`; property
facts project this to `kb_facts` (`evidence_text`, `evidence_status`,
`evidence_method`, `evidence_chunk`), and relationships record it in
`provenance.evidence` / `provenance.evidence_spans`. The policy is
`KB_EXTRACTION_EVIDENCE_POLICY` (or the per-document `evidence_policy`):
`verify` (default: check supplied quotes, keep missing ones flagged), `require`
(also hold facts without a quote), `off`.

**Re-indexing replaces a document's contribution rather than stacking on it.**
A forced re-index first retires what the document previously wrote: its facts in
an entity's property history, its provenance on relationships (relationships
sourced only by it are deleted), and its `kb_facts` rows. Entities are not
deleted in that pass — a node the new extraction still produces keeps its id and
curation — but a `proposed` node left with no document, no properties, no edge
and no card is pruned, and open suggestions naming it are dismissed with that
reason. A same-value fact on re-index refreshes the kept history entry with the
new run's evidence, date and validity, so a fact written before evidence existed
gains its snippet.

**One document disagreeing with itself is not a contradiction.** The indexing
recorder skips a conflict whose two facts come from the same document, matching
the scan's `doc_count < 2` suppression: repeated elements and period
observations from one structured source are extraction shape, not two sources in
disagreement.

A ceiling of 12 M characters per document applies to structured data
(`KB_DISCOVERY_MAX_STRUCTURED_CHARS`, and `XML_MAX_CHARS` in the converter), sized
to hold a full reporting file; prose keeps its 200 000-character limit and now
says when that limit bites. Measured on `unhcr-activities-2025-reloaded.xml`: 7.7
MB → 8.7 M characters, 124 sections, 8 588 chunks all embedded, no mid-record
truncation, 0.15% of chunks a single short fact rather than a fragment. Both entry
paths convert identically — the crawl path in the API process, the upload path in
the `kb-io` worker — which is why the workers are restarted with the API after an
upgrade (see `OPS.md`).

## 3. Section

Text is chunked for retrieval and labelled by section (`findings`, `methodology`,
`recommendations`, …) from heading rules. The label is what lets an agent ask for
"the methodology" rather than a chunk index.

A section label is a hint, not a verdict: a curator can correct one, the
correction survives re-ingestion (`kb_chunk_corrections`), and the human label
wins over the rule.

## 4. Facts

Extraction decomposes text into ontology-bound facts. Only types, properties and
relationships the instance's ontology declares may become facts; anything else is
an *unmapped signal* (`kb_unmapped_signals`) for a curator to review, never an
invented node.

Three passes, in order of cost:

1. **Structure.** A typed heading (`## Country: Kenya`), a table with columns the
   ontology knows, a definition sentence, a key–value line. Nearly free, and high
   precision because the document said what it meant. The separator has to be a
   separator: `:` always, and a dash only when it stands free (`## Country — Kenya`).
   A hyphen inside a word does not split, because `## budget-line (5) — The UN
   Refugee Agency` would otherwise declare type `budget` with the name
   `line (5) — The UN Refugee Agency` — accepted, since `Budget` is a real type,
   then rejected downstream for starting in lower case. Structured XML made that
   constant: a handful of rejected entities per record file.
2. **Vocabulary.** A scan for names the deployment already knows — countries,
   places, agencies, armed groups, donors (`gazetteer_discovery.py`). This is what
   recovers documents that have no structure at all: on one corpus 1,424 documents
   had no line breaks, and 2,749 of 2,671 extracted documents declared no entity
   while naming a dozen countries in prose.
3. **A model** (`KB_EXTRACTION_MODE=llm` or `auto`). The only pass that produces
   facts and relationships from unstructured prose. Measured: ~60 seconds per
   document, 45 triples from a 10-document sample.

**The type check.** Every name is validated against the shape its type actually
takes (`entity_validation.py`): a Person is two to four capitalised tokens
starting with a known given name; a Settlement is a place and not a country, a
person or an armed group; an `InterventionType` must be one of the ontology's
declared category labels. Universal guards reject dates, quantities, clauses and
sentence punctuation for every type. This exists because relation slots used to
decide types: "funded by November 2022" made a date a Donor.

A fact survives only if both operands are entities the document establishes, not
substrings a regex captured.

### The three tiers

The graph is not one kind of claim. Every node is in exactly one tier:

| Tier | Meaning | Can carry a card |
|---|---|---|
| `proposed` | an assertion: the extractor stated something | yes, if the eligibility gate passes |
| `mentioned` | a name the text uses, found by the vocabulary scan | not until promoted |
| `rejected` | cannot be a thing of its type; kept with its reason | no |

Promotion (`POST /mentions/promote`) turns a name attested in five or more
documents into an assertion, with the count in its provenance. Rejection is
reversible (`POST /entities/{id}/restore`), which is why a heuristic may reject
and a person may disagree.

**Relationships are off by default.** A rule that looks for "X verb Y" cannot
tell a statement from a sentence fragment: on 1,851 documents it produced 139
edges of which about four were true ("Due to the increase comparedTo Class I
systems", "Faso targeting mainly nomad refugees partOf Mali"). `KB_EXTRACTION_PROSE_RELATIONS=on`
restores it for a corpus whose prose is regular enough to trust.

## 5. Evidence (framework mapping)

This answers a different question from the graph: not *what does the corpus
assert* but *which documents are evidence for objective X, and how strongly*.

A **framework** is a versioned vocabulary imported from its published files and
immutable once published. A **component** is a dimension to classify a document
along ("GCM objective 7") — deliberately not an ontology entity type, because an
entity is something the corpus talks about and a component is a question asked of
it.

Scoring a document produces one row per (document, component):

- a **score**, and a **band** derived from that score **by code** — never accepted
  from the model, so the mapper, the API and a run diff cannot disagree about a
  boundary;
- the **passage** the score rests on, above a relevance threshold, verified against
  the text the model actually read. An unverifiable quote keeps the score but is
  marked unverified;
- the **run**, so a re-run is a new row and two runs can be diffed by band
  transition rather than by delta alone.

A run that loses the model, names an unknown component, or returns unparseable
JSON is marked `failed` with the reason — never a zero, which would read as
"irrelevant" and libel a document the model never saw.

## 6. Cards

The suggestion engine proposes; a person decides. There are six kinds of
suggestion:

| Type | Proposes |
|---|---|
| `new_card` | Create a card for an entity |
| `card_update` | Refresh a card whose evidence grew |
| `entity_merge` | Merge two nodes that look like the same thing. Similarity only nominates a candidate; a second model turn (`merge` / `distinct` / `uncertain`) must confirm the two names denote the same entity before the proposal enters the queue, and a candidate it does not confirm is withheld and audited as `merge_proposal_withheld`. Names differing only by an ordinal or an identifier token (like `Transaction AME-RB 1` vs `… 2`) are siblings, not aliases, and are not proposed at all |
| `ontology_refinement` | Add a property or type that kept appearing unmapped |
| `contradiction` | Two sources disagree on a dated value |
| `citation_issue` | A card states something its sources do not support |

**The eligibility gate.** A card is a claim published to a reader, so it is only
proposed when all of these hold (`eligibility.py`):

- the name passes the type check;
- the entity has a populated property or at least two typed relationships — or is
  a name-only entity attested in 50+ documents;
- those facts come from at least two distinct documents;
- the template's own contract is met (an outcome-evidence card requires an
  intervention category, not any node typed as one).

**Creating a card is never automatic.** `auto_accept` applies `card_update` only.
A new card asserts that a concept exists and that the corpus has something to say
about it, which only a person can weigh.

Once a card exists, generation is per section: the evidence pool covers the entity
*and its neighbourhood*, is ranked by section vocabulary, and is partitioned so no
fact appears in two sections. Prose is grounded — every factual sentence carries
the evidence marker it came from, and a sentence that cites nothing is dropped.

A card section reports its `mode`: `narrative` (generated prose), `evidence`
(deterministic fallback, no model), or `gap` (no evidence). An empty string would
read as "there is nothing on this subject" when the truth may be that the model
was unreachable.

## 7. Serve

Cards, graph and chunks are served three ways: the API, hybrid search, and the MCP
server.

Retrieval is lexical + semantic, fused by reciprocal rank, then re-scored by a
cross-encoder when one is configured. Each result says which retrievers found it
and whether the reranker ran, so an empty result reads as "nothing here" rather
than "unknown".

---

## What the pipeline does not do

- **It does not infer relationships it was not told.** No transitive closure, no
  "if A is in B and B is in C then A is in C". The graph holds what documents
  state.
- **It does not invent ontology terms.** A label it cannot map becomes a signal.
- **It does not overwrite a curator.** A hand-edited section is skipped by
  regeneration unless forced; an approved card is not rewritten by a refresh.
- **It does not claim more support than it can show.** An unverified quote keeps
  its score and loses its trust.

---

For the schema, see [DATABASE.md](./DATABASE.md). For the review loop, see
[CURATION.md](./CURATION.md). For the runtime topology, see
[ARCHITECTURE.md](./ARCHITECTURE.md).
