"""Guided card-template drafting: a model proposes, the curator decides.

The draft must come back complete and compliant-shaped — but the checks that
matter are the ones that keep a model's guess from becoming a broken template:
invented field names are dropped, keys are unique, word limits are sane, and no
model ever means no draft (never an invented one).
"""

from __future__ import annotations

import json

import pytest

from app.services.kb import design_assistant as da


ONTOLOGY = {
    "name": "Test Ontology",
    "entity_types": [
        {
            "name": "Country",
            "label": "Country",
            "description": "A sovereign state.",
            "parent": None,
            "properties": [
                {"name": "population", "label": "Population", "datatype": "integer",
                 "description": "Number of residents."},
                {"name": "iso3", "label": "ISO3", "datatype": "string",
                 "description": "Three-letter country code."},
            ],
            "relationships": [
                {"name": "locatedIn", "label": "located in", "target": "Region",
                 "description": "Where it is."}
            ],
        },
        {
            "name": "Region",
            "label": "Region",
            "description": "A sub-national area.",
            "parent": None,
            "properties": [],
            "relationships": [],
        },
    ],
    "relationships": [
        {"name": "locatedIn", "label": "located in", "description": "Where it is.",
         "from": "Country", "to": "Region"},
    ],
    "global_properties": [{"name": "description", "label": "Description", "datatype": "string"}],
    "concept_schemes": [],
}


class Reply:
    def __init__(self, payload, model="test-model"):
        self.text = payload if isinstance(payload, str) else json.dumps(payload)
        self.model = model


GOOD_REPLY = {
    "thinking": "A Country card should orient a reader on the country itself and its profile.",
    "name": "Country Profile Card",
    "description": "A concise profile of a country.",
    "sections": [
        {
            "key": "Overview",
            "name": "Overview",
            "word_limit": 300,
            "instructions": (
                "Summarise the country's identity in two or three paragraphs, citing the "
                "evidence documents. Avoid repeating the population table verbatim."
            ),
            "fields": ["population", "iso3"],
            "graph_sources": ["entity properties"],
            "curation_note": "Check the figures against the latest source.",
            "live": True,
        },
        {
            "key": "overview",
            "name": "Population & Codes",
            "word_limit": 50,
            "instructions": (
                "Report the recorded population figure with its date and source, and the ISO3 "
                "code. Say explicitly when no dated value exists."
            ),
            "fields": ["population", "inventedField"],
            "graph_sources": ["entity properties"],
            "curation_note": "Confirm the year of the population figure.",
            "live": False,
        },
    ],
    "eligibility": {"min_documents": 1, "required_any_properties": ["iso3", "bogus"]},
}


def _capture(monkeypatch, reply):
    captured = {}

    def fake_chat(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return reply

    monkeypatch.setattr(da.llm, "chat", fake_chat)
    return captured


def test_a_draft_comes_back_with_thinking_and_a_compliance_report(monkeypatch):
    _capture(monkeypatch, Reply(GOOD_REPLY))

    result = da.draft_template("Country", ONTOLOGY, brief="A profile card for analysts")

    assert result["status"] == "ready"
    assert result["thinking"].startswith("A Country card")
    draft = result["draft"]
    assert draft["name"] == "Country Profile Card"
    assert draft["entity_type"] == "Country"
    assert len(draft["sections"]) == 2
    assert result["compliance"]["valid"] is True
    assert result["model"] == "test-model"


def test_unknown_fields_are_removed_before_compliance(monkeypatch):
    _capture(monkeypatch, Reply(GOOD_REPLY))

    result = da.draft_template("Country", ONTOLOGY)

    section = result["draft"]["sections"][1]
    assert section["fields"] == ["population"]
    assert any("inventedField" in note for note in result["notes"])
    assert result["compliance"]["valid"] is True


def test_duplicate_keys_are_made_unique_and_limits_clamped(monkeypatch):
    _capture(monkeypatch, Reply(GOOD_REPLY))

    result = da.draft_template("Country", ONTOLOGY)
    keys = [section["key"] for section in result["draft"]["sections"]]

    assert keys[0] == "overview"
    assert keys[1] == "overview-2"
    assert result["draft"]["sections"][1]["word_limit"] == 80  # clamped up from 50
    assert any("word limit" in note for note in result["notes"])


def test_eligibility_names_are_checked_against_the_ontology(monkeypatch):
    _capture(monkeypatch, Reply(GOOD_REPLY))

    result = da.draft_template("Country", ONTOLOGY)

    eligibility = result["draft"]["eligibility"]
    assert eligibility["required_any_properties"] == ["iso3"]
    assert eligibility["min_documents"] == 1
    assert any("bogus" in note for note in result["notes"])


def test_the_prompt_carries_the_type_definition_brief_and_corpus(monkeypatch):
    captured = _capture(monkeypatch, Reply(GOOD_REPLY))

    da.draft_template(
        "Country",
        ONTOLOGY,
        brief="A profile for analysts",
        corpus_context='3 Country entities are extracted, e.g. "Kenya".',
        existing_templates=[
            {"name": "Country Brief", "entity_type": "Country",
             "sections": [{"name": "Key facts"}]}
        ],
    )

    user_prompt = captured["messages"][1]["content"]
    assert "A profile for analysts" in user_prompt
    assert "population" in user_prompt
    assert "locatedIn" in user_prompt
    assert "3 Country entities" in user_prompt
    assert "Key facts" in user_prompt
    assert captured["kwargs"]["json_mode"] is True
    assert captured["kwargs"]["operation"] == "template_draft"


def test_a_revision_sends_the_previous_draft_and_feedback(monkeypatch):
    captured = _capture(monkeypatch, Reply(GOOD_REPLY))

    da.draft_template(
        "Country",
        ONTOLOGY,
        previous={"name": "Old", "sections": [{"name": "Overview"}]},
        feedback="Add a funding section and shorten the overview",
    )

    user_prompt = captured["messages"][1]["content"]
    assert "PREVIOUS DRAFT" in user_prompt
    assert "Old" in user_prompt
    assert "Add a funding section" in user_prompt
    assert "REVISE" in user_prompt


def test_no_model_means_no_draft_and_a_note_saying_so(monkeypatch):
    monkeypatch.setattr(da.llm, "chat", lambda *a, **k: None)

    result = da.draft_template("Country", ONTOLOGY)

    assert result["draft"] is None
    assert result["compliance"] is None
    assert result["status"] == "model_unavailable"
    assert "No model" in result["model_note"]


def test_an_unparseable_reply_is_reported_not_fabricated(monkeypatch):
    _capture(monkeypatch, Reply("I think the template should have an overview section."))

    result = da.draft_template("Country", ONTOLOGY)

    assert result["draft"] is None
    assert result["status"] == "unreadable_reply"
    assert "could not be read" in result["model_note"]


def test_a_reply_with_no_sections_is_refused(monkeypatch):
    _capture(monkeypatch, Reply({"thinking": "x", "name": "Empty", "sections": []}))

    result = da.draft_template("Country", ONTOLOGY)

    assert result["draft"] is None
    assert result["status"] == "unusable_draft"


def test_an_unknown_entity_type_is_refused():
    with pytest.raises(ValueError, match="not in this ontology"):
        da.draft_template("Spaceship", ONTOLOGY)


def test_a_draft_that_breaks_compliance_is_marked_needs_editing(monkeypatch):
    """The model can still miss the bar — the compliance report says why."""
    reply = {
        "thinking": "x",
        "name": "Thin Card",
        "sections": [
            {"key": "part", "name": "Summary", "word_limit": 200, "instructions": "", "fields": []},
            {"key": "detail", "name": "Summary", "word_limit": 200, "instructions": "", "fields": []},
        ],
        "eligibility": {},
    }
    _capture(monkeypatch, Reply(reply))

    result = da.draft_template("Country", ONTOLOGY)

    assert result["status"] == "needs_editing"
    assert result["draft"] is not None
    assert any(issue["code"] == "duplicate-name" for issue in result["compliance"]["errors"])
