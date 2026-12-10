"""Multilingual discipline: one rule, three prompts, and a visible flag.

The corpora are heavily FR and ES. Two things must hold: the same instruction is
given to every model call that reads a document, and a document in a language the
deployment did not declare is *flagged* rather than producing a silent empty
graph. The extraction patterns are extended only where the syntax is mechanical —
the type noun still has to exist in the ontology.
"""

from __future__ import annotations

import httpx

from app.services.kb import extraction, mapper, narrative
from app.services.kb.prompts import MULTILINGUAL_RULE, configured_languages


ONTOLOGY = {
    "entity_types": [
        {"name": "Country", "label": "pays", "properties": []},
        {"name": "Settlement", "label": "ville", "properties": []},
    ],
    "relationships": [],
}


def test_the_shared_rule_is_in_the_narrative_prompt():
    assert MULTILINGUAL_RULE in narrative.SYSTEM_PROMPT


def test_the_shared_rule_is_in_the_mapping_rubric():
    assert MULTILINGUAL_RULE in mapper.render_rubric()


def test_the_shared_rule_reaches_the_extraction_request(monkeypatch):
    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"entities":[],"triples":[],"properties":[]}'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["payload"] = json
            return Response()

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(httpx, "Client", Client)

    extraction.extract_document("A text.", ONTOLOGY, mode="llm")
    system = captured["payload"]["messages"][0]["content"]
    assert MULTILINGUAL_RULE in system


def test_a_french_definition_types_its_subject():
    result = extraction.extract_document(
        "Le Tchad est un pays d'Afrique centrale. Le pays accueille des réfugiés.",
        ONTOLOGY,
        mode="rules",
    )
    assert any(entity["entity_type"] == "Country" for entity in result.entities)
    assert any("Tchad" in entity["name"] for entity in result.entities)


def test_a_spanish_definition_types_its_subject():
    ontology = {
        "entity_types": [{"name": "Country", "label": "país", "properties": []}],
        "relationships": [],
    }
    result = extraction.extract_document(
        "El Perú es un país andino. El país tiene costa y sierra.",
        ontology,
        mode="rules",
    )
    assert any(entity["entity_type"] == "Country" for entity in result.entities)


def test_an_english_definition_still_types_its_subject():
    ontology = {
        "entity_types": [{"name": "Country", "label": "Country", "properties": []}],
        "relationships": [],
    }
    result = extraction.extract_document(
        "Kenya is a Country in East Africa.", ontology, mode="rules"
    )
    assert any(entity["entity_type"] == "Country" for entity in result.entities)


def test_language_detection_separates_french_spanish_and_english():
    french = (
        "Le rapport présente les résultats de l'évaluation. Les données ont été "
        "collectées dans les camps et les villages de la région. La méthodologie "
        "est décrite dans une annexe et les conclusions sont claires."
    )
    spanish = (
        "El informe presenta los resultados de la evaluación. Los datos fueron "
        "recogidos en los campamentos y las aldeas de la región. La metodología "
        "está descrita en un anexo y las conclusiones son claras."
    )
    english = (
        "The report presents the findings of the evaluation. The data were "
        "collected in the camps and villages of the region, and the methodology "
        "is described in an annex."
    )
    assert extraction.detect_language(french) == "fr"
    assert extraction.detect_language(spanish) == "es"
    assert extraction.detect_language(english) == "en"
    assert extraction.detect_language("2024-12-10") == "unknown"


def test_a_document_outside_the_configured_languages_is_flagged(monkeypatch):
    monkeypatch.setenv("KB_EXTRACTION_LANGUAGES", "en,fr")
    assert configured_languages() == ("en", "fr")

    result = extraction.extract_document(
        "El Perú es un país andino. Los datos fueron recogidos en los campamentos "
        "y las aldeas de la región. La metodología está descrita en un anexo.",
        ONTOLOGY,
        mode="rules",
    )
    assert result.language == "es"
    assert result.language_supported is False
    assert result.as_dict()["language_supported"] is False


def test_a_document_inside_the_configured_languages_is_not_flagged(monkeypatch):
    monkeypatch.setenv("KB_EXTRACTION_LANGUAGES", "en,fr")
    result = extraction.extract_document(
        "Le Tchad est un pays d'Afrique centrale. Les données ont été collectées "
        "dans les camps et les villages de la région.",
        ONTOLOGY,
        mode="rules",
    )
    assert result.language == "fr"
    assert result.language_supported is True
