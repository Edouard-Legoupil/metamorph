"""Unit tests for the Knowledge Base Builder's pure parts.

These deliberately avoid the database: the parser and the text helpers are the
pieces that decide whether the authored ontology and templates seed correctly,
and they can be verified without a running PostgreSQL.
"""

from app.services.kb import ontology as ontology_lib
from app.services.kb import service


def test_authored_ontology_parses():
    document = ontology_lib.load_authored_ontology()

    assert document["stats"]["entity_types"] >= 80
    assert document["stats"]["relationships"] >= 100

    types = {t["name"]: t for t in document["entity_types"]}
    assert "Settlement" in types
    assert "Country" in types
    assert "LegalFramework" in types

    located_in = next(r for r in document["relationships"] if r["name"] == "locatedIn")
    assert located_in["from"] == "GeographicEntity"
    assert located_in["to"] == "GeographicEntity"

    settlement_props = {p["name"] for p in types["Settlement"]["properties"]}
    assert "populationFigure" in settlement_props
    assert "settlementType" in settlement_props


def test_authored_templates_parse():
    templates = ontology_lib.load_authored_templates()

    assert [t["card_code"] for t in templates] == ["KC-1", "KC-2", "KC-3", "KC-4", "KC-5", "KC-6"]

    kc2 = next(t for t in templates if t["card_code"] == "KC-2")
    assert kc2["entity_type"] == "Country"
    assert len(kc2["sections"]) == 10
    keys = [s["key"] for s in kc2["sections"]]
    assert len(keys) == len(set(keys))
    assert kc2["sections"][0]["word_limit"] > 0
    assert all(s["instructions"] for s in kc2["sections"])


def test_section_type_mapping_handles_plurals():
    risk_types = service._section_allowed_types({"operational", "risks", "assumptions"})
    assert "AccessConstraint" in risk_types
    assert "ConflictEvent" in risk_types

    population_types = service._section_allowed_types({"population", "profile", "demographics"})
    assert "Settlement" in population_types
    assert "PopulationGroup" in population_types


def test_chunking_is_lossless_for_short_text():
    text = "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."
    chunks = service._chunk_text(text, size=900)
    assert len(chunks) == 1
    assert "First paragraph." in chunks[0]
    assert "Third paragraph." in chunks[0]


def test_chunking_splits_a_long_block_and_loses_nothing():
    """The unit is now tokens, not characters; the property is unchanged.

    A single block far longer than the budget must be split into several chunks,
    and concatenating them must still contain every word of the input. (Exact
    string equality no longer holds because the splitter joins on word
    boundaries rather than cutting mid-token.)
    """
    text = "word " * 4000
    chunks = service._chunk_text(text)
    assert len(chunks) >= 3, [len(c) for c in chunks]
    joined = " ".join(chunks)
    assert joined.count("word") == 4000


def test_content_hash_is_content_not_url_identity():
    assert service.content_hash("same bytes") == service.content_hash("same bytes")
    assert service.content_hash("same bytes") != service.content_hash("different bytes")


def test_slugify_is_stable():
    assert service.slugify("UNHCR Humanitarian Knowledge Base") == "unhcr-humanitarian-knowledge-base"
    assert service.slugify("  ").startswith("kb-")


def test_database_name_is_a_safe_postgres_identifier():
    from app.services.kb import provisioning

    name = provisioning.database_name_for("UNHCR Humanitarian Knowledge Base")
    assert name == "kb_unhcr_humanitarian_knowledge_base"
    assert len(name) <= 63
    assert name.replace("_", "").isalnum()
    assert name.islower()
