"""
Read-only query layer for the Metamorph wiki MCP server.

Deliberately plain psycopg2 rather than the application's SQLAlchemy models. The
MCP server is a separate process in a separate image; importing the app would
drag in FastAPI, APScheduler, docling and the rest, for a service that only reads
six tables. The cost of that coupling is a ~2 GB image and a import that can fail
for reasons unrelated to querying.

Every statement here is a SELECT. The server has no write path at all: an agent
asking the wiki a question must not be able to mutate the knowledge base, and the
cheapest way to guarantee that is to have no code that could.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional

import psycopg2
import psycopg2.extras


def dsn() -> str:
    """Connection string for the Metamorph database.

    METAMORPH_DSN wins; otherwise the parts are composed from the same variables
    the backend uses, so one .env serves both.
    """
    explicit = os.getenv("METAMORPH_DSN")
    if explicit:
        return explicit
    user = os.getenv("POSTGRES_USER", "metamorph")
    password = os.getenv("POSTGRES_PASSWORD", "")
    database = os.getenv("POSTGRES_DB", "metamorph")
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "5432")
    return f"postgresql://{user}:{password}@{host}:{port}/{database}"


@contextmanager
def connection():
    """A short-lived, read-only connection."""
    conn = psycopg2.connect(dsn())
    try:
        # Belt and braces alongside the SELECT-only statements: even a mistake
        # cannot commit a write from this session.
        conn.set_session(readonly=True, autocommit=False)
        yield conn
    finally:
        conn.close()


def _patterns(term: str) -> List[str]:
    """ILIKE patterns for each term; the whole phrase is kept as well."""
    words = _terms(term)
    if not words:
        return [f"%{term}%"] if term else ["%%"]
    return [f"%{w}%" for w in words] + [f"%{term}%"]


def _terms(term: str, min_length: int = 3) -> List[str]:
    """Split a query into searchable words.

    A single ILIKE on the whole phrase only matches contiguous text, so
    "water sanitation funding" found nothing even though the card contains all
    three words. OR-ing the terms is what makes natural-language queries work
    against a substring index.
    """
    import re

    words = re.split(r"[^0-9A-Za-z\u00C0-\u024F]+", (term or "").lower())
    return [w for w in words if len(w) >= min_length][:12]


def _norm_card_type(value: Any) -> Any:
    """Render a stored card type as "KC-1".

    SQLAlchemy persists the enum *name*, so the column holds ``KC1``, while the
    application and every API response use ``KC-1``. Returning the raw column
    would make the MCP output disagree with the REST API over the same row.
    """
    if not isinstance(value, str):
        return value
    if value.upper().startswith("KC") and "-" not in value:
        return f"KC-{value[2:]}"
    return value


def _norm_enum(value: Any) -> Any:
    """Lowercase an enum name for output ("DRAFT" -> "draft")."""
    return value.lower() if isinstance(value, str) else value


def _shape_card(row: Dict[str, Any]) -> Dict[str, Any]:
    if "card_type" in row:
        row["card_type"] = _norm_card_type(row["card_type"])
    for key in ("status", "verification_state", "block_type"):
        if key in row:
            row[key] = _norm_enum(row[key])
    return row


def _rows(cur) -> List[Dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [_shape_card(dict(zip(cols, row))) for row in cur.fetchall()]


# ----------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------
def search_cards(term: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Title/description match over knowledge cards."""
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.card_type::text AS card_type, c.domain,
                   c.status::text AS status, c.confidence_score,
                   c.created_at, left(coalesce(c.description, ''), 400) AS excerpt
            FROM knowledge_cards c
            WHERE (c.title ILIKE ANY(%(patterns)s) OR c.description ILIKE ANY(%(patterns)s))
            ORDER BY c.confidence_score DESC NULLS LAST, c.created_at DESC
            LIMIT %(limit)s
            """,
            {"patterns": _patterns(term), "limit": max(1, min(limit, 50))},
        )
        return _rows(cur)


def search_blocks(term: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Section-content match, which is where the prose actually lives."""
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT b.id, b.card_id, b.section_name, c.title AS card_title,
                   b.verification_state::text AS verification_state,
                   left(b.content, 600) AS excerpt
            FROM wiki_blocks b
            JOIN knowledge_cards c ON c.id = b.card_id
            WHERE (b.content ILIKE ANY(%(patterns)s) OR b.section_name ILIKE ANY(%(patterns)s))
            ORDER BY b.created_at DESC
            LIMIT %(limit)s
            """,
            {"patterns": _patterns(term), "limit": max(1, min(limit, 50))},
        )
        return _rows(cur)


def semantic_blocks(embedding: List[float], limit: int = 10) -> List[Dict[str, Any]]:
    """Nearest knowledge-card sections by cosine distance."""
    literal = "[" + ",".join(repr(float(v)) for v in embedding) + "]"
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.card_id, e.section_name, e.content_text,
                   c.title AS card_title,
                   1 - (e.embedding <=> CAST(%(vec)s AS vector)) AS similarity
            FROM knowledge_card_embeddings e
            LEFT JOIN knowledge_cards c ON c.id = e.card_id
            ORDER BY e.embedding <=> CAST(%(vec)s AS vector)
            LIMIT %(limit)s
            """,
            {"vec": literal, "limit": max(1, min(limit, 50))},
        )
        return _rows(cur)


def semantic_documents(embedding: List[float], limit: int = 10) -> List[Dict[str, Any]]:
    """Nearest ingested documents by cosine distance."""
    literal = "[" + ",".join(repr(float(v)) for v in embedding) + "]"
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT d.document_id, d.document_type, d.document_source,
                   d.metadata,
                   1 - (d.embedding <=> CAST(%(vec)s AS vector)) AS similarity
            FROM document_embeddings d
            ORDER BY d.embedding <=> CAST(%(vec)s AS vector)
            LIMIT %(limit)s
            """,
            {"vec": literal, "limit": max(1, min(limit, 50))},
        )
        return _rows(cur)


# ----------------------------------------------------------------------
# Retrieval
# ----------------------------------------------------------------------
def get_card(card_id: str) -> Optional[Dict[str, Any]]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.description, c.card_type::text AS card_type,
                   c.domain, c.status::text AS status, c.confidence_score,
                   c.tags, c.source_websites, c.source_documents, c.source_entities,
                   c.validity_start, c.validity_end, c.created_at, c.created_by,
                   c.updated_at, c.version
            FROM knowledge_cards c WHERE c.id = %(id)s
            """,
            {"id": card_id},
        )
        rows = _rows(cur)
        if not rows:
            return None
        card = rows[0]
        cur.execute(
            """
            SELECT id, section_name, block_type::text AS block_type, content,
                   word_limit, verification_state::text AS verification_state,
                   confidence_score, is_live, created_at
            FROM wiki_blocks WHERE card_id = %(id)s
            ORDER BY section_name
            """,
            {"id": card_id},
        )
        card["blocks"] = _rows(cur)
    return card


def list_cards(
    status: Optional[str] = None,
    card_type: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    clauses, params = [], {"limit": max(1, min(limit, 100))}
    if status:
        # The column holds the enum name ("DRAFT"), callers pass "draft".
        clauses.append("upper(c.status::text) = upper(%(status)s)")
        params["status"] = status
    if card_type:
        # Accept "KC-1" and "KC1"; the column stores the enum name ("KC1").
        clauses.append(
            "replace(upper(c.card_type::text), '-', '') = replace(upper(%(card_type)s), '-', '')"
        )
        params["card_type"] = card_type
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT c.id, c.title, c.card_type::text AS card_type, c.domain,
                   c.status::text AS status, c.confidence_score, c.created_at,
                   (SELECT count(*) FROM wiki_blocks b WHERE b.card_id = c.id) AS blocks_count
            FROM knowledge_cards c
            {where}
            ORDER BY c.created_at DESC
            LIMIT %(limit)s
            """,
            params,
        )
        return _rows(cur)


def get_block(card_id: str, section_name: str) -> Optional[Dict[str, Any]]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, card_id, section_name, content, word_limit,
                   verification_state::text AS verification_state, created_at
            FROM wiki_blocks
            WHERE card_id = %(cid)s AND section_name ILIKE %(sec)s
            LIMIT 1
            """,
            {"cid": card_id, "sec": f"%{section_name}%"},
        )
        rows = _rows(cur)
        return rows[0] if rows else None


# ----------------------------------------------------------------------
# Knowledge graph
# ----------------------------------------------------------------------
def find_entities(term: str, limit: int = 10) -> List[Dict[str, Any]]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.identifier, e.name, e.entity_type, e.status, e.version,
                   e.properties, e.updated_at
            FROM kg_entities e
            WHERE e.name ILIKE %(term)s OR %(raw)s ILIKE '%%' || e.name || '%%'
            ORDER BY e.name
            LIMIT %(limit)s
            """,
            {"term": f"%{term}%", "raw": term, "limit": max(1, min(limit, 50))},
        )
        return _rows(cur)


def related_entities(identifier: str, depth: int = 2) -> Dict[str, Any]:
    """Undirected traversal, same semantics as the backend's recursive CTE."""
    depth = max(0, min(int(depth), 6))
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            WITH RECURSIVE walk AS (
                SELECT CAST(%(root)s AS text) AS node_id, 0 AS depth,
                       ARRAY[CAST(%(root)s AS text)] AS visited
                UNION ALL
                SELECT CASE WHEN r.subject_id = w.node_id THEN r.object_id ELSE r.subject_id END,
                       w.depth + 1,
                       w.visited || CASE WHEN r.subject_id = w.node_id
                                         THEN r.object_id ELSE r.subject_id END
                FROM walk w
                JOIN kg_relationships r
                  ON (r.subject_id = w.node_id OR r.object_id = w.node_id)
                WHERE w.depth < %(depth)s
                  AND NOT (CASE WHEN r.subject_id = w.node_id
                                THEN r.object_id ELSE r.subject_id END) = ANY(w.visited)
            )
            SELECT DISTINCT node_id, min(depth) AS distance FROM walk
            WHERE depth > 0 GROUP BY node_id ORDER BY distance, node_id
            """,
            {"root": identifier, "depth": depth},
        )
        reached = _rows(cur)
        if not reached:
            return {"entity": identifier, "related": [], "relationships": []}
        ids = [r["node_id"] for r in reached]
        cur.execute(
            """
            SELECT identifier, name, entity_type, status FROM kg_entities
            WHERE identifier = ANY(%(ids)s)
            """,
            {"ids": ids},
        )
        entities = _rows(cur)
        cur.execute(
            """
            SELECT identifier, subject_id, predicate, object_id, status
            FROM kg_relationships
            WHERE subject_id = ANY(%(ids)s) OR object_id = ANY(%(ids)s)
            """,
            {"ids": ids + [identifier]},
        )
        rels = _rows(cur)
    return {"entity": identifier, "related": entities, "relationships": rels}


# ----------------------------------------------------------------------
# Inventory
# ----------------------------------------------------------------------
def stats() -> Dict[str, Any]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              (SELECT count(*) FROM knowledge_cards) AS cards,
              (SELECT count(*) FROM knowledge_cards WHERE upper(status::text) = 'DRAFT') AS draft_cards,
              (SELECT count(*) FROM wiki_blocks) AS blocks,
              (SELECT count(*) FROM document_embeddings) AS document_embeddings,
              (SELECT count(*) FROM knowledge_card_embeddings) AS card_embeddings,
              (SELECT count(*) FROM kg_entities) AS entities,
              (SELECT count(*) FROM kg_relationships) AS relationships,
              (SELECT count(*) FROM websites) AS websites
            """
        )
        return _rows(cur)[0]


def embedding(text: str) -> List[float]:
    """Embed a query string against the vLLM embedding server."""
    import httpx

    base = os.getenv("EMBED_BASE_URL") or os.getenv("EMBEDDING_VLLM_URL") or "http://127.0.0.1:8002/v1"
    model = os.getenv("EMBEDDING_MODEL") or "bge-m3"
    headers = {"Content-Type": "application/json"}
    key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        resp = httpx.post(
            f"{base.rstrip('/')}/embeddings",
            json={"model": model, "input": text[:4000]},
            headers=headers,
            timeout=30.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json().get("data") or []
        return list(data[0]["embedding"]) if data else []
    except Exception:
        return []
