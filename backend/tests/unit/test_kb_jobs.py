"""Long operations as jobs with visible progress.

The failure these exist for: a 5 GB upload was killed by the web server's worker
timeout after twelve minutes and reached the user as a bare 502, with nothing in
the application log — the worker was killed, not an exception raised. Two things
follow from that, and both are pinned here:

* work whose duration depends on what someone uploads runs as a job, not on the
  request;
* the job's progress is a **row**, because the deployment runs more than one
  worker, so a job submitted to one process is polled from another.
"""

from __future__ import annotations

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

    from contextlib import contextmanager

    from app.services.kb import jobs, service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)

    # `jobs.progress` deliberately opens its own session — it runs from a worker
    # thread that must not share the request's. Point it at this test's database
    # so the behaviour under test is the progress bookkeeping, not PostgreSQL.
    @contextmanager
    def test_session(_instance_id):
        yield instance, db

    monkeypatch.setattr(jobs, "instance_session", test_session)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def test_a_progress_percentage_is_computable_without_special_cases(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=8, stage="queued")
    payload = job.as_dict()
    assert payload["total"] == 8
    assert payload["done"] == 0
    assert payload["percent"] == 0
    assert payload["status"] == "queued"


def test_progress_moves_the_bar_and_names_the_stage(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=4)
    jobs.progress(instance.id, job.id, stage="expanding bundle.zip", done=2, total=4)

    db.expire_all()
    row = jobs.get(db, instance.id, job.id)
    assert row["done"] == 2
    assert row["percent"] == 50
    assert row["stage"] == "expanding bundle.zip"
    # A first progress update is what moves a queued job to running.
    assert row["status"] == "running"


def test_progress_never_exceeds_one_hundred(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=2)
    jobs.progress(instance.id, job.id, done=9, total=2)
    db.expire_all()
    assert jobs.get(db, instance.id, job.id)["percent"] == 100


def test_a_job_with_no_total_reports_no_percentage_rather_than_zero(kb):
    """Zero would draw an empty bar and read as "nothing happened"."""
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=0)
    assert jobs.get(db, instance.id, job.id)["percent"] is None


def test_a_completed_job_with_no_total_reads_as_complete(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=0)
    row = db.get(__import__("app.models.sql.kb", fromlist=["KBJob"]).KBJob, job.id)
    row.status = jobs.COMPLETE
    db.commit()
    assert jobs.get(db, instance.id, job.id)["percent"] == 100


def test_progress_detail_accumulates_rather_than_replacing(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1, detail={"a": 1})
    jobs.progress(instance.id, job.id, detail={"b": 2})
    db.expire_all()
    detail = jobs.get(db, instance.id, job.id)["detail"]
    assert detail == {"a": 1, "b": 2}


def test_a_dispatch_note_does_not_mark_a_queued_job_running(kb):
    """Regression: submitting a Celery job marked it running while it still sat
    in the broker. A serial queue then looked like N concurrent runs, and the
    observe stuck-job check accused a job that was merely waiting its turn."""
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_DOCUMENT, total=0)
    jobs._note_dispatch(instance.id, job.id, "celery", queue="kb-model", task_id="kbjob-x")

    db.expire_all()
    row = jobs.get(db, instance.id, job.id)
    assert row["status"] == "queued"
    assert row["started_at"] is None
    assert row["detail"]["dispatched_to"] == "celery"
    assert row["detail"]["queue"] == "kb-model"


def test_progress_on_a_missing_job_is_ignored_not_raised():
    """Progress must never fail the work it is reporting on."""
    from app.services.kb import jobs

    jobs.progress("kbi_does_not_exist", "kbj_missing", stage="x", done=1, total=2)


def test_one_instances_job_is_not_visible_to_another(kb):
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    with pytest.raises(KeyError):
        jobs.get(db, "other-instance", job.id)


def test_interrupting_stale_jobs_marks_them_failed_with_a_reason(kb):
    """A killed worker leaves a row saying "running" forever; a UI that polls it
    spins on work nobody is doing."""
    db, instance = kb
    from app.services.kb import jobs

    running = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=3)
    queued = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    finished = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    row = db.get(__import__("app.models.sql.kb", fromlist=["KBJob"]).KBJob, running.id)
    row.status = jobs.RUNNING
    done_row = db.get(__import__("app.models.sql.kb", fromlist=["KBJob"]).KBJob, finished.id)
    done_row.status = jobs.COMPLETE
    db.commit()

    count = jobs.interrupt_stale(instance.id, db)
    assert count == 2

    db.expire_all()
    assert jobs.get(db, instance.id, running.id)["status"] == "failed"
    assert "Interrupted" in jobs.get(db, instance.id, running.id)["error"]
    assert jobs.get(db, instance.id, queued.id)["status"] == "failed"
    # A finished job is left alone.
    assert jobs.get(db, instance.id, finished.id)["status"] == "complete"


def test_a_celery_owned_job_is_not_declared_dead_at_startup(kb):
    """The web process does not own a Celery job.

    A queued Celery message is still in Redis and a running task lives in another
    container. Failing the row here made ``jobs._run`` treat the worker's
    redelivery as already handled, so a curator's upload could vanish while the
    row claimed it had been interrupted.
    """
    from datetime import datetime, timezone

    from app.models.sql.kb import KBJob
    from app.services.kb import jobs

    db, instance = kb
    queued = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    running = jobs.create(db, instance.id, kind=jobs.KIND_PIPELINE, total=3)
    for job_id, status in ((queued.id, jobs.QUEUED), (running.id, jobs.RUNNING)):
        row = db.get(KBJob, job_id)
        row.status = status
        row.detail = {"dispatched_to": "celery"}
        row.started_at = datetime.now(timezone.utc)
    db.commit()

    assert jobs.interrupt_stale(instance.id, db) == 0

    db.expire_all()
    assert jobs.get(db, instance.id, queued.id)["status"] == "queued"
    assert jobs.get(db, instance.id, running.id)["status"] == "running"


def test_a_celery_row_past_the_visibility_window_is_reclaimed(kb):
    """The age bound is the backstop for a message the broker lost.

    Celery redelivers an unacked message after its visibility timeout (12 hours
    in ``celery_app``). Past that window nothing will deliver the row again, so
    leaving it ``queued`` would make the UI poll a job nobody runs.
    """
    from datetime import datetime, timedelta, timezone

    from app.models.sql.kb import KBJob
    from app.services.kb import jobs

    db, instance = kb
    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    row = db.get(KBJob, job.id)
    row.detail = {"dispatched_to": "celery"}
    row.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.commit()

    assert jobs.interrupt_stale(instance.id, db) == 1

    db.expire_all()
    assert jobs.get(db, instance.id, job.id)["status"] == "failed"


def test_a_wrapped_failure_reports_its_cause_not_the_wrapper():
    """A poisoned session used to hide the real defect behind a rollback error.

    The recorded rows said ``PendingRollbackError`` and the foreign-key violation
    that caused it was cut off by the column limit, so the operator was told how
    the failure was wrapped instead of why it happened.
    """
    from app.services.kb.jobs import _failure_message

    original = ValueError("(psycopg2.errors.ForeignKeyViolation) Key (page_id)=(kbp_x) is not present")
    wrapper = RuntimeError(
        "This Session's transaction has been rolled back due to a previous "
        f"exception during flush. Original exception was: {original}"
    )

    message = _failure_message(wrapper)

    assert "ForeignKeyViolation" in message
    assert "original cause" in message


def test_recent_jobs_are_newest_first(kb):
    db, instance = kb
    from app.services.kb import jobs

    for _ in range(3):
        jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    listed = jobs.recent(db, instance.id)
    assert len(listed) == 3
    assert listed[0]["created_at"] >= listed[-1]["created_at"]


def test_progress_reported_from_another_session_survives_completion(kb):
    """Regression: the worker's session held the job object it loaded at start, so
    the final write reset `total`/`done` to the creation values. A finished
    120-document import reported "1 of 120"."""
    db, instance = kb
    from app.services.kb import jobs

    job = jobs.create(db, instance.id, kind=jobs.KIND_UPLOAD, total=1)
    # What `import_uploads` does as it learns the real work count.
    jobs.progress(instance.id, job.id, stage="12 documents to import", done=0, total=12)
    jobs.progress(instance.id, job.id, stage="reading x", done=12, total=12)

    # The worker's completion path, which must not clobber what progress wrote.
    row = db.get(__import__("app.models.sql.kb", fromlist=["KBJob"]).KBJob, job.id)
    db.refresh(row)
    row.status = jobs.COMPLETE
    if row.total:
        row.done = row.total
    row.stage = "finished"
    db.commit()

    db.expire_all()
    finished = jobs.get(db, instance.id, job.id)
    assert finished["total"] == 12
    assert finished["done"] == 12
    assert finished["percent"] == 100


# ----------------------------------------------------------------------
# Upload limits
# ----------------------------------------------------------------------
def test_a_zip_larger_than_the_document_limit_is_still_an_acceptable_upload():
    """Regression: one limit served two purposes, and that made the stated use
    case impossible. A zip is a single uploaded file, so a 2 GB per-file limit
    refused a 5 GB archive however generous the total was."""
    from app.services.kb import uploads

    limits = uploads.limits()
    assert limits["max_file_bytes"] > limits["max_member_bytes"]
    assert limits["max_file_bytes"] >= 5 * 1024 ** 3, "a 5 GB zip must be acceptable"
    assert limits["max_member_bytes"] >= 1024 ** 3
    assert limits["max_file_bytes"] <= limits["max_total_bytes"]


def test_the_declared_limits_are_large_enough_for_a_real_bundle():
    """The stated use case is "a large collection of documents"; 400 MB total with
    60 MB per file was not that, and a 5 GB archive would have been refused after
    twelve minutes of uploading."""
    from app.services.kb import uploads

    limits = uploads.limits()
    assert limits["max_total_bytes"] >= 4 * 1024 ** 3
    assert limits["max_file_bytes"] >= 1024 ** 3
    assert limits["max_members"] >= 1000
    assert set(limits) == {
        "max_file_bytes",
        "max_member_bytes",
        "max_total_bytes",
        "max_members",
        "max_request_bytes",
    }
