"""
Vector Store Service using PostgreSQL pgvector extension

Provides semantic search, similarity matching, and hybrid query capabilities
using PostgreSQL's pgvector extension for efficient vector operations.
"""

import logging
import os
import threading
import time
from typing import List, Dict, Any, Optional
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from fastapi import HTTPException
from app.core.config import settings
from app.database import engine


def _json_or_empty(value):
    """Serialise a mapping for a jsonb column.

    psycopg2 has no default adapter for dict ("can't adapt type 'dict'"), so the
    value is passed as JSON text and cast in SQL.
    """
    import json as _json

    return _json.dumps(value or {})


def _pgvector_literal(values) -> str:
    """Serialise a float sequence to pgvector's text input form.

    psycopg2 sends a Python list as an ARRAY[..] literal, and PostgreSQL then has
    no ``vector <=> numeric[]`` operator -- measured at runtime as "operator does
    not exist: vector <=> numeric[]". Handing pgvector the ``[a,b,c]`` text form
    and casting it in SQL is the portable way to bind a vector parameter.
    """
    if values is None:
        raise ValueError("embedding values are required")
    return "[" + ",".join(repr(float(v)) for v in values) + "]"



log = logging.getLogger(__name__)


class VectorStoreService:
    """Service for vector-based operations using pgvector"""
    
    def __init__(self):
        self.db_url = settings.sqlalchemy_database_url
        self.dimensions = int(os.getenv("VECTOR_DIMENSIONS", "384"))
        self.index_type = os.getenv("VECTOR_INDEX_TYPE", "HNSW")
        self.hnsw_m = int(os.getenv("VECTOR_M", "16"))
        self.hnsw_ef_construction = int(os.getenv("VECTOR_EF_CONSTRUCTION", "64"))
        self.hnsw_ef_search = int(os.getenv("VECTOR_EF_SEARCH", "40"))
        
        # Initialisation is LAZY and non-fatal.
        #
        # This module is imported from app.main, so running DDL in __init__ meant
        # that an unreachable database -- or, worse, a table whose vector width
        # differs from VECTOR_DIMENSIONS -- turned into an import-time exception
        # that took down every router and every test module that touched the app.
        # A vector index is an optimisation: semantic search degrades without it
        # (see the MCP layer's ``degraded`` contract), while an API that cannot be
        # imported degrades everything. So the first real operation attempts
        # initialisation once, records why it failed, and keeps serving.
        self._initialised = False
        self._init_error: Optional[str] = None
        self._lock = threading.Lock()

    # -- lazy bootstrap ---------------------------------------------------
    def ensure_ready(self) -> Optional[str]:
        """Initialise on first use. Returns the error string, or None when ready.

        Idempotent and thread-safe: concurrent first requests each find the flag
        already set once one of them wins, and a failure is not retried on every
        request (that would turn an outage into a connection storm).
        """
        # Instances built with ``__new__`` (unit tests of the pure helpers) have
        # no state yet; initialise it here rather than requiring a constructor.
        if not hasattr(self, "_initialised"):
            self._initialised = False
            self._init_error = None
            self._lock = threading.Lock()
        if self._initialised:
            return self._init_error
        with self._lock:
            if self._initialised:
                return self._init_error
            last_error: Optional[str] = None
            for attempt in range(1, 4):
                try:
                    self._ensure_pgvector_extension()
                    self._initialize_vector_tables()
                    last_error = None
                    break
                except Exception as exc:  # SQLAlchemyError or a dimension mismatch
                    last_error = f"{type(exc).__name__}: {exc}"
                    log.warning(
                        "vector store not ready (attempt %s/3): %s", attempt, last_error
                    )
                    if attempt < 3:
                        time.sleep(min(2 ** attempt, 8))
            self._initialised = True
            self._init_error = last_error
            return self._init_error
    
    def _ensure_pgvector_extension(self) -> None:
        """Ensure pgvector extension is enabled in the database"""
        try:
            with engine.connect() as conn:
                # Check if extension exists
                result = conn.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
                if result.fetchone() is None:
                    # Enable the extension
                    conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                    conn.commit()
                    print("✅ pgvector extension enabled successfully")
                else:
                    print("✅ pgvector extension already enabled")
        except SQLAlchemyError as e:
            print(f"❌ Error enabling pgvector extension: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enable pgvector extension: {str(e)}"
            )
    
    def _vector_column_dimensions(self, conn, table: str) -> Optional[int]:
        """Width of the table's ``embedding`` column, or None if it has no rows to judge.

        CREATE TABLE IF NOT EXISTS silently keeps an existing table, so switching
        the embedding model (384 -> 1024 dimensions) leaves a column that rejects
        every new vector with "expected 384 dimensions, not 1024". Detecting the
        mismatch is what turns that into a clear message instead of a runtime
        DataError on the first insert.
        """
        row = conn.execute(
            text(
                """
                SELECT atttypmod
                FROM pg_attribute
                WHERE attrelid = CAST(:tbl AS regclass)
                  AND attname = 'embedding'
                  AND NOT attisdropped
                """
            ),
            {"tbl": table},
        ).fetchone()
        if not row or row[0] is None or row[0] < 0:
            return None
        # pgvector stores the dimension directly in atttypmod.
        return int(row[0])

    def _ensure_dimension(self, conn, table: str) -> None:
        """Recreate ``table`` when its vector width differs from the configured one.

        Only an empty table is recreated. If it holds rows, the mismatch is
        reported and left alone: dropping embeddings silently would discard data
        that takes a full re-embed to rebuild, and that is the operator's call,
        not a startup side effect.
        """
        existing = self._vector_column_dimensions(conn, table)
        if existing is None or existing == self.dimensions:
            return

        count = conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() or 0
        if count:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"{table} was created with vector({existing}) but "
                    f"VECTOR_DIMENSIONS={self.dimensions}. The table holds {count} "
                    "row(s), so it is not recreated automatically. Either set "
                    f"VECTOR_DIMENSIONS={existing} to match the data, or empty the "
                    f"table (TRUNCATE {table}) and restart to re-embed."
                ),
            )

        conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        conn.commit()
        print(f"♻️  {table}: recreated at vector({self.dimensions}) (was {existing}, table was empty)")

    def _initialize_vector_tables(self) -> None:
        """Create vector tables if they don't exist"""
        try:
            with engine.connect() as conn:
                # Reconcile an existing table's width before CREATE TABLE IF NOT
                # EXISTS can silently keep it.
                for tbl in ("document_embeddings", "knowledge_card_embeddings"):
                    if conn.execute(
                        text("SELECT to_regclass(:t)"), {"t": tbl}
                    ).scalar():
                        self._ensure_dimension(conn, tbl)

                # Create document embeddings table
                conn.execute(text("""
                CREATE TABLE IF NOT EXISTS document_embeddings (
                    id SERIAL PRIMARY KEY,
                    document_id VARCHAR(255) NOT NULL,
                    document_type VARCHAR(50),
                    document_source VARCHAR(255),
                    embedding vector(:dimensions) NOT NULL,
                    metadata JSONB,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    UNIQUE(document_id)
                )
                """).bindparams(dimensions=self.dimensions))
                
                # Create index based on configuration
                if self.index_type.upper() == "HNSW":
                    conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_document_embeddings_hnsw 
                    ON document_embeddings USING hnsw (embedding vector_l2_ops)
                    """))
                else:  # IVFFlat
                    conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_document_embeddings_ivfflat 
                    ON document_embeddings USING ivfflat (embedding vector_l2_ops)
                    """))
                
                # Create index for document_id lookup
                conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_document_embeddings_doc_id 
                ON document_embeddings (document_id)
                """))
                
                # Create knowledge card embeddings table
                conn.execute(text("""
                CREATE TABLE IF NOT EXISTS knowledge_card_embeddings (
                    id SERIAL PRIMARY KEY,
                    card_id VARCHAR(50) NOT NULL,
                    card_type VARCHAR(50),
                    section_name VARCHAR(100),
                    embedding vector(:dimensions) NOT NULL,
                    content_text TEXT,
                    metadata JSONB,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                )
                """).bindparams(dimensions=self.dimensions))
                
                # Create index for knowledge card embeddings
                if self.index_type.upper() == "HNSW":
                    conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_knowledge_card_embeddings_hnsw 
                    ON knowledge_card_embeddings USING hnsw (embedding vector_l2_ops)
                    """))
                else:  # IVFFlat
                    conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_knowledge_card_embeddings_ivfflat 
                    ON knowledge_card_embeddings USING ivfflat (embedding vector_l2_ops)
                    """))
                
                conn.commit()
                print("✅ Vector tables initialized successfully")
        except SQLAlchemyError as e:
            print(f"❌ Error initializing vector tables: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to initialize vector tables: {str(e)}"
            )
    
    def store_document_embedding(
        self, 
        document_id: str, 
        embedding: List[float], 
        document_type: str = "unknown",
        document_source: str = "",
        metadata: Dict[str, Any] = None
    ) -> Dict[str, Any]:
        """Store a document embedding in the vector store"""
        if len(embedding) != self.dimensions:
            raise HTTPException(
                status_code=400,
                detail=f"Embedding dimension mismatch. Expected {self.dimensions}, got {len(embedding)}"
            )
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    INSERT INTO document_embeddings 
                    (document_id, document_type, document_source, embedding, metadata)
                    VALUES (:document_id, :document_type, :document_source, CAST(:embedding AS vector), CAST(:metadata AS jsonb))
                    ON CONFLICT (document_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        document_type = EXCLUDED.document_type,
                        document_source = EXCLUDED.document_source,
                        metadata = EXCLUDED.metadata,
                        updated_at = NOW()
                    RETURNING id, document_id, created_at, updated_at
                    """
                ), {
                    "document_id": document_id,
                    "document_type": document_type,
                    "document_source": document_source,
                    "embedding": _pgvector_literal(embedding),
                    "metadata": _json_or_empty(metadata)
                })
                
                conn.commit()
                return dict(result.fetchone()._mapping)
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to store document embedding: {str(e)}"
            )
    
    def store_knowledge_card_embedding(
        self, 
        card_id: str, 
        section_name: str, 
        embedding: List[float],
        card_type: str = "unknown",
        content_text: str = "",
        metadata: Dict[str, Any] = None
    ) -> Dict[str, Any]:
        """Store a knowledge card section embedding in the vector store"""
        if len(embedding) != self.dimensions:
            raise HTTPException(
                status_code=400,
                detail=f"Embedding dimension mismatch. Expected {self.dimensions}, got {len(embedding)}"
            )
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    INSERT INTO knowledge_card_embeddings 
                    (card_id, card_type, section_name, embedding, content_text, metadata)
                    VALUES (:card_id, :card_type, :section_name, CAST(:embedding AS vector), :content_text, CAST(:metadata AS jsonb))
                    RETURNING id, card_id, section_name, created_at
                    """
                ), {
                    "card_id": card_id,
                    "card_type": card_type,
                    "section_name": section_name,
                    "embedding": _pgvector_literal(embedding),
                    "content_text": content_text,
                    "metadata": _json_or_empty(metadata)
                })
                
                conn.commit()
                return dict(result.fetchone()._mapping)
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to store knowledge card embedding: {str(e)}"
            )
    
    def semantic_search_documents(
        self, 
        query_embedding: List[float], 
        limit: int = 10,
        min_score: float = 0.1
    ) -> List[Dict[str, Any]]:
        """Perform semantic search on documents using vector similarity"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        if len(query_embedding) != self.dimensions:
            raise HTTPException(
                status_code=400,
                detail=f"Query embedding dimension mismatch. Expected {self.dimensions}, got {len(query_embedding)}"
            )
        
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    SELECT 
                        id, 
                        document_id, 
                        document_type, 
                        document_source, 
                        metadata,
                        1 - (embedding <=> CAST(:query_embedding AS vector)) AS similarity_score
                    FROM document_embeddings
                    WHERE 1 - (embedding <=> CAST(:query_embedding AS vector)) > :min_score
                    ORDER BY similarity_score DESC
                    LIMIT :limit
                    """
                ), {
                    "query_embedding": _pgvector_literal(query_embedding),
                    "min_score": min_score,
                    "limit": limit
                })
                
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to perform semantic search: {str(e)}"
            )
    
    def semantic_search_knowledge_cards(
        self, 
        query_embedding: List[float], 
        limit: int = 10,
        min_score: float = 0.1
    ) -> List[Dict[str, Any]]:
        """Perform semantic search on knowledge card sections using vector similarity"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        if len(query_embedding) != self.dimensions:
            raise HTTPException(
                status_code=400,
                detail=f"Query embedding dimension mismatch. Expected {self.dimensions}, got {len(query_embedding)}"
            )
        
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    SELECT 
                        id, 
                        card_id, 
                        card_type, 
                        section_name, 
                        content_text,
                        metadata,
                        1 - (embedding <=> CAST(:query_embedding AS vector)) AS similarity_score
                    FROM knowledge_card_embeddings
                    WHERE 1 - (embedding <=> CAST(:query_embedding AS vector)) > :min_score
                    ORDER BY similarity_score DESC
                    LIMIT :limit
                    """
                ), {
                    "query_embedding": _pgvector_literal(query_embedding),
                    "min_score": min_score,
                    "limit": limit
                })
                
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to perform knowledge card semantic search: {str(e)}"
            )
    
    def hybrid_search(
        self, 
        query_embedding: List[float],
        text_query: str = "",
        limit: int = 10,
        min_score: float = 0.1
    ) -> List[Dict[str, Any]]:
        """Perform hybrid search combining vector similarity and text search"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        if len(query_embedding) != self.dimensions:
            raise HTTPException(
                status_code=400,
                detail=f"Query embedding dimension mismatch. Expected {self.dimensions}, got {len(query_embedding)}"
            )
        
        try:
            with engine.connect() as conn:
                # Combine vector similarity with text search
                result = conn.execute(
                    text("""
                    SELECT 
                        id, 
                        document_id, 
                        document_type, 
                        document_source, 
                        metadata,
                        1 - (embedding <=> CAST(:query_embedding AS vector)) AS similarity_score,
                        ts_rank(
                            to_tsvector('english', document_source || ' ' || COALESCE(metadata->>'title', '')),
                            plainto_tsquery('english', :text_query)
                        ) AS text_score,
                        (1 - (embedding <=> CAST(:query_embedding AS vector))) * 0.7 + 
                        ts_rank(
                            to_tsvector('english', document_source || ' ' || COALESCE(metadata->>'title', '')),
                            plainto_tsquery('english', :text_query)
                        ) * 0.3 AS combined_score
                    FROM document_embeddings
                    WHERE 
                        1 - (embedding <=> CAST(:query_embedding AS vector)) > :min_score
                        AND (:text_query = '' OR 
                            to_tsvector('english', document_source || ' ' || COALESCE(metadata->>'title', '')) @@ 
                            plainto_tsquery('english', :text_query))
                    ORDER BY combined_score DESC
                    LIMIT :limit
                    """
                ), {
                    "query_embedding": _pgvector_literal(query_embedding),
                    "text_query": text_query,
                    "min_score": min_score,
                    "limit": limit
                })
                
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to perform hybrid search: {str(e)}"
            )
    
    def get_embedding_stats(self) -> Dict[str, Any]:
        """Get statistics about the vector store"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        try:
            with engine.connect() as conn:
                # Get document embeddings stats
                doc_result = conn.execute(text("""
                    SELECT 
                        COUNT(*) as document_count,
                        COUNT(DISTINCT document_type) as type_count
                    FROM document_embeddings
                """))
                
                # Get knowledge card embeddings stats
                card_result = conn.execute(text("""
                    SELECT 
                        COUNT(*) as card_count,
                        COUNT(DISTINCT card_id) as unique_cards,
                        COUNT(DISTINCT section_name) as section_count
                    FROM knowledge_card_embeddings
                """))
                
                # SQLAlchemy 2.x returns Row objects, which dict() cannot consume;
                # _mapping is the supported conversion. The old dict(fetchone())
                # raised "cannot convert dictionary update sequence element #0 to a
                # sequence" on every call.
                doc_row = doc_result.fetchone()
                card_row = card_result.fetchone()

                return {
                    "documents": dict(doc_row._mapping) if doc_row else {},
                    "knowledge_cards": dict(card_row._mapping) if card_row else {},
                    "dimensions": self.dimensions,
                    "index_type": self.index_type
                }
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to get embedding stats: {str(e)}"
            )
    
    def delete_document_embedding(self, document_id: str) -> bool:
        """Delete a document embedding from the vector store"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    DELETE FROM document_embeddings 
                    WHERE document_id = :document_id
                    """
                ), {"document_id": document_id})
                
                conn.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to delete document embedding: {str(e)}"
            )
    
    def delete_knowledge_card_embeddings(self, card_id: str) -> bool:
        """Delete all embeddings for a knowledge card"""
        self.ensure_ready()  # best-effort bootstrap; see ensure_ready
        try:
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    DELETE FROM knowledge_card_embeddings 
                    WHERE card_id = :card_id
                    """
                ), {"card_id": card_id})
                
                conn.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to delete knowledge card embeddings: {str(e)}"
            )


# Singleton instance
vector_store_service = VectorStoreService()
