"""The design assistant behind the ontology and template editors.

The checks must run without a model — that is the whole point of separating them
from the commentary. These tests pin the mechanical half, and pin the honest
degradation: no model means no commentary, never an invented one.
"""

from __future__ import annotations

import pytest

from app.services.kb import design_assistant as da


def codes(findings):
    return [f["code"] for f in findings]


ONTOLOGY = {
    "entity_types": [
        {
            "name": "Country",
            "description": "A sovereign state.",
            "parent": None,
            "properties": [{"name": "iso3", "label": "ISO code"}],
            "relationships": [],
        },
        {
            "name": "Region",
            "description": "A sub-national area.",
            "parent": "Place",
            "properties": [],
            "relationships": [],
        },
    ],
    "relationships": [
        {"name": "locatedIn", "from": "Region", "to": "Country"},
    ],
}


# ----------------------------------------------------------------------
# Ontology checks
# ----------------------------------------------------------------------
def test_an_empty_ontology_is_an_error_not_a_clean_bill():
    findings = da.check_ontology({"entity_types": []})
    assert "no-types" in codes(findings)
    assert findings[0]["severity"] == "error"


def test_a_dangling_parent_is_an_error():
    findings = da.check_ontology(ONTOLOGY)
    assert "dangling-parent" in codes(findings)


def test_a_dangling_range_is_an_error():
    findings = da.check_ontology(
        {
            "entity_types": [{"name": "A", "description": "x"}],
            "relationships": [{"name": "links", "from": "A", "to": "B"}],
        }
    )
    assert "dangling-range" in codes(findings)


def test_a_missing_description_is_a_warning():
    findings = da.check_ontology(
        {"entity_types": [{"name": "Thing", "properties": [{"name": "p"}]}]}
    )
    assert "undescribed-type" in codes(findings)


def test_a_type_with_nothing_in_it_is_a_suggestion():
    findings = da.check_ontology(
        {"entity_types": [{"name": "Hollow", "description": "An empty type."}]}
    )
    assert "bare-type" in codes(findings)


def test_an_inheritance_cycle_is_an_error():
    findings = da.check_ontology(
        {
            "entity_types": [
                {"name": "A", "description": "x", "parent": "B", "properties": [{"name": "p"}]},
                {"name": "B", "description": "x", "parent": "A", "properties": [{"name": "p"}]},
            ],
            "relationships": [{"name": "r", "from": "A", "to": "B"}],
        }
    )
    assert "inheritance-cycle" in codes(findings)


def test_a_generic_relation_is_flagged():
    findings = da.check_ontology(
        {
            "entity_types": [
                {"name": "A", "description": "x", "properties": [{"name": "p"}]},
                {"name": "B", "description": "x", "properties": [{"name": "p"}]},
            ],
            "relationships": [{"name": "relatedTo", "from": "A", "to": "B"}],
        }
    )
    assert "generic-relation" in codes(findings)


def test_a_coherent_ontology_produces_no_errors():
    findings = da.check_ontology(
        {
            "entity_types": [
                {
                    "name": "Country",
                    "description": "A sovereign state.",
                    "properties": [{"name": "iso3"}],
                },
                {
                    "name": "Region",
                    "description": "A sub-national area.",
                    "parent": "Country",
                    "properties": [{"name": "code"}],
                },
            ],
            "relationships": [{"name": "partOf", "from": "Region", "to": "Country"}],
        }
    )
    assert [f for f in findings if f["severity"] == "error"] == []


# ----------------------------------------------------------------------
# Template checks
# ----------------------------------------------------------------------
TEMPLATE = {
    "entity_type": "Country",
    "name": "Country card",
    "sections": [
        {"key": "overview", "name": "Overview", "instructions": "Say what is known.", "fields": ["iso3"]},
    ],
}


def test_a_template_with_no_sections_is_an_error():
    findings = da.check_template({"sections": []})
    assert "no-sections" in codes(findings)


def test_a_section_without_a_key_cannot_be_addressed():
    findings = da.check_template({"sections": [{"name": "Orphan", "instructions": "x"}]})
    assert "missing-key" in codes(findings)


def test_a_duplicate_key_is_an_error():
    findings = da.check_template(
        {
            "sections": [
                {"key": "a", "instructions": "x"},
                {"key": "a", "instructions": "y"},
            ]
        }
    )
    assert "duplicate-key" in codes(findings)


def test_missing_instructions_are_flagged():
    findings = da.check_template({"sections": [{"key": "a", "name": "A"}]})
    assert "no-instructions" in codes(findings)


def test_a_field_the_ontology_lacks_is_an_error():
    findings = da.check_template(TEMPLATE, ONTOLOGY)
    # iso3 exists on Country
    assert "unknown-field" not in codes(findings)

    findings = da.check_template(
        {"sections": [{"key": "s", "instructions": "x", "fields": ["populationFigure"]}]},
        ONTOLOGY,
    )
    assert "unknown-field" in codes(findings)


def test_a_very_long_section_is_flagged():
    findings = da.check_template(
        {"sections": [{"key": "s", "instructions": "x", "word_limit": 4000}]}
    )
    assert "long-section" in codes(findings)


# ----------------------------------------------------------------------
# Degradation is visible
# ----------------------------------------------------------------------
def test_no_model_means_no_commentary_and_a_note_saying_so(monkeypatch):
    """A review that silently omitted the model half would read as approval."""
    monkeypatch.setattr(da.llm, "chat", lambda *a, **k: None)

    result = da.review("ontology", ONTOLOGY)
    assert result["commentary"] is None
    assert result["model_note"] and "No model" in result["model_note"]
    assert result["findings"], "the mechanical checks must still run"


def test_an_unparseable_reply_is_reported_not_faked(monkeypatch):
    class Reply:
        text = "I think it is quite good, actually."
        model = "test"

    monkeypatch.setattr(da.llm, "chat", lambda *a, **k: Reply())
    result = da.review("ontology", ONTOLOGY)
    assert result["commentary"] is None
    assert "could not be read" in (result["model_note"] or "")


def test_model_commentary_is_labelled_as_opinion(monkeypatch):
    import json

    class Reply:
        text = json.dumps(
            {
                "verdict": "workable",
                "strengths": ["clear names"],
                "risks": ["Region may stay empty"],
                "suggestions": ["drop Region"],
            }
        )
        model = "test-model"

    monkeypatch.setattr(da.llm, "chat", lambda *a, **k: Reply())
    result = da.review("ontology", ONTOLOGY)
    assert result["commentary"]["is_opinion"] is True
    assert result["commentary"]["risks"] == ["Region may stay empty"]
    assert result["commentary"]["model"] == "test-model"


def test_status_separates_blocking_from_advice(monkeypatch):
    monkeypatch.setattr(da.llm, "chat", lambda *a, **k: None)
    result = da.review("ontology", {"entity_types": []})
    assert result["status"] == "blocking"
    assert result["counts"]["error"] >= 1


def test_an_unknown_kind_is_refused():
    with pytest.raises(ValueError):
        da.review("something-else", {})
