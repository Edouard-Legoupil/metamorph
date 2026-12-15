"""Asynchronous discovery: a run is a job, not a request.

Discovery used to be synchronous, which cannot work for a real site. Measured on
a government portal: 150 pages, 77 PDFs, and a polite pace — minutes of wall
clock. An HTTP request cannot hold that, so the run was truncated at a time
budget and the curator was told to press the button again.

This module makes the run a background job:

* the request creates the run and returns immediately, status ``queued``;
* a worker drains the site in chunks, each bounded by its own time budget, and
  carries the crawl frontier between chunks so the work continues rather than
  restarting;
* the run row is the progress record — chunks completed, documents found, URLs
  remaining — so the UI can show a run that is still going;
* a per-site advisory lock (the same one the scheduler uses) means a manual run
  and a scheduled run of the same site cannot fight each other.

If the process dies mid-run, the row stays ``running`` and the next startup marks
stale runs as ``interrupted`` — a run is not reported as finished because the
worker vanished.
"""

from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from app.core import runtime_settings
from app.models.sql.kb import KBDiscoveryRun
from app.services.kb import provisioning
from app.services.kb.scheduler import site_lock
from app.services.kb.session import control_session, instance_session

log = logging.getLogger(__name__)

# One chunk's time budget. Small enough that progress is visible, large enough to
# do real work.
CHUNK_SECONDS = float(os.getenv("KB_DISCOVERY_CHUNK_SECONDS", "45"))
# Ceiling for one job, so a vast site cannot hold a worker forever. The curator
# can start another run to continue.
MAX_CHUNKS = int(os.getenv("KB_DISCOVERY_MAX_CHUNKS", "40"))
# Two sites at once: enough to feel responsive, few enough to stay polite.
WORKERS = int(os.getenv("KB_DISCOVERY_JOB_WORKERS", "2"))


def _refresh_settings() -> None:
    global CHUNK_SECONDS, MAX_CHUNKS, WORKERS
    CHUNK_SECONDS = runtime_settings.get_float("KB_DISCOVERY_CHUNK_SECONDS", 45.0)
    MAX_CHUNKS = runtime_settings.get_int("KB_DISCOVERY_MAX_CHUNKS", 40)
    WORKERS = runtime_settings.get_int("KB_DISCOVERY_JOB_WORKERS", 2)


runtime_settings.register(_refresh_settings)

_EXECUTOR: Optional[ThreadPoolExecutor] = None
_EXECUTOR_LOCK = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=WORKERS, thread_name_prefix="kb-discovery"
            )
        return _EXECUTOR


def _now() -> datetime:
    return datetime.now(timezone.utc)


def interrupt_stale_runs() -> int:
    """Mark runs left ``running`` by a dead process as interrupted.

    Called at startup. Without it a crashed run keeps a spinner on screen for
    ever, which is worse than an honest failure.
    """
    control = control_session()
    try:
        rows = (
            control.query(provisioning.KBInstance)
            .filter(provisioning.KBInstance.database_name.isnot(None))
            .all()
        )
        instances = [(row.id, row.database_name) for row in rows]
        control.expunge_all()
    finally:
        control.close()

    interrupted = 0
    for instance_id, database_name in instances:
        try:
            with instance_session(instance_id) as (instance, db):
                stale = (
                    db.query(KBDiscoveryRun)
                    .filter(KBDiscoveryRun.status.in_(["queued", "running"]))
                    .all()
                )
                for run in stale:
                    run.status = "interrupted"
                    if run.outcome in (None, "", "ok"):
                        run.outcome = "error"
                    report = dict(run.report or {})
                    report["interrupted"] = (
                        "The process restarted while this run was in progress."
                    )
                    run.report = report
                    interrupted += 1
                if stale:
                    db.commit()
        except Exception as exc:  # one broken instance must not stop the rest
            log.warning("Could not interrupt stale runs for %s: %s", database_name, exc)
    if interrupted:
        log.info("Marked %s interrupted discovery run(s)", interrupted)
    return interrupted


def submit(instance_id: str, site_id: str, *, trigger: str = "manual", actor: str = "system") -> str:
    """Create the run row and hand it to a worker. Returns the run id."""
    run_id = None
    with instance_session(instance_id) as (instance, db):
        run = KBDiscoveryRun(
            instance_id=instance.id,
            site_id=site_id,
            trigger=trigger,
            actor=actor,
            status="queued",
            outcome="partial",
            report={"queued_at": _now().isoformat()},
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id

    _executor().submit(_run_job, instance_id, site_id, run_id)
    return run_id


def cancel(
    db,
    instance_id: str,
    run_id: str,
    *,
    actor: str = "system",
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Cancel a queued or running discovery run.

    The worker checks the row between crawl chunks (each bounded by
    ``KB_DISCOVERY_CHUNK_SECONDS``), so the run stops within one chunk and the
    row stays ``cancelled``. Work already written to the registry stays.
    """
    run = db.get(KBDiscoveryRun, run_id)
    if run is None or run.instance_id != instance_id:
        raise KeyError("Discovery run not found")
    if run.status not in ("queued", "running"):
        raise ValueError(
            f"Discovery run is {run.status}; only queued or running runs can be cancelled"
        )
    previous = run.status
    now = _now()
    report = dict(run.report or {})
    report["cancelled_by"] = actor
    report["cancelled_at"] = now.isoformat()
    if reason:
        report["cancellation_reason"] = reason
    run.status = "cancelled"
    run.report = report
    try:
        from app.services.kb import service as service_module

        service_module._audit(
            db,
            instance_id,
            "discovery_run_cancelled",
            actor=actor,
            target_type="discovery_run",
            target_id=run_id,
            detail={"site_id": run.site_id, "previous_status": previous, "reason": reason},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not audit discovery run cancellation %s: %s", run_id, exc)
    result = run.as_dict()
    db.commit()
    return result


def _run_job(instance_id: str, site_id: str, run_id: str) -> None:
    """Drain a site in chunks, recording progress on the run row."""
    from app.core import runtime_settings
    from app.services.kb import service

    runtime_settings.refresh(force=True)
    control = control_session()
    try:
        row = control.get(provisioning.KBInstance, instance_id)
        database_name = row.database_name if row else None
        control.expunge_all()
    finally:
        control.close()

    if not database_name:
        _finish(instance_id, run_id, status="failed", outcome="error", error="instance has no database")
        return

    with site_lock(database_name, site_id) as acquired:
        if not acquired:
            _finish(
                instance_id,
                run_id,
                status="failed",
                outcome="blocked",
                error="another discovery for this site is already running",
            )
            return

        totals = {"created": 0, "updated": 0, "duplicates": 0, "fetched": 0, "documents": 0}
        resume_state: Optional[Dict[str, Any]] = None
        chunks = 0
        last_report: Dict[str, Any] = {}
        outcome = "empty"
        error: Optional[str] = None

        try:
            for chunks in range(1, MAX_CHUNKS + 1):
                if not _mark(instance_id, run_id, status="running", chunks=chunks - 1):
                    return
                with instance_session(instance_id) as (instance, db):
                    result = service.discover_site(
                        db,
                        instance,
                        site_id,
                        actor="worker",
                        resume_state=resume_state,
                        deadline_seconds=CHUNK_SECONDS,
                        run_id=None,  # progress is written by this module, not the service
                    )
                last_report = result.get("report") or {}
                totals["created"] += result.get("created", 0)
                totals["updated"] += result.get("updated", 0)
                totals["duplicates"] += result.get("duplicates", 0)
                totals["fetched"] += int(last_report.get("fetched") or 0)
                totals["documents"] += int(last_report.get("document_candidates") or 0)

                outcome = result.get("outcome") or "ok"
                remaining = int(last_report.get("remaining") or 0)
                if not _progress(
                    instance_id,
                    run_id,
                    chunks=chunks,
                    totals=totals,
                    remaining=remaining,
                    report=last_report,
                ):
                    return

                if outcome in {"blocked", "error"}:
                    break
                resume_state = last_report.get("resume_state")
                if not resume_state or not remaining:
                    break

            if resume_state and (last_report.get("remaining") or 0) > 0:
                # Ran out of chunks with work left. Honest about it rather than
                # reporting a finished run.
                outcome = "partial"
                error = f"stopped after {MAX_CHUNKS} chunks; {last_report.get('remaining')} URL(s) remain"

            _finish(
                instance_id,
                run_id,
                status="completed",
                outcome=outcome,
                totals=totals,
                report=last_report,
                error=error,
            )
        except Exception as exc:
            log.exception("Discovery job failed for %s", site_id)
            _finish(
                instance_id,
                run_id,
                status="failed",
                outcome="error",
                totals=totals,
                report=last_report,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )


# ----------------------------------------------------------------------
# Run-row writes (each in its own short session: the worker holds no state)
# ----------------------------------------------------------------------
def _with_run(instance_id: str, run_id: str, mutate):
    try:
        with instance_session(instance_id) as (_instance, db):
            run = db.get(KBDiscoveryRun, run_id)
            if run is None:
                return None
            result = mutate(run)
            db.commit()
            return result
    except Exception as exc:
        log.warning("Could not update discovery run %s: %s", run_id, exc)
        return None


def _mark(instance_id: str, run_id: str, *, status: str, chunks: int) -> bool:
    state = {"continue": True}

    def mutate(run: KBDiscoveryRun) -> None:
        if run.status == "cancelled":
            state["continue"] = False
            return
        run.status = status
        run.chunks = chunks

    _with_run(instance_id, run_id, mutate)
    return state["continue"]


def _progress(
    instance_id: str,
    run_id: str,
    *,
    chunks: int,
    totals: Dict[str, int],
    remaining: int,
    report: Dict[str, Any],
) -> bool:
    state = {"continue": True}

    def mutate(run: KBDiscoveryRun) -> None:
        if run.status == "cancelled":
            state["continue"] = False
            return
        run.status = "running"
        run.chunks = chunks
        run.remaining = remaining
        run.created = totals["created"]
        run.updated = totals["updated"]
        run.duplicates = totals["duplicates"]
        run.fetched = totals["fetched"]
        run.discovered = totals["fetched"] + remaining
        run.report = {**report, "chunks": chunks, "totals": totals}

    _with_run(instance_id, run_id, mutate)
    return state["continue"]


def _finish(
    instance_id: str,
    run_id: str,
    *,
    status: str,
    outcome: str,
    totals: Optional[Dict[str, int]] = None,
    report: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> None:
    totals = totals or {}

    def mutate(run: KBDiscoveryRun) -> None:
        if run.status == "cancelled":
            return
        run.status = status
        run.outcome = outcome
        run.created = totals.get("created", run.created or 0)
        run.updated = totals.get("updated", run.updated or 0)
        run.duplicates = totals.get("duplicates", run.duplicates or 0)
        run.fetched = totals.get("fetched", run.fetched or 0)
        if report is not None:
            merged = {**report, "totals": totals}
            if error:
                merged["job_error"] = error
            run.report = merged
        elif error:
            run.report = {**(run.report or {}), "job_error": error}

    _with_run(instance_id, run_id, mutate)


def prune_old_runs(days: int = 30) -> int:
    """Delete finished runs older than ``days``."""
    cutoff = _now() - timedelta(days=days)
    control = control_session()
    try:
        rows = (
            control.query(provisioning.KBInstance)
            .filter(provisioning.KBInstance.database_name.isnot(None))
            .all()
        )
        instances = [row.id for row in rows]
        control.expunge_all()
    finally:
        control.close()

    removed = 0
    for instance_id in instances:
        try:
            with instance_session(instance_id) as (_instance, db):
                deleted = (
                    db.query(KBDiscoveryRun)
                    .filter(
                        KBDiscoveryRun.started_at < cutoff,
                        KBDiscoveryRun.status.in_(["completed", "failed", "interrupted", "cancelled"]),
                    )
                    .delete(synchronize_session=False)
                )
                db.commit()
                removed += deleted or 0
        except Exception:
            continue
    return removed
