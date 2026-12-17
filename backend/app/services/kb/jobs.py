"""Long operations as tracked jobs, with progress a person can watch.

Two things here are forced by how the deployment actually runs, and both were
learned the hard way:

**Work must leave the request thread.** A 5 GB upload was killed by the web
server's worker timeout after twelve minutes and surfaced as an opaque 502, with
nothing in the application log — the worker was killed, not an error raised. Any
operation whose duration depends on the size of what someone uploads or on how
many documents a corpus holds cannot be a synchronous request.

**Progress must be persisted, not held in memory.** The application runs more
than one worker process, so a job submitted to worker A is polled from worker B;
an in-process dict would return "not found" half the time. A row is also the only
thing that survives a restart — and a restart is exactly when someone most needs
to know what happened.

So a job is a row, and the row is the progress record. `total` and `done` are
always both present so a UI can draw a bar without special cases; `stage` is the
sentence a person reads.

Two backends, one contract
--------------------------
The **row** is the source of truth either way; a backend only decides *where the
work runs*. That is deliberate: the UI polls `GET /jobs/{id}`, and moving progress
into a broker's result backend would make the queue's availability a dependency
of the read path.

* ``thread`` (default) — a ``ThreadPoolExecutor`` in the web process. Fine for a
  single worker; a job submitted to worker A cannot be picked up by worker B, and
  the concurrency limit is per process rather than per deployment.
* ``celery`` — Redis as broker, one or more worker containers. Submissions cross
  the process boundary, queues carry their own concurrency, and the model server
  gets a lane of its own (``kb-model``, concurrency 1) so a batch of card jobs
  cannot OOM it. See ``services/kb/job_tasks.py``.

If the broker is unreachable, submission falls back to the thread executor and
records why on the job. A queue that is down must not mean a job that is lost.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.core import runtime_settings
from app.models.sql.kb import KBJob
from app.services.kb.session import instance_session

log = logging.getLogger(__name__)

KIND_UPLOAD = "upload"
KIND_PIPELINE = "pipeline"
KIND_DOCUMENT = "document"

QUEUED = "queued"
RUNNING = "running"
COMPLETE = "complete"
FAILED = "failed"
CANCELLED = "cancelled"


class JobCancelled(Exception):
    """Raised inside a running job when its row has been cancelled.

    Python threads cannot be killed safely, so cancellation is cooperative: the
    job checks its row at each progress report (and when it starts) and unwinds
    when the row says ``cancelled``. Work already committed stays committed; the
    job's current step is rolled back.
    """

    def __init__(self, job_id: str = ""):
        self.job_id = job_id
        super().__init__(f"job {job_id} cancelled" if job_id else "job cancelled")

# A Celery job belongs to the broker, not to the web process. A queued message is
# still in Redis and a running task lives in another container, so marking either
# one interrupted here makes ``_run`` skip it when the worker picks it up — the
# row already says ``failed`` — and the work is lost while the row claims it was
# killed. Celery recovers a dead worker itself (unacked messages are redelivered
# after the visibility timeout), so this only reclaims a Celery row once the
# broker has had ample time to do so and nothing will deliver it again.
CELERY_STALE_AFTER = timedelta(hours=12)

# Two at once: a pipeline run is database- and model-heavy, and an upload import
# saturates a core. More would make one person's long job slow another's.
WORKERS = int(os.getenv("KB_JOB_WORKERS", "2"))


def _refresh_settings() -> None:
    global WORKERS
    WORKERS = runtime_settings.get_int("KB_JOB_WORKERS", 2)


runtime_settings.register(_refresh_settings)

_EXECUTOR: Optional[ThreadPoolExecutor] = None
_LOCK = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=WORKERS, thread_name_prefix="kb-job"
            )
        return _EXECUTOR


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(
    db: Session,
    instance_id: str,
    *,
    kind: str,
    total: int = 0,
    stage: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    actor: str = "system",
) -> KBJob:
    job = KBJob(
        instance_id=instance_id,
        kind=kind,
        status=QUEUED,
        stage=stage,
        total=max(0, int(total)),
        done=0,
        detail=detail or {},
        created_by=actor,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def progress(
    instance_id: str,
    job_id: str,
    *,
    stage: Optional[str] = None,
    done: Optional[int] = None,
    total: Optional[int] = None,
    detail: Optional[Dict[str, Any]] = None,
    mark_running: bool = True,
) -> None:
    """Update the visible state of a job. Best-effort: progress must not fail work.

    A database hiccup while reporting progress should never abort the operation it
    is reporting on, so this swallows and logs rather than raising into the job.

    ``instance_id`` is passed rather than looked up: every knowledge base is its
    own database, so finding a job requires knowing which one to open — and the
    caller is the job itself, which always knows.

    ``mark_running=False`` records a detail without moving the row out of
    ``queued``. Dispatch notes use it: a Celery job that is still sitting in the
    broker has not started, and marking it ``running`` at submit made a serial
    queue look like six concurrent runs — and made ``observe``'s stuck-job check
    accuse a job that was merely waiting its turn.
    """
    try:
        with instance_session(instance_id) as (_local, db):
            job = db.get(KBJob, job_id)
            if job is None:
                return
            # Cooperative cancellation: a cancelled row is terminal, and the next
            # progress call is the checkpoint where the work unwinds.
            if job.status == CANCELLED:
                raise JobCancelled(job_id)
            if job.status in (COMPLETE, FAILED):
                return
            if stage is not None:
                job.stage = stage[:120]
            if done is not None:
                job.done = max(0, int(done))
            if total is not None:
                job.total = max(0, int(total))
            if detail is not None:
                job.detail = {**(job.detail or {}), **detail}
            if mark_running and job.status == QUEUED:
                job.status = RUNNING
                job.started_at = job.started_at or _now()
            db.commit()
    except JobCancelled:
        # Cancellation is the one progress outcome that must reach the work.
        raise
    except Exception as exc:  # noqa: BLE001 - progress is not the work
        log.warning("job %s: progress update failed: %s", job_id, exc)


def get(db: Session, instance_id: str, job_id: str) -> Dict[str, Any]:
    job = db.get(KBJob, job_id)
    if job is None or job.instance_id != instance_id:
        raise KeyError("Job not found")
    return job.as_dict()


def recent(db: Session, instance_id: str, *, limit: int = 20) -> list:
    rows = (
        db.query(KBJob)
        .filter(KBJob.instance_id == instance_id)
        .order_by(KBJob.created_at.desc())
        .limit(limit)
        .all()
    )
    return [row.as_dict() for row in rows]


def may_cancel(
    created_by: Optional[str],
    *,
    role: Optional[str],
    label: str,
    email: Optional[str] = None,
    is_service: bool = False,
) -> bool:
    """Whether this caller may kill a job started by ``created_by``.

    The author of the job may kill it. A deployment or instance administrator
    (and the service principal) may kill any job. A viewer may kill nothing.
    """
    from app.core import authz

    if is_service or authz.rank(role) >= authz.rank("admin"):
        return True
    if not authz.can(role or "", authz.JOB_CANCEL):
        return False
    candidates = {label}
    if email:
        candidates.update({email, f"user:{email}"})
    return str(created_by or "") in candidates


def cancel(
    db: Session,
    instance_id: str,
    job_id: str,
    *,
    actor: str = "system",
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Kill a queued or running job.

    The row is marked ``cancelled`` immediately, so every poll and every worker
    sees it at once. The running task then unwinds at its next progress
    checkpoint (``JobCancelled``) and a Celery task that has not started is
    revoked. Work already committed stays; the step in flight rolls back.
    """
    job = db.get(KBJob, job_id)
    if job is None or job.instance_id != instance_id:
        raise KeyError("Job not found")
    if job.status not in (QUEUED, RUNNING):
        raise ValueError(
            f"Job is {job.status}; only queued or running jobs can be cancelled"
        )
    previous = job.status
    now = _now()
    detail = {**(job.detail or {}), "cancelled_by": actor, "cancelled_at": now.isoformat()}
    if reason:
        detail["cancellation_reason"] = reason
    job.status = CANCELLED
    job.stage = "cancelled"
    job.finished_at = now
    job.error = f"Cancelled by {actor}" + (f": {reason}" if reason else "")
    job.detail = detail
    try:
        from app.services.kb import service as service_module

        service_module._audit(
            db,
            instance_id,
            "job_cancelled",
            actor=actor,
            target_type="job",
            target_id=job_id,
            detail={
                "kind": job.kind,
                "previous_status": previous,
                "reason": reason,
            },
        )
    except Exception as exc:  # noqa: BLE001 - the cancellation itself stands
        log.warning("job %s: could not audit cancellation: %s", job_id, exc)
    result = job.as_dict()
    db.commit()
    _revoke_celery(job_id, detail)
    return result


def _revoke_celery(job_id: str, detail: Dict[str, Any]) -> None:
    """Best-effort broker revoke for a Celery-owned job.

    A queued message is revoked so a worker discards it; a running task is
    stopped cooperatively at its next progress checkpoint (the deployment uses
    the threads pool, which cannot be terminated by signal). The row is already
    cancelled, so a worker that does pick the task up skips it.
    """
    if (detail or {}).get("dispatched_to") != "celery":
        return
    task_id = (detail or {}).get("celery_task_id") or job_id
    try:
        from app.worker.celery_app import celery_app

        celery_app.control.revoke(task_id, terminate=False)
    except Exception as exc:  # noqa: BLE001 - the row is the source of truth
        log.warning("job %s: could not revoke celery task %s: %s", job_id, task_id, exc)


def backend() -> str:
    """Which executor a submission should use: ``thread`` or ``celery``."""
    chosen = (os.getenv("KB_JOB_BACKEND") or "thread").strip().lower()
    return chosen if chosen in {"thread", "celery"} else "thread"


def submit(
    instance_id: str,
    job_id: str,
    task: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    queue: Optional[str] = None,
) -> Dict[str, Any]:
    """Queue a named task, marking the job either way.

    ``task`` names an entry in ``services/kb/job_tasks.py``; ``params`` is
    JSON-serialisable data, so the work can cross a process boundary. A closure
    cannot, which is why the closure-based signature this replaced could only
    ever run in the requesting process.

    Returns how it was dispatched, so the caller can record it — and so a test
    can assert the fallback happened instead of inferring it.
    """
    from app.services.kb import job_tasks

    if not job_tasks.known(task):
        raise ValueError(f"unknown job task {task!r}")
    queue = queue or job_tasks.queue_for(task)
    params = params or {}

    if backend() == "celery":
        try:
            from app.worker.celery_app import celery_app

            # apply_async, not delay: the queue is part of the routing decision
            # (model work is serial), so it is chosen here rather than left to a
            # default that a future task might fall into by accident.
            task_id = f"kbjob-{job_id}"
            celery_app.send_task(
                "kb.run_job",
                args=[instance_id, job_id, task, params],
                queue=queue,
                task_id=task_id,
            )
            _note_dispatch(instance_id, job_id, "celery", queue=queue, task_id=task_id)
            return {"backend": "celery", "queue": queue}
        except Exception as exc:  # broker down, celery not importable
            log.warning(
                "job %s: queue unavailable (%s: %s); running in-process",
                job_id,
                type(exc).__name__,
                exc,
            )
            _note_dispatch(
                instance_id, job_id, "thread", reason=f"queue unavailable: {type(exc).__name__}"
            )
            _executor().submit(_run, instance_id, job_id, task, params)
            return {"backend": "thread", "queue": queue, "fallback": True}

    _note_dispatch(instance_id, job_id, "thread")
    _executor().submit(_run, instance_id, job_id, task, params)
    return {"backend": "thread", "queue": queue}


def _note_dispatch(
    instance_id: str,
    job_id: str,
    how: str,
    *,
    queue: Optional[str] = None,
    reason: Optional[str] = None,
    task_id: Optional[str] = None,
) -> None:
    """Record where a job was sent, on the job row.

    Best-effort like every progress write: failing to note the dispatch must not
    fail the dispatch.
    """
    detail: Dict[str, Any] = {"dispatched_to": how}
    if queue:
        detail["queue"] = queue
    if reason:
        detail["dispatch_note"] = reason
    if task_id:
        detail["celery_task_id"] = task_id
    try:
        progress(instance_id, job_id, detail=detail, mark_running=False)
    except JobCancelled:
        # Cancelled between creation and dispatch: the worker will skip the row.
        log.info("job %s cancelled before dispatch was recorded", job_id)


def run_registered(instance_id: str, job_id: str, task: str, params: Dict[str, Any]) -> None:
    """Run one named task and record the outcome. The Celery worker's entry point.

    Identical to the in-process path on purpose: one implementation of "what
    happens to a job row", whichever process is doing the work.
    """
    _run(instance_id, job_id, task, params)


def _failure_message(exc: BaseException) -> str:
    """The line a person should read, not the wrapper that surfaced last.

    A failed flush leaves the SQLAlchemy session rollback-only, and the next
    write raises ``PendingRollbackError``, whose text buries the original cause
    in the middle of a long sentence. Truncating that to the column's limit
    reported a rollback error for what was really a foreign-key violation: the
    operator was told how the failure was wrapped, not why it happened.
    """
    marker = "Original exception was:"
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current)
        if marker in message:
            cause = message.split(marker, 1)[1].strip()
            if cause:
                return f"{type(current).__name__} (original cause): {cause}"[:500]
        current = current.__cause__ or current.__context__
    return f"{type(exc).__name__}: {exc}"[:500]


def _run(
    instance_id: str,
    job_id: str,
    task: str,
    params: Dict[str, Any],
) -> None:
    from app.core import runtime_settings
    from app.services.kb import job_tasks

    runtime_settings.refresh(force=True)
    try:
        with instance_session(instance_id) as (_local, db):
            job = db.get(KBJob, job_id)
            if job is None:
                return
            # Idempotency. A queue delivers at least once, so the same job can
            # arrive twice — a retry, a redelivery after a worker restart. Running
            # it again would duplicate an import or rewrite a card under a
            # curator, so a job that already finished is left alone.
            if job.status in (COMPLETE, FAILED, CANCELLED):
                log.info("job %s already %s; skipping", job_id, job.status)
                return
            job.status = RUNNING
            job.started_at = job.started_at or _now()
            db.commit()

            result = job_tasks.run_task(db, instance_id, job_id, task, params)

            job = db.get(KBJob, job_id)
            if job is not None:
                # Refresh first. `work` reports progress from its own session, so
                # this one still holds the object it loaded at start — total=1,
                # done=0 — and writing over it erased every update the job made.
                # That is how a finished 120-document import reported "1 of 120".
                db.refresh(job)
                job.status = COMPLETE
                if job.total:
                    job.done = job.total
                job.stage = "finished"
                job.detail = {**(job.detail or {}), **(result or {})}
                job.finished_at = _now()
                db.commit()
    except JobCancelled:
        # The row already says cancelled (cancel() wrote it); make sure a race
        # that raised before that write still records the terminal state.
        log.info("job %s stopped: cancelled", job_id)
        try:
            with instance_session(instance_id) as (_local, db):
                job = db.get(KBJob, job_id)
                if job is not None and job.status != CANCELLED:
                    job.status = CANCELLED
                    job.stage = "cancelled"
                    job.finished_at = _now()
                    db.commit()
        except Exception:  # noqa: BLE001
            log.exception("job %s: could not record cancellation", job_id)
    except Exception as exc:  # noqa: BLE001 - the failure is the job's outcome
        log.exception("job %s failed", job_id)
        try:
            with instance_session(instance_id) as (_local, db):
                job = db.get(KBJob, job_id)
                if job is not None:
                    job.status = FAILED
                    # The message a person sees; the traceback is in the log.
                    job.error = _failure_message(exc)
                    job.finished_at = _now()
                    db.commit()
        except Exception:  # noqa: BLE001
            log.exception("job %s: could not record failure", job_id)


def interrupt_stale(
    instance_id: str,
    db: Session,
    *,
    celery_stale_after: timedelta = CELERY_STALE_AFTER,
) -> int:
    """Mark jobs left ``running`` by a dead process as interrupted.

    Only jobs this process actually ran. A Celery job is owned by the broker: a
    queued message is still in Redis and a running task is in another container,
    so failing the row here would make the worker treat its redelivery as
    already handled and drop real work. The age bound reclaims a Celery row only
    after the broker's visibility timeout has passed several times over, at
    which point no redelivery is still coming. A killed worker leaves a row that
    says "running" forever, and a UI that polls it spins on a job nobody is
    doing; that is what this exists to prevent.
    """
    rows = (
        db.query(KBJob)
        .filter(KBJob.instance_id == instance_id, KBJob.status.in_((QUEUED, RUNNING)))
        .all()
    )
    now = _now()
    interrupted = 0
    for row in rows:
        if (row.detail or {}).get("dispatched_to") == "celery":
            reference = row.started_at or row.created_at
            if reference is not None:
                if reference.tzinfo is None:  # SQLite returns naive datetimes
                    reference = reference.replace(tzinfo=timezone.utc)
                if now - reference < celery_stale_after:
                    continue
        row.status = FAILED
        row.error = "Interrupted: the process running this job stopped."
        row.stage = "interrupted"
        row.finished_at = now
        interrupted += 1
    if interrupted:
        db.commit()
    return interrupted


# ----------------------------------------------------------------------
# Upload staging
# ----------------------------------------------------------------------
def staging_dir(instance_id: str, job_id: str) -> str:
    """Where an upload's bytes wait between the request and the job.

    A temp directory, not memory: a 5 GB archive read into a bytes object is 5 GB
    of resident memory, and expanding it in place doubles that. Files are removed
    when the job finishes, whether it succeeded or not.
    """
    base = os.getenv("KB_UPLOAD_STAGING_DIR") or "/tmp/metamorph-uploads"
    path = os.path.join(base, instance_id, job_id)
    os.makedirs(path, exist_ok=True)
    return path


def clear_staging(instance_id: str, job_id: str) -> None:
    base = os.getenv("KB_UPLOAD_STAGING_DIR") or "/tmp/metamorph-uploads"
    shutil.rmtree(os.path.join(base, instance_id, job_id), ignore_errors=True)
