"""Read-only queries for one knowledge base database.

The server is started with ``KB_DATABASE_NAME`` pointing at exactly one
instance. Isolation therefore comes from the connection, not from a filter that
a future query might forget: this process cannot see another knowledge base.

Every statement is a SELECT and connections are opened ``readonly=True``. An
agent must not be able to mutate the knowledge base, and the simplest way to
guarantee that is to have no code that could.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

import psycopg2
import psycopg2.extras


def dsn() -> str:
    explicit = os.getenv("KB_DSN")
    if explicit:
        return explicit
    user = os.getenv("POSTGRES_USER", "metamorph")
    password = os.getenv("POSTGRES_PASSWORD", "")
    database = os.getenv("KB_DATABASE_NAME") or os.getenv("POSTGRES_DB", "metamorph")
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "5432")
    return f"postgresql://{user}:{password}@{host}:{port}/{database}"


@contextmanager
def connection():
    conn = psycopg2.connect(dsn())
    try:
        conn.set_session(readonly=True, autocommit=False)
        yield conn
    finally:
        conn.close()


def _rows(cursor) -> List[Dict[str, Any]]:
    return [dict(row) for row in cursor.fetchall()]


def instance_info() -> Dict[str, Any]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, name, slug, description, status, ontology_version,
                   auto_accept_threshold, database_name, mcp_port
            FROM kb_instances
            LIMIT 1
            """
        )
        row = cur.fetchone()
        return dict(row) if row else {}


def list_cards(limit: int = 100) -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, card_code, entity_type, title, status, version,
                   ontology_version, confidence, updated_at
            FROM kb_wiki_pages
            ORDER BY entity_type, title
            LIMIT %s
            """,
            (limit,),
        )
        return _rows(cur)


def get_card(page_id: Optional[str] = None, title: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if page_id:
            cur.execute("SELECT * FROM kb_wiki_pages WHERE id = %s", (page_id,))
        elif title:
            cur.execute(
                "SELECT * FROM kb_wiki_pages WHERE title ILIKE %s ORDER BY updated_at DESC LIMIT 1",
                (f"%{title}%",),
            )
        else:
            return None
        row = cur.fetchone()
        return dict(row) if row else None


# The graph has three tiers. The API's graph_view excludes ``rejected`` (a
# curator/type check said it is not a thing of this corpus) and ``mentioned``
# (a vocabulary mention, not an assertion). The MCP tools used to return both
# as if they were asserted, so an agent could not tell "a document says X" from
# "a document mentions X". Default to the asserted tier; mention them only when
# the caller asks, and always return the status so the tier is visible.
HIDDEN_STATUSES = ("rejected", "mentioned")


def _tier_clause(include_mentioned: bool) -> str:
    if include_mentioned:
        return "status <> 'rejected'"
    return "status NOT IN ('rejected', 'mentioned')"


def find_entities(
    term: str, limit: int = 20, include_mentioned: bool = False
) -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT id, name, entity_type, properties, provenance, confidence, status
            FROM kb_entities
            WHERE name ILIKE %s AND {_tier_clause(include_mentioned)}
            ORDER BY entity_type, name
            LIMIT %s
            """,
            (f"%{term}%", limit),
        )
        return _rows(cur)


def related_entities(entity_id: str, depth: int = 2) -> Dict[str, Any]:
    """Graph neighbourhood via one recursive CTE, bounded with truncation shown.

    The previous breadth-first implementation issued one query per hop with an
    unconditional ``LIMIT 200``. On this graph (edges skewed over a few hub
    subjects) that silently truncated the neighbourhood. A recursive CTE walks
    the reachable set in the database and returns the same edges plus
    ``truncated`` so a caller can tell a complete neighbourhood from a cut one.
    """
    depth = max(1, min(int(depth), 3))
    limit = 200
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM kb_entities WHERE id = %s", (entity_id,))
        root = cur.fetchone()
        if not root:
            return {"entity": None, "neighbours": [], "edges": [], "truncated": False}

        cur.execute(
            """
            WITH RECURSIVE reachable(node_id, depth) AS (
                SELECT %s::varchar, 0
                UNION
                SELECT n.next_id, r.depth + 1
                FROM reachable r
                JOIN kb_relationships rel
                  ON (rel.subject_id = r.node_id OR rel.object_id = r.node_id)
                 AND rel.status <> 'rejected'
                CROSS JOIN LATERAL (
                    SELECT CASE WHEN rel.subject_id = r.node_id
                                THEN rel.object_id ELSE rel.subject_id END AS next_id
                ) n
                WHERE r.depth < %s
            ),
            edge_rows AS (
                SELECT r.id, r.subject_id, r.predicate, r.object_id, r.provenance,
                       s.name AS subject_name, s.entity_type AS subject_type,
                       o.name AS object_name, o.entity_type AS object_type
                FROM kb_relationships r
                JOIN kb_entities s ON s.id = r.subject_id
                JOIN kb_entities o ON o.id = r.object_id
                WHERE r.subject_id IN (SELECT node_id FROM reachable)
                  AND r.object_id IN (SELECT node_id FROM reachable)
                  AND r.status <> 'rejected'
                ORDER BY r.id
                LIMIT %s
            ),
            node_rows AS (
                SELECT e.id, e.name, e.entity_type, e.status
                FROM reachable r
                JOIN kb_entities e ON e.id = r.node_id
                WHERE r.node_id <> %s
                  AND e.status NOT IN ('rejected', 'mentioned')
                ORDER BY r.depth, e.id
                LIMIT %s
            )
            SELECT
                COALESCE((SELECT json_agg(edge_rows) FROM edge_rows), '[]'::json) AS edges,
                COALESCE((SELECT json_agg(node_rows) FROM node_rows), '[]'::json) AS neighbours,
                (SELECT count(*) FROM edge_rows) AS edge_count,
                (SELECT count(*) FROM node_rows) AS node_count
            """,
            (entity_id, depth, limit + 1, entity_id, limit + 1),
        )
        payload = cur.fetchone() or {}
        edges = payload.get("edges") or []
        neighbours = payload.get("neighbours") or []
        truncated = len(edges) > limit or len(neighbours) > limit
        edges = list(edges)[:limit]
        neighbours = list(neighbours)[:limit]
        return {
            "entity": dict(root),
            "neighbours": neighbours,
            "edges": edges,
            "truncated": truncated,
            "limits": {"depth": depth, "edges": limit, "nodes": limit},
        }


def registry_status() -> Dict[str, Any]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT status, count(*) AS n FROM kb_registry_documents GROUP BY status ORDER BY status"
        )
        by_status = {row["status"]: row["n"] for row in _rows(cur)}
        cur.execute(
            """
            SELECT id, title, canonical_url, content_hash, status, version, publication_date
            FROM kb_registry_documents
            ORDER BY discovered_at DESC
            LIMIT 50
            """
        )
        documents = _rows(cur)
    return {"by_status": by_status, "documents": documents}


def pending_suggestions(limit: int = 50) -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, suggestion_type, entity_type, title, summary, confidence, status,
                   payload, evidence, created_at
            FROM kb_suggestions
            WHERE status = 'pending'
            ORDER BY confidence DESC, created_at DESC
            LIMIT %s
            """,
            (limit,),
        )
        return _rows(cur)


def ontology_summary() -> Dict[str, Any]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT version, change_summary, created_at FROM kb_ontology_versions ORDER BY version DESC LIMIT 1"
        )
        version = cur.fetchone()
        cur.execute("SELECT entity_type, count(*) AS n FROM kb_entities GROUP BY entity_type")
        population = {row["entity_type"]: row["n"] for row in _rows(cur)}
        cur.execute(
            "SELECT predicate, count(*) AS n FROM kb_relationships "
            "WHERE status <> 'rejected' GROUP BY predicate"
        )
        relationships = {row["predicate"]: row["n"] for row in _rows(cur)}
        cur.execute(
            "SELECT kind, label, occurrences FROM kb_unmapped_signals WHERE resolved = false ORDER BY occurrences DESC LIMIT 50"
        )
        unmapped = _rows(cur)
    document = {}
    if version:
        with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT document FROM kb_ontology_versions WHERE version = %s", (version["version"],)
            )
            row = cur.fetchone()
            document = row["document"] if row else {}
    return {
        "version": dict(version) if version else None,
        "entity_types": [t.get("name") for t in (document or {}).get("entity_types", [])],
        "population": population,
        "relationship_population": relationships,
        "unmapped_signals": unmapped,
    }


def lexical_search(term: str, limit: int = 10) -> Dict[str, List[Dict[str, Any]]]:
    pattern = f"%{term}%"
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, card_code, entity_type, title, status
            FROM kb_wiki_pages
            WHERE title ILIKE %s OR sections::text ILIKE %s
            LIMIT %s
            """,
            (pattern, pattern, limit),
        )
        cards = _rows(cur)
        cur.execute(
            """
            SELECT id, name, entity_type, status
            FROM kb_entities
            WHERE name ILIKE %s AND status NOT IN ('rejected', 'mentioned')
            LIMIT %s
            """,
            (pattern, limit),
        )
        entities = _rows(cur)
        cur.execute(
            """
            SELECT id, title, canonical_url, status
            FROM kb_registry_documents
            WHERE title ILIKE %s OR snippet ILIKE %s
            LIMIT %s
            """,
            (pattern, pattern, limit),
        )
        documents = _rows(cur)
    return {"cards": cards, "entities": entities, "documents": documents}


def semantic_search(embedding: List[float], limit: int = 10) -> List[Dict[str, Any]]:
    literal = "[" + ",".join(repr(float(v)) for v in embedding) + "]"
    dims = int(os.getenv("VECTOR_DIMENSIONS", "1024"))
    ef_search = max(1, int(os.getenv("KB_VECTOR_EF_SEARCH", "100")))
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        try:
            cur.execute(f"SET LOCAL hnsw.ef_search = {ef_search}")
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        except Exception:
            pass
        try:
            # ORDER BY the distance operator itself (not the similarity alias),
            # and use the halfvec projection the HNSW index is built on.
            cur.execute(
                f"""
                SELECT document_id, metadata,
                       1 - (embedding::halfvec({dims}) <=> CAST(%s AS halfvec({dims}))) AS similarity
                FROM document_embeddings
                ORDER BY embedding::halfvec({dims}) <=> CAST(%s AS halfvec({dims}))
                LIMIT %s
                """,
                (literal, literal, limit),
            )
            return _rows(cur)
        except Exception:
            # Pre-halfvec database or dimension mismatch: operator-ordered
            # vector query still uses the index if present and stays correct.
            conn.rollback()
            cur.execute(
                """
                SELECT document_id, metadata,
                       1 - (embedding <=> CAST(%s AS vector)) AS similarity
                FROM document_embeddings
                ORDER BY embedding <=> CAST(%s AS vector)
                LIMIT %s
                """,
                (literal, literal, limit),
            )
            return _rows(cur)


def embedding(text: str, base_url: Optional[str] = None, model: Optional[str] = None) -> List[float]:
    """Ask the shared embedding server for a query vector.

    Returns an empty list when the server is unavailable; the caller degrades to
    lexical search and says so.
    """
    import httpx

    url = (base_url or os.getenv("EMBED_BASE_URL") or "http://127.0.0.1:8002/v1").rstrip("/")
    payload = {"model": model or os.getenv("EMBEDDING_MODEL", "bge-m3"), "input": (text or "")[:4000]}
    headers = {"Content-Type": "application/json"}
    key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(f"{url}/embeddings", json=payload, headers=headers)
            if resp.status_code != 200:
                return []
            data = resp.json().get("data") or []
            return list(data[0].get("embedding") or []) if data else []
    except Exception:
        return []


# ----------------------------------------------------------------------
# Tools added for agent navigation (all SELECT-only)
# ----------------------------------------------------------------------
def list_entities(
    term: Optional[str] = None,
    entity_type: Optional[str] = None,
    limit: int = 50,
    include_mentioned: bool = False,
) -> List[Dict[str, Any]]:
    """Graph entities, newest first, optionally filtered by type or name term.

    Only asserted (non-rejected, non-mentioned) nodes unless ``include_mentioned``;
    every row carries its status and provenance (document ids, sources, confidence)
    so a caller can tell what a node rests on without a second call.
    """
    clauses = [_tier_clause(include_mentioned)]
    params: List[Any] = []
    if term:
        clauses.append("name ILIKE %s")
        params.append(f"%{term}%")
    if entity_type:
        clauses.append("entity_type = %s")
        params.append(entity_type)
    where = "WHERE " + " AND ".join(clauses)
    params.append(limit)
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT id, entity_type, name, status, confidence, provenance, version, updated_at
            FROM kb_entities
            {where}
            ORDER BY updated_at DESC NULLS LAST
            LIMIT %s
            """,
            params,
        )
        return _rows(cur)


def get_entity(entity_id: str) -> Optional[Dict[str, Any]]:
    """One entity with its property facts and immediate edges."""
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, entity_type, name, properties, provenance, status,
                   confidence, low_confidence_merge, version, created_at, updated_at
            FROM kb_entities WHERE id = %s
            """,
            (entity_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        entity = dict(row)
        entity["edges"] = get_entity_edges(entity_id)
        return entity


def get_entity_edges(entity_id: str) -> List[Dict[str, Any]]:
    """Immediate asserted edges with the neighbour's name and type included.

    The first edge query returned only ``predicate`` and ``other_id``, forcing an
    agent into one lookup per neighbour to learn what a node is. One join answers
    that in the same call; mentioned/rejected neighbours are excluded, keeping
    the agent's view aligned with the API's graph_view.
    """
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT r.predicate,
                   CASE WHEN r.subject_id = %s THEN 'outgoing' ELSE 'incoming' END AS direction,
                   x.id AS other_id, x.name AS other_name, x.entity_type AS other_type,
                   x.status AS other_status, r.confidence, r.provenance
            FROM kb_relationships r
            JOIN kb_entities x
              ON x.id = CASE WHEN r.subject_id = %s THEN r.object_id ELSE r.subject_id END
            WHERE (r.subject_id = %s OR r.object_id = %s)
              AND r.status <> 'rejected'
              AND x.status NOT IN ('rejected', 'mentioned')
            ORDER BY r.predicate, x.name
            LIMIT 200
            """,
            (entity_id, entity_id, entity_id, entity_id),
        )
        return _rows(cur)


def find_facts(
    term: str,
    entity_type: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Fact-first search over the normalised fact table.

    An agent asking "what does the KB say about X" used to be limited to entity
    names (ILIKE) or a card. This searches the facts themselves — entity name,
    property and value — and returns each with its date, validity, evidence
    snippet, verification status, source document and confidence. Stale,
    orphaned and curator-rejected facts, and facts on rejected/mentioned
    entities, are excluded: the answer is the asserted graph.
    """
    pattern = f"%{term}%"
    clauses = [
        "(e.name ILIKE %s OR f.property ILIKE %s OR f.value_text ILIKE %s)",
        "f.stale = false",
        "f.orphaned = false",
        "(f.arbitration IS NULL OR f.arbitration <> 'rejected')",
        "e.status NOT IN ('rejected', 'mentioned')",
    ]
    params: List[Any] = [pattern, pattern, pattern]
    if entity_type:
        clauses.append("e.entity_type = %s")
        params.append(entity_type)
    params.append(limit)
    where = " AND ".join(clauses)
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT f.entity_id, e.name AS entity_name, e.entity_type,
                   f.property, f.value_text, f.datatype, f.fact_date,
                   f.valid_from, f.valid_until,
                   f.evidence_text, f.evidence_status,
                   f.source_document_id, f.source_title, f.confidence
            FROM kb_facts f
            JOIN kb_entities e ON e.id = f.entity_id
            WHERE {where}
            ORDER BY f.confidence DESC NULLS LAST, e.name, f.property
            LIMIT %s
            """,
            params,
        )
        return _rows(cur)


def list_documents(
    status: Optional[str] = None,
    term: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Registry documents with their extraction state."""
    clauses = []
    params: List[Any] = []
    if status:
        clauses.append("status = %s")
        params.append(status)
    if term:
        clauses.append("(title ILIKE %s OR content_text ILIKE %s)")
        params.extend([f"%{term}%", f"%{term}%"])
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT id, title, canonical_url, status, content_type, version,
                   extraction_state, extraction_version, extraction_error,
                   discovered_at, ingested_at
            FROM kb_registry_documents
            {where}
            ORDER BY discovered_at DESC NULLS LAST
            LIMIT %s
            """,
            params,
        )
        return _rows(cur)


def coverage() -> Dict[str, Any]:
    """What this knowledge base holds, and what it has not yet absorbed.

    The distinction matters to an agent: "no results" is a different answer when
    the registry is empty than when it holds 400 validated-but-unindexed
    documents. Returning both numbers lets the agent say which it is.
    """
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT status, count(*) AS n FROM kb_registry_documents GROUP BY status
            """
        )
        documents = {row["status"]: row["n"] for row in _rows(cur)}
        cur.execute(
            """
            SELECT extraction_state, count(*) AS n FROM kb_registry_documents
            GROUP BY extraction_state
            """
        )
        extraction = {(row["extraction_state"] or "pending"): row["n"] for row in _rows(cur)}
        cur.execute("SELECT count(*) AS n FROM kb_entities")
        entities = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM kb_relationships WHERE status <> 'rejected'")
        relationships = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM kb_wiki_pages")
        cards = cur.fetchone()["n"]
        cur.execute(
            "SELECT count(*) AS n FROM kb_wiki_pages WHERE status = 'draft'"
        )
        drafts = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM kb_chunks")
        chunks = cur.fetchone()["n"]
        cur.execute(
            "SELECT count(*) AS n FROM kb_chunks WHERE embedding_status = 'embedded'"
        )
        embedded = cur.fetchone()["n"]
    return {
        "documents_by_status": documents,
        "extraction_by_state": extraction,
        "entities": entities,
        "relationships": relationships,
        "cards": cards,
        "draft_cards": drafts,
        "chunks": chunks,
        "embedded_chunks": embedded,
        "empty_registry": not documents,
        "unindexed_documents": documents.get("validated", 0) + documents.get("ingested", 0)
        if not entities
        else 0,
    }


def citation_health(limit: int = 200) -> Dict[str, Any]:
    """Count cards and sections whose citations are dangling or unverified.

    An agent reading a card needs to know whether its citations resolve. This
    turns the per-section ``citation_map`` / ``citation_check`` blocks into one
    summary, so "how much of this KB is well-sourced" is a single call rather than
    a scan of every card.
    """
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT id, title, status, sections FROM kb_wiki_pages LIMIT %s",
            (limit,),
        )
        rows = _rows(cur)

    total_sections = 0
    with_markers = 0
    dangling = 0
    unverified = 0
    partial = 0
    flagged_cards = []
    for row in rows:
        card_flagged = False
        for key, section in (row.get("sections") or {}).items():
            total_sections += 1
            mapping = (section or {}).get("citation_map") or {}
            check = (section or {}).get("citation_check") or {}
            if mapping.get("markers"):
                with_markers += 1
            if mapping.get("dangling"):
                dangling += len(mapping["dangling"])
                card_flagged = True
            status = check.get("status")
            if status == "unverified":
                unverified += 1
                card_flagged = True
            elif status == "partial":
                partial += 1
                card_flagged = True
        if card_flagged:
            flagged_cards.append({"id": row["id"], "title": row["title"], "status": row["status"]})

    return {
        "cards_scanned": len(rows),
        "sections": total_sections,
        "sections_with_citations": with_markers,
        "dangling_markers": dangling,
        "unverified_sections": unverified,
        "partially_verified_sections": partial,
        "cards_needing_review": flagged_cards[:25],
    }


def list_statuses() -> Dict[str, List[str]]:
    """The status vocabulary a caller can filter on, read from the data."""
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT DISTINCT status FROM kb_registry_documents WHERE status IS NOT NULL"
        )
        documents = sorted(row["status"] for row in _rows(cur))
        cur.execute("SELECT DISTINCT status FROM kb_wiki_pages WHERE status IS NOT NULL")
        cards = sorted(row["status"] for row in _rows(cur))
        cur.execute("SELECT DISTINCT entity_type FROM kb_entities WHERE entity_type IS NOT NULL")
        entity_types = sorted(row["entity_type"] for row in _rows(cur))
    return {"documents": documents, "cards": cards, "entity_types": entity_types}


def relations(
    page_id: Optional[str] = None, relation_type: Optional[str] = None, limit: int = 100
) -> List[Dict[str, Any]]:
    """Governance edges asserted about curated resources."""
    clauses = []
    params: List[Any] = []
    if page_id:
        clauses.append("(from_id = %s OR to_id = %s)")
        params.extend([page_id, page_id])
    if relation_type:
        clauses.append("relation_type = %s")
        params.append(relation_type)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        try:
            cur.execute(
                f"""
                SELECT id, from_type, from_id, relation_type, to_type, to_id,
                       origin, status, note, created_at
                FROM kb_resource_relations
                {where}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                params,
            )
            return _rows(cur)
        except psycopg2.errors.UndefinedTable:
            conn.rollback()
            return []


# ----------------------------------------------------------------------
# Strategic frameworks and document mapping
#
# A framework is a versioned vocabulary a document is scored against. These
# queries answer the question the capability exists for: which documents are
# evidence for this component, and how strongly. Read-only, like every other
# statement in this module.
# ----------------------------------------------------------------------
BANDS = ("NOT_RELEVANT", "PERIPHERAL", "RELEVANT", "FUNDAMENTAL")


def list_frameworks() -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT f.id, f.name, f.slug, f.version, f.status, f.description,
                   f.published_at,
                   (SELECT count(*) FROM kb_framework_components c
                     WHERE c.framework_id = f.id) AS component_count
            FROM kb_frameworks f
            ORDER BY f.slug, f.version DESC
            """
        )
        return _rows(cur)


def framework_components(framework: str) -> Dict[str, Any]:
    """One framework version (by id or slug, latest if ambiguous) and its components."""
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, name, slug, version, status, description, published_at
            FROM kb_frameworks
            WHERE id = %s OR slug = %s
            ORDER BY version DESC
            LIMIT 1
            """,
            (framework, framework),
        )
        head = cur.fetchone()
        if not head:
            return {"framework": None, "components": []}
        cur.execute(
            """
            SELECT id, code, title, description, parent_id, level, sort_order
            FROM kb_framework_components
            WHERE framework_id = %s
            ORDER BY level, sort_order, code
            """,
            (head["id"],),
        )
        return {"framework": dict(head), "components": _rows(cur)}


def document_mappings(document_id: str) -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT m.document_id, m.score, m.band, m.reasoning, m.evidence,
                   m.run_id, c.code AS component_code, c.title AS component_title,
                   f.slug AS framework_slug, f.version AS framework_version
            FROM kb_document_mappings m
            JOIN kb_framework_components c ON c.id = m.component_id
            JOIN kb_frameworks f ON f.id = m.framework_id
            WHERE m.document_id = %s
            ORDER BY m.score DESC
            """,
            (document_id,),
        )
        return _rows(cur)


def component_documents(
    component_code: str, min_band: Optional[str] = None, limit: int = 20
) -> List[Dict[str, Any]]:
    allowed = list(BANDS)
    if min_band:
        if min_band not in BANDS:
            raise ValueError(f"min_band must be one of {', '.join(BANDS)}")
        allowed = list(BANDS[BANDS.index(min_band):])
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT m.document_id, d.title, d.canonical_url, m.score, m.band,
                   f.slug AS framework_slug, f.version AS framework_version
            FROM kb_document_mappings m
            JOIN kb_framework_components c ON c.id = m.component_id
            JOIN kb_frameworks f ON f.id = m.framework_id
            LEFT JOIN kb_registry_documents d ON d.id = m.document_id
            WHERE upper(c.code) = upper(%s) AND m.band = ANY(%s)
            ORDER BY m.score DESC
            LIMIT %s
            """,
            (component_code, allowed, limit),
        )
        return _rows(cur)
