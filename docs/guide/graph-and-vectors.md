# Metamorph — the graph and the vector index

Both live in PostgreSQL, in the knowledge base's own database. There is no graph
database and no separate vector store. This page explains what that means in
practice: what the storage is, what the queries can express, and what was given up
by not using a purpose-built engine.

---

## 1. One graph

The graph is the knowledge base's own tables — `kb_entities`, `kb_relationships`
and `kb_entity_mentions` — in that knowledge base's database (`kb_<slug>`),
written by `services/kb/service.py` via `index_document` and read by
`/api/v1/kb/instances/{id}/graph` and `mcp/kb`. Entities and typed edges live in
relational tables, traversed with `WITH RECURSIVE` rather than Cypher.

---

## 2. The graph, relationally

```sql
kb_entities(id, instance_id, entity_type, name, properties jsonb, provenance jsonb,
            confidence, status, low_confidence_merge, version, created_at, updated_at)
UNIQUE (instance_id, entity_type, name)

kb_relationships(id, instance_id, subject_id, predicate, object_id,
                 properties jsonb, provenance jsonb, confidence, status, created_at)
UNIQUE (instance_id, subject_id, predicate, object_id)

kb_entity_mentions(id, instance_id, entity_id, document_id, chunk_id,
                   occurrence, snippet, created_at)
```

**Two unique constraints do the work a graph database would do for you.**

- `(instance_id, entity_type, name)` means the same thing cannot become two nodes.
  Merging is therefore a repair operation, not a routine one.
- `(instance_id, subject_id, predicate, object_id)` means re-ingesting a document
  is idempotent: an edge that already exists gains provenance, not a duplicate.

**Traversal is a recursive CTE.** `related_entities` (MCP) walks the
neighbourhood in one SQL recursive query bounded by depth and row limits, and
reports `truncated` when the limits were hit rather than silently cutting the
result. `graph_view` filters edges to the visible entity ids in SQL (the old
order truncated the whole edge table before filtering). Neighbourhood queries for
card generation (`build_pool`) stay bounded in depth and breadth:

```
entity → its edges → neighbours → their edges (depth 2, ≤25 nodes)
```

**Properties are history, not scalars.** An entity's `properties` is an open map
whose values are lists of `{value, date, source_document_id, confidence, stale,
orphaned}`. That is what lets a card say *285,000 as of January 2025, superseded by
a newer source*, and what lets a fact whose source was removed be flagged rather
than silently deleted.

**The indexed form is `kb_facts`.** The JSON history on the entity is the
materialised view. Every property write also synchronises one row per fact into
`kb_facts` (entity, property, value text, parsed numeric value, datatype, fact
date, source document, confidence, stale/orphaned). Contradiction scans, coverage
queries and audits query rows and their indexes — not every entity's JSON blob.
`idx_kb_facts_entity_property`, `idx_kb_fact_property_value`, a source-document
index and a trigram index on text values make the scan SQL.

**Ontology semantics are applied.** `kb_ontology_terms` is a queryable projection
of each ontology version: entity types with `parent` and ordered `ancestors`,
properties per type, relationships with `from`/`to`/`cardinality`/`inverse_of`/
`symmetric`, and concept schemes. Extraction validates the domain/range type pair
of every triple (`relation_type_error`). When a document is indexed, symmetric
relations and declared inverse relations are materialised on the reverse pair,
and a relation the ontology marks single-valued (`many-to-one`, `one-to-one`)
raises a contradiction when independent documents attach different objects to the
same subject.

**The JSON columns are `jsonb`** (entities, provenance, ontology documents,
crawl metadata, suggestion payloads) so PostgreSQL's binary JSON operators and
GIN indexing are available without schema changes.

**The graph includes inherited properties.** A property declared on a superclass
(`populationFigure` on `GeographicEntity`) is valid on every subclass; the index
boundary walks `parent` rather than reading only the type's own property list.

### What the relational model cannot do

Worth knowing before writing a query:

- **No path queries as a first-class operation.** Reachability yes; shortest path
  with edge weights, no.
- **Property facts are normalised** in `kb_facts` with B-tree/trigram indexes;
  open-ended qualifiers still live in JSON and need an expression index when
  queried.
- **No variable-length pattern syntax.** `[:FUNDS*1..3]` becomes explicit recursion
  with an explicit visited set — more code, and easier to reason about.
- **No graph algorithms.** No PageRank, no community detection, no centrality.
  Nothing in the product needs them; a ranking task uses the model, not the graph.

### Why relational anyway

- One database, one transaction, one backup. A fact and its provenance cannot get
  out of step, because they are in the same commit.
- The graph is joined to the registry constantly — *which documents mention this*,
  *which cards cite it*. Cross-store joins are the expensive part of every
  multi-store design.
- Foreign keys cascade. Deleting an instance drops every derived row by
  construction; there is no second store to fall out of sync.
- The traversal the product needs is two hops, twice. A recursive CTE does that at
  this scale without a second engine to operate, back up and monitor.

---

## 3. What is in the graph, and how much to trust it

Storage says nothing about quality, and the quality rules are what a reader needs.

**Three tiers.** Every node is in exactly one:

| Status | Produced by | Trust | Card |
|---|---|---|---|
| `proposed` | an extractor asserted something, or a name was promoted | an assertion | eligible |
| `mentioned` | the vocabulary scan found the name in the text | a reference | not until promoted |
| `rejected` | the type check refused the name | not a thing of this type | no |

The distinction exists because the graph was once one undifferentiated pile, and
a card about a date ("Donor Intelligence Card: November 2022") is what that
produces.

**Type checking at write time.** `entity_validation.py` checks a name against the
shape its type takes — a Person is a capitalised name from a given-name list; a
Settlement is a place and not a country, person or armed group; an
`InterventionType` must be an ontology category label. Universal guards reject
dates, quantities, clauses, and sentence punctuation for every type.

**Mentions are recorded, not inferred.** `kb_entity_mentions` holds word-boundary
matches with document, chunk and count. Evidence counting reads this table, not a
`LIKE '%name%'` — which is how "US" used to match "because".

**Relationships are off by default.** A prose pattern cannot distinguish a
statement from a fragment. Measured on 1,851 documents: 139 edges, about four true.
`KB_EXTRACTION_PROSE_RELATIONS=on` restores the pass for a regular corpus.

**Confidence is a measurement, not a constant.** Every entity declares where its
0.55 or 0.9 came from. A graph where every node is 0.55 is a graph where the number
means nothing — which was true of this one until the tiers above were added.

**Only asserted nodes reach an agent by default.** The graph tiers are enforced at
the API's `graph_view` and in `mcp/kb`: `kb_find_entity`, `kb_list_entities`,
the lexical arm of `kb_search`, and the neighbour lists of `kb_get_entity` /
`kb_related_entities` exclude `rejected` and `mentioned` nodes unless asked
(`include_mentioned=True`), and every row carries its `status`. `kb_find_facts`
searches `kb_facts` directly (entity name, property or value) and returns each
fact with its date, validity window, evidence snippet and status, source document
and confidence — stale, orphaned, arbitrated-out and mention-only facts excluded.
`kb_get_entity` edges carry the neighbour's name, type and status.

**A document is indexed in batches.** `index_document` loads each entity type's
candidates once, resolves declarations, triples and property facts in memory,
inserts all new entities in one flush (with a per-entity fallback only on a
concurrent name collision), fetches existing edges with a tuple-IN lookup,
inserts new edges/facts/mentions/audits with Core executemany chunks, and rewrites
`kb_facts` for every touched entity in bulk. A record-shaped document with
hundreds of nodes and facts costs a small constant number of SQL statements, not
one or more per row (pinned by `tests/unit/test_kb_bulk_indexing.py`).

---

## 4. The vector index

```sql
document_embeddings(document_id varchar, chunk_index, embedding vector(1024), …)
```

- **One table per instance database**, in that knowledge base's own database.
- **The width is configuration.** `VECTOR_DIMENSIONS` (default 1024, matching
  `bge-m3`). Changing the embedding model means dropping and rebuilding the table
  — a pgvector column's width is fixed.
- **Cosine HNSW index on a half-precision projection**:
  `USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)`. halfvec halves
  storage and index size at negligible 1024-dim recall cost. The old full
  precision cosine index and the unused L2 index are dropped.
- **Queries order by the distance operator itself** (`ORDER BY embedding::halfvec <=> q`),
  never by `1 - distance` alias, which would prevent the planner from using HNSW.
  `hnsw.ef_search` (`KB_VECTOR_EF_SEARCH`, default 100) and iterative scan
  (`KB_VECTOR_ITERATIVE_SCAN=relaxed_order`) are applied per session; iterative
  scanning avoids returning fewer rows than `LIMIT` after an approximate scan.
- **The index is created by `vectors.ensure_schema`**, and migration `0031`
  upgrades existing database indexes.

Coverage is reported (`GET …/embeddings/coverage`) as embedded / total per
instance, because "search returns nothing" and "half the corpus has no vectors"
look identical from a query.

### Embedding is a cost, treated as one

`content_hash` is identity, so unchanged content is never embedded twice. A
re-embedding pass skips chunks whose text and model are unchanged, reports how many
it did, and fails per chunk rather than aborting a run. A deployment without an
embedding server degrades to lexical search and says so (`degraded: True` on the
result) instead of returning an empty list.

---

## 5. Search over both

Hybrid retrieval fuses two arms by **reciprocal rank**:

1. **Lexical** — full-text over `kb_chunks.content_tsv` (generated `tsvector`
   with a GIN index, OR of terms) plus trigram-backed title matching. Chunks are
   the ranking unit, matching the semantic arm; the old `ILIKE` over 100 MB of
   document text was a sequential scan (586 ms for one term on the large KB).
2. **Semantic** — cosine over the halfvec HNSW index on `document_embeddings`.

Fusion by rank rather than by score, because the two scores are not comparable and
normalising them invents a calibration nobody verified. Each result carries the
ranks it earned and which retrievers found it, so a surprising rank is
explainable.

Then, if a cross-encoder is configured, the top of the list is **re-scored** —
`RERANK_BASE_URL`, `bge-reranker-v2-m3`, and `search.rerank` defaults to `auto`
(use it when one exists, skip silently when none does). Each result says whether
the reranker ran, so "the ranking is worse than I expected" has a first thing to
check.

---

## 5.1 Contradictions over the graph

`find_fact_contradictions` aggregates `kb_facts` in SQL (distinct value, document
and date counts per entity/property), suppresses set-valued properties and
single-source self-disagreement, and labels undated vs same-date disagreement.
`find_relationship_contradictions` checks relationships the ontology declares
single-valued. Both feed the same suggestion queue. The JSON history path remains
as a fallback for databases before the backfill.

---

## 6. Operating it

| Task | Where |
|---|---|
| Coverage per instance | `GET …/embeddings/coverage` |
| Re-embed everything | `POST …/embeddings/reindex` (takes a confirmation string) |
| Re-derive the graph from the registry | `scripts/rebuild_knowledge_graph.py` |
| Re-extract documents that yielded nothing | `scripts/reindex_documents.py` |
| Reject nodes that cannot be of their type | `scripts/reject_invalid_entities.py` (also run by the rebuild) |
| Withdraw noisy pending merge suggestions | `scripts/withdraw_merge_suggestions.py --instance kbi_...` (dry run; `--apply` dismisses orphans, ordinal/identifier siblings, and unreviewed pre-review proposals) |
| Promote widely attested names | `POST …/mentions/promote` |
| Traverse | `GET …/graph`, `kb_related_entities` (MCP) |

Every maintenance script is a dry run by default and records its decisions in the
audit log.

---

## 7. The archived design

The Neo4j-based proposal that preceded this is at
[`archive/graph-vectorstore-design-2026-05.md`](./archive/graph-vectorstore-design-2026-05.md).
It is kept for its reasoning about graph cost and cached card artifacts; it does
not describe the running system.

---

For the tables, see [DATABASE.md](./DATABASE.md). For how facts arrive in the
graph, see [PIPELINE.md](./PIPELINE.md).
