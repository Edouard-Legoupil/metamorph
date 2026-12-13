# Metamorph — the graph and the vector index

Both live in PostgreSQL, in the knowledge base's own database. There is no graph
database and no separate vector store. This page explains what that means in
practice: what the storage is, what the queries can express, and what was given up
by not using a purpose-built engine.

---

## 1. Two graphs, and which one is live

There are two entity schemas in this repository, and confusing them is the most
common way to read the wrong table.

| | Legacy graph | Knowledge-base graph |
|---|---|---|
| Tables | `kg_entities`, `kg_relationships` | `kb_entities`, `kb_relationships`, `kb_entity_mentions` |
| Database | control (`metamorph`) | one per knowledge base (`kb_<slug>`) |
| Written by | `services/ingestion/`, `knowledge_graph.py`, `graph_store.py` | `services/kb/service.py` via `index_document` |
| Read by | `/api/v1/knowledge-graph/*`, `mcp/wiki` | `/api/v1/kb/instances/{id}/graph`, `mcp/kb` |
| State | empty on a `/kb` deployment | the live graph |

`kg_*` is the single-tenant schema the earlier ingestion pipeline wrote. It is kept
because those endpoints and the legacy wiki server still read it, and it is
expected to be empty here. **Any new work should use `kb_entities`.**

The two share one idea: entities and typed edges in relational tables, traversed
with `WITH RECURSIVE` rather than Cypher.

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

**Traversal is a recursive CTE.** `find_related_entities` walks
`kb_relationships` tracking visited ids to terminate on cycles. The depth bound is
enforced *inside the recursive term*, not after it, so a densely connected graph
cannot expand past `max_depth` before the limit applies. Neighbourhood queries for
card generation (`build_pool`) use the same pattern, bounded in depth and breadth:

```
entity → its edges → neighbours → their edges (depth 2, ≤25 nodes)
```

**Properties are history, not scalars.** An entity's `properties` is an open map
whose values are lists of `{value, date, source_document_id, confidence, stale,
orphaned}`. That is what lets a card say *285,000 as of January 2025, superseded by
a newer source*, and what lets a fact whose source was removed be flagged rather
than silently deleted.

### What the relational model cannot do

Worth knowing before writing a query:

- **No path queries as a first-class operation.** Reachability yes; shortest path
  with edge weights, no.
- **No property-graph index beyond btree on the columns.** Filtering on a value
  inside `properties` is a JSONB expression index you have to add deliberately.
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

---

## 4. The vector index

```sql
document_embeddings(document_id varchar, chunk_index, embedding vector(1024), …)
```

- **One table, shared by every instance**, keyed `"{instance}:{document}:{chunk}"`.
  Embeddings are the only cross-instance table on purpose: the model is the same
  for all of them, and a single HNSW index is a single structure to maintain.
  Filtering by `document_id` prefix keeps a query inside its instance.
- **The width is configuration.** `VECTOR_DIMENSIONS` (default 1024, matching
  `bge-m3`). Changing the embedding model means dropping and rebuilding the table
  — a pgvector column's width is fixed.
- **Two HNSW indexes on the same column**, deliberately: L2 for the legacy vector
  endpoints, cosine for fused hybrid search. It costs some write throughput and
  saves the two search paths from having to agree on a similarity definition.
- **The index is created by `vectors.ensure_schema`, not a migration**, because
  the width is deployment-specific and the table may not exist when the migration
  runner first executes. One owner for the vector schema.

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

1. **Lexical** — a term match over card text, document titles and document text,
   exact on a rare term and useless on a paraphrase. It is `ILIKE` with an OR over
   the query terms rather than `tsvector`: a multi-word question must not be
   required to match contiguously, which is the bug the legacy `ILIKE '%whole
   query%'` had. The cost is that it cannot use a trigram index, which is
   acceptable per instance and would be the first thing to change at a much larger
   corpus.
2. **Semantic** — cosine over `document_embeddings`, the reverse.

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

## 6. Operating it

| Task | Where |
|---|---|
| Coverage per instance | `GET …/embeddings/coverage` |
| Re-embed everything | `POST …/embeddings/reindex` (takes a confirmation string) |
| Re-derive the graph from the registry | `scripts/rebuild_knowledge_graph.py` |
| Re-extract documents that yielded nothing | `scripts/reindex_documents.py` |
| Reject nodes that cannot be of their type | `scripts/reject_invalid_entities.py` (also run by the rebuild) |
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
