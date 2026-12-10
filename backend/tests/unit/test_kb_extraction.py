"""Unit tests for the KB extraction engine.

These are the regression net for the defect that motivated the module: the KB
pipeline had no extraction step, so a real document produced no graph facts.
Each test exercises one deterministic pass against a small ontology fixture.
"""

from __future__ import annotations

import pytest

from app.services.kb.extraction import OntologyIndex, extract_document


@pytest.fixture()
def ontology():
    return {
        "name": "test",
        "entity_types": [
            {
                "name": "Country",
                "label": "Country",
                "properties": [
                    {"name": "population", "label": "Population", "datatype": "integer"},
                    {"name": "iso3", "label": "ISO3", "datatype": "string"},
                ],
                "relationships": [],
            },
            {
                "name": "Donor",
                "label": "Donor",
                "properties": [
                    {"name": "donorType", "label": "Donor Type", "datatype": "string"}
                ],
                "relationships": [],
            },
            {
                "name": "Operation",
                "label": "Operation",
                "properties": [
                    {"name": "budgetUsd", "label": "Budget (USD)", "datatype": "decimal"}
                ],
                "relationships": [],
            },
            {
                "name": "Region",
                "label": "Region",
                "properties": [],
                "relationships": [],
            },
        ],
        "relationships": [
            {"name": "funds", "label": "funds", "from": "Donor", "to": "Operation"},
            {"name": "locatedIn", "label": "located in", "from": "Country", "to": "Region"},
        ],
        "global_properties": [],
    }


def test_table_becomes_property_facts(ontology):
    text = """
## Country: Kenya

| Name | Population | ISO3 |
|---|---|---|
| Kenya | 55,100,586 | KEN |
| Uganda | 48,582,334 | UGA |
"""
    result = extract_document(text, ontology, document_title="Kenya profile")

    assert result.method == "rules"
    assert result.degraded is None
    pairs = {(f["entity"], f["property"], f["value"]) for f in result.properties}
    assert ("Kenya", "population", "55,100,586") in pairs
    assert ("Uganda", "iso3", "UGA") in pairs
    # The declared datatype wins over inference.
    population = next(f for f in result.properties if f["property"] == "population")
    assert population["datatype"] == "integer"


def test_key_value_lines_under_typed_heading(ontology):
    text = """
## Donor: ECHO

Donor Type: Institutional
Population: 12
"""
    result = extract_document(text, ontology, document_title="ECHO")
    facts = {(f["entity"], f["property"], f["value"]) for f in result.properties}
    assert ("ECHO", "donorType", "Institutional") in facts
    # `Population` is not a Donor property, so it must be reported, not attached.
    assert any(u["label"] == "Population" for u in result.unmapped)


def test_definition_sentence_creates_typed_entity(ontology):
    result = extract_document(
        "Uganda is a country in East Africa.",
        ontology,
        document_title="note",
    )
    assert {"name": "Uganda", "entity_type": "Country"} in [
        {"name": e["name"], "entity_type": e["entity_type"]} for e in result.entities
    ]


def test_relationship_sentence_becomes_triple(ontology):
    result = extract_document(
        "USAID funds the 2024 HIP.",
        ontology,
        document_title="funding note",
    )
    assert result.triples, "a known relationship verb must produce a triple"
    triple = result.triples[0]
    assert triple["predicate"] == "funds"
    assert triple["subject_type"] == "Donor"
    assert triple["object_type"] == "Operation"
    assert triple["subject"] == "USAID"


def test_unknown_table_column_is_reported_as_unmapped(ontology):
    text = """
## Country: Kenya

| Name | Population | Mystery Column |
|---|---|---|
| Kenya | 55,100,586 | x |
"""
    result = extract_document(text, ontology, document_title="t")
    assert any(
        u["kind"] == "property" and u["label"] == "Mystery Column" for u in result.unmapped
    )


def test_llm_mode_degrades_to_rules_without_a_server(ontology, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    result = extract_document(
        "## Country: Kenya\n\nPopulation: 1,000\n",
        ontology,
        document_title="t",
        mode="llm",
    )
    assert result.method == "rules"
    assert result.degraded and "llm" in result.degraded.lower()
    assert any(f["property"] == "population" for f in result.properties)


def test_empty_ontology_is_reported_not_crashed():
    result = extract_document("Kenya is a country.", {"entity_types": []})
    assert result.is_empty()
    assert result.degraded


def test_key_value_without_section_terminates(ontology):
    """Regression: the line loop must advance on every branch."""
    result = extract_document(
        "Population: 10\nPopulation: 20\n", ontology, document_title="t"
    )
    # No typed section, so nothing can be attached; the call must simply return.
    assert result.properties == []


def test_ontology_index_maps_labels_and_identifiers(ontology):
    index = OntologyIndex.build(ontology)
    assert index.type_name("country") == "Country"
    assert index.property_for("Budget (USD)", "Operation")[0] == "budgetUsd"
    # A Country-only property must not attach to a Donor.
    assert index.property_for("Population", "Donor") is None
    # Untyped and unique: it resolves.
    assert index.property_for("Population", None)[0] == "population"


def test_relation_operands_are_short_noun_phrases(ontology):
    """A clause is not a node name.

    Regression: an unbounded capture turned "the EU funds the Kakuma WASH
    project, implemented by a Kenyan NGO partner" into two entities whose names
    were whole clauses.
    """
    a, b = "European Union", "Kakuma WASH Project"
    sentence = (
        f"{a} funds the {b} 2024, implemented by a Kenyan NGO partner."
    )
    result = extract_document(sentence, ontology, document_title="t")
    assert result.triples, "the relationship must still be found"
    triple = result.triples[0]
    assert triple["subject"] == a
    assert len(triple["object"].split()) <= 6
    assert "implemented" not in triple["object"]


def test_trailing_prepositional_phrase_is_trimmed(ontology):
    from app.services.kb.extraction import _trim_name

    assert _trim_name("Kakuma in 2024") == "Kakuma"
    assert _trim_name("the European Union") == "European Union"
    assert _trim_name("Kenya, which hosts refugees") == "Kenya"
