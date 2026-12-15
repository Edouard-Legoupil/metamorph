"""The starter ontology: small, coherent, and valid against the builder's rules.

An ontology is a contract with three consumers — the extractor, the card
templates and the compliance checker — so the tests here are about *structure*,
not prose. A relationship pointing at a type that does not exist, a subclass with
a missing parent, or a duplicate name produces a knowledge base that looks
configured and extracts nothing, which is the failure mode this file exists to
prevent.
"""

from __future__ import annotations

import re

import pytest

from app.services.kb import ontology as onto


@pytest.fixture(scope="module")
def core():
    return onto.load_core_ontology()


def test_the_header_is_read_from_the_file(core):
    """Regression: the parser hardcoded the UNHCR name and namespace, so every
    parsed ontology claimed to be that one."""
    assert core["name"] == "Metamorph Core Knowledge Ontology"
    assert core["namespace"] == "https://metamorph.example.org/ontology/core#"
    assert core["version_label"] == "1.0"


def test_the_identity_fields_are_strings(core):
    """Regression: the parser's own loop variables were named `name` and
    `source`, shadowing the keyword arguments added to parameterise it. The
    document's name silently became the last class identifier and its source
    became a class dictionary — a payload that still parsed, and lied.
    """
    assert isinstance(core["name"], str) and core["name"]
    assert isinstance(core["source"], str) and core["source"]
    assert isinstance(core["namespace"], str) and core["namespace"]
    assert not core["source"].startswith("{")
    assert not core["name"].startswith("{")


def test_it_is_a_starter_set_not_a_domain_taxonomy(core):
    """Small enough to read. The exact number is not sacred, the order of
    magnitude is: a default 80-type vocabulary is one nobody chose."""
    assert 12 <= len(core["entity_types"]) <= 30


def test_every_type_has_a_name_label_and_description(core):
    """A label is what a curator reads, so it must not be the identifier with a
    capital letter — "ImplementingPartner" is a name, "Implementing Partner" is a
    label, and a single word like "Activity" is correctly both."""
    for entity_type in core["entity_types"]:
        assert entity_type["name"]
        assert entity_type["label"]
        assert not re.search(r"^[A-Z][a-z]+[A-Z]", entity_type["label"]), (
            f"{entity_type['name']} has a CamelCase label: {entity_type['label']!r}"
        )
        assert len(entity_type["description"] or "") >= 20, entity_type["name"]


def test_type_names_are_unique(core):
    names = [t["name"] for t in core["entity_types"]]
    assert len(names) == len(set(names))


def test_every_parent_exists(core):
    names = {t["name"] for t in core["entity_types"]}
    for entity_type in core["entity_types"]:
        parent = entity_type.get("parent")
        if parent:
            assert parent in names, f"{entity_type['name']} extends unknown {parent}"


def test_the_hierarchy_terminates(core):
    """A cycle would make the depth sort — and any UI tree — hang."""
    by_name = {t["name"]: t for t in core["entity_types"]}
    for entity_type in core["entity_types"]:
        seen = {entity_type["name"]}
        parent = entity_type.get("parent")
        while parent:
            assert parent not in seen, f"cycle at {entity_type['name']}"
            seen.add(parent)
            parent = (by_name.get(parent) or {}).get("parent")


def test_every_relationship_range_exists(core):
    """The builder refuses to save a dangling range; a preset must not ship one."""
    names = {t["name"] for t in core["entity_types"]}
    for relationship in core["relationships"]:
        assert relationship["to"] in names, (
            f"{relationship['name']} points at unknown {relationship['to']}"
        )
        if relationship.get("from"):
            assert relationship["from"] in names, (
                f"{relationship['name']} starts at unknown {relationship['from']}"
            )


def test_every_relationship_has_a_prose_label(core):
    """Extraction matches the label in running text, so an identifier is useless."""
    for relationship in core["relationships"]:
        label = relationship["label"]
        assert label and label == label.lower()
        assert " " not in relationship["name"], "relationship names are camelCase"
        assert "_" not in label


def test_no_relation_means_everything(core):
    """`related to` and `associated with` filter nothing and would let the
    extractor assert an edge between any two things on a page."""
    banned = {"related", "relatedto", "associatedwith", "mentions", "refersto"}
    for relationship in core["relationships"]:
        assert relationship["name"].lower() not in banned


def test_the_core_relations_a_card_needs_are_present(core):
    names = {r["name"] for r in core["relationships"]}
    for required in ("locatedIn", "funds", "implements", "worksFor", "evaluates"):
        assert required in names


def test_properties_are_typed(core):
    allowed = {"string", "date", "integer", "decimal", "anyURI", "gYear", "boolean"}
    for entity_type in core["entity_types"]:
        for prop in entity_type["properties"]:
            assert prop["datatype"] in allowed, (entity_type["name"], prop["name"])
            assert prop["label"], (entity_type["name"], prop["name"])


def test_no_personal_data_fields(core):
    """There is no email or phone property, on purpose: a field that exists is
    eventually populated, and a document corpus does not need contact details."""
    names = {p["name"].lower() for t in core["entity_types"] for p in t["properties"]}
    globals_ = {p["name"].lower() for p in core["global_properties"]}
    for banned in ("email", "phone", "mobile", "phonenumber", "emailaddress"):
        assert banned not in names | globals_


def test_global_properties_apply_to_every_type(core):
    globals_ = {p["name"] for p in core["global_properties"]}
    assert {"description", "externalId", "sourceUrl", "asOfDate"} <= globals_


def test_a_subclass_inherits_its_parent_relationships(core):
    """`locatedIn` is declared once on Place; a Country card must still show it.

    The parser attaches a relationship only to the class named in rdfs:domain, so
    without inheritance a subclass had an empty neighbourhood and its card could
    not render the relation.
    """
    country = next(t for t in core["entity_types"] if t["name"] == "Country")
    names = {r["name"]: r for r in country["relationships"]}
    assert "locatedIn" in names
    assert names["locatedIn"].get("inherited") is True


def test_a_subclass_inherits_nothing_it_already_declares(core):
    for entity_type in core["entity_types"]:
        seen = set()
        for relationship in entity_type["relationships"]:
            name = relationship["name"]
            assert name not in seen, f"{entity_type['name']} lists {name} twice"
            seen.add(name)


def test_concept_schemes_hold_their_concepts(core):
    schemes = {s["name"]: s for s in core["concept_schemes"]}
    assert "SectorScheme" in schemes
    sectors = {c["label"] for c in schemes["SectorScheme"]["concepts"]}
    assert "Water, sanitation and hygiene" in sectors
    assert len(schemes["SettlementTypeScheme"]["concepts"]) >= 3


def test_the_document_satisfies_the_builder_save_rules(core):
    """The check `save_ontology` performs, applied to the preset: a preset that
    the editor would refuse is a preset that cannot be re-saved."""
    names = set()
    for entity_type in core["entity_types"]:
        name = entity_type["name"]
        assert name and name not in names
        names.add(name)
    for relationship in core["relationships"]:
        target = relationship.get("to")
        if target:
            assert target in names


# ----------------------------------------------------------------------
# Presets
# ----------------------------------------------------------------------
def test_the_default_preset_is_the_general_one():
    assert onto.DEFAULT_PRESET == "core"
    assert onto.normalise_preset(None) == "core"


def test_an_unknown_preset_falls_back_rather_than_failing():
    assert onto.normalise_preset("nonsense") == "core"
    assert onto.normalise_preset("UNHCR") == "unhcr"


def test_loading_a_preset_returns_an_ontology_and_a_template_plan():
    core = onto.load_preset("core")
    assert core["ontology"]["name"] == "Metamorph Core Knowledge Ontology"
    assert core["templates"] == []
    assert "Country" in core["card_types"]

    unhcr = onto.load_preset("unhcr")
    assert len(unhcr["ontology"]["entity_types"]) >= 80
    assert len(unhcr["templates"]) == 6


def test_core_card_types_all_exist_in_the_core_ontology():
    core = onto.load_preset("core")
    names = {t["name"] for t in core["ontology"]["entity_types"]}
    missing = [t for t in core["card_types"] if t not in names]
    assert missing == [], f"card types not in the ontology: {missing}"


def test_the_unhcr_ontology_still_parses_unchanged():
    """The parameterisation must not alter the existing artefact's reading."""
    unhcr = onto.load_authored_ontology()
    assert unhcr["name"] == "UNHCR Knowledge Ontology (HKO)"
    assert unhcr["source"] == "https://proposalgen.unhcr.org/ontology/hko"
    assert unhcr["namespace"] == "https://proposalgen.unhcr.org/ontology/hko#"
    assert unhcr["stats"]["entity_types"] >= 80
