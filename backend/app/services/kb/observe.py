"""What the system is doing, and what is going wrong.

Why this module exists
----------------------
Every fact an operator needs was already stored somewhere — jobs in ``kb_jobs``,
transitions in ``kb_audit_events``, model calls in ``kb_llm_usage``, failures on
the document rows — but nothing put them in one place or said which of them
matter. Diagnosing a problem meant knowing which five endpoints to call and what
a normal number looks like.

This assembles one read-only snapshot for the Observe screen, and — more
importantly — derives **findings**: the checks a person would otherwise have to
perform from memory. A count is data; "nine documents failed extraction in the
last day" is a defect.

Design rules
------------
* **Read-only.** Nothing here writes, retries or repairs. An observability screen
  that changes the system is not an observability screen.
* **Never raise for a probe.** A model server that is down is the thing you came
  to see. Every external check returns a failure it can describe.
* **Say when a number is missing.** ``None`` is reported as ``null`` with a
  reason, never as zero — "no failures recorded" and "could not read the table"
  are different facts.
* **Cheap to poll.** The screen refreshes every few seconds. Probes are cached
  briefly in-process, so a browser tab cannot turn into a load source.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBAuditEvent,
    KBChunk,
    KBDiscoveryRun,
    KBEntity,
    KBFact,
    KBInstance,
    KBJob,
    KBLlmUsage,
    KBRegistryDocument,
    KBSuggestion,
    KBUnmappedSignal,
    KBWikiPage,
)

log = logging.getLogger(__name__)

# Probes are cached for this long. The screen polls every few seconds; a model
# server or a worker does not change state that quickly, and an observability
# page must not be the busiest client in the system.
PROBE_TTL_SECONDS = 15.0
PROBE_TIMEOUT_SECONDS = 2.5

# A job running longer than this is reported as possibly stuck. Not an error by
# itself — a regenerate-all over a large corpus legitimately takes a long time —
# so it is a warning with the elapsed time, not a claim.
STUCK_JOB_MINUTES = 45

_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Any]] = {}

SEVERITIES = ("critical", "warning", "info")


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _cached(key: str, producer: Callable[[], Any], ttl: float = PROBE_TTL_SECONDS) -> Any:
    """Compute at most once per TTL, across threads.

    One lock for the whole cache is deliberate: the values are small, the
    producers are I/O-bound and already timeout-bounded, and a per-key lock
    scheme would be more machinery than the problem deserves.
    """
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    # Computed outside the lock so a slow probe does not block unrelated keys;
    # a duplicate computation under concurrency is harmless.
    value = producer()
    with _LOCK:
        _CACHE[key] = (now + ttl, value)
    return value


def _redacted(url: str) -> str:
    """Scheme, host and port only — a configured endpoint may carry a key."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    except ValueError:
        return ""


# ----------------------------------------------------------------------
# Probes
# ----------------------------------------------------------------------
def queue_health() -> Dict[str, Any]:
    """The job queue: which backend, is Redis up, how deep, who is listening.

    ``workers`` is the one that explains a stalled screen: a job sits at
    ``queued`` forever when the broker accepts it and nothing consumes it. Celery
    has no registry to read, so the only way to know is to ask, with a short
    timeout.
    """
    from app.services.kb import jobs as jobs_module

    backend = jobs_module.backend()
    payload: Dict[str, Any] = {
        "backend": backend,
        "redis": {"configured": bool(os.getenv("REDIS_URL")), "reachable": None},
        "queues": {},
        "queues_expected": [],
        "workers": [],
        "workers_expected": 0,
        "consumers": {},
        "unserved": [],
    }
    if backend != "celery":
        # Nothing to probe: jobs run in this process, and pretending otherwise
        # would show an empty queue as a fault.
        return payload

    def probe() -> Dict[str, Any]:
        out = dict(payload)
        out["queues_expected"] = ["kb-model", "kb-io"]  # one worker each
        out["workers_expected"] = len(out["queues_expected"])
        try:
            import redis  # a Celery dependency, so present whenever celery is

            client = redis.from_url(
                os.getenv("REDIS_URL") or "redis://127.0.0.1:6379/0",
                socket_connect_timeout=1,
                socket_timeout=1,
            )
            client.ping()
            out["redis"] = {"configured": True, "reachable": True}
            for name in ("kb-model", "kb-io"):
                try:
                    out["queues"][name] = int(client.llen(name))
                except Exception:
                    out["queues"][name] = None
        except Exception as exc:
            out["redis"] = {
                "configured": True,
                "reachable": False,
                "error": type(exc).__name__,
            }
            return out

        try:
            from app.worker.celery_app import celery_app

            # Two broadcasts, issued together: ping answers *who* is alive,
            # active_queues answers *what each of them consumes*. Serially they
            # would cost two probe timeouts on a cold cache, which is the state
            # the screen is in exactly when a worker is missing.
            def ask(kind: str):
                inspector = celery_app.control.inspect(timeout=0.8)
                return getattr(inspector, kind)() or {}

            with ThreadPoolExecutor(max_workers=2) as pool:
                ping_future = pool.submit(ask, "ping")
                queues_future = pool.submit(ask, "active_queues")
                try:
                    replies = ping_future.result()
                except Exception as exc:  # broker reachable but workers silent
                    out["workers"] = []
                    out["workers_error"] = type(exc).__name__
                    return out
                try:
                    consuming = queues_future.result()
                except Exception as exc:
                    consuming = None
                    out["consumers_error"] = type(exc).__name__
        except Exception as exc:  # celery not importable
            out["workers"] = []
            out["workers_error"] = type(exc).__name__
            return out

        out["workers"] = sorted(replies.keys())
        if not consuming:
            # No answer is not the same as an empty answer: leave `unserved`
            # alone rather than accusing a healthy queue of having no consumer.
            return out

        # A worker count says nothing about *which* lane is consuming. Two
        # workers where the model one is dead looks identical to a healthy
        # pair until you ask each of them what it subscribes to.
        mapping: Dict[str, List[str]] = {}
        for worker, queues in consuming.items():
            for entry in queues or []:
                name = entry.get("name") if isinstance(entry, dict) else str(entry)
                if name:
                    mapping.setdefault(name, []).append(worker)
        out["consumers"] = {name: sorted(who) for name, who in mapping.items()}
        out["unserved"] = [q for q in out["queues_expected"] if not mapping.get(q)]
        return out

    return _cached("queue", probe)


def model_health(db: Session, instance_id: str) -> Dict[str, Any]:
    """Each configured model endpoint, and whether it answers.

    The three are probed concurrently: sequentially, three unreachable servers
    would make the screen take three timeouts to load — which is exactly when
    someone is staring at it.
    """
    from app.services.kb import providers

    def probe() -> Dict[str, Any]:
        resolved: Dict[str, Dict[str, Any]] = {}
        for kind in ("llm", "embedding", "rerank"):
            try:
                resolved[kind] = providers.resolve(db, instance_id, kind)
            except Exception as exc:
                resolved[kind] = {"base_url": "", "model": None, "error": type(exc).__name__}

        def check(kind: str) -> Tuple[str, Dict[str, Any]]:
            provider = resolved[kind]
            base = (provider.get("base_url") or "").rstrip("/")
            entry: Dict[str, Any] = {
                "kind": kind,
                "model": provider.get("model"),
                "source": provider.get("source") or "environment",
                "endpoint": _redacted(base),
                "configured": bool(base),
                "reachable": None,
                "latency_ms": None,
            }
            if not base:
                return kind, entry
            started = time.perf_counter()
            try:
                import httpx

                with httpx.Client(timeout=PROBE_TIMEOUT_SECONDS) as client:
                    response = client.get(f"{base}/models")
                entry["reachable"] = response.status_code < 500
                entry["status"] = response.status_code
            except Exception as exc:
                entry["reachable"] = False
                entry["error"] = type(exc).__name__
            entry["latency_ms"] = round((time.perf_counter() - started) * 1000)
            return kind, entry

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = dict(pool.map(check, ("llm", "embedding", "rerank")))
        return results

    return _cached(f"models:{instance_id}", probe)


def database_health(db: Session) -> Dict[str, Any]:
    """Name, version and size of the instance database."""
    try:
        row = db.execute(
            text(
                "SELECT current_database(), "
                "pg_size_pretty(pg_database_size(current_database())), "
                "pg_database_size(current_database())"
            )
        ).fetchone()
        return {
            "name": row[0] if row else None,
            "size": row[1] if row else None,
            "size_bytes": int(row[2]) if row and row[2] is not None else None,
        }
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


# ----------------------------------------------------------------------
# Activity
# ----------------------------------------------------------------------
def activity(db: Session, instance_id: str, *, limit: int = 25) -> Dict[str, Any]:
    """What has run recently: jobs, transitions, crawls."""
    now = _now()

    jobs = (
        db.query(KBJob)
        .filter(KBJob.instance_id == instance_id)
        .order_by(KBJob.created_at.desc())
        .limit(limit)
        .all()
    )
    job_rows = []
    for job in jobs:
        total = job.total or 0
        done = job.done or 0
        started = job.started_at
        finished = job.finished_at
        elapsed = None
        if started:
            end = finished or now
            elapsed = round((end - started).total_seconds())
        job_rows.append(
            {
                "id": job.id,
                "kind": job.kind,
                "status": job.status,
                "stage": job.stage,
                "done": done,
                "total": total,
                "percent": round(100 * done / total) if total else None,
                "error": job.error,
                "created_at": _iso(job.created_at),
                "started_at": _iso(started),
                "finished_at": _iso(finished),
                "elapsed_seconds": elapsed,
                "created_by": job.created_by,
                "dispatch": (job.detail or {}).get("dispatched_to"),
                "queue": (job.detail or {}).get("queue"),
            }
        )

    events = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.instance_id == instance_id)
        .order_by(KBAuditEvent.created_at.desc())
        .limit(limit * 2)
        .all()
    )
    event_rows = [
        {
            "id": event.id,
            "event_type": event.event_type,
            "actor": event.actor,
            "target_type": event.target_type,
            "target_id": event.target_id,
            "severity": _event_severity(event.event_type),
            "detail": event.detail or {},
            "created_at": _iso(event.created_at),
        }
        for event in events
    ]

    crawls = (
        db.query(KBDiscoveryRun)
        .filter(KBDiscoveryRun.instance_id == instance_id)
        .order_by(KBDiscoveryRun.started_at.desc())
        .limit(8)
        .all()
    )
    crawl_rows = [
        {
            "id": run.id,
            "site_id": run.site_id,
            "status": run.status,
            "outcome": run.outcome,
            "discovered": run.discovered,
            "created": run.created,
            "fetched": run.fetched,
            "blocked": run.blocked,
            "robots_denied": run.robots_denied,
            "duration_ms": run.duration_ms,
            "started_at": _iso(run.started_at),
            "actor": run.actor,
        }
        for run in crawls
    ]

    return {"jobs": job_rows, "events": event_rows, "discovery_runs": crawl_rows}


_FAILURE_MARKERS = ("fail", "error", "interrupt", "reject", "refus", "blocked")
_WARN_MARKERS = (
    "stale",
    "withheld",
    "contradiction",
    "citation",
    "degrad",
    "unavailable",
    "orphan",
    "skipped",
)


def _event_severity(event_type: str) -> str:
    """One classification for the event stream, so it can be filtered by risk.

    Marker-based rather than an enumerated table: a new event type should appear
    as ``info`` immediately, not disappear because nobody updated a list. An
    explicit table would be more precise and would silently rot.
    """
    name = (event_type or "").lower()
    if any(marker in name for marker in _FAILURE_MARKERS):
        return "critical"
    if any(marker in name for marker in _WARN_MARKERS):
        return "warning"
    return "info"


# ----------------------------------------------------------------------
# Defects and coverage
# ----------------------------------------------------------------------
def defects(db: Session, instance_id: str, *, since: datetime) -> Dict[str, Any]:
    """The things that indicate a defect rather than a workload."""
    documents = dict(
        db.query(KBRegistryDocument.status, func.count())
        .filter(KBRegistryDocument.instance_id == instance_id)
        .group_by(KBRegistryDocument.status)
        .all()
    )

    extraction_failed = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.extraction_state == "failed",
        )
        .order_by(KBRegistryDocument.id)
        .limit(10)
        .all()
    )

    rejection_reasons = [
        {"reason": reason, "count": count}
        for reason, count in db.query(
            KBRegistryDocument.rejection_reason, func.count()
        )
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status == "rejected",
            KBRegistryDocument.rejection_reason.isnot(None),
        )
        .group_by(KBRegistryDocument.rejection_reason)
        .order_by(func.count().desc())
        .limit(6)
        .all()
    ]

    entities = dict(
        db.query(KBEntity.status, func.count())
        .filter(KBEntity.instance_id == instance_id)
        .group_by(KBEntity.status)
        .all()
    )

    suggestions = dict(
        db.query(KBSuggestion.suggestion_type, func.count())
        .filter(
            KBSuggestion.instance_id == instance_id,
            KBSuggestion.status == "pending",
        )
        .group_by(KBSuggestion.suggestion_type)
        .all()
    )

    unmapped = (
        db.query(KBUnmappedSignal)
        .filter(
            KBUnmappedSignal.instance_id == instance_id,
            KBUnmappedSignal.resolved.is_(False),
        )
        .order_by(KBUnmappedSignal.occurrences.desc())
        .limit(10)
        .all()
    )

    failed_jobs = (
        db.query(KBJob)
        .filter(
            KBJob.instance_id == instance_id,
            KBJob.status == "failed",
            KBJob.created_at >= since,
        )
        .order_by(KBJob.created_at.desc())
        .limit(10)
        .all()
    )

    stuck_cutoff = _now() - timedelta(minutes=STUCK_JOB_MINUTES)
    stuck_jobs = (
        db.query(KBJob)
        .filter(
            KBJob.instance_id == instance_id,
            KBJob.status == "running",
            KBJob.started_at.isnot(None),
            KBJob.started_at < stuck_cutoff,
        )
        .all()
    )

    queued_cutoff = _now() - timedelta(minutes=STUCK_JOB_MINUTES)
    queued_jobs = (
        db.query(KBJob)
        .filter(
            KBJob.instance_id == instance_id,
            KBJob.status == "queued",
            KBJob.created_at < queued_cutoff,
        )
        .count()
    )

    stale_cards = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id, KBWikiPage.status == "stale")
        .count()
    )

    # --- graph quality -----------------------------------------------------
    # Facts without evidence cannot be checked by a reader or an agent; and a
    # node carrying several values of a property the ontology declares
    # single-valued usually means an identity was collapsed (e.g. IATI
    # transaction refs reused across activities).
    facts_without_evidence = (
        db.query(KBFact)
        .filter(
            KBFact.instance_id == instance_id,
            KBFact.stale.is_(False),
            KBFact.orphaned.is_(False),
            KBFact.evidence_text.is_(None),
        )
        .count()
    )
    total_facts = (
        db.query(KBFact)
        .filter(KBFact.instance_id == instance_id, KBFact.stale.is_(False))
        .count()
    )
    collapsed = (
        db.query(KBFact.entity_id, KBFact.property, func.count(func.distinct(KBFact.value_text)))
        .filter(
            KBFact.instance_id == instance_id,
            KBFact.stale.is_(False),
            KBFact.orphaned.is_(False),
            KBFact.property.in_(
                ("transactionValue", "transactionTypeCode", "transactionCurrency",
                 "transactionRef", "baselineValue", "targetValue", "actualValue")
            ),
        )
        .group_by(KBFact.entity_id, KBFact.property)
        .having(func.count(func.distinct(KBFact.value_text)) > 1)
        .count()
    )

    return {
        "documents_by_status": documents,
        "entities_by_status": entities,
        "pending_suggestions_by_type": suggestions,
        "extraction_failures": {
            "count": len(extraction_failed),
            "recent": [
                {
                    "id": doc.id,
                    "title": doc.title,
                    "error": (doc.extraction_error or "")[:240],
                }
                for doc in extraction_failed
            ],
        },
        "rejection_reasons": rejection_reasons,
        "unmapped_signals": {
            "count": db.query(KBUnmappedSignal)
            .filter(
                KBUnmappedSignal.instance_id == instance_id,
                KBUnmappedSignal.resolved.is_(False),
            )
            .count(),
            "top": [
                {
                    "label": signal.label,
                    "kind": signal.kind,
                    "entity_type": signal.entity_type,
                    "occurrences": signal.occurrences,
                }
                for signal in unmapped
            ],
        },
        "failed_jobs": {
            "count": len(failed_jobs),
            "recent": [
                {
                    "id": job.id,
                    "kind": job.kind,
                    "error": (job.error or "")[:240],
                    "created_at": _iso(job.created_at),
                }
                for job in failed_jobs
            ],
        },
        "stuck_jobs": [
            {
                "id": job.id,
                "kind": job.kind,
                "stage": job.stage,
                "started_at": _iso(job.started_at),
                "elapsed_seconds": round((_now() - job.started_at).total_seconds()),
                "created_by": job.created_by,
            }
            for job in stuck_jobs
        ],
        "queued_too_long": queued_jobs,
        "stale_cards": stale_cards,
        "facts_without_evidence": {
            "count": facts_without_evidence,
            "total": total_facts,
        },
        "multi_valued_single_facts": {"count": collapsed},
    }


def usage(db: Session, instance_id: str, *, since: datetime) -> Dict[str, Any]:
    """Model calls in the window: volume, spend, latency, and failures.

    Failures are listed with their operation because "the model is slow" and "the
    model is refusing" look identical in a token count and different here.
    """
    rows = (
        db.query(KBLlmUsage)
        .filter(
            KBLlmUsage.instance_id == instance_id,
            KBLlmUsage.created_at >= since,
        )
        .all()
    )
    total = len(rows)
    failed = [row for row in rows if (row.status or "") != "ok"]
    prompt = sum(int(row.prompt_tokens or 0) for row in rows)
    completion = sum(int(row.completion_tokens or 0) for row in rows)
    cost = sum(float(row.cost_usd or 0) for row in rows)
    # Latency over *successful* calls only. A failed call's duration is usually a
    # timeout, and folding 600-second timeouts into a p95 reports the health of
    # the network rather than the speed of the service.
    latencies = sorted(
        int(row.latency_ms or 0)
        for row in rows
        if row.latency_ms and (row.status or "") == "ok"
    )

    def percentile(values: List[int], fraction: float) -> Optional[int]:
        if not values:
            return None
        index = min(len(values) - 1, int(round(fraction * (len(values) - 1))))
        return values[index]

    by_operation: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        bucket = by_operation.setdefault(
            row.operation or "unknown",
            {"calls": 0, "failed": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
        )
        bucket["calls"] += 1
        if (row.status or "") != "ok":
            bucket["failed"] += 1
        bucket["prompt_tokens"] += int(row.prompt_tokens or 0)
        bucket["completion_tokens"] += int(row.completion_tokens or 0)
        bucket["cost_usd"] = round(bucket["cost_usd"] + float(row.cost_usd or 0), 6)

    return {
        "calls": total,
        "failed": len(failed),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cost_usd": round(cost, 6),
        "latency_ms": {
            "p50": percentile(latencies, 0.5),
            "p95": percentile(latencies, 0.95),
            "max": latencies[-1] if latencies else None,
        },
        "by_operation": [
            {"operation": op, **values}
            for op, values in sorted(by_operation.items(), key=lambda item: -item[1]["calls"])
        ],
        # Grouped, not listed. Ten identical "narrative failed" rows are one fact
        # said ten times; a curator needs the operation, how often, and when last.
        "recent_failures": _group_failures(failed),
    }


def _group_failures(rows: List[KBLlmUsage]) -> List[Dict[str, Any]]:
    """Failures by (operation, model), newest last-seen and a count."""
    groups: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        key = (row.operation or "unknown", row.model or "")
        entry = groups.setdefault(
            key,
            {
                "operation": key[0],
                "model": key[1],
                "count": 0,
                "last_at": None,
                "last_latency_ms": None,
            },
        )
        entry["count"] += 1
        stamp = row.created_at
        if stamp is not None and (entry["last_at"] is None or stamp > entry["last_at"]):
            entry["last_at"] = stamp
            entry["last_latency_ms"] = row.latency_ms
    ordered = sorted(groups.values(), key=lambda item: -item["count"])[:6]
    for entry in ordered:
        entry["last_at"] = _iso(entry["last_at"])
    return ordered


def coverage(db: Session, instance: KBInstance) -> Dict[str, Any]:
    """How much of the corpus is chunked, embedded and in the graph.

    ``service.embedding_coverage`` already answers this and is the same number the
    Embeddings panel shows, so it is reused rather than recomputed: two screens
    disagreeing about coverage is worse than either being slightly stale.
    """
    from app.services.kb import service

    try:
        vectors = service.embedding_coverage(db, instance)
    except Exception as exc:
        vectors = {"error": f"{type(exc).__name__}: {exc}"[:200]}

    chunks = (
        db.query(KBChunk.embedding_status, func.count(KBChunk.id))
        .filter(KBChunk.instance_id == instance.id)
        .group_by(KBChunk.embedding_status)
        .all()
    )
    return {
        "vectors": vectors,
        "chunks_by_embedding_status": {
            status or "unknown": count for status, count in chunks
        },
    }


# ----------------------------------------------------------------------
# Findings — the reason the screen exists
# ----------------------------------------------------------------------
def _share(part: int, whole: int) -> float:
    return round(part / whole, 3) if whole else 0.0


def findings(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Turn a snapshot into the checks a person would otherwise have to make.

    Ordered by severity, then by how much it costs to ignore. Each finding says
    what to look at, and — where the application has a place to look — links
    there. A finding with no evidence behind it is not emitted: every one of
    these is computed from the payload above, so the screen and the numbers
    cannot disagree.
    """
    out: List[Dict[str, Any]] = []
    instance_id = payload["instance"]["id"]

    def add(
        key: str,
        severity: str,
        title: str,
        detail: str,
        *,
        metric: Optional[str] = None,
        tab: Optional[str] = None,
        section: Optional[str] = None,
    ) -> None:
        entry: Dict[str, Any] = {
            "id": key,
            "severity": severity,
            "title": title,
            "detail": detail,
        }
        if metric:
            entry["metric"] = metric
        if tab:
            entry["href"] = f"/kb/{instance_id}?tab={tab}"
            if section:
                entry["href"] += f"&section={section}"
        out.append(entry)

    queue = payload["health"]["queue"]
    models = payload["health"]["models"]
    db_health = payload["health"]["database"]
    defects = payload["defects"]
    usage_block = payload["usage"]
    cover = payload["coverage"]

    # --- infrastructure ---------------------------------------------------
    if db_health.get("error"):
        add(
            "database.unreadable",
            "critical",
            "The instance database cannot be read",
            db_health["error"],
        )

    if queue["backend"] == "celery":
        if queue["redis"].get("reachable") is False:
            add(
                "queue.redis_down",
                "warning",
                "Redis is not answering",
                "Jobs fall back to running inside the API process. They still run, "
                "but the model lane is no longer serialised and a restart loses them.",
            )
        elif not queue["workers"]:
            add(
                "queue.no_workers",
                "critical",
                "No Celery worker is listening",
                "Jobs will be accepted and never start. Start metamorph-worker-model "
                "and metamorph-worker-io, then check the queue depth.",
            )
        elif queue.get("unserved") and not queue.get("consumers_error"):
            unserved = queue["unserved"]
            add(
                "queue.unserved",
                "critical",
                f"No worker is consuming {', '.join(unserved)}",
                f"{len(queue['workers'])} worker(s) are connected, but none subscribes "
                f"to this lane. A job routed to it is accepted and then waits "
                f"forever, which looks like a slow run rather than a fault. "
                f"Check that metamorph-worker-model and metamorph-worker-io are "
                f"both up: the model lane is serial, so one missing worker stops "
                f"every narrative, card and pipeline job.",
                metric=", ".join(unserved),
            )
    for kind, entry in models.items():
        if not entry.get("configured"):
            if kind == "llm":
                add(
                    "models.llm_missing",
                    "warning",
                    "No reasoning model is configured",
                    "Extraction runs in rules mode and card sections are labelled "
                    "“facts only”. This is a valid configuration, not a failure.",
                )
            continue
        if entry.get("reachable") is False:
            add(
                f"models.{kind}_unreachable",
                "critical" if kind == "llm" else "warning",
                f"The {kind} endpoint is not answering",
                f"{entry['endpoint']} ({entry['model']}) failed with "
                f"{entry.get('error', 'no response')}.",
            )

    # --- stuck work -------------------------------------------------------
    for job in defects["stuck_jobs"]:
        add(
            f"jobs.stuck.{job['id']}",
            "warning",
            f"Job {job['id']} has been running for {job['elapsed_seconds'] // 60} minutes",
            f"{job['kind']} at stage “{job['stage'] or 'unknown'}”. If the worker was "
            "killed, the row clears at the next API restart; otherwise it may still "
            "be working.",
            metric=job["id"],
        )
    if defects["queued_too_long"]:
        add(
            "jobs.queued_too_long",
            "warning",
            f"{defects['queued_too_long']} job(s) have waited more than {STUCK_JOB_MINUTES} minutes",
            "Nothing is consuming the queue. Check that the workers are running and "
            "on the right queue.",
        )

    # --- failure evidence -------------------------------------------------
    if defects["extraction_failures"]["count"]:
        add(
            "documents.extraction_failed",
            "warning",
            f"{defects['extraction_failures']['count']} document(s) failed extraction",
            "Their text is stored but they contribute nothing to the graph. "
            "Open the registry to see the recorded error per document.",
            metric=str(defects["extraction_failures"]["count"]),
            tab="registry",
        )
    failed_jobs = defects["failed_jobs"]
    if failed_jobs["count"]:
        add(
            "jobs.failed",
            "warning",
            f"{failed_jobs['count']} job(s) failed in this window",
            failed_jobs["recent"][0]["error"] if failed_jobs["recent"] else "",
            metric=str(failed_jobs["count"]),
        )
    if usage_block["failed"]:
        add(
            "models.calls_failed",
            "warning",
            f"{usage_block['failed']} model call(s) failed in this window",
            "Failure is a failure, not a zero: the operation that made the call "
            "reports it rather than recording an empty result.",
            metric=str(usage_block["failed"]),
        )

    # --- drift ------------------------------------------------------------
    entities = defects["entities_by_status"]
    total_entities = sum(entities.values())
    rejected = entities.get("rejected", 0)
    if total_entities and _share(rejected, total_entities) >= 0.25:
        add(
            "entities.rejected_share",
            "warning",
            f"{round(100 * _share(rejected, total_entities))}% of graph nodes are rejected",
            "A high rejection rate usually means extraction is reading the wrong "
            "shapes — dates or clauses typed as entities. Check the rejection reasons "
            "in the graph view before adding documents.",
            metric=f"{rejected}/{total_entities}",
        )
    documents = defects["documents_by_status"]
    total_documents = sum(documents.values())
    if total_documents and documents.get("candidate", 0) > 0:
        add(
            "documents.candidates_waiting",
            "info",
            f"{documents['candidate']} candidate document(s) awaiting review",
            "Discovery never ingests on its own; these will not enter the graph "
            "until a curator accepts them.",
            metric=str(documents["candidate"]),
            tab="candidates",
        )
    if defects["unmapped_signals"]["count"]:
        top = defects["unmapped_signals"]["top"][0] if defects["unmapped_signals"]["top"] else None
        add(
            "ontology.unmapped",
            "info",
            f"{defects['unmapped_signals']['count']} label(s) do not fit the ontology",
            (
                f"Most frequent: “{top['label']}” ({top['occurrences']}×). These are the "
                "raw material for an ontology refinement — a recurring one becomes a "
                "suggestion."
                if top
                else "Review the unmapped signals in the ontology panel."
            ),
            metric=str(defects["unmapped_signals"]["count"]),
            tab="ontology",
        )
    pending = defects["pending_suggestions_by_type"]
    if pending.get("contradiction"):
        add(
            "suggestions.contradictions",
            "warning",
            f"{pending['contradiction']} unresolved contradiction(s)",
            "Two sources disagree on a dated value. A card built before the "
            "arbitration may state the superseded one.",
            metric=str(pending["contradiction"]),
            tab="suggestions",
        )
    if pending.get("citation_issue"):
        add(
            "suggestions.citation_issues",
            "warning",
            f"{pending['citation_issue']} citation issue(s) raised",
            "A section states something its sources do not support. The card is "
            "published with the claim until a curator resolves it.",
            metric=str(pending["citation_issue"]),
            tab="suggestions",
        )
    if defects["stale_cards"]:
        add(
            "cards.stale",
            "info",
            f"{defects['stale_cards']} card(s) are stale",
            "Newer evidence has arrived since they were built. Drafts can be "
            "regenerated; approved cards need a curator's review.",
            metric=str(defects["stale_cards"]),
            tab="wiki",
        )

    # --- graph quality ----------------------------------------------------
    facts_no_ev = defects.get("facts_without_evidence") or {}
    if facts_no_ev.get("count"):
        add(
            "graph.facts_without_evidence",
            "warning",
            f"{facts_no_ev['count']} of {facts_no_ev.get('total', 0)} fact(s) have no evidence snippet",
            "A fact with no evidence cannot be checked by a reader or an agent. "
            "Re-extract the affected documents; structured sources now keep the "
            "element they were read from.",
            metric=str(facts_no_ev["count"]),
            tab="ontology",
        )
    collapsed = (defects.get("multi_valued_single_facts") or {}).get("count") or 0
    if collapsed:
        add(
            "graph.collapsed_identities",
            "warning",
            f"{collapsed} single-valued property(ies) carry several values on one node",
            "This usually means two records were merged under one node name. "
            "For IATI this is a transaction ref reused across activities; "
            "re-extract after the reader scopes transaction names to their activity.",
            metric=str(collapsed),
            tab="ontology",
        )

    # --- retrieval --------------------------------------------------------
    vectors = cover["vectors"]
    if not vectors.get("error"):
        pending_vectors = vectors.get("chunks", {}).get("pending") if isinstance(
            vectors.get("chunks"), dict
        ) else None
        if pending_vectors:
            add(
                "search.embeddings_pending",
                "warning",
                f"{pending_vectors} chunk(s) have no embedding",
                "Semantic search cannot find them; lexical search still can. "
                "Re-index the instance when the backlog is stable.",
                metric=str(pending_vectors),
            )

    order = {"critical": 0, "warning": 1, "info": 2}
    out.sort(key=lambda item: (order.get(item["severity"], 3), item["title"]))
    return out


# ----------------------------------------------------------------------
# The snapshot
# ----------------------------------------------------------------------
def snapshot(
    db: Session, instance: KBInstance, *, window_hours: int = 24
) -> Dict[str, Any]:
    """Everything the Observe screen shows, in one read-only call."""
    since = _now() - timedelta(hours=window_hours)
    started = time.perf_counter()

    payload: Dict[str, Any] = {
        "generated_at": _iso(_now()),
        "window_hours": window_hours,
        "instance": {
            "id": instance.id,
            "name": instance.name,
            "slug": instance.slug,
            "status": instance.status,
            "ontology_version": instance.ontology_version,
        },
        "health": {
            "database": database_health(db),
            "queue": queue_health(),
            "models": model_health(db, instance.id),
        },
        "activity": activity(db, instance.id),
        "defects": defects(db, instance.id, since=since),
        "usage": usage(db, instance.id, since=since),
        "coverage": coverage(db, instance),
    }
    payload["findings"] = findings(payload)
    payload["counts"] = {
        "critical": sum(1 for f in payload["findings"] if f["severity"] == "critical"),
        "warning": sum(1 for f in payload["findings"] if f["severity"] == "warning"),
        "info": sum(1 for f in payload["findings"] if f["severity"] == "info"),
    }
    payload["duration_ms"] = round((time.perf_counter() - started) * 1000)
    return payload
