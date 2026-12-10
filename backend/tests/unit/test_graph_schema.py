"""
Schema tests for the knowledge graph.

These replace a Neo4j test that created a :Country node and read it back. The
graph is now two PostgreSQL tables, so the equivalent assertions are about the
declared schema: the columns that are queried, the indexes that make them
queryable, and the foreign key that keeps an edge from pointing at nothing.

Pure metadata inspection — no database required.
"""

import pytest
from sqlalchemy import inspect

from app.models.sql.knowledge_graph import KGEntity, KGRelationship


class TestEntityTable:
    def test_tablename(self):
        assert KGEntity.__tablename__ == "kg_entities"

    def test_identifier_is_the_primary_key(self):
        """Identity is the hash of (type, name), not a surrogate serial."""
        pk = inspect(KGEntity).primary_key
        assert [c.name for c in pk] == ["identifier"]

    @pytest.mark.parametrize(
        "column", ["identifier", "name", "entity_type", "status", "version"]
    )
    def test_query_columns_exist(self, column):
        assert column in inspect(KGEntity).columns

    def test_properties_are_json_not_fixed_columns(self):
        """The extractor emits arbitrary keys, so a fixed schema would drop them."""
        prop = inspect(KGEntity).columns["properties"]
        assert prop.nullable is True
        assert "JSON" in str(prop.type).upper()

    def test_name_and_type_are_not_nullable(self):
        cols = inspect(KGEntity).columns
        assert cols["name"].nullable is False
        assert cols["entity_type"].nullable is False
        assert cols["status"].nullable is False

    def test_search_and_filter_columns_are_indexed(self):
        """search_entities and the stats query filter on these; unindexed would scan."""
        indexed = {idx.name for idx in KGEntity.__table__.indexes}
        indexed |= {c.name for c in KGEntity.__table__.columns if c.index}
        assert any("type" in n for n in indexed), indexed
        assert any("status" in n for n in indexed), indexed


class TestRelationshipTable:
    def test_tablename(self):
        assert KGRelationship.__tablename__ == "kg_relationships"

    def test_identifier_is_the_primary_key(self):
        pk = inspect(KGRelationship).primary_key
        assert [c.name for c in pk] == ["identifier"]

    @pytest.mark.parametrize(
        "column", ["identifier", "subject_id", "predicate", "object_id", "status"]
    )
    def test_edge_columns_exist(self, column):
        assert column in inspect(KGRelationship).columns

    def test_edges_cascade_when_an_endpoint_is_deleted(self):
        """A dangling edge would make traversal return ids that resolve to nothing."""
        fks = list(KGRelationship.__table__.foreign_keys)
        assert len(fks) == 2, f"expected subject and object FKs, got {fks}"
        for fk in fks:
            assert fk.column.table.name == "kg_entities"
            assert fk.ondelete == "CASCADE"

    def test_traversal_columns_are_indexed(self):
        """find_related joins on subject_id OR object_id at every recursion level."""
        indexed = {idx.name for idx in KGRelationship.__table__.indexes}
        assert len(indexed) >= 2, indexed


class TestGraphShape:
    def test_an_edge_needs_both_endpoints(self):
        cols = inspect(KGRelationship).columns
        assert cols["subject_id"].nullable is False
        assert cols["object_id"].nullable is False
        assert cols["predicate"].nullable is False
