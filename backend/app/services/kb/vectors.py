"""pgvector operations scoped to one instance database.

The instance database carries its own ``document_embeddings`` table, so the
vector index is as isolated as the registry and the graph. Chunk documents are
namespaced only for readability; the isolation itself comes from the database.

The table shape matches the legacy one (same column names) so an operator can
move data between deployments with a plain ``pg_dump`` and so the existing
``document_embeddings`` tooling remains familiar.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app.services.embeddings import embed_text


def dimensions() -> int:
    return int(os.getenv("VECTOR_DIMENSIONS", "1024"))


def _literal(values: List[float]) -> str:
    return "[" + ",".join(repr(float(v)) for v in values) + "]"


def ensure_schema(engine: Engine) -> None:
    """Create the extension, table and indexes in an instance database."""
    dims = dimensions()
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS document_embeddings (
                    id SERIAL PRIMARY KEY,
                    document_id VARCHAR(255) NOT NULL,
                    document_type VARCHAR(255),
                    document_source VARCHAR(1000),
                    embedding vector({dims}) NOT NULL,
                    metadata JSONB,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    UNIQUE(document_id)
                )
                """
            )
        )
        # Heal tables created before these widths were corrected. `document_type`
        # held a MIME type in VARCHAR(50), which is narrower than the Office Open
        # XML types an upload produces --
        # `application/vnd.openxmlformats-officedocument.wordprocessingml.document`
        # is 71 characters -- so every DOCX and XLSX chunk failed to embed.
        # `document_source` held a canonical URL in VARCHAR(255) when the registry
        # allows 1000. Widening a varchar is a catalogue-only change in
        # PostgreSQL, so this is cheap, it rewrites no rows, and re-running it is
        # a no-op.
        conn.execute(
            text(
                "ALTER TABLE document_embeddings "
                "ALTER COLUMN document_type TYPE VARCHAR(255)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE document_embeddings "
                "ALTER COLUMN document_source TYPE VARCHAR(1000)"
            )
        )
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_kb_document_embeddings_hnsw
                ON document_embeddings USING hnsw (embedding vector_l2_ops)
                """
            )
        )
        # Cosine distance backs the fused hybrid search (see kb/search.py). The
        # L2 index above stays for the legacy vector endpoints, which order by
        # ``<=>``-incompatible distances. Two HNSW indexes on the same column is
        # a deliberate, small write cost for a large read benefit: the two
        # search paths never have to agree on a similarity definition.
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_kb_document_embeddings_hnsw_cosine
                ON document_embeddings USING hnsw (embedding vector_cosine_ops)
                """
            )
        )


def store_embedding(
    db: Session,
    *,
    document_id: str,
    content: str,
    metadata: Dict[str, Any],
    document_type: str = "kb-document",
    document_source: str = "",
    vector: Optional[List[float]] = None,
    embed_config: Optional[Dict[str, Any]] = None,
) -> str:
    """Embed (unless supplied) and upsert one chunk. Returns the status."""
    config = embed_config or {}
    values = vector if vector is not None else embed_text(
        content, base_url=config.get("base_url"), model=config.get("model")
    )
    if not values:
        return "unavailable"
    if len(values) != dimensions():
        return "dimension_mismatch"
    db.execute(
        text(
            """
            INSERT INTO document_embeddings
                (document_id, document_type, document_source, embedding, metadata)
            VALUES
                (:document_id, :document_type, :document_source,
                 CAST(:embedding AS vector), CAST(:metadata AS jsonb))
            ON CONFLICT (document_id) DO UPDATE SET
                embedding = EXCLUDED.embedding,
                metadata = EXCLUDED.metadata,
                document_type = EXCLUDED.document_type,
                document_source = EXCLUDED.document_source,
                updated_at = NOW()
            """
        ),
        {
            "document_id": document_id,
            "document_type": document_type,
            "document_source": document_source,
            "embedding": _literal(values),
            "metadata": json.dumps(metadata or {}, default=str),
        },
    )
    return "embedded"


def delete_document(db: Session, document_id: str) -> None:
    db.execute(
        text("DELETE FROM document_embeddings WHERE document_id LIKE :prefix"),
        {"prefix": f"{document_id}:%"},
    )


def delete_prefix(db: Session, prefix: str) -> None:
    db.execute(
        text("DELETE FROM document_embeddings WHERE document_id LIKE :prefix"),
        {"prefix": f"{prefix}%"},
    )


def search(db: Session, query: str, *, limit: int = 10) -> Dict[str, Any]:
    vector = embed_text(query)
    if not vector:
        return {"results": [], "degraded": "embedding server unavailable"}
    try:
        rows = db.execute(
            text(
                """
                SELECT document_id, metadata,
                       1 - (embedding <=> CAST(:q AS vector)) AS similarity
                FROM document_embeddings
                ORDER BY similarity DESC
                LIMIT :limit
                """
            ),
            {"q": _literal(vector), "limit": limit},
        ).fetchall()
    except Exception as exc:  # table missing on a partially provisioned database
        return {"results": [], "degraded": str(exc)[:200]}

    results = []
    for row in rows:
        mapping = row._mapping
        results.append(
            {
                "document_id": mapping["document_id"],
                "metadata": mapping["metadata"] or {},
                "similarity": round(float(mapping["similarity"] or 0), 4),
            }
        )
    return {"results": results, "degraded": None}
