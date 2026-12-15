"""Killing a long-running job: who may, and what happens to the work.

Python threads cannot be killed safely, so cancellation is cooperative: the job
row is marked ``cancelled`` at once, the next progress checkpoint raises
``JobCancelled``, and ``_run`` leaves the row in its terminal state. The author
of the job and an administrator may cancel; another editor or a viewer may not.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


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

    from app.services.kb import discovery_jobs, jobs, service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)

    @contextmanager
    def test_session(_instance_id):
        yield instance, db

    monkeypatch.setattr(jobs, "instance_session", test_session)
    monkeypatch.setattr(discovery_jobs, "instance_session", test_session)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _row(db, job_id):
    from app.models.sql.kb import KBJob

    db.expire_all()
    return db.get(KBJob, job_id)


def test_cancel_marks_a_running_job_cancelled_with_actor_and_reason(kb):
    from app.models.sql.kb import KBAuditEvent
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(
        db, instance.id, kind=jobs.KIND_PIPELINE, total=10, actor="user:author@example.org"
    )
    row = _row(db, job.id)
    row.status = jobs.RUNNING
    row.started_at = datetime.now(timezone.utc)
    db.commit()

    cancelled = jobs.cancel(
        db, instance.id, job.id, actor="user:author@example.org", reason="stuck for an hour"
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["stage"] == "cancelled"
    assert cancelled["finished_at"] is not None
    assert cancelled["detail"]["cancelled_by"] == "user:author@example.org"
    assert cancelled["detail"]["cancellation_reason"] == "stuck for an hour"
    assert cancelled["detail"]["cancelled_at"]
    assert "Cancelled by user:author@example.org" in cancelled["error"]
    assert "stuck for an hour" in cancelled["error"]

    event = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "job_cancelled", KBAuditEvent.target_id == job.id)
        .first()
    )
    assert event is not None
    assert event.actor == "user:author@example.org"
    assert event.detail["previous_status"] == "running"


def test_cancel_a_queued_job(kb):
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=3, actor="user:author@example.org")
    cancelled = jobs.cancel(db, instance.id, job.id, actor="user:author@example.org")
    assert cancelled["status"] == "cancelled"


def test_cancel_refuses_a_finished_job(kb):
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    row = _row(db, job.id)
    row.status = jobs.COMPLETE
    db.commit()
    with pytest.raises(ValueError, match="only queued or running"):
        jobs.cancel(db, instance.id, job.id, actor="user:admin@example.org")


def test_cancel_of_a_missing_job_is_a_lookup_error(kb):
    from app.services.kb import jobs

    db, instance = kb
    with pytest.raises(KeyError):
        jobs.cancel(db, instance.id, "kbj_missing", actor="user:admin@example.org")


def test_progress_after_cancel_raises_and_does_not_revive_the_job(kb):
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=4)
    jobs.cancel(db, instance.id, job.id, actor="user:author@example.org")

    with pytest.raises(jobs.JobCancelled):
        jobs.progress(instance.id, job.id, stage="still working", done=2, total=4)

    row = jobs.get(db, instance.id, job.id)
    assert row["status"] == "cancelled"
    assert row["stage"] == "cancelled"
    assert row["done"] == 0


def test_a_cancelled_job_is_skipped_before_the_task_runs(kb, monkeypatch):
    from app.services.kb import job_tasks, jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=1)
    jobs.cancel(db, instance.id, job.id, actor="user:admin@example.org")

    called = {"ran": False}

    def fail_if_called(*args, **kwargs):
        called["ran"] = True
        raise AssertionError("a cancelled job must not run")

    monkeypatch.setattr(job_tasks, "run_task", fail_if_called)
    monkeypatch.setattr(jobs, "_executor", lambda: (_ for _ in ()).throw(AssertionError("no dispatch")))

    jobs.run_registered(instance.id, job.id, "run_pipeline", {})
    assert called["ran"] is False
    assert jobs.get(db, instance.id, job.id)["status"] == "cancelled"


@pytest.mark.parametrize(
    "created_by,role,label,email,is_service,expected",
    [
        ("user:author@example.org", "editor", "user:author@example.org", "author@example.org", False, True),
        ("user:other@example.org", "editor", "user:author@example.org", "author@example.org", False, False),
        ("user:other@example.org", "admin", "user:admin@example.org", "admin@example.org", False, True),
        ("user:other@example.org", "owner", "user:owner@example.org", "owner@example.org", False, True),
        ("user:author@example.org", "viewer", "user:author@example.org", "author@example.org", False, False),
        ("service", "owner", "service", None, True, True),
        ("system", "editor", "user:author@example.org", "author@example.org", False, False),
    ],
)
def test_may_cancel_is_author_or_administrator(
    created_by, role, label, email, is_service, expected
):
    from app.services.kb import jobs

    assert (
        jobs.may_cancel(
            created_by, role=role, label=label, email=email, is_service=is_service
        )
        is expected
    )


def test_cancelled_job_survives_interrupt_stale(kb):
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=1)
    jobs.cancel(db, instance.id, job.id, actor="user:author@example.org")
    assert jobs.interrupt_stale(instance.id, db) == 0
    assert jobs.get(db, instance.id, job.id)["status"] == "cancelled"


# ----------------------------------------------------------------------
# Discovery runs
# ----------------------------------------------------------------------
def _discovery_run(db, instance, actor="user:author@example.org"):
    from app.models.sql.kb import KBDiscoveryRun, KBReferenceSite

    site = KBReferenceSite(
        instance_id=instance.id,
        name="Site",
        url="https://site.example.org/",
        scope={},
    )
    db.add(site)
    db.flush()
    run = KBDiscoveryRun(
        instance_id=instance.id,
        site_id=site.id,
        trigger="manual",
        actor=actor,
        status="running",
        outcome="partial",
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def test_cancel_discovery_run_marks_it_cancelled_and_blocks_later_progress(kb):
    from app.models.sql.kb import KBAuditEvent
    from app.services.kb import discovery_jobs

    db, instance = kb
    run = _discovery_run(db, instance)
    cancelled = discovery_jobs.cancel(
        db, instance.id, run.id, actor="user:admin@example.org", reason="crawling too long"
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["report"]["cancelled_by"] == "user:admin@example.org"
    assert cancelled["report"]["cancellation_reason"] == "crawling too long"

    event = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "discovery_run_cancelled", KBAuditEvent.target_id == run.id)
        .first()
    )
    assert event is not None
    assert event.detail["previous_status"] == "running"

    # The worker checks between crawl chunks; both writes must refuse to revive
    # a cancelled run.
    assert discovery_jobs._mark(instance.id, run.id, status="running", chunks=2) is False
    assert (
        discovery_jobs._progress(
            instance.id,
            run.id,
            chunks=2,
            totals={"created": 1, "updated": 0, "duplicates": 0, "fetched": 2},
            remaining=4,
            report={},
        )
        is False
    )
    db.expire_all()
    row = db.get(type(run), run.id)
    assert row.status == "cancelled"


def test_cancel_discovery_run_refuses_completed(kb):
    from app.services.kb import discovery_jobs

    db, instance = kb
    run = _discovery_run(db, instance)
    run.status = "completed"
    db.commit()
    with pytest.raises(ValueError, match="only queued or running"):
        discovery_jobs.cancel(db, instance.id, run.id, actor="user:admin@example.org")


def test_observe_activity_carries_who_started_each_job_and_crawl(kb):
    from app.services.kb import jobs, observe

    db, instance = kb
    jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=1, actor="user:author@example.org")
    _discovery_run(db, instance, actor="user:crawler@example.org")
    data = observe.activity(db, instance.id)
    assert data["jobs"][0]["created_by"] == "user:author@example.org"
    assert data["discovery_runs"][0]["actor"] == "user:crawler@example.org"
