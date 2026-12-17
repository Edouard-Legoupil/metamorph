"""The observation snapshot, and the findings derived from it.

A monitoring screen is only useful if its verdicts are trustworthy, so the tests
here are mostly about the *derivation*: a count is data, and "nine documents
failed extraction" is a defect. The checks are fed a fabricated payload, because
that is what makes it possible to assert every branch without a live model server
or a dead queue.

Two properties are load-bearing and pinned below:

* a finding is only emitted when the evidence for it is in the payload, so the
  screen and the numbers cannot disagree;
* a missing number is reported as missing, never as zero — "no failures" and
  "could not read the table" are different facts.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.services.kb import observe


# ----------------------------------------------------------------------
# Event severity
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "event_type,expected",
    [
        ("document_extraction_failed", "critical"),
        ("ingestion_failed", "critical"),
        ("candidate_rejected", "critical"),
        ("suggestion_withheld_summary", "warning"),
        ("card_marked_stale", "warning"),
        ("suggestion_created", "info"),
        ("document_ingested", "info"),
        ("ontology_version_published", "info"),
    ],
)
def test_event_severity_is_derived_from_the_event_name(event_type, expected):
    assert observe._event_severity(event_type) == expected


# ----------------------------------------------------------------------
# Findings
# ----------------------------------------------------------------------
def _payload(**overrides):
    """A healthy snapshot, with named parts replaceable.

    Built as one dict rather than five fixtures so a test can change exactly the
    number it is asserting on and nothing else — a finding that fires because a
    neighbouring field was zero would be a false pass.
    """
    base = {
        "instance": {"id": "kbi_test", "name": "KB", "slug": "kb", "status": "active", "ontology_version": 1},
        "health": {
            "database": {"name": "kb", "size": "1 MB", "size_bytes": 1024},
            "queue": {
                "backend": "celery",
                "redis": {"configured": True, "reachable": True},
                "queues": {"kb-model": 0, "kb-io": 0},
                "workers": ["celery@kb-model", "celery@kb-io"],
                "workers_expected": 2,
            },
            "models": {
                "llm": {"kind": "llm", "model": "qwen", "endpoint": "http://127.0.0.1:8001",
                        "configured": True, "reachable": True, "latency_ms": 20},
                "embedding": {"kind": "embedding", "model": "bge-m3", "endpoint": "http://127.0.0.1:8002",
                              "configured": True, "reachable": True, "latency_ms": 20},
                "rerank": {"kind": "rerank", "model": "bge-reranker", "endpoint": "http://127.0.0.1:8006",
                           "configured": True, "reachable": True, "latency_ms": 20},
            },
        },
        "activity": {"jobs": [], "events": [], "discovery_runs": []},
        "defects": {
            "documents_by_status": {"ingested": 10},
            "entities_by_status": {"proposed": 10},
            "pending_suggestions_by_type": {},
            "extraction_failures": {"count": 0, "recent": []},
            "rejection_reasons": [],
            "unmapped_signals": {"count": 0, "top": []},
            "failed_jobs": {"count": 0, "recent": []},
            "stuck_jobs": [],
            "queued_too_long": 0,
            "stale_cards": 0,
        },
        "usage": {
            "calls": 10, "failed": 0, "prompt_tokens": 100, "completion_tokens": 50,
            "cost_usd": 0.0, "latency_ms": {"p50": 100, "p95": 200, "max": 300},
            "by_operation": [], "recent_failures": [],
        },
        "coverage": {
            "vectors": {"chunks": {"total": 10, "embedded": 10, "pending": 0, "ratio": 1.0}},
            "chunks_by_embedding_status": {"embedded": 10},
        },
    }
    for path, value in overrides.items():
        target = base
        parts = path.split(".")
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return base


def _ids(payload):
    return {finding["id"] for finding in observe.findings(payload)}


def test_a_healthy_system_produces_no_findings():
    """The most important case: no noise. A screen that always warns is ignored."""
    assert observe.findings(_payload()) == []


def test_an_unreachable_reasoning_model_is_critical():
    payload = _payload()
    payload["health"]["models"]["llm"]["reachable"] = False
    payload["health"]["models"]["llm"]["error"] = "ConnectError"

    findings = observe.findings(payload)
    llm = next(f for f in findings if f["id"] == "models.llm_unreachable")
    assert llm["severity"] == "critical"
    assert "ConnectError" in llm["detail"]


def test_an_unreachable_reranker_is_only_a_warning():
    """Reranking improves ordering; losing it degrades search, it does not stop it."""
    payload = _payload()
    payload["health"]["models"]["rerank"]["reachable"] = False
    rerank = next(f for f in observe.findings(payload) if f["id"] == "models.rerank_unreachable")
    assert rerank["severity"] == "warning"


def test_a_missing_reasoning_model_is_not_a_failure():
    """Rules mode is a valid configuration, not a defect."""
    payload = _payload()
    payload["health"]["models"]["llm"]["configured"] = False
    payload["health"]["models"]["llm"]["reachable"] = None
    finding = next(f for f in observe.findings(payload) if f["id"] == "models.llm_missing")
    assert finding["severity"] == "warning"
    assert "valid configuration" in finding["detail"]


def test_no_workers_with_celery_backend_is_critical():
    payload = _payload()
    payload["health"]["queue"]["workers"] = []
    queue = next(f for f in observe.findings(payload) if f["id"] == "queue.no_workers")
    assert queue["severity"] == "critical"
    assert "never start" in queue["detail"]


def test_redis_down_is_a_warning_because_jobs_still_run():
    payload = _payload()
    payload["health"]["queue"]["redis"]["reachable"] = False
    redis = next(f for f in observe.findings(payload) if f["id"] == "queue.redis_down")
    assert redis["severity"] == "warning"


def test_a_lane_with_no_consumer_is_critical_even_with_workers_up():
    """A worker count hides a dead lane: two workers, only one consuming.

    This was a real defect. The model worker was stopped and the io worker kept
    running, so ``workers`` was non-empty, ``queue.no_workers`` stayed silent,
    and every narrative and card job sat at ``queued`` forever — failure that
    looked like a slow run.
    """
    payload = _payload()
    queue = payload["health"]["queue"]
    queue["workers"] = ["celery@kb-io"]
    queue["consumers"] = {"kb-io": ["celery@kb-io"]}
    queue["unserved"] = ["kb-model"]

    finding = next(f for f in observe.findings(payload) if f["id"] == "queue.unserved")
    assert finding["severity"] == "critical"
    assert "kb-model" in finding["title"]
    assert finding["metric"] == "kb-model"


def test_a_silent_inspection_is_not_reported_as_an_unserved_lane():
    """No answer is not an empty answer.

    If ``active_queues`` itself fails, ``unserved`` is unknown rather than
    "nothing is consuming" — accusing a healthy queue would train the reader to
    ignore the panel.
    """
    payload = _payload()
    queue = payload["health"]["queue"]
    queue["workers"] = ["celery@kb-io"]
    queue["unserved"] = ["kb-model"]
    queue["consumers_error"] = "ConnectionError"

    assert not any(f["id"] == "queue.unserved" for f in observe.findings(payload))


def test_fully_consumed_lanes_raise_nothing():
    payload = _payload()
    queue = payload["health"]["queue"]
    queue["consumers"] = {
        "kb-model": ["celery@kb-model"],
        "kb-io": ["celery@kb-io"],
    }
    queue["unserved"] = []
    assert not any(f["id"].startswith("queue.") for f in observe.findings(payload))


def test_thread_backend_is_not_reported_as_a_fault():
    """Jobs running in-process is a choice, not a broken queue."""
    payload = _payload()
    payload["health"]["queue"] = {
        "backend": "thread",
        "redis": {"configured": False, "reachable": None},
        "queues": {},
        "workers": [],
        "workers_expected": 0,
    }
    assert not any(f["id"].startswith("queue.") for f in observe.findings(payload))


def test_extraction_failures_raise_a_warning_that_links_to_the_registry():
    payload = _payload()
    payload["defects"]["extraction_failures"] = {
        "count": 3,
        "recent": [{"id": "kbd_1", "title": "Scan", "error": "no text layer"}],
    }
    finding = next(f for f in observe.findings(payload) if f["id"] == "documents.extraction_failed")
    assert finding["severity"] == "warning"
    assert finding["metric"] == "3"
    assert finding["href"].endswith("?tab=registry")


def test_a_high_rejection_share_suggests_the_extractor_is_wrong():
    payload = _payload()
    payload["defects"]["entities_by_status"] = {"proposed": 5, "rejected": 5}
    finding = next(f for f in observe.findings(payload) if f["id"] == "entities.rejected_share")
    assert finding["severity"] == "warning"
    assert "50%" in finding["title"]


def test_a_low_rejection_share_is_silent():
    payload = _payload()
    payload["defects"]["entities_by_status"] = {"proposed": 90, "rejected": 10}
    assert "entities.rejected_share" not in _ids(payload)


def test_pending_embeddings_are_reported_with_the_count():
    payload = _payload()
    payload["coverage"]["vectors"]["chunks"]["pending"] = 42
    finding = next(f for f in observe.findings(payload) if f["id"] == "search.embeddings_pending")
    assert finding["metric"] == "42"


def test_stuck_jobs_are_named_individually():
    payload = _payload()
    payload["defects"]["stuck_jobs"] = [
        {"id": "kbj_a", "kind": "pipeline", "stage": "indexing", "started_at": "x", "elapsed_seconds": 5400}
    ]
    finding = next(f for f in observe.findings(payload) if f["id"] == "jobs.stuck.kbj_a")
    assert "90 minutes" in finding["title"]


def test_findings_are_ordered_by_severity():
    payload = _payload()
    payload["health"]["models"]["llm"]["reachable"] = False
    payload["defects"]["stale_cards"] = 2
    payload["defects"]["extraction_failures"] = {"count": 1, "recent": []}

    severities = [f["severity"] for f in observe.findings(payload)]
    rank = {"critical": 0, "warning": 1, "info": 2}
    assert severities == sorted(severities, key=lambda s: rank[s])


def test_every_finding_carries_a_title_for_a_reader():
    payload = _payload()
    payload["health"]["models"]["llm"]["reachable"] = False
    payload["defects"]["entities_by_status"] = {"proposed": 1, "rejected": 9}
    for finding in observe.findings(payload):
        assert finding["title"].strip(), finding
        assert finding["severity"] in observe.SEVERITIES


# ----------------------------------------------------------------------
# Snapshot over a real schema
# ----------------------------------------------------------------------
@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance
    from app.services.kb import service

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    # No broker, and closed model ports: probes must fail fast and be reported,
    # not hang the snapshot.
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("KB_JOB_BACKEND", "thread")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("EMBED_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("RERANK_BASE_URL", "http://127.0.0.1:9/v1")
    observe._CACHE.clear()
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()
        observe._CACHE.clear()


def test_a_snapshot_has_every_section_the_screen_reads(kb, monkeypatch):
    db, instance = kb

    # A fake service function, because sqlite has no pgvector table to count.
    from app.services.kb import service

    monkeypatch.setattr(
        service,
        "embedding_coverage",
        lambda db, inst: {"chunks": {"total": 0, "embedded": 0, "pending": 0, "ratio": None}},
    )

    snap = observe.snapshot(db, instance, window_hours=24)
    for key in ("generated_at", "instance", "health", "activity", "defects", "usage", "coverage", "findings", "counts"):
        assert key in snap, key
    assert snap["instance"]["id"] == instance.id
    # The counts are derived from the findings, not counted separately: two
    # sources for one number is how a screen starts disagreeing with itself.
    assert set(snap["counts"]) == {"critical", "warning", "info"}
    for severity in ("critical", "warning", "info"):
        assert snap["counts"][severity] == sum(
            1 for finding in snap["findings"] if finding["severity"] == severity
        )


def test_an_unreachable_model_is_reported_in_the_snapshot(kb, monkeypatch):
    db, instance = kb
    from app.services.kb import service

    monkeypatch.setattr(
        service,
        "embedding_coverage",
        lambda db, inst: {"chunks": {"total": 0, "embedded": 0, "pending": 0, "ratio": None}},
    )

    snap = observe.snapshot(db, instance)
    assert snap["health"]["models"]["llm"]["reachable"] is False
    assert "models.llm_unreachable" in {f["id"] for f in snap["findings"]}


def test_the_snapshot_is_read_only(kb, monkeypatch):
    """An observability screen that writes is not an observability screen."""
    db, instance = kb
    from app.services.kb import service

    monkeypatch.setattr(
        service,
        "embedding_coverage",
        lambda db, inst: {"chunks": {"total": 0, "embedded": 0, "pending": 0, "ratio": None}},
    )
    tables = ("kb_jobs", "kb_audit_events", "kb_suggestions")

    def counts():
        return {table: db.execute(text(f"SELECT count(*) FROM {table}")).scalar() for table in tables}

    before = counts()
    observe.snapshot(db, instance)
    assert counts() == before


def test_probes_are_cached_so_polling_is_cheap(monkeypatch):
    calls = []

    def probe():
        calls.append(1)
        return {"backend": "thread"}

    observe._CACHE.clear()
    observe._cached("test-key", probe, ttl=60)
    observe._cached("test-key", probe, ttl=60)
    observe._cached("test-key", probe, ttl=60)
    assert len(calls) == 1, "a cached probe must not run again inside its TTL"
    observe._CACHE.clear()


def test_failures_are_grouped_rather_than_repeated():
    """Ten identical failures are one fact, not ten rows to read."""
    from datetime import datetime, timedelta, timezone

    from app.models.sql.kb import KBLlmUsage

    now = datetime.now(timezone.utc)
    rows = [
        KBLlmUsage(
            instance_id="kbi_t",
            operation="narrative",
            model="qwen3-30b",
            status="failed",
            latency_ms=2,
            prompt_tokens=10,
            completion_tokens=0,
            created_at=now - timedelta(minutes=index),
        )
        for index in range(10)
    ]
    grouped = observe._group_failures(rows)
    assert len(grouped) == 1
    assert grouped[0]["operation"] == "narrative"
    assert grouped[0]["count"] == 10
    # Newest wins the "last seen" slot.
    assert grouped[0]["last_at"].startswith(now.isoformat()[:19])


def test_successful_calls_only_drive_the_latency_percentiles(kb, monkeypatch):
    """A timeout is a failure, not a slow answer.

    Folding a 600-second timeout into p95 reports the health of the network
    rather than the speed of the service.
    """
    db, instance = kb
    from datetime import datetime, timezone

    from app.models.sql.kb import KBLlmUsage
    from app.services.kb import service

    monkeypatch.setattr(
        service,
        "embedding_coverage",
        lambda db, inst: {"chunks": {"total": 0, "embedded": 0, "pending": 0, "ratio": None}},
    )
    now = datetime.now(timezone.utc)
    db.add_all(
        [
            KBLlmUsage(instance_id=instance.id, operation="narrative", model="m",
                       status="ok", latency_ms=100, created_at=now),
            KBLlmUsage(instance_id=instance.id, operation="narrative", model="m",
                       status="ok", latency_ms=200, created_at=now),
            KBLlmUsage(instance_id=instance.id, operation="narrative", model="m",
                       status="failed", latency_ms=600_000, created_at=now),
        ]
    )
    db.commit()

    snap = observe.snapshot(db, instance, window_hours=24)
    assert snap["usage"]["calls"] == 3
    assert snap["usage"]["failed"] == 1
    assert snap["usage"]["latency_ms"]["max"] == 200, snap["usage"]["latency_ms"]


def test_facts_without_evidence_raise_a_graph_warning():
    payload = _payload()
    payload["defects"]["facts_without_evidence"] = {"count": 12, "total": 100}
    finding = next(f for f in observe.findings(payload) if f["id"] == "graph.facts_without_evidence")
    assert finding["severity"] == "warning"
    assert finding["metric"] == "12"


def test_collapsed_single_valued_properties_raise_a_graph_warning():
    payload = _payload()
    payload["defects"]["multi_valued_single_facts"] = {"count": 3}
    finding = next(f for f in observe.findings(payload) if f["id"] == "graph.collapsed_identities")
    assert finding["severity"] == "warning"
    assert finding["metric"] == "3"


def test_a_clean_graph_raises_no_graph_findings():
    payload = _payload()
    payload["defects"]["facts_without_evidence"] = {"count": 0, "total": 100}
    payload["defects"]["multi_valued_single_facts"] = {"count": 0}
    ids = {f["id"] for f in observe.findings(payload)}
    assert not any(i.startswith("graph.") for i in ids)
