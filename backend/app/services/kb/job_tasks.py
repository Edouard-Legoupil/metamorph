"""The work a background job performs, addressed by name.

Why this module exists
----------------------
A job used to be submitted as a closure: ``jobs.submit(instance_id, job_id, work)``
where ``work`` captured the instance id, a page id, an actor and a flag from the
request that created it. That works while the work runs in the same process as
the request, and it cannot work anywhere else: a closure is not serialisable, so
the job cannot cross a process or a machine boundary.

Moving execution to a queue therefore requires the work to be *named* and its
inputs to be *data*. That is what this module provides — a registry from a task
name to a handler, and handlers that take only JSON-serialisable parameters.

The registry is the seam, not the queue: the in-process executor and the Celery
worker both call ``run_task``, so there is one implementation of "what a pipeline
run does" and the two backends cannot drift apart.

Queues
------
A task declares the queue it belongs on, and the queue decides concurrency:

* ``kb-model`` — anything that calls the model server. Serial by configuration,
  because six concurrent requests OOM-killed vLLM on this host (18.7 GB peak)
  and a killed model server turns every card in flight into a facts dump.
* ``kb-io`` — upload import and parsing. CPU and disk, no model, safe to run
  two at once.

That split is the load management: the scarce resource is model capacity, so it
gets its own lane with a concurrency of one.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional

from sqlalchemy.orm import Session

from app.services.kb import jobs, service, uploads

log = logging.getLogger(__name__)

QUEUE_MODEL = "kb-model"
QUEUE_IO = "kb-io"

# Marks the staging directory an upload job reads its files from. Passed through
# params so a worker in another container reads the path the API wrote to; both
# must mount it at the same path or the job cannot see its input.
TASK_UPLOAD_IMPORT = "upload_import"
TASK_RUN_PIPELINE = "run_pipeline"
TASK_REGENERATE_PAGE = "regenerate_page"
TASK_REFRESH_STALE_CARDS = "refresh_stale_cards"
TASK_REGENERATE_ALL_CARDS = "regenerate_all_cards"
TASK_DOCUMENT_PROCESS = "document_process"

ProgressFn = Callable[[str, int, int], None]


def _progress(instance_id: str, job_id: str) -> ProgressFn:
    """A progress reporter bound to one job.

    Opens its own session: the job's reporting must not depend on the session
    the work is using, which may be mid-transaction.
    """

    def report(stage: str, done: int, total: int) -> None:
        jobs.progress(instance_id, job_id, stage=stage, done=done, total=total)

    return report


# ----------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------
def _upload_import(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    instance = db.get(service.KBInstance, instance_id)
    files = [(name, path) for name, path in params.get("files") or []]
    try:
        result = uploads.import_uploads(
            db,
            instance,
            files,
            source_name=params.get("source_name"),
            source_id=params.get("source_id"),
            actor=params.get("actor") or "upload",
            on_progress=on_progress,
        )
    finally:
        # In a ``finally``, not only on success. A failed import used to leave
        # the archive on disk: five gigabytes of a curator's upload sitting in
        # /tmp, once per failed attempt.
        jobs.clear_staging(instance_id, job_id)
    return {
        "imported": result["imported"],
        "duplicates": result["duplicates"],
        # Documents re-converted because their original was never kept. Reported
        # separately from "imported": nothing new entered the registry, but a
        # document changed.
        "upgraded": result.get("upgraded", 0),
        "unreadable": result["unreadable"],
        "problems": result["problems"],
        "site": result["site"],
        "bytes_received": params.get("total_bytes"),
    }


def _run_pipeline(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    instance = db.get(service.KBInstance, instance_id)
    result = service.run_pipeline(
        db, instance, actor=params.get("actor") or "pipeline", on_progress=on_progress
    )
    # run_pipeline returns stage blocks (``ingestion``, ``indexing``,
    # ``suggestions_created``, ``auto_accept``, ``cards_refreshed``); the job row
    # is the only place a caller reads the outcome, so expose the counts under
    # the keys the progress panel expects. Reading result["ingested"] here (a key
    # the service never returned) recorded null/0 after a pipeline that had
    # actually worked.
    ingestion = result.get("ingestion") or {}
    indexing = result.get("indexing") or {}
    auto = result.get("auto_accept") or {}
    suggestions = result.get("suggestions_created")
    return {
        "ingested": ingestion.get("ingested"),
        "ingest_results": ingestion.get("results"),
        "indexed": indexing.get("indexed"),
        "suggestions": len(suggestions) if isinstance(suggestions, list) else int(suggestions or 0),
        "auto_accepted": auto.get("auto_accepted", auto.get("accepted")),
        "cards_refreshed": result.get("cards_refreshed"),
        "cards_needing_review": result.get("cards_needing_review"),
    }


def _regenerate_page(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    instance = db.get(service.KBInstance, instance_id)
    result = service.regenerate_page(
        db,
        instance,
        params["page_id"],
        force=bool(params.get("force")),
        actor=params.get("actor") or "system",
        on_progress=on_progress,
    )
    report = result.get("report") or []
    return {
        "sections": len(report),
        "skipped_manual_edit": len(
            [item for item in report if item.get("status") == "skipped_manual_edit"]
        ),
        "version": (result.get("page") or {}).get("version"),
    }


def _refresh_stale_cards(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    instance = db.get(service.KBInstance, instance_id)
    result = service.refresh_stale_cards(
        db, instance, actor=params.get("actor") or "auto-refresh", on_progress=on_progress
    )
    return {
        "refreshed": result["refreshed"],
        "needs_review": len(result["needs_review"]),
        "deferred": result["deferred"],
    }


def _document_process(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    """Re-ingest or re-extract one document, reporting progress and advice.

    The single-document counterpart of ``run_pipeline``: the progress callback
    reaches every expensive stage (chunking, each embedding, each model-read
    chunk, graph indexing) and the result carries the curation advice shown in
    the progress modal when the job completes.
    """
    instance = db.get(service.KBInstance, instance_id)
    result = service.process_document(
        db,
        instance,
        params["document_id"],
        action=params.get("action") or "ingest",
        params=params.get("params"),
        save_params=bool(params.get("save_params")),
        reindex=bool(params.get("reindex", True)),
        actor=params.get("actor") or "system",
        on_progress=on_progress,
    )
    return result


def _regenerate_all_cards(
    db: Session, instance_id: str, job_id: str, params: Dict[str, Any], on_progress: ProgressFn
) -> Dict[str, Any]:
    instance = db.get(service.KBInstance, instance_id)
    result = service.regenerate_all_cards(
        db,
        instance,
        force=bool(params.get("force")),
        include_approved=bool(params.get("include_approved")),
        actor=params.get("actor") or "system",
        on_progress=on_progress,
    )
    return {
        "cards": result["cards"],
        "regenerated": result["regenerated"],
        "failed": result["failed"],
        "deleted": result["deleted"],
        "skipped_approved": result["skipped_approved"],
        "sections": result["sections"],
    }


_HANDLERS: Dict[str, tuple] = {
    TASK_UPLOAD_IMPORT: (_upload_import, QUEUE_IO),
    TASK_RUN_PIPELINE: (_run_pipeline, QUEUE_MODEL),
    TASK_REGENERATE_PAGE: (_regenerate_page, QUEUE_MODEL),
    TASK_REFRESH_STALE_CARDS: (_refresh_stale_cards, QUEUE_MODEL),
    TASK_REGENERATE_ALL_CARDS: (_regenerate_all_cards, QUEUE_MODEL),
    TASK_DOCUMENT_PROCESS: (_document_process, QUEUE_MODEL),
}


def queue_for(task: str) -> str:
    handler = _HANDLERS.get(task)
    if handler is None:
        raise ValueError(f"unknown job task {task!r}")
    return handler[1]


def known(task: str) -> bool:
    return task in _HANDLERS


def run_task(
    db: Session,
    instance_id: str,
    job_id: str,
    task: str,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute a named task against an already-open session.

    The session is the caller's: the in-process executor opens one per job and
    the Celery worker does the same, so the library never owns a connection it
    would have to know when to close.
    """
    handler = _HANDLERS.get(task)
    if handler is None:
        raise ValueError(f"unknown job task {task!r}")
    return handler[0](db, instance_id, job_id, params or {}, _progress(instance_id, job_id))
