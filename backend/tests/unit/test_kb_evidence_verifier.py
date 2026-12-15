"""Evidence verification: a model fact is accepted only when its quote is real.

The failure this exists for: the extraction prompt asks for a verbatim supporting
quote, but an LLM can paraphrase or invent one. The verifier checks the quote
against the source chunk deterministically and holds the candidate with a
structured rejection code instead of writing it to the graph.
"""

from __future__ import annotations

import pytest

from app.services.kb import evidence_verifier as ev
from app.services.kb import extraction
from app.services.kb.extraction import OntologyIndex


SOURCE = (
    "Kenya reported a population of 55 million in 2024. The refugee operation "
    "in Kakuma serves people from South Sudan and Somalia."
)


def test_exact_quote_matches_after_whitespace_collapse():
    verdict = ev.verify_evidence("population  of 55 million", SOURCE)
    assert verdict["status"] == ev.STATUS_VERIFIED
    assert verdict["method"] == ev.METHOD_EXACT
    assert verdict["code"] is None


def test_fuzzy_quote_tolerates_case_punctuation_and_unicode_width():
    verdict = ev.verify_evidence("KENYA reported a population of 55 million,", SOURCE)
    assert verdict["status"] == ev.STATUS_VERIFIED_FUZZY
    assert verdict["method"] == ev.METHOD_FUZZY
    assert verdict["code"] is None
    # Full-width digits and punctuation normalise under NFKC.
    fullwidth = "population of ５５ million"
    assert ev.verify_evidence(fullwidth, SOURCE)["status"] == ev.STATUS_VERIFIED_FUZZY


def test_fabricated_quote_is_held_with_a_structured_code():
    verdict = ev.verify_evidence("Kenya has 99 million inhabitants", SOURCE)
    assert verdict["status"] == ev.STATUS_NOT_FOUND
    assert verdict["code"] == "evidence_not_found"


def test_missing_quote_depends_on_policy():
    assert ev.verify_evidence(None, SOURCE, policy="verify")["code"] is None
    assert ev.verify_evidence(None, SOURCE, policy="verify")["status"] == ev.STATUS_MISSING
    required = ev.verify_evidence(None, SOURCE, policy="require")
    assert required["code"] == "evidence_missing"
    assert ev.verify_evidence(None, SOURCE, policy="off")["status"] == ev.STATUS_UNCHECKED


def test_a_relation_quote_must_name_both_ends():
    source = "UNHCR works with the Ministry of Education in Nairobi."
    ok = ev.verify_evidence(
        "UNHCR works with the Ministry of Education in Nairobi.",
        source,
        kind="relation",
        source_name="UNHCR",
        target_name="Ministry of Education",
    )
    assert ok["status"] == ev.STATUS_VERIFIED
    missing_end = ev.verify_evidence(
        "UNHCR works with the Ministry of Education in Nairobi.",
        source,
        kind="relation",
        source_name="UNHCR",
        target_name="Kenya Red Cross",
    )
    assert missing_end["code"] == "evidence_relation_ends_missing"


def test_relation_ends_can_be_found_in_the_window_around_the_quote():
    source = (
        "The Ministry of Health and UNHCR signed an agreement. "
        "Hand-washing campaigns continued in the camps."
    )
    verdict = ev.verify_evidence(
        "Hand-washing campaigns continued in the camps.",
        source,
        kind="relation",
        source_name="Ministry of Health",
        target_name="UNHCR",
        policy="verify",
    )
    # Both names sit within the window before the quote, so the relation holds.
    assert verdict["status"] == ev.STATUS_VERIFIED


class _ReplyClient:
    replies: list = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        class Response:
            status_code = 200

            def json(self):
                content = _ReplyClient.replies.pop(0)
                return {
                    "choices": [
                        {"message": {"content": content}, "finish_reason": "stop"}
                    ]
                }

        return Response()


CONTRACT_ONTOLOGY = {
    "entity_types": [
        {"name": "Country", "label": "Country", "properties": []},
        {
            "name": "Situation",
            "label": "Situation",
            "properties": [
                {"name": "population", "label": "population", "datatype": "string"},
            ],
        },
    ],
    "relationships": [
        {"name": "locatedIn", "from": "Country", "to": "Country", "cardinality": "many-to-many"},
    ],
    "concept_schemes": [],
}


@pytest.fixture()
def stub_model(monkeypatch):
    import httpx

    from app.services.kb import extraction as extraction_module

    _ReplyClient.replies = []
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(httpx, "Client", _ReplyClient)
    monkeypatch.setattr(extraction_module, "LLM_EXTRACTION_CHARS", 8000)
    monkeypatch.setattr(extraction_module, "LLM_EXTRACTION_MAX_TOKENS", 2400)
    return _ReplyClient


def _index():
    return OntologyIndex.build(CONTRACT_ONTOLOGY)


def test_verified_model_facts_carry_quote_status_and_chunk(stub_model):
    stub_model.replies = [
        '{"entities":[{"name":"Kenya","entity_type":"Country",'
        '"evidence":"Kenya reported a population of 55 million in 2024."}],'
        '"triples":[{"subject":"Kenya","subject_type":"Country","predicate":"locatedIn",'
        '"object":"Kakuma","object_type":"Country","confidence":0.9,'
        '"evidence":"The refugee operation in Kakuma serves people from South Sudan"}],'
        '"properties":[{"entity":"Kenya","entity_type":"Situation","property":"population",'
        '"value":"55 million","fact_date":"2024",'
        '"confidence":0.9,"evidence":"population of 55 million in 2024"}]}'
    ]
    result = extraction._llm_extract(
        SOURCE, _index(), "test", 3, evidence_policy="verify", chunk_index=4
    )
    assert result is not None
    entity = next(e for e in result.entities if e["name"] == "Kenya")
    assert entity["evidence_status"] == "verified"
    assert entity["chunk_index"] == 4
    assert entity["origin"] == "llm"
    prop = next(p for p in result.properties if p["property"] == "population")
    assert prop["evidence_status"] == "verified"
    assert prop["evidence"] == "population of 55 million in 2024"
    assert prop["chunk_index"] == 4
    assert result.rejected == []


def test_fabricated_quote_is_held_not_written_to_the_graph(stub_model):
    stub_model.replies = [
        '{"entities":[{"name":"Atlantis","entity_type":"Country",'
        '"evidence":"Atlantis is an island nation in the Atlantic."}],'
        '"triples":[{"subject":"Kenya","subject_type":"Country","predicate":"locatedIn",'
        '"object":"Uganda","object_type":"Country","confidence":0.9,'
        '"evidence":"Kenya is located in Uganda near Kampala."}],'
        '"properties":[{"entity":"Kenya","entity_type":"Situation","property":"population",'
        '"value":"99 million","fact_date":"2024","confidence":0.9,'
        '"evidence":"Kenya has a population of 99 million"}]}'
    ]
    result = extraction._llm_extract(
        SOURCE, _index(), "test", 3, evidence_policy="verify", chunk_index=1
    )
    assert result is not None
    assert result.entities == []
    assert result.triples == []
    assert result.properties == []
    codes = {(item["kind"], item["code"]) for item in result.rejected}
    assert ("entity", "evidence_not_found") in codes
    assert ("triple", "evidence_not_found") in codes
    assert ("property", "evidence_not_found") in codes
    for item in result.rejected:
        assert item["candidate"], "held candidates keep their payload for restore"
        assert item["candidate"]["evidence"] == item["candidate"].get("evidence")
        assert item["candidate"]["chunk_index"] == 1


def test_require_policy_holds_a_fact_with_no_quote(stub_model):
    stub_model.replies = [
        '{"entities":[],"triples":[],"properties":[{"entity":"Kenya",'
        '"entity_type":"Situation","property":"population","value":"55 million",'
        '"fact_date":"2024"}]}'
    ]
    result = extraction._llm_extract(
        SOURCE, _index(), "test", 3, evidence_policy="require"
    )
    assert result is not None
    assert result.properties == []
    assert result.rejected[0]["code"] == "evidence_missing"

    stub_model.replies = [
        '{"entities":[],"triples":[],"properties":[{"entity":"Kenya",'
        '"entity_type":"Situation","property":"population","value":"55 million",'
        '"fact_date":"2024"}]}'
    ]
    lenient = extraction._llm_extract(
        SOURCE, _index(), "test", 3, evidence_policy="verify"
    )
    assert lenient is not None
    assert lenient.properties[0]["evidence_status"] == "missing"


def test_verification_stats_are_reported_in_the_payload(stub_model):
    stub_model.replies = [
        '{"entities":[{"name":"Kenya","entity_type":"Country","evidence":"Kenya reported"}],'
        '"triples":[],'
        '"properties":[{"entity":"Kenya","entity_type":"Situation","property":"population",'
        '"value":"99 million","fact_date":"2024","evidence":"not in the text"}]}'
    ]
    result = extraction._llm_extract(
        SOURCE, _index(), "test", 3, evidence_policy="verify"
    )
    payload = result.as_dict()
    assert payload["stats"]["evidence_verified"] == 1
    assert payload["stats"]["evidence_held"] == 1


def test_rejection_codes_are_machine_readable():
    assert extraction.rejection_code("a generic word is not an entity name") == "generic_name"
    assert extraction.rejection_code("a clause is not an entity name") == "clause_as_name"
    assert extraction.rejection_code("an operand is not an entity this document establishes") == "operand_not_established"
    assert extraction.rejection_code("name has too many words") == "name_too_long"
    assert extraction.rejection_code("something new") == "validation_failed"


def test_validate_facts_attaches_a_code_to_rules_rejections():
    from app.services.kb.extraction import ExtractionResult

    result = ExtractionResult(
        entities=[{"name": "the deal", "entity_type": "Country"}],
        method="rules",
    )
    validated = extraction._validate_facts(result, _index())
    assert validated.rejected
    assert validated.rejected[0]["code"] in {"clause_as_name", "generic_name"}
    assert validated.rejected[0]["candidate"]["name"] == "the deal"


def test_fact_rows_project_assignment_evidence_fields():
    from types import SimpleNamespace

    from app.services.kb import facts as facts_lib

    entity = SimpleNamespace(instance_id="i", id="e", entity_type="Country")
    row = facts_lib.fact_row(
        entity,
        "population",
        {
            "value": "55 million",
            "datatype": "string",
            "evidence": "population of 55 million in 2024",
            "evidence_status": "verified",
            "evidence_method": "exact",
            "chunk_index": 2,
        },
    )
    assert row["evidence_text"] == "population of 55 million in 2024"
    assert row["evidence_status"] == "verified"
    assert row["evidence_method"] == "exact"
    assert row["evidence_chunk"] == 2


def test_service_evidence_helper_keeps_only_present_fields():
    from app.services.kb import service

    fields = service._evidence_from_item(
        {
            "value": "x",
            "evidence": "a quote",
            "evidence_status": "verified_fuzzy",
            "evidence_method": "fuzzy",
            "chunk_index": "3",
            "origin": "llm",
        }
    )
    assert fields == {
        "evidence": "a quote",
        "evidence_status": "verified_fuzzy",
        "evidence_method": "fuzzy",
        "chunk_index": 3,
        "origin": "llm",
    }
    assert service._evidence_from_item({"value": "x"}) == {}
