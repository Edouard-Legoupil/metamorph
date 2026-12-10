"""Compliance rules for card templates.

These are pure functions over an ontology document, so they run without a
database. The cases are the ones that matter: a template must not reference
fields the ontology lacks, must not duplicate section identity, and must warn
when it cannot be grounded at generation time.
"""

from app.services.kb import compliance

ONTOLOGY = {
    "entity_types": [
        {
            "name": "Country",
            "label": "Country",
            "properties": [
                {"name": "iso3", "label": "ISO code"},
                {"name": "populationFigure", "label": "Population"},
            ],
            "relationships": [{"name": "locatedIn", "label": "located in", "target": "Region"}],
        },
        {"name": "Region", "label": "Region", "properties": [], "relationships": []},
    ],
    "relationships": [
        {"name": "locatedIn", "from": "Country", "to": "Region", "label": "located in"},
        {"name": "hostedBy", "from": "Country", "to": "Country", "label": "hosted by"},
    ],
}


def section(**overrides):
    base = {
        "key": "overview",
        "name": "Overview",
        "word_limit": 400,
        "instructions": "Summarise the country context, the population and the operational setting " * 2,
        "graph_sources": ["Country nodes"],
        "fields": [],
    }
    base.update(overrides)
    return base


def template(**overrides):
    base = {"entity_type": "Country", "name": "Country Card", "sections": [section()]}
    base.update(overrides)
    return base


def codes(report, bucket="errors"):
    return [item["code"] for item in report[bucket]]


# ----------------------------------------------------------------------
# Errors: saving must be refused
# ----------------------------------------------------------------------
def test_a_wellformed_template_is_valid():
    report = compliance.check_template(template(), ONTOLOGY)
    assert report["valid"] is True
    assert report["errors"] == []


def test_unknown_entity_type_is_an_error():
    report = compliance.check_template(template(entity_type="Nation"), ONTOLOGY)
    assert "unknown-entity-type" in codes(report)


def test_template_needs_at_least_one_section():
    report = compliance.check_template(template(sections=[]), ONTOLOGY)
    assert "no-sections" in codes(report)


def test_unknown_structured_field_is_an_error():
    report = compliance.check_template(
        template(sections=[section(fields=["notAProperty"])]), ONTOLOGY
    )
    assert "unknown-field" in codes(report)


def test_known_property_and_relationship_fields_pass():
    report = compliance.check_template(
        template(sections=[section(fields=["iso3", "populationFigure", "locatedIn"])]), ONTOLOGY
    )
    assert report["valid"] is True


def test_duplicate_section_key_is_an_error():
    report = compliance.check_template(
        template(sections=[section(), section(name="Second", key="overview")]), ONTOLOGY
    )
    assert "duplicate-key" in codes(report)


def test_duplicate_section_name_is_an_error():
    report = compliance.check_template(
        template(sections=[section(), section(name="Overview", key="overview-2")]), ONTOLOGY
    )
    assert "duplicate-name" in codes(report)


def test_section_without_a_name_is_an_error():
    report = compliance.check_template(
        template(sections=[section(name="")]), ONTOLOGY
    )
    assert "missing-name" in codes(report)


def test_zero_word_limit_is_an_error():
    report = compliance.check_template(template(sections=[section(word_limit=0)]), ONTOLOGY)
    assert "bad-word-limit" in codes(report)


def test_non_numeric_word_limit_is_an_error():
    report = compliance.check_template(template(sections=[section(word_limit="lots")]), ONTOLOGY)
    assert "bad-word-limit" in codes(report)


# ----------------------------------------------------------------------
# Warnings: valid, but weak
# ----------------------------------------------------------------------
def test_missing_instructions_is_a_warning():
    report = compliance.check_template(template(sections=[section(instructions="")]), ONTOLOGY)
    assert report["valid"] is True
    assert "no-instructions" in codes(report, "warnings")


def test_short_instructions_is_a_warning():
    report = compliance.check_template(template(sections=[section(instructions="Do it")]), ONTOLOGY)
    assert "thin-instructions" in codes(report, "warnings")


def test_section_with_no_mapping_cannot_be_grounded():
    report = compliance.check_template(
        template(sections=[section(graph_sources=[], fields=[])]), ONTOLOGY
    )
    assert report["valid"] is True
    assert "no-sources" in codes(report, "warnings")


def test_prose_source_naming_no_known_type_is_a_warning():
    report = compliance.check_template(
        template(sections=[section(graph_sources=["whatever we have"])]), ONTOLOGY
    )
    assert "unrecognised-sources" in codes(report, "warnings")


def test_prose_source_naming_a_known_type_is_accepted():
    report = compliance.check_template(
        template(sections=[section(graph_sources=["Country nodes", "Region nodes"])]), ONTOLOGY
    )
    assert "unrecognised-sources" not in codes(report, "warnings")


def test_low_word_limit_is_a_warning_not_an_error():
    report = compliance.check_template(template(sections=[section(word_limit=20)]), ONTOLOGY)
    assert report["valid"] is True
    assert "low-word-limit" in codes(report, "warnings")


def test_live_section_without_fields_is_a_warning():
    report = compliance.check_template(template(sections=[section(live=True)]), ONTOLOGY)
    assert "live-without-fields" in codes(report, "warnings")


# ----------------------------------------------------------------------
# Impact: existing cards
# ----------------------------------------------------------------------
def test_removing_a_section_used_by_a_card_is_impact():
    report = compliance.check_template(
        template(sections=[section()]),
        ONTOLOGY,
        existing_cards=[{"id": "p1", "title": "Country: Kenya", "sections": ["overview", "risks"]}],
        known_section_keys={"overview", "risks"},
    )
    assert report["valid"] is True
    assert any(item["code"] == "sections-removed" for item in report["impact"])
    removed = next(item for item in report["impact"] if item["code"] == "sections-removed")
    assert removed["removed_keys"] == ["risks"]
    assert removed["affected_count"] == 1


def test_removing_an_unused_section_is_only_a_warning():
    report = compliance.check_template(
        template(sections=[section()]),
        ONTOLOGY,
        existing_cards=[{"id": "p1", "title": "Card", "sections": ["overview"]}],
        known_section_keys={"overview", "unused"},
    )
    assert report["impact"] == []
    assert any(
        item["code"] == "sections-removed" for item in report["warnings"]
    )


def test_adding_a_section_reports_impact_on_all_cards():
    report = compliance.check_template(
        template(sections=[section(), section(name="Risks", key="risks")]),
        ONTOLOGY,
        existing_cards=[{"id": "p1", "title": "Card", "sections": ["overview"]}],
        known_section_keys={"overview"},
    )
    added = next(item for item in report["impact"] if item["code"] == "sections-added")
    assert added["added_keys"] == ["risks"]
    assert added["affected_count"] == 1


def test_no_impact_without_existing_cards():
    report = compliance.check_template(
        template(sections=[section()]), ONTOLOGY, existing_cards=[], known_section_keys={"overview", "x"}
    )
    assert report["impact"] == []


# ----------------------------------------------------------------------
# The authored templates must themselves comply
# ----------------------------------------------------------------------
def test_authored_templates_are_compliant():
    """The shipped KC templates are the reference; they must pass their own rules."""
    from app.services.kb import ontology as ontology_lib

    document = ontology_lib.load_authored_ontology()
    templates = ontology_lib.load_authored_templates()
    assert templates, "no authored templates found"

    for tpl in templates:
        report = compliance.check_template(
            {
                "entity_type": tpl["entity_type"],
                "name": tpl["name"],
                "sections": tpl["sections"],
            },
            document,
        )
        assert report["valid"], f"{tpl['card_code']} has errors: {codes(report)}"
