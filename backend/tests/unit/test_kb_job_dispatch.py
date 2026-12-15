"""Job dispatch: named tasks, queue routing, and the fallback.

Why these exist
---------------
Moving execution behind a queue is only safe if three things hold, and each one
is a way to lose a curator's work if it does not:

* a job's work is addressed by name, so it can cross a process boundary — a
  closure cannot;
* model work is routed to a serial queue, because concurrency is what killed the
  model server;
* a queue that is down degrades to the in-process executor instead of dropping
  the job;
* redelivery is safe, because a queue delivers at least once and re-running an
  import or a card regeneration would duplicate real work.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


# ----------------------------------------------------------------------
# Routing
# ----------------------------------------------------------------------
def test_every_task_names_a_queue():
    from app.services.kb import job_tasks

    for task in (
        job_tasks.TASK_UPLOAD_IMPORT,
        job_tasks.TASK_RUN_PIPELINE,
        job_tasks.TASK_REGENERATE_PAGE,
        job_tasks.TASK_REFRESH_STALE_CARDS,
        job_tasks.TASK_REGENERATE_ALL_CARDS,
        job_tasks.TASK_DOCUMENT_PROCESS,
    ):
        assert job_tasks.queue_for(task) in {
            job_tasks.QUEUE_MODEL,
            job_tasks.QUEUE_IO,
        }


def test_model_work_is_on_the_model_queue_and_upload_is_not():
    """The split is the load management, so it is pinned.

    Six concurrent model requests OOM-killed vLLM on this host. Everything that
    calls the model server must share one serial lane; upload parsing must not be
    stuck behind it.
    """
    from app.services.kb import job_tasks

    for task in (
        job_tasks.TASK_RUN_PIPELINE,
        job_tasks.TASK_REGENERATE_PAGE,
        job_tasks.TASK_REFRESH_STALE_CARDS,
        job_tasks.TASK_REGENERATE_ALL_CARDS,
        job_tasks.TASK_DOCUMENT_PROCESS,
    ):
        assert job_tasks.queue_for(task) == job_tasks.QUEUE_MODEL, task
    assert job_tasks.queue_for(job_tasks.TASK_UPLOAD_IMPORT) == job_tasks.QUEUE_IO


def test_an_unknown_task_is_refused_rather_than_queued():
    from app.services.kb import jobs

    with pytest.raises(ValueError, match="unknown job task"):
        jobs.submit("kbi_x", "kbj_x", "does_not_exist")


# ----------------------------------------------------------------------
# Dispatch
# ----------------------------------------------------------------------
def test_the_thread_backend_runs_the_named_task(monkeypatch):
    from app.services.kb import jobs

    submitted = []

    class Executor:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    monkeypatch.setenv("KB_JOB_BACKEND", "thread")
    monkeypatch.setattr(jobs, "_EXECUTOR", Executor())
    monkeypatch.setattr(jobs, "progress", lambda *a, **k: None)

    result = jobs.submit("kbi_1", "kbj_1", "run_pipeline", {"actor": "me"})

    assert result["backend"] == "thread"
    assert len(submitted) == 1
    _fn, args = submitted[0]
    # Named task and data, not a closure: that is what makes it portable.
    assert args == ("kbi_1", "kbj_1", "run_pipeline", {"actor": "me"})


def test_an_unreachable_queue_falls_back_to_the_thread_executor(monkeypatch):
    """A queue that is down must not mean a job that is lost."""
    from app.services.kb import jobs

    submitted = []

    class Executor:
        def submit(self, fn, *args):
            submitted.append(args)

    monkeypatch.setenv("KB_JOB_BACKEND", "celery")
    monkeypatch.setattr(jobs, "_EXECUTOR", Executor())
    notes = []
    monkeypatch.setattr(
        jobs, "_note_dispatch", lambda *a, **k: notes.append(k or a)
    )

    # Simulate an unreachable broker explicitly. Relying on "no Redis here" made
    # this test pass on a developer machine and fail wherever Redis was running,
    # which is the worst kind of environment dependence in a fallback test.
    from app.worker import celery_app as celery_module

    class BrokenApp:
        def send_task(self, *args, **kwargs):
            raise ConnectionError("broker unreachable")

    monkeypatch.setattr(celery_module, "celery_app", BrokenApp())

    result = jobs.submit("kbi_1", "kbj_1", "regenerate_page", {"page_id": "p1"})

    assert result["backend"] == "thread"
    assert result.get("fallback") is True
    assert submitted, "the job must still be dispatched in-process"
    assert any(note.get("reason") for note in notes)


def test_the_celery_backend_uses_the_declared_queue(monkeypatch):
    from app.services.kb import jobs
    from app.worker import celery_app as celery_module

    sent = []

    class FakeApp:
        def send_task(self, name, args=None, queue=None, task_id=None, **kwargs):
            sent.append({"name": name, "args": args, "queue": queue, "task_id": task_id})

    monkeypatch.setenv("KB_JOB_BACKEND", "celery")
    monkeypatch.setattr(celery_module, "celery_app", FakeApp())
    monkeypatch.setattr(jobs, "_note_dispatch", lambda *a, **k: None)

    jobs.submit("kbi_1", "kbj_1", "regenerate_all_cards", {"force": False})

    assert sent[0]["name"] == "kb.run_job"
    assert sent[0]["queue"] == "kb-model"
    assert sent[0]["args"][:3] == ["kbi_1", "kbj_1", "regenerate_all_cards"]
    # The task id is recorded so a cancellation can revoke the queued message.
    assert sent[0]["task_id"] == "kbjob-kbj_1"


# ----------------------------------------------------------------------
# Idempotency
# ----------------------------------------------------------------------
@pytest.fixture()
def sqlite_jobs(monkeypatch):
    from app.models.sql.kb import KBBase, KBJob

    engine = create_engine("sqlite+pysqlite:///:memory:")
    KBBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    class Ctx:
        def __enter__(self):
            return (None, db)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("app.services.kb.jobs.instance_session", lambda _i: Ctx())
    try:
        yield db, KBJob
    finally:
        db.close()
        engine.dispose()


def test_a_finished_job_is_not_run_again(sqlite_jobs, monkeypatch):
    """At-least-once delivery means the same job can arrive twice."""
    from app.services.kb import job_tasks, jobs

    db, KBJob = sqlite_jobs
    db.add(
        KBJob(
            id="kbj_done",
            instance_id="kbi_1",
            kind=jobs.KIND_PIPELINE,
            status=jobs.COMPLETE,
            stage="finished",
            done=1,
            total=1,
            detail={},
        )
    )
    db.commit()

    ran = []
    monkeypatch.setattr(
        job_tasks, "run_task", lambda *a, **k: ran.append(1) or {"ok": True}
    )

    jobs._run("kbi_1", "kbj_done", "run_pipeline", {})

    assert ran == [], "a completed job must not run twice"
