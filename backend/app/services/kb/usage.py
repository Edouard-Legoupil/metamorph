"""LLM usage accounting: what a knowledge base cost to build and to answer.

Every call goes through ``services/kb/llm.py``, which writes one row here. This
module owns the write and the aggregates; the footprint estimate lives in
``services/kb/footprint.py`` so the accounting stays testable without model data.

Why a table rather than a log line: cost and token use are per-instance, per
operation and per day, and an operator needs to answer "what did this run cost"
and "which operation dominates" without parsing logs. A row is also the only way
to make MCP- and agent-driven spend visible, since those calls have no human at
the keyboard to attribute them to.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.sql.kb import KBLlmUsage

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(
    *,
    instance_id: str,
    operation: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    status: str = "ok",
    actor: Optional[str] = None,
    request_id: Optional[str] = None,
    latency_ms: Optional[int] = None,
    estimated: bool = False,
    provider: Optional[str] = None,
) -> Optional[str]:
    """Write one usage row in its own short session.

    Its own session on purpose: a usage row must survive a caller that rolls back
    its own work (a failed ingestion still cost the extraction call), and it must
    never hold a write lock on the caller's transaction.
    """
    if not instance_id:
        return None
    from app.services.kb import footprint
    from app.services.kb.session import instance_session

    # The usage table lives in the INSTANCE database, not the control database:
    # a row about one knowledge base belongs with that knowledge base, and the
    # session helper resolves the instance's engine for us.
    estimate = footprint.estimate(model, prompt_tokens, completion_tokens)
    try:
        with instance_session(instance_id) as (_local, db):
            return _write(db, instance_id=instance_id, operation=operation, model=model,
                          provider=provider, prompt_tokens=prompt_tokens,
                          completion_tokens=completion_tokens, estimate=estimate,
                          status=status, estimated=estimated, latency_ms=latency_ms,
                          actor=actor, request_id=request_id)
    except Exception as exc:  # accounting must never break a call
        log.warning("LLM usage row not written: %s", exc)
        return None


def _write(db: Session, *, instance_id: str, operation: str, model: str, provider,
           prompt_tokens: int, completion_tokens: int, estimate: dict, status: str,
           estimated: bool, latency_ms, actor, request_id) -> Optional[str]:
    row = KBLlmUsage(
        instance_id=instance_id,
        operation=operation,
        model=model,
        provider=provider,
        prompt_tokens=int(prompt_tokens or 0),
        completion_tokens=int(completion_tokens or 0),
        cost_usd=estimate.get("cost_usd"),
        energy_kwh_min=estimate.get("energy_kwh_min"),
        energy_kwh_max=estimate.get("energy_kwh_max"),
        gwp_kgco2e_min=estimate.get("gwp_kgco2e_min"),
        gwp_kgco2e_max=estimate.get("gwp_kgco2e_max"),
        water_l_min=estimate.get("water_l_min"),
        water_l_max=estimate.get("water_l_max"),
        footprint_basis=estimate.get("basis") or {},
        status=status,
        estimated=bool(estimated),
        latency_ms=latency_ms,
        actor=(actor or "")[:120] or None,
        request_id=request_id,
    )
    db.add(row)
    db.flush()  # assigns the id before the context manager commits
    return row.id


def usage_summary(
    db: Session, instance_id: str, *, window_hours: int = 24 * 30
) -> Dict[str, Any]:
    """Totals by operation, model and day over the window."""
    since = _now() - timedelta(hours=max(1, window_hours))
    base = db.query(KBLlmUsage).filter(
        KBLlmUsage.instance_id == instance_id, KBLlmUsage.created_at >= since
    )

    total_calls = base.count()
    totals = db.query(
        func.coalesce(func.sum(KBLlmUsage.prompt_tokens), 0),
        func.coalesce(func.sum(KBLlmUsage.completion_tokens), 0),
        func.coalesce(func.sum(KBLlmUsage.cost_usd), 0.0),
    ).filter(KBLlmUsage.instance_id == instance_id, KBLlmUsage.created_at >= since).one()

    by_operation = [
        {
            "operation": op,
            "calls": calls,
            "prompt_tokens": int(p or 0),
            "completion_tokens": int(c or 0),
            "cost_usd": round(float(cost or 0.0), 6),
        }
        for op, calls, p, c, cost in db.query(
            KBLlmUsage.operation,
            func.count(KBLlmUsage.id),
            func.coalesce(func.sum(KBLlmUsage.prompt_tokens), 0),
            func.coalesce(func.sum(KBLlmUsage.completion_tokens), 0),
            func.coalesce(func.sum(KBLlmUsage.cost_usd), 0.0),
        )
        .filter(KBLlmUsage.instance_id == instance_id, KBLlmUsage.created_at >= since)
        .group_by(KBLlmUsage.operation)
        .all()
    ]

    by_model = [
        {
            "model": model,
            "calls": calls,
            "prompt_tokens": int(p or 0),
            "completion_tokens": int(c or 0),
            "cost_usd": round(float(cost or 0.0), 6),
        }
        for model, calls, p, c, cost in db.query(
            KBLlmUsage.model,
            func.count(KBLlmUsage.id),
            func.coalesce(func.sum(KBLlmUsage.prompt_tokens), 0),
            func.coalesce(func.sum(KBLlmUsage.completion_tokens), 0),
            func.coalesce(func.sum(KBLlmUsage.cost_usd), 0.0),
        )
        .filter(KBLlmUsage.instance_id == instance_id, KBLlmUsage.created_at >= since)
        .group_by(KBLlmUsage.model)
        .all()
    ]

    failed = base.filter(KBLlmUsage.status == "failed").count()
    estimated = base.filter(KBLlmUsage.estimated.is_(True)).count()
    # A zero cost column must not read as "this was free": count the calls whose
    # model has no configured price, so the UI can say "n of m unpriced".
    unpriced = base.filter(KBLlmUsage.cost_usd.is_(None), KBLlmUsage.status == "ok").count()

    return {
        "window_hours": window_hours,
        "calls": total_calls,
        "failed_calls": failed,
        "estimated_calls": estimated,
        "unpriced_calls": unpriced,
        "prompt_tokens": int(totals[0] or 0),
        "completion_tokens": int(totals[1] or 0),
        "cost_usd": round(float(totals[2] or 0.0), 6),
        "by_operation": sorted(by_operation, key=lambda x: -x["calls"]),
        "by_model": sorted(by_model, key=lambda x: -x["calls"]),
    }


def extraction_seconds_per_chunk(
    db: Session,
    instance_id: str,
    *,
    limit: int = 200,
    window_hours: int = 24 * 7,
) -> Optional[float]:
    """Median wall-clock seconds of recent successful extraction calls.

    Used to derive the per-document model time budget instead of a hard-coded
    "~13 s per chunk" that was stale on the first real run. Only rows that
    recorded a positive latency and status ``ok`` are sampled; a cache hit
    writes no usage row, so this measures real model calls, not served chunks.
    Returns ``None`` when no sample exists, so callers fall back to a stated
    default.
    """
    since = _now() - timedelta(hours=max(1, window_hours))
    try:
        rows = (
            db.query(KBLlmUsage.latency_ms)
            .filter(
                KBLlmUsage.instance_id == instance_id,
                KBLlmUsage.operation == "extraction",
                KBLlmUsage.status == "ok",
                KBLlmUsage.latency_ms.isnot(None),
                KBLlmUsage.latency_ms > 0,
                KBLlmUsage.created_at >= since,
            )
            .order_by(KBLlmUsage.created_at.desc())
            .limit(max(1, int(limit)))
            .all()
        )
    except Exception as exc:  # telemetry is advisory; never break extraction
        log.warning("extraction latency sample unavailable: %s", exc)
        return None
    values = sorted(float(row[0]) for row in rows if row and row[0])
    if not values:
        return None
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid] / 1000.0
    return ((values[mid - 1] + values[mid]) / 2.0) / 1000.0
