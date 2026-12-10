"""
Unit tests for the vector store.

Replaces a test file that patched ``engine.connect`` and relied on the module
import connecting to a live database — which made it hang. These test the parts
that are pure logic: pgvector literal serialisation, jsonb serialisation, the
dimension guard, and the width-reconciliation decision. No connection is opened.

The database side is covered by ``tests/integration`` where a real Postgres is
available.
"""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.services import vector_store as vs


class TestPgvectorLiteral:
    def test_renders_the_pgvector_text_form(self):
        assert vs._pgvector_literal([1, 2.5]) == "[1.0,2.5]"

    def test_empty_sequence_renders_an_empty_vector(self):
        assert vs._pgvector_literal([]) == "[]"

    def test_none_is_rejected(self):
        with pytest.raises(ValueError):
            vs._pgvector_literal(None)

    def test_floats_are_not_locale_dependent(self):
        """repr() is what pgvector parses; str() formatting could drift."""
        assert "0.1" in vs._pgvector_literal([0.1])


class TestJsonSerialisation:
    def test_dict_becomes_json_text(self):
        """psycopg2 has no dict adapter; the value is cast to jsonb in SQL."""
        assert vs._json_or_empty({"a": 1}) == '{"a": 1}'

    def test_none_becomes_an_empty_object(self):
        assert vs._json_or_empty(None) == "{}"


class TestDimensionGuard:
    def test_store_rejects_a_mismatched_vector(self):
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 4
        svc.index_type = "HNSW"
        with pytest.raises(HTTPException) as exc:
            svc.store_document_embedding("d1", [0.1, 0.2])
        assert exc.value.status_code == 400
        assert "Expected 4" in exc.value.detail

    def test_search_rejects_a_mismatched_vector(self):
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 4
        with pytest.raises(HTTPException):
            svc.semantic_search_documents([0.1])

    def test_message_names_both_numbers(self):
        """A bare 'mismatch' wastes the operator's next hour."""
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 1024
        with pytest.raises(HTTPException) as exc:
            svc.store_document_embedding("d1", [0.1] * 3)
        assert "1024" in exc.value.detail and "3" in exc.value.detail


class TestDimensionReconciliation:
    """Switching embedding model leaves a table sized for the old one."""

    def test_matching_width_is_left_alone(self):
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 1024
        conn = MagicMock()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(svc, "_vector_column_dimensions", lambda *_: 1024)
            svc._ensure_dimension(conn, "document_embeddings")
        conn.execute.assert_not_called()

    def test_empty_mismatched_table_is_recreated(self):
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 1024
        conn = MagicMock()
        conn.execute.return_value.scalar.return_value = 0
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(svc, "_vector_column_dimensions", lambda *_: 384)
            svc._ensure_dimension(conn, "document_embeddings")
        statements = " ".join(str(c.args[0]) for c in conn.execute.call_args_list)
        assert "DROP TABLE" in statements

    def test_populated_mismatched_table_is_refused(self):
        """Dropping embeddings silently would discard data — the operator decides."""
        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 1024
        conn = MagicMock()
        conn.execute.return_value.scalar.return_value = 7
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(svc, "_vector_column_dimensions", lambda *_: 384)
            with pytest.raises(HTTPException) as exc:
                svc._ensure_dimension(conn, "document_embeddings")
        assert exc.value.status_code == 500
        assert "384" in exc.value.detail and "1024" in exc.value.detail
        assert "TRUNCATE" in exc.value.detail


class TestSearchDegradation:
    def test_sql_failure_becomes_a_500_http_error(self):
        """A driver error must reach the endpoint as an HTTP status, not a 500 trace."""
        from sqlalchemy.exc import SQLAlchemyError

        svc = vs.VectorStoreService.__new__(vs.VectorStoreService)
        svc.dimensions = 2
        broken = MagicMock()
        broken.connect.side_effect = SQLAlchemyError("down")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(vs, "engine", broken)
            with pytest.raises(HTTPException) as exc:
                svc.semantic_search_documents([0.1, 0.2])
        assert exc.value.status_code == 500
        assert "down" in exc.value.detail
