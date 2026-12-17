"""Ingestion advice and the single-document processing job.

A curator who re-ingests or re-extracts a document must be able to see where
the run stands and, when it ends, read a deterministic report: what was
recorded, what needs attention, which per-document parameter would help, and
which parts of the extraction record to inspect.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import ingestion_advice


def _doc(state="extracted"):
    return SimpleNamespace(extraction_state=state, status="ingested", content_type="application/pdf")


def _specs():
    return [
        {"key": "mode", "type": "enum", "default": "auto"},
        {"key": "llm_max_chunks", "type": "int", "default": 40},
        {"key": "llm_budget_seconds", "type": "float", "default": 1200},
        {"key": "llm_chunk_tokens", "type": "int", "default": 450},
    ]


def _extraction(**overrides):
    base = {
        "state": "extracted",
        "version": 2,
        "indexed": True,
        "method": "rules+llm+chunked",
        "language": "en",
        "language_supported": True,
        "stats": {"triples": 12, "properties": 30, "entities": 20, "rejected": 0, "unmapped": 0},
        "coverage": {
            "chunks": 21,
            "chunks_read": 21,
            "chars_total": 20000,
            "chars_read": 20000,
            "coverage": 1.0,
            "truncated": False,
            "stopped_for_time": False,
        },
        "overrides": {},
        "effective_params": {"mode": "auto", "llm_max_chunks": 40, "llm_budget_seconds": 1200},
        "rejected": [],
        "unmapped": [],
        "graph_registration": {"entities": 20, "relationships": 12, "withheld": {}},
    }
    base.update(overrides)
    return base


def test_a_healthy_extraction_reports_ok_and_spot_check_instructions():
    advice = ingestion_advice.build_document_advice(_doc(), _extraction(), param_specs=_specs())
    assert advice["verdict"] == "healthy"
    assert advice["headline"]
    assert advice["recommendations"][0]["key"] == "spot_check"
    assert advice["recommended_params"] == {}
    assert all(check["status"] == "ok" for check in advice["checks"])
    assert "Triples recorded" in advice["what_to_look_at"]
    assert "Extracted content" in advice["what_to_look_at"]


def test_truncated_coverage_suggests_max_chunks_override():
    extraction = _extraction(
        degraded="read 8 of 21 chunk(s); raise KB_EXTRACTION_LLM_MAX_CHUNKS to read more",
        effective_params={"mode": "auto", "llm_max_chunks": 8, "llm_budget_seconds": 1200},
        coverage={
            "chunks": 21,
            "chunks_read": 8,
            "chars_total": 20000,
            "chars_read": 12395,
            "coverage": 0.62,
            "truncated": True,
            "stopped_for_time": False,
        },
    )
    advice = ingestion_advice.build_document_advice(_doc(), extraction, param_specs=_specs())
    keys = {rec["key"]: rec for rec in advice["recommendations"]}
    assert "raise_max_chunks" in keys
    assert keys["raise_max_chunks"]["params"] == {"llm_max_chunks": 21}
    assert advice["recommended_params"]["llm_max_chunks"] == 21
    check = next(c for c in advice["checks"] if c["key"] == "coverage")
    assert check["status"] == "warning"
    assert "8 of 21" in check["value"]
    # The percentage beside a chunk count is the chunk share (8/21 = 38%), not
    # the character share (62%) the record also carries.
    assert "(38%)" in check["value"]
    assert "Coverage" in advice["what_to_look_at"]


def test_time_budget_stop_suggests_a_smaller_explicit_segment():
    extraction = _extraction(
        coverage={
            "chunks": 40,
            "chunks_read": 12,
            "chars_total": 40000,
            "chars_read": 12000,
            "coverage": 0.3,
            "truncated": True,
            "stopped_for_time": True,
        }
    )
    advice = ingestion_advice.build_document_advice(_doc(), extraction, param_specs=_specs())
    keys = {rec["key"]: rec for rec in advice["recommendations"]}
    assert "raise_time_budget" in keys
    assert keys["raise_time_budget"]["params"]["llm_budget_seconds"] >= 1200
    # The chunk ceiling already covers all chunks, so the budget is the only
    # parameter the recommendation needs to suggest.
    assert "llm_max_chunks" not in keys["raise_time_budget"]["params"]
    assert "llm_chunk_tokens" in keys["tune_chunk_size"]["params"]


def test_zero_facts_in_rules_mode_recommends_auto_mode():
    extraction = _extraction(
        stats={"triples": 0, "properties": 0, "entities": 3, "rejected": 0, "unmapped": 0},
        coverage={},
        effective_params={"mode": "rules", "llm_max_chunks": 40, "llm_budget_seconds": 1200},
    )
    advice = ingestion_advice.build_document_advice(_doc(), extraction, param_specs=_specs())
    assert advice["verdict"] == "attention"
    keys = {rec["key"]: rec for rec in advice["recommendations"]}
    assert keys["switch_mode_auto"]["params"] == {"mode": "auto"}
    assert advice["recommended_params"]["mode"] == "auto"


def test_rejected_unmapped_and_language_are_reported_with_look_at():
    extraction = _extraction(
        language="sw",
        language_supported=False,
        rejected=[
            {"kind": "entity", "name": "x", "reason": "a generic word is not an entity name"},
            {"kind": "entity", "name": "y", "reason": "a generic word is not an entity name"},
        ],
        unmapped=[{"kind": "property", "label": "customField", "entity_type": "Country"}],
    )
    advice = ingestion_advice.build_document_advice(_doc(), extraction, param_specs=_specs())
    keys = {rec["key"] for rec in advice["recommendations"]}
    assert {"language_setting", "review_rejected", "review_unmapped"} <= keys
    look = " ".join(advice["what_to_look_at"])
    assert "Rejected candidates" in look
    assert "Unmapped signals" in look
    assert any(c["key"] == "language" and c["status"] == "warning" for c in advice["checks"])


def test_not_indexed_and_never_extracted_reports_are_actionable():
    not_indexed = ingestion_advice.build_document_advice(
        _doc(), _extraction(indexed=False), param_specs=_specs()
    )
    assert "index_document" in {rec["key"] for rec in not_indexed["recommendations"]}

    never = ingestion_advice.build_document_advice(_doc("not_extracted"), None, param_specs=_specs())
    assert never["verdict"] == "attention"
    assert never["recommendations"][0]["key"] == "run_extraction"


@pytest.fixture()
def kb_db(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance, KBRegistryDocument

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url="upload:doc.pdf",
        content_hash="hash1",
        title="Doc",
        content_type="application/pdf",
        status="ingested",
        content_text="Some text",
        crawl_metadata={},
    )
    db.add(doc)
    db.commit()
    yield db, instance, doc
    db.close()
    engine.dispose()


def test_process_document_reports_monotonic_progress_and_returns_advice(kb_db, monkeypatch):
    from app.services.kb import service

    db, instance, doc = kb_db
    events = []

    def fake_ingest(db_, instance_, doc_, **kwargs):
        kwargs["on_progress"]("splitting text into chunks", 0, 1)
        kwargs["on_progress"]("embedding chunk 1 of 2", 1, 2)
        kwargs["on_progress"]("embedding chunk 2 of 2", 2, 2)
        return {"document_id": doc_.id, "status": "ingested", "chunks": 2, "embedded": 2}

    def fake_extract(db_, instance_, doc_, **kwargs):
        kwargs["on_progress"]("model read: chunk 1 of 2", 1, 2)
        kwargs["on_progress"]("validating extracted facts", 0, 1)
        return {"document_id": doc_.id, "version": 2}

    def fake_index(db_, instance_, doc_, **kwargs):
        kwargs["on_progress"]("recording property facts: 1 of 1", 1, 1)
        return {"document_id": doc_.id, "skipped": False, "entities": 1, "relationships": 1}

    monkeypatch.setattr(service, "ingest_document", fake_ingest)
    monkeypatch.setattr(service, "extract_document_record", fake_extract)
    monkeypatch.setattr(service, "index_document", fake_index)
    monkeypatch.setattr(
        service,
        "document_extraction_detail",
        lambda row, meta=None: _extraction(),
    )
    monkeypatch.setattr(service.extraction_lib, "param_specs", _specs)

    result = service.process_document(
        db,
        instance,
        doc.id,
        action="ingest",
        params={"llm_max_chunks": 21},
        save_params=True,
        actor="test",
        on_progress=lambda stage, done, total: events.append((stage, done, total)),
    )

    assert events, "progress was reported"
    dones = [done for _, done, _ in events]
    assert dones == sorted(dones), "progress never goes backwards"
    assert dones[0] == 0 and dones[-1] == 100
    assert all(total == 100 for _, _, total in events)
    assert any("embedding chunk" in stage for stage, _, _ in events)
    assert result["action"] == "ingest"
    assert result["advice"]["verdict"] in {"healthy", "attention", "degraded"}
    assert result["extraction"]["method"]
    assert result["extraction_params"] == {"llm_max_chunks": 21}
    db.refresh(doc)
    assert doc.extraction_params == {"llm_max_chunks": 21}


def test_process_document_extract_action_skips_ingestion(kb_db, monkeypatch):
    from app.services.kb import service

    db, instance, doc = kb_db
    monkeypatch.setattr(service, "ingest_document", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ingest")))
    monkeypatch.setattr(
        service,
        "extract_document_record",
        lambda *a, **k: {"document_id": doc.id, "version": 3},
    )
    monkeypatch.setattr(
        service,
        "index_document",
        lambda *a, **k: {"document_id": doc.id, "skipped": False, "entities": 0, "relationships": 0},
    )
    monkeypatch.setattr(service, "document_extraction_detail", lambda row, meta=None: _extraction())
    monkeypatch.setattr(service.extraction_lib, "param_specs", _specs)

    out = service.process_document(db, instance, doc.id, action="extract", actor="test")
    assert out["action"] == "extract"
    assert out["ingestion"] is None
    assert out["indexing"]["skipped"] is False


def test_extraction_progress_does_not_saturate_before_model_chunks(monkeypatch):
    """The deterministic rules step must not report itself as 100% of extraction.

    The outer job scales the extraction phase by done/total. Reporting the
    instant rules pass as 1 of 1 pushed the bar to the end of the phase and the
    monotonic clamp then hid every per-chunk model update (live bug: stage stuck
    at "chunk 1 of 10" while the model kept reading).
    """
    from app.services.kb import extraction
    from app.services.kb.chunking import ChunkSpec
    from app.services.kb.extraction import ExtractionResult

    monkeypatch.setattr(
        extraction.chunking,
        "chunk_text",
        lambda text, **kwargs: [
            ChunkSpec(text="alpha " * 30, token_count=30),
            ChunkSpec(text="beta " * 30, token_count=30),
        ],
    )
    monkeypatch.setattr(
        extraction,
        "_llm_extract",
        lambda *a, **k: ExtractionResult(method="llm"),
    )
    events = []
    ontology_document = {
        "entity_types": [{"name": "Organisation", "properties": []}],
        "relationships": [],
        "concept_schemes": [],
    }
    extraction.extract_document(
        "Some text",
        ontology_document,
        mode="llm",
        params={"mode": "llm", "llm_chunk_tokens": 50},
        on_progress=lambda stage, done, total: events.append((stage, done, total)),
    )
    rules_events = [e for e in events if e[0] == "applying deterministic extraction rules"]
    assert rules_events
    assert all(total == 100 for _, _, total in rules_events), rules_events
    model_events = [e for e in events if e[0].startswith("model read")]
    assert any("chunk 1 of 2" in stage for stage, _, _ in model_events)
    assert any(done == total and total == 2 for _, done, total in model_events)


def test_a_budget_stop_is_reported_as_partial_not_as_a_failure():
    """Regression: a degraded message ("read 40 of 120 chunk(s); ...") was
    written into extraction_error, and the advice panel rendered any non-empty
    error as "Extraction failed" — hiding a good partial extraction."""
    extraction = _extraction(
        degraded="read 40 of 120 chunk(s); raise KB_EXTRACTION_LLM_MAX_CHUNKS to read more",
        coverage={
            "chunks": 120,
            "chunks_read": 40,
            "chars_total": 146206,
            "chars_read": 48000,
            "coverage": 0.33,
            "truncated": True,
            "stopped_for_time": False,
        },
    )
    assert extraction.get("error") is None
    advice = ingestion_advice.build_document_advice(_doc(), extraction, param_specs=_specs())
    assert advice["verdict"] == "attention"
    assert "failed" not in advice["headline"].lower()
    assert "stopped short" in advice["headline"].lower() or "limitation" in advice["headline"].lower()
    assert "inspect_error" not in {rec["key"] for rec in advice["recommendations"]}


def test_pipeline_job_detail_reports_the_stage_counts():
    """Regression: _run_pipeline read result["ingested"] from a service that
    returns stage blocks, so a successful pipeline stored null/0 in its job row."""
    from app.services.kb import job_tasks

    class FakeService:
        @staticmethod
        def run_pipeline(db, instance, actor, on_progress):
            return {
                "ingestion": {"ingested": 2, "results": [{"document_id": "d1"}]},
                "indexing": {"indexed": 2},
                "suggestions_created": [{"id": "s1"}, {"id": "s2"}],
                "auto_accept": {"accepted": 1},
                "cards_refreshed": 3,
                "cards_needing_review": 1,
            }

    class FakeInstance:
        pass

    class FakeDB:
        def get(self, _model, _id):
            return FakeInstance()

    class FakeServiceWithModel(FakeService):
        KBInstance = FakeInstance

    original_service = job_tasks.service
    try:
        job_tasks.service = FakeServiceWithModel  # type: ignore[assignment]
        detail = job_tasks._run_pipeline(FakeDB(), "kbi_1", "kbj_1", {}, lambda *a: None)
    finally:
        job_tasks.service = original_service
    assert detail["ingested"] == 2
    assert detail["indexed"] == 2
    assert detail["suggestions"] == 2
    assert detail["cards_refreshed"] == 3
