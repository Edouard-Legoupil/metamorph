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
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import KBJob
from app.services.kb.session import instance_session

log = logging.getLogger(__name__)

KIND_UPLOAD = "upload"
KIND_PIPELINE = "pipeline"

QUEUED = "queued"
RUNNING = "running"
COMPLETE = "complete"
FAILED = "failed"

# Two at once: a pipeline run is database- and model-heavy, and an upload import
# saturates a core. More would make one person's long job slow another's.
WORKERS = int(os.getenv("KB_JOB_WORKERS", "2"))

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
) -> None:
    """Update the visible state of a job. Best-effort: progress must not fail work.

    A database hiccup while reporting progress should never abort the operation it
    is reporting on, so this swallows and logs rather than raising into the job.

    ``instance_id`` is passed rather than looked up: every knowledge base is its
    own database, so finding a job requires knowing which one to open — and the
    caller is the job itself, which always knows.
    """
    try:
        with instance_session(instance_id) as (_local, db):
            job = db.get(KBJob, job_id)
            if job is None:
                return
            if stage is not None:
                job.stage = stage[:120]
            if done is not None:
                job.done = max(0, int(done))
            if total is not None:
                job.total = max(0, int(total))
            if detail is not None:
                job.detail = {**(job.detail or {}), **detail}
            if job.status == QUEUED:
                job.status = RUNNING
                job.started_at = job.started_at or _now()
            db.commit()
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


def submit(
    instance_id: str,
    job_id: str,
    work: Callable[[Session, str], Dict[str, Any]],
) -> None:
    """Run ``work(db, job_id)`` in the background, marking the job either way.

    The worker opens its own session: the request's session is closed when the
    response is sent, and using it from another thread after that is the classic
    "idle in transaction" leak this codebase already fixed once in the scheduler.
    """
    _executor().submit(_run, instance_id, job_id, work)


def _run(instance_id: str, job_id: str, work: Callable[[Session, str], Dict[str, Any]]) -> None:
    try:
        with instance_session(instance_id) as (_local, db):
            job = db.get(KBJob, job_id)
            if job is None:
                return
            job.status = RUNNING
            job.started_at = job.started_at or _now()
            db.commit()

            result = work(db, job_id)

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
    except Exception as exc:  # noqa: BLE001 - the failure is the job's outcome
        log.exception("job %s failed", job_id)
        try:
            with instance_session(instance_id) as (_local, db):
                job = db.get(KBJob, job_id)
                if job is not None:
                    job.status = FAILED
                    # The message a person sees; the traceback is in the log.
                    job.error = f"{type(exc).__name__}: {exc}"[:500]
                    job.finished_at = _now()
                    db.commit()
        except Exception:  # noqa: BLE001
            log.exception("job %s: could not record failure", job_id)


def interrupt_stale(instance_id: str, db: Session) -> int:
    """Mark jobs left ``running`` by a dead process as interrupted.

    A killed worker leaves a row that says "running" forever, and a UI that polls
    it spins on a job nobody is doing. Called at startup.
    """
    rows = (
        db.query(KBJob)
        .filter(KBJob.instance_id == instance_id, KBJob.status.in_((QUEUED, RUNNING)))
        .all()
    )
    for row in rows:
        row.status = FAILED
        row.error = "Interrupted: the process running this job stopped."
        row.stage = "interrupted"
        row.finished_at = _now()
    if rows:
        db.commit()
    return len(rows)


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
