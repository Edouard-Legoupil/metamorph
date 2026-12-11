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


# ----------------------------------------------------------------------
# A clause is not a node name
# ----------------------------------------------------------------------
_FRAGMENTS = [
    # Each of these was a real node in a production corpus, extracted from prose
    # by a relation regex whose operands are bounded to 60 characters — which a
    # clause fits inside. They were all typed as the ontology root, so nothing
    # downstream could tell them from a real entity, and the merge queue paired
    # them with each other.
    "Each such special operation directly",
    "In Asia",
    "Pre-eclampsia is a hypertensive disorder that",
    "Russians' ability",
    "UNHCR workforce management and how it",
    # A finite verb mid-phrase: the operands are a noun phrase plus a clause.
    "Addis Ababa is only 2 percent",
    "World Bank funding will help cover",
    "Contingency planning is an integral",
]

_REAL_NAMES = [
    # Names that must survive: they contain the words the guards look for
    # (for, of, and, a leading capitalised word) but are noun phrases.
    "Cash",
    "Country Offices",
    "General Protection",
    "Title Vision 2030",
    "Cash for Work",
    "Ministry of Health",
    "Doctors Without Borders",
    "Water and Sanitation",
    "Kakuma",
    "Italy",
    "United Nations High Commissioner for Refugees",
    "Kenya WASH Programme Evaluation 2024",
]


def test_a_sentence_fragment_is_not_a_plausible_name():
    from app.services.kb.extraction import _plausible_name

    for fragment in _FRAGMENTS:
        assert not _plausible_name(fragment), fragment


def test_real_names_are_not_rejected_as_fragments():
    """Precision matters more than recall here.

    A guard that rejects real names loses knowledge silently, which is worse than
    keeping one fragment: the fragment is visible and can be merged or deleted,
    where a missing entity is simply absent.
    """
    from app.services.kb.extraction import _plausible_name

    for name in _REAL_NAMES:
        assert _plausible_name(name), name


def test_prose_with_a_relation_verb_yields_no_clause_operand():
    """The sentence that produced two fragments in production.

    Reproduces the exact shape: a relation declared on the ontology **root**
    (``affects``, domain and range ``Entity``) matched across a clause boundary,
    so the operands were "Pre-eclampsia is a hypertensive disorder that" and
    "In Asia". Neither is a name, and both became nodes in the graph.
    """
    root_typed = {
        "name": "root-typed",
        "entity_types": [
            {"name": "Entity", "label": "Entity", "properties": [], "relationships": []}
        ],
        "relationships": [
            {"name": "affects", "label": "affects", "from": "Entity", "to": "Entity"}
        ],
        "global_properties": [],
    }
    text = (
        "Pre-eclampsia is a hypertensive disorder that affects In Asia and Africa, "
        "it accounts for a large share of maternal deaths."
    )
    result = extract_document(text, root_typed, document_title="pre-eclampsia")

    # The correct outcome is *no* fact: both operands are fragments, so the
    # match is discarded rather than recorded with a clause as a node name.
    names = [entity["name"] for entity in result.entities]
    names += [side for triple in result.triples for side in (triple["subject"], triple["object"])]
    for name in names:
        assert not name.lower().endswith(" that"), name
        assert not name.lower().startswith("in "), name
    assert not any(
        triple["subject"].lower().endswith(" that") for triple in result.triples
    ), result.triples

    # And the emptiness above is the guard at work, not a fixture that cannot
    # extract at all: the same ontology over a clean sentence yields a triple.
    clean = extract_document(
        "Flooding affects Kakuma.", root_typed, document_title="clean"
    )
    assert clean.triples, "the fixture must be able to produce a fact"
    assert clean.triples[0]["subject"] == "Flooding"
    assert clean.triples[0]["object"] == "Kakuma"


def test_a_bare_quantity_is_not_a_plausible_name():
    """A measurement is a value, not a node.

    "99 million" and "84 million" were both entities in a real corpus — two
    numbers in a funding table — and the merge queue then proposed merging one
    into the other, because they are, as strings, very similar.
    """
    from app.services.kb.extraction import _plausible_name

    for quantity in ["99 million", "84 million", "100.ODA", "12 percent"]:
        assert not _plausible_name(quantity), quantity


def test_a_dated_name_survives_the_quantity_guard():
    """The guard is narrow on purpose: it must not reject a real name.

    A quantity phrase that names something ("109 States") and a dated title
    ("2024 Global Report") are wrong in other ways, and a heuristic that guesses
    at them starts rejecting real names.
    """
    from app.services.kb.extraction import _plausible_name

    for name in ["109 States", "2024 Global Report", "12 million people reached by 2024"]:
        assert _plausible_name(name), name
