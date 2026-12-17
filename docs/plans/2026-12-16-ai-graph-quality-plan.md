# Knowledge-graph quality for AI use — specification and plan (2026-12-16)

Seven issues found by reviewing the `kb_unhcr_test` graph (16,148 entities,
68,134 relationships, 98,151 facts) through the MCP/API surfaces an agent sees.
Each entry states the problem, the change, and the measurable check.

## 1. A transaction node must be scoped to its activity

**Problem.** IATI `transaction/@ref` is local to an activity, not globally
unique: in the reference file 309 refs occur on more than one activity (up to
142 times). The reader named the node `Transaction <ref>`, so every activity's
transaction with that ref collapsed into one node: `Transaction 24-GOV-US-013`
carries 139 stacked `transactionValue` facts. 283 of 2,217 transaction nodes
have multi-valued single-valued properties.

**Change.** `xml_outline._child_entity_name` names a keyed child of an
`IATITransaction` (and any class whose tokens include `transaction`) as
`Transaction <activity-short-ref> <ref>`. Existing names remain readable; the
identity is `(activity, ref)`.

**Check.** Re-extracting the IATI file yields one node per `(activity, ref)`
and no transaction with more than one `transactionValue` per source document.

## 2. Every fact must carry the source snippet it came from

**Problem.** 97,993 of 98,151 facts have no `evidence_text`, `evidence_status`
or `evidence_chunk`: only the LLM path writes evidence. The deterministic XML
reader discards the element it read a fact from, so an agent cannot verify or
cite those facts.

**Change.** `xml_outline._fact` attaches `evidence` (the rendered element:
`tag (attrs): text`, bounded to 500 chars), `evidence_status="unchecked"` (the
structured source is not prose-verified) and `evidence_method="xml"` to every
fact emitted from an element (binding, fallback, and inherited properties).
`service._evidence_from_item` already copies those fields into property
history and `kb_facts`.

**Check.** After re-extraction every XML-derived fact row has non-null
`evidence_text` and `evidence_status`; the observe defect "facts without
evidence" reports 0.

## 3. Facts need their validity interval, not only a publication date

**Problem.** `valid_from` is populated 0 times and `fact_date` is the document
publication date for all 98,151 rows, even for facts whose XML element carries
a date (`transaction-date/@iso-date`, `period-start/@iso-date`, `year`). An
agent asking "what was true in 2024" gets publication-time values only.

**Change.** `xml_outline` derives the record date from the element itself
(`iso-date` attribute, a `*-date` child's `@iso-date`, `year`, or the nearest
`period-start`/`period-end` in the node) and passes it as `fact_date`; a node
with a period gets `valid_from` / `valid_until` from those elements. The same
date fields are copied by `_evidence_from_item` onto the fact history.

**Check.** After re-extraction transaction and observation facts carry the
transaction/period dates in `fact_date`, and observation facts carry
`valid_from`/`valid_until`.

## 4. MCP graph tools must agree with the API on graph tiers

**Problem.** The API `graph_view` excludes `rejected` and `mentioned` nodes;
MCP `find_entities`, `list_entities`, `lexical_search`, `get_entity` and
`related_entities` return mentioned nodes as if they were asserted, and some
omit `status`. An agent cannot tell a vocabulary mention from an assertion.

**Change.** MCP entity queries default to `status NOT IN ('rejected',
'mentioned')`, accept `include_mentioned: bool = False`, always return
`status` (and `confidence`/`provenance`), and `get_entity` / `related_entities`
filter edges and neighbours to the same tiers.

**Check.** `kb_find_entity` on a mention-only name returns empty by default and
returns the node with `status="mentioned"` when `include_mentioned=True`.

## 5. Give agents a fact-first retrieval surface

**Problem.** The graph is reachable from MCP only by exact/ILIKE name or id.
`get_entity` edges carry ids and predicates but not the neighbour's name, so an
agent needs N+1 calls; there is no query over `kb_facts` (value, date,
evidence, source).

**Change.**
- `queries.find_facts(term, entity_type=None, limit=...)` searches
  `kb_facts` joined to `kb_entities`, excluding stale/orphaned/arbitrated-out
  facts and rejected/mentioned entities, returning entity name/type, property,
  value, `fact_date`, validity, evidence text/status, source document, confidence.
- New MCP tool `kb_find_facts(query, entity_type=None, limit=20)`.
- `get_entity` edges include `other_name`, `other_type`, `other_status`,
  `confidence` and `provenance`; `list_entities` includes `provenance`.

**Check.** `kb_find_facts("actual")` returns Indicator facts with their period
dates and evidence; a `kb_get_entity` edge names its neighbour.

## 6. Measurements must not dominate the entity graph

**Problem.** 11,857 `IndicatorObservation` nodes (74% of the graph) and 7
`DisaggregationDimension` nodes represent measurements, not entities. An agent
listing/browsing entities sees measurements first and the graph is ten times
larger than it needs to be.

**Change — REVERTED after the first re-extraction (2026-12-16).** The folding
was implemented and passed its unit tests, but on the real IATI file it was
wrong: the `Indicator` node is the *shared definition* (one node per indicator
across 123 activities), while each observation is scoped to one activity, one
period and one disaggregation slice. Folding 11,857 observations into 71
indicator nodes stacked every activity's numbers on the same indicator, and
the indexing-time contradiction recorder queued **116,179** contradictions
between values that were never competing (different activities, different
periods). Observations therefore stay as nodes (each keyed to its activity).
The structural fix, if revisited, is an activity-scoped observation key or a
qualified measurement node — not folding onto the shared indicator.
Retained from this item: the observation/period facts still gained evidence,
dates and validity (items 2 and 3).

**Check (as reverted).** The extracted outline still yields
`IndicatorObservation` nodes, and a re-extraction produces no single-document
contradiction suggestions.

## 7. Reports must expose provenance and evidence coverage

**Problem.** Provenance exists on entities (every node has documents/sources,
confidence) and now on facts, but MCP list results omit it, and the Observe
screen reports no defect for facts with no evidence or for collapsed
single-valued properties.

**Change.**
- MCP `list_entities` returns `provenance` and `confidence`.
- Observe `defects` gains `facts_without_evidence` and
  `multi_valued_single_facts`; `findings` emits a warning when either is
  non-zero, with the count and where to look.
- `Fact` evidence status `unchecked` with an `evidence_text` is shown as its
  own neutral badge in the document detail evidence cell (`structured source`).

**Check.** Observe on a graph with missing evidence emits
`graph.facts_without_evidence`; MCP `kb_list_entities` payload includes
`provenance`.

## Status board

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Transaction node scoped to its activity | done | `xml_outline._child_entity_name`; `test_kb_xml_outline.py::test_a_transaction_node_is_scoped_to_its_activity`, `::test_a_ref_repeated_within_one_activity_is_still_two_nodes`; `entity_validation` transaction record rule (`test_kb_entity_validation.py::test_an_activity_scoped_transaction_name_survives_validation`) |
| 2 | Every fact carries its source snippet | done | `xml_outline._node_evidence`, `_fact`; `test_kb_xml_outline.py::test_every_fact_carries_its_source_element_as_evidence`; re-index refreshes same-value evidence (`test_kb_bulk_indexing.py::test_a_same_value_fact_gains_new_evidence_on_reindex`) |
| 3 | Facts carry validity interval and record date | done | `xml_outline._node_date` / `_node_validity`; `test_kb_xml_outline.py::test_a_fact_carries_the_date_of_the_element_it_came_from` |
| 4 | MCP graph tools agree with API on tiers | done | `queries._tier_clause`; `mcp/kb/tests/test_server_contract.py::test_entity_tier_clause_hides_mentioned_and_rejected_by_default` |
| 5 | Fact-first retrieval surface | done | `queries.find_facts`, `kb_find_facts`, `get_entity_edges`; `test_server_contract.py::test_find_facts_is_registered_and_documented` |
| 6 | Measurements must not dominate the graph | **reverted** | folding broke on the real IATI file (shared indicator definitions); observations stay as nodes, scoped to their activity; single-document contradictions suppressed (`test_kb_bulk_indexing.py::test_two_values_from_one_document_are_not_a_contradiction`) |
| 7 | Reports expose provenance and evidence coverage | done | `observe.defects`/`findings`; `test_kb_observe.py::test_facts_without_evidence_raise_a_graph_warning`, `::test_collapsed_single_valued_properties_raise_a_graph_warning`; MCP `list_entities` returns `provenance`; document detail badge |

Also landed alongside this plan: a forced re-index retires the document's prior
contribution before replacing it (`service._strip_document_contribution`,
`_prune_orphaned_entities`; `test_kb_bulk_indexing.py::test_reindexing_replaces_the_documents_previous_contribution`);
merge proposals are guarded against ordinal/identifier siblings and existing
noisy ones can be withdrawn with `scripts/withdraw_merge_suggestions.py`
(`test_kb_merge_names.py`); the model extraction budget and chunk ceiling are
auto-derived per document from measured latency
(`test_kb_extraction.py::test_auto_chunk_ceiling_reads_every_chunk_and_records_the_derived_values`);
framework bulk-add accepts `None`/blank parents and non-numeric level labels
(`test_kb_mapping_core.py::test_none_parent_means_top_level_not_a_component_called_none`,
`FrameworksPanel.test.tsx`).
