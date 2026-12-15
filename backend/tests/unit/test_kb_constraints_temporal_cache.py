"""Ontology constraints, temporal validity and chunk cache.

Step 4/5 of the ontology-anything alignment:

* ontology declarations (disjointWith, irreflexive/asymmetric, required,
  allowedValues, pattern) are parsed, exported and enforced;
* fact validity intervals make disjoint periods a change over time and
  overlapping periods a contradiction;
* a chunk-level result cache avoids paying the model twice for the same chunk.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import extraction, ontology
from app.services.kb.extraction import ExtractionResult, OntologyIndex


CONSTRAINT_TTL = '''@prefix : <https://example.org/constraints#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://example.org/constraints> a owl:Ontology ; rdfs:label "Constraints" ; owl:versionInfo "1.0" .

:Dog a owl:Class ;
  rdfs:label "Dog" ;
  rdfs:comment "A dog." ;
  owl:disjointWith :Cat .

:Cat a owl:Class ;
  rdfs:label "Cat" ;
  rdfs:comment "A cat." .

:code a owl:DatatypeProperty ;
  rdfs:domain :Dog ; rdfs:range xsd:string ; rdfs:label "code" ;
  :allowedValues "A, B, C" .

:iso3 a owl:DatatypeProperty ;
  rdfs:domain :Dog ; rdfs:range xsd:string ; rdfs:label "ISO3" ;
  :pattern "^[A-Z]{3}$" .

:name a owl:DatatypeProperty ;
  rdfs:domain :Dog ; rdfs:range xsd:string ; rdfs:label "name" ;
  :required "true" .

:siredBy a owl:ObjectProperty , owl:IrreflexiveProperty ;
  rdfs:domain :Dog ; rdfs:range :Dog ; rdfs:label "sired by" .

:guards a owl:ObjectProperty ;
  rdfs:domain :Dog ; rdfs:range :Dog ; rdfs:label "guards" .
'''


def test_constraints_parse_and_export():
    report = ontology.validate_ttl(CONSTRAINT_TTL)
    assert report["valid"] is True, report["errors"]
    document = report["document"]
    types = {t["name"]: t for t in document["entity_types"]}
    assert types["Dog"]["disjoint_with"] == ["Cat"]
    dog_props = {p["name"]: p for p in types["Dog"]["properties"]}
    assert dog_props["code"]["allowed_values"] == ["A", "B", "C"]
    assert dog_props["iso3"]["pattern"] == "^[A-Z]{3}$"
    assert dog_props["name"]["required"] is True
    relations = {r["name"]: r for r in document["relationships"]}
    assert relations["siredBy"]["irreflexive"] is True

    exported = ontology.to_turtle(document)
    assert "owl:disjointWith :Cat" in exported
    assert "owl:IrreflexiveProperty" in exported
    assert ':allowedValues "A, B, C"' in exported
    assert ':pattern "^[A-Z]{3}$"' in exported
    assert ':required "true"' in exported

    reparsed = ontology.parse_turtle(exported)
    types_again = {t["name"]: t for t in reparsed["entity_types"]}
    assert types_again["Dog"]["disjoint_with"] == ["Cat"]
    props_again = {p["name"]: p for p in types_again["Dog"]["properties"]}
    assert props_again["code"]["allowed_values"] == ["A", "B", "C"]
    assert props_again["name"]["required"] is True


def test_a_disjoint_target_that_is_not_declared_warns():
    ttl = CONSTRAINT_TTL.replace("owl:disjointWith :Cat", "owl:disjointWith :Ghost")
    report = ontology.validate_ttl(ttl)
    assert report["valid"] is True
    assert any("disjointWith 'Ghost'" in warning for warning in report["warnings"])


@pytest.fixture()
def index():
    return OntologyIndex.build(ontology.validate_ttl(CONSTRAINT_TTL)["document"])


def _facts(index, *, entities, triples=None, properties=None):
    result = ExtractionResult(
        entities=entities,
        triples=triples or [],
        properties=properties or [],
        method="rules",
    )
    return extraction._validate_facts(result, index)


def test_irreflexive_relation_rejects_a_self_loop(index):
    validated = _facts(
        index,
        entities=[
            {"name": "Rex", "entity_type": "Dog"},
        ],
        triples=[
            {
                "subject": "Rex", "subject_type": "Dog",
                "predicate": "siredBy",
                "object": "Rex", "object_type": "Dog",
            }
        ],
    )
    assert validated.triples == []
    assert validated.rejected
    assert validated.rejected[0]["code"] == "irreflexive_relation"


def test_disjoint_types_are_reported_as_disjoint(index):
    validated = _facts(
        index,
        entities=[
            {"name": "Rex", "entity_type": "Dog"},
            {"name": "Milo", "entity_type": "Cat"},
        ],
        triples=[
            {
                "subject": "Rex", "subject_type": "Dog",
                "predicate": "guards",
                "object": "Milo", "object_type": "Cat",
            }
        ],
    )
    assert validated.triples == []
    assert validated.rejected
    assert validated.rejected[0]["code"] == "disjoint_types"
    assert "disjoint" in validated.rejected[0]["reason"]


def test_allowed_values_and_pattern_reject_bad_values_and_keep_good_ones(index):
    validated = _facts(
        index,
        entities=[{"name": "Rex", "entity_type": "Dog"}],
        properties=[
            {"entity": "Rex", "entity_type": "Dog", "property": "code", "value": "Z"},
            {"entity": "Rex", "entity_type": "Dog", "property": "code", "value": "A"},
            {"entity": "Rex", "entity_type": "Dog", "property": "iso3", "value": "ke1"},
            {"entity": "Rex", "entity_type": "Dog", "property": "iso3", "value": "KEN"},
        ],
    )
    kept = {(p["property"], p["value"]) for p in validated.properties}
    assert kept == {("code", "A"), ("iso3", "KEN")}
    codes = {item["code"] for item in validated.rejected}
    assert codes == {"value_not_allowed", "value_pattern_mismatch"}


def test_relation_self_loop_error_helper_uses_declaration():
    document = ontology.validate_ttl(CONSTRAINT_TTL)["document"]
    assert extraction.relation_self_loop_error(document, "siredBy", "Rex", "rex")
    assert extraction.relation_self_loop_error(document, "siredBy", "Rex", "Fido") is None
    assert extraction.relation_self_loop_error(document, "guards", "Rex", "Rex") is None


# ----------------------------------------------------------------------
# Temporal validity
# ----------------------------------------------------------------------
def test_fact_intervals_disjoint_periods_are_supersession_not_contradiction():
    from app.services.kb import service

    first = {"value": "100", "date": "2024-12-31", "valid_from": "2024-01-01", "valid_until": "2024-12-31"}
    second = {"value": "120", "date": "2025-12-31", "valid_from": "2025-01-01", "valid_until": "2025-12-31"}
    assert service._intervals_overlap(first, second) is False
    assert service._fact_conflict_or_stale(first, second) == ("stale", None)


def test_overlapping_validity_periods_contradict():
    from app.services.kb import service

    first = {"value": "100", "valid_from": "2024-01-01", "valid_until": "2025-12-31"}
    second = {"value": "120", "valid_from": "2025-01-01", "valid_until": "2026-12-31"}
    assert service._intervals_overlap(first, second) is True
    assert service._fact_conflict_or_stale(first, second) == (
        "contradiction",
        "overlapping_intervals",
    )


def test_same_point_date_is_still_a_contradiction():
    from app.services.kb import service

    assert service._fact_conflict_or_stale(
        {"value": "a", "date": "2025-01-01"}, {"value": "b", "date": "2025-01-01"}
    ) == ("contradiction", "same_date")
    assert service._fact_conflict_or_stale(
        {"value": "a", "date": "2024-01-01"}, {"value": "b", "date": "2025-01-01"}
    ) == ("stale", None)


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _entity_row(db, instance, properties):
    from app.models.sql.kb import KBEntity

    row = KBEntity(
        instance_id=instance.id,
        entity_type="IndicatorObservation",
        name="Observation X",
        properties=properties,
        provenance={"documents": []},
        status="proposed",
    )
    db.add(row)
    db.commit()
    return row


def _temporal_fact(value, document_id, *, valid_from=None, valid_until=None, date=None):
    return {
        "value": value,
        "datatype": "string",
        "date": date,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "source_document_id": document_id,
        "source_title": document_id,
        "confidence": 0.8,
        "stale": False,
        "orphaned": False,
    }


def test_scan_treats_disjoint_validity_windows_as_supersession(kb):
    from app.services.kb import service

    db, instance = kb
    _entity_row(
        db,
        instance,
        {
            "observationValue": [
                _temporal_fact(
                    "100", "kbd_a", valid_from="2024-01-01", valid_until="2024-12-31"
                ),
                _temporal_fact(
                    "120", "kbd_b", valid_from="2025-01-01", valid_until="2025-12-31"
                ),
            ]
        },
    )
    candidates, suppressed = service.find_fact_contradictions(db, instance)
    assert candidates == []
    assert suppressed["superseded"] == 1


def test_scan_flags_overlapping_validity_windows_as_temporal_inconsistency(kb):
    from app.services.kb import service

    db, instance = kb
    _entity_row(
        db,
        instance,
        {
            "observationValue": [
                _temporal_fact(
                    "100", "kbd_a", valid_from="2024-01-01", valid_until="2025-12-31"
                ),
                _temporal_fact(
                    "120", "kbd_b", valid_from="2025-01-01", valid_until="2026-12-31"
                ),
            ]
        },
    )
    candidates, _suppressed = service.find_fact_contradictions(db, instance)
    assert len(candidates) == 1
    assert candidates[0]["basis"] == "overlapping_intervals"
    assert candidates[0]["conflict_kind"] == "temporal_inconsistency"


def test_conflict_kind_taxonomy():
    from app.services.kb import service

    assert service.conflict_kind_for("same_date", [{"value": "10"}, {"value": "20"}]) == "numerical_discrepancy"
    assert service.conflict_kind_for("same_date", [{"value": "Kenya"}, {"value": "Uganda"}]) == "source_contradiction"
    assert service.conflict_kind_for("undated", [{"value": "a"}, {"value": "b"}]) == "source_contradiction"
    assert service.conflict_kind_for("single_valued_relation", []) == "single_valued_conflict"
    assert service.conflict_kind_for("overlapping_intervals", []) == "temporal_inconsistency"


# ----------------------------------------------------------------------
# Chunk-level LLM cache
# ----------------------------------------------------------------------
class _CachedCache:
    def __init__(self):
        self.rows = {}
        self.hits = 0
        self.misses = 0

    def get(self, key):
        if key in self.rows:
            self.hits += 1
            return self.rows[key]
        self.misses += 1
        return None

    def set(self, key, payload, *, model=None):
        self.rows[key] = payload


class _CountingClient:
    calls = 0
    reply = '{"entities":[],"triples":[],"properties":[]}'

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        _CountingClient.calls += 1

        class Response:
            status_code = 200

            def json(self):
                content = _CountingClient.reply
                return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

        return Response()


def test_identical_chunk_prompt_is_served_from_cache(monkeypatch):
    import httpx

    _CountingClient.calls = 0
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(httpx, "Client", _CountingClient)
    monkeypatch.setattr(extraction, "LLM_EXTRACTION_CHARS", 4000)
    monkeypatch.setattr(extraction, "LLM_EXTRACTION_MAX_TOKENS", 1000)
    index = OntologyIndex.build(
        {"entity_types": [{"name": "Country", "properties": []}], "relationships": [], "concept_schemes": []}
    )
    cache = _CachedCache()
    first = extraction._llm_extract("Kenya text", index, "doc", 1, cache=cache)
    second = extraction._llm_extract("Kenya text", index, "doc", 1, cache=cache)
    assert first is not None and second is not None
    assert _CountingClient.calls == 1
    assert cache.hits == 1
    # A different chunk text is a different prompt and misses the cache.
    extraction._llm_extract("Uganda text", index, "doc", 1, cache=cache)
    assert _CountingClient.calls == 2


def test_db_cache_reads_and_writes_rows(kb):
    from app.models.sql.kb import KBLlmCache
    from app.services.kb import service

    db, instance = kb
    cache = service._DbLlmCache(db, instance.id)
    assert cache.get("missing") is None
    cache.set("key1", {"entities": [{"name": "Kenya"}]}, model="test-model")
    assert cache.hits == 0
    assert cache.get("key1") == {"entities": [{"name": "Kenya"}]}
    assert cache.hits == 1
    row = db.get(KBLlmCache, "key1")
    assert row is not None and row.instance_id == instance.id and row.model == "test-model"
