"""
Unit tests for the knowledge-graph service.

The previous version of this file tested ``KnowledgeGraphService``, ``Entity`` and
``Relationship`` — none of which exist. The service is ``KnowledgeGraph`` and its
storage is PostgreSQL, so these tests target the real surface: deterministic ids,
the flat dict shape callers index into, enum coercion, and delegation to the
store.

Storage is mocked. What is under test here is the service's contract, not
Postgres; ``test_graph_store_integration.py`` covers the SQL.
"""

from unittest.mock import patch

import pytest

from app.services.knowledge_graph import (
    EntityType,
    KnowledgeGraph,
    KnowledgeStatus,
    ProvenanceLevel,
    RelationshipType,
    _as_enum,
)


@pytest.fixture
def kg():
    return KnowledgeGraph()


class TestEnumCoercion:
    def test_accepts_an_enum_member(self):
        assert _as_enum(EntityType.PERSON, EntityType) is EntityType.PERSON

    def test_accepts_the_string_value(self):
        assert _as_enum("Person", EntityType) is EntityType.PERSON

    def test_unknown_value_falls_back_to_generic(self):
        """An extractor emitting an unseen label must not abort a document."""
        assert _as_enum("Spacecraft", EntityType) is EntityType.GENERIC

    def test_none_falls_back_to_generic(self):
        assert _as_enum(None, EntityType) is EntityType.GENERIC

    def test_relationship_fallback_is_generic(self):
        assert _as_enum("WORMHOLE", RelationshipType) is RelationshipType.GENERIC


class TestDeterministicIdentity:
    def test_same_type_and_name_gives_the_same_id(self, kg):
        a = kg._generate_entity_id(EntityType.PERSON, "Ada Lovelace")
        b = kg._generate_entity_id(EntityType.PERSON, "Ada Lovelace")
        assert a == b

    def test_identity_is_case_insensitive(self, kg):
        assert kg._generate_entity_id(
            EntityType.PERSON, "Ada Lovelace"
        ) == kg._generate_entity_id(EntityType.PERSON, "ada lovelace")

    def test_different_type_gives_a_different_id(self, kg):
        assert kg._generate_entity_id(
            EntityType.PERSON, "Analytical Engine"
        ) != kg._generate_entity_id(EntityType.CONCEPT, "Analytical Engine")

    def test_id_fits_the_identifier_column(self, kg):
        """identifier is String(64); an md5 hex digest is 32 chars."""
        assert len(kg._generate_entity_id(EntityType.PERSON, "x")) == 32


class TestCreateEntity:
    def test_delegates_to_the_store_with_a_deterministic_id(self, kg):
        stored = {"identifier": "abc", "name": "Ada", "type": "Person"}
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_entity.return_value = stored
            result = kg.create_entity("Ada", EntityType.PERSON, properties={"field": "maths"})

        kwargs = store.upsert_entity.call_args.kwargs
        assert kwargs["identifier"] == kg._generate_entity_id(EntityType.PERSON, "Ada")
        assert kwargs["entity_type"] == "Person"
        assert kwargs["status"] == KnowledgeStatus.PROPOSED.value
        assert kwargs["properties"]["field"] == "maths"
        assert result is stored

    def test_provenance_level_is_defaulted(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_entity.return_value = {}
            kg.create_entity("Ada", EntityType.PERSON)
        assert (
            store.upsert_entity.call_args.kwargs["provenance"]["provenance_level"]
            == ProvenanceLevel.MEDIUM.value
        )

    def test_source_document_is_recorded_as_a_property(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_entity.return_value = {}
            kg.create_entity("Ada", EntityType.PERSON, source_document_id="doc-1")
        assert store.upsert_entity.call_args.kwargs["properties"]["source_document_id"] == "doc-1"

    def test_creation_is_cached(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_entity.return_value = {"identifier": "abc"}
            kg.create_entity("Ada", EntityType.PERSON)
        assert kg.entity_cache


class TestCreateRelationship:
    def test_id_is_subject_predicate_object(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_relationship.return_value = {"identifier": "x"}
            kg.create_relationship("s1", RelationshipType.PART_OF, "o1")
        assert store.upsert_relationship.call_args.kwargs["identifier"] == "s1_PART_OF_o1"

    def test_string_predicate_is_accepted(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.upsert_relationship.return_value = {}
            kg.create_relationship("s1", "RELATED_TO", "o1")
        assert store.upsert_relationship.call_args.kwargs["predicate"] == "RELATED_TO"


class TestQueriesDelegate:
    def test_search_passes_the_type_value(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.search_entities.return_value = []
            kg.search_entities("ada", EntityType.PERSON, 5)
        store.search_entities.assert_called_once_with("ada", "Person", 5)

    def test_entity_relationships_pass_the_predicate_value(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.get_entity_relationships.return_value = []
            kg.get_entity_relationships("id-1", RelationshipType.PART_OF)
        store.get_entity_relationships.assert_called_once_with("id-1", "PART_OF")

    def test_recent_changes_are_exposed(self, kg):
        """The monitor calls this; it did not exist before and failed silently."""
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.recent_changes.return_value = [{"entity_id": "e"}]
            assert kg.get_recent_changes(6) == [{"entity_id": "e"}]
        store.recent_changes.assert_called_once_with(6)

    def test_stats_come_from_the_store(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.stats.return_value = {"total_entities": 3}
            assert kg.get_knowledge_graph_stats() == {"total_entities": 3}

    def test_find_related_passes_predicate_values(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.find_related.return_value = {"paths_found": 0}
            kg.find_related_entities("id", 2, [RelationshipType.PART_OF])
        store.find_related.assert_called_once_with("id", 2, ["PART_OF"])

    def test_export_rejects_unsupported_formats(self, kg):
        with pytest.raises(ValueError, match="JSON"):
            kg.export_knowledge_subgraph(["a"], format="graphml")

    def test_export_json_delegates(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.export_subgraph.return_value = "{}"
            assert kg.export_knowledge_subgraph(["a"]) == "{}"


class TestValidation:
    def test_validated_status_on_success(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.update_entity.return_value = {}
            result = kg.validate_knowledge("e1", "curator", True, "looks right")
        assert result["new_status"] == KnowledgeStatus.VALIDATED.value
        assert result["validated_by"] == "curator"

    def test_rejected_status_on_failure(self, kg):
        with patch("app.services.knowledge_graph.graph_store") as store:
            store.update_entity.return_value = {}
            result = kg.validate_knowledge("e1", "curator", False)
        assert result["new_status"] == KnowledgeStatus.REJECTED.value


class TestCardDelegation:
    def test_create_knowledge_card_delegates_to_the_card_service(self, kg):
        """The method existed only as a call site before; this pins it exists."""
        with patch(
            "app.services.knowledge_cards.create_knowledge_card",
            return_value={"id": "card-1"},
        ) as create:
            result = kg.create_knowledge_card("KC-1", "# T\n\n## A\n\nb", source_entity="e1")
        assert result == {"id": "card-1"}
        kwargs = create.call_args.kwargs
        assert kwargs["card_type"] == "KC-1"
        assert kwargs["source_entity"] == "e1"
