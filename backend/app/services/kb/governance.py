"""Governance over curated content: locks, typed relations, freshness, pulse.

These are the mechanics that make a curated knowledge base trustworthy over
time, as distinct from the ingestion mechanics that fill it:

* **Locks** stop a card being deleted or renamed while an agent or a colleague
  is relying on it. The content stays editable — a lock is a commitment about
  identity, not a freeze on knowledge.
* **Typed relations** record how resources govern each other (a card is governed
  by an SOP, a card supersedes an older one). They carry an origin (human or AI)
  and a status (suggested or confirmed), so an agent's assertion is visibly a
  proposal until a person confirms it.
* **Freshness rules** turn "expiry is a feature" from prose into a query: a card
  older than N days is marked stale with a reason, and approving it clears the
  mark.
* **The pulse** is the activity feed, with actors classified into service, human
  and agent, because once agents can act, "who did this" must not be a guess.

All of it is per instance, and all of it is audited.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBAuditEvent,
    KBFreshnessRule,
    KBInstance,
    KBInstanceSettings,
    KBResourceFreshness,
    KBResourceRelation,
    KBWikiPage,
)

log = logging.getLogger(__name__)

# Which resource kinds a relation may connect, and what each relation's object
# type must be. This is policy, not schema, so it lives here.
RELATION_TYPE_MATRIX: Dict[str, Optional[str]] = {
    "governed-by": "document",   # card  → governing document/SOP
    "supersedes": "*same*",      # card  → the card it replaces
    "built-from": "entity",      # card  → the graph entity it describes
    "explained-by": "document",  # card  → the source that justifies it
}

RESOURCE_TYPES = ("page", "document", "entity")
RELATION_ORIGINS = ("human", "ai")
RELATION_STATUSES = ("suggested", "confirmed")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audit(db: Session, instance_id: str, event: str, *, actor: str, target_type: str,
           target_id: str, detail: Optional[Dict[str, Any]] = None) -> None:
    db.add(
        KBAuditEvent(
            instance_id=instance_id,
            event_type=event,
            actor=actor,
            target_type=target_type,
            target_id=target_id,
            detail=detail or {},
        )
    )


def _page(db: Session, instance_id: str, page_id: str) -> KBWikiPage:
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance_id:
        raise KeyError("card not found")
    return page


# ----------------------------------------------------------------------
# Locks
# ----------------------------------------------------------------------
def lock_page(
    db: Session,
    instance: KBInstance,
    page_id: str,
    *,
    comment: str,
    actor: str,
) -> Dict[str, Any]:
    """Lock a card so it cannot be deleted or renamed.

    Re-locking an already-locked card is refused rather than silently
    overwriting the original reason and holder: the first lock is the record of
    who committed to this card.
    """
    page = _page(db, instance.id, page_id)
    if page.locked_by:
        raise ValueError(f"card is already locked by {page.locked_by}")
    if not (comment or "").strip():
        raise ValueError("a lock requires a comment saying why")
    page.locked_by = actor
    page.locked_at = _now()
    page.lock_comment = comment.strip()
    _audit(
        db, instance.id, "card_locked", actor=actor, target_type="page",
        target_id=page.id, detail={"comment": page.lock_comment},
    )
    db.commit()
    return page.as_dict()


def unlock_page(
    db: Session, instance: KBInstance, page_id: str, *, actor: str, force: bool = False
) -> Dict[str, Any]:
    """Release a lock. The holder may always unlock their own card."""
    page = _page(db, instance.id, page_id)
    if not page.locked_by:
        raise ValueError("card is not locked")
    if page.locked_by != actor and not force:
        raise PermissionError(f"only {page.locked_by} may unlock this card")
    previous = page.locked_by
    page.locked_by = None
    page.locked_at = None
    page.lock_comment = None
    _audit(
        db, instance.id, "card_unlocked", actor=actor, target_type="page",
        target_id=page.id, detail={"released_from": previous, "forced": force},
    )
    db.commit()
    return page.as_dict()


def assert_not_locked(page: KBWikiPage) -> None:
    if page.locked_by:
        raise ValueError(
            f"card is locked by {page.locked_by}: {page.lock_comment or 'no reason recorded'}"
        )


# ----------------------------------------------------------------------
# Typed relations
# ----------------------------------------------------------------------
def validate_relation(from_type: str, to_type: str, relation_type: str) -> None:
    if relation_type not in RELATION_TYPE_MATRIX:
        raise ValueError(
            f"unknown relation_type {relation_type!r}; "
            f"use one of {', '.join(RELATION_TYPE_MATRIX)}"
        )
    if from_type not in RESOURCE_TYPES or to_type not in RESOURCE_TYPES:
        raise ValueError(f"resource types must be one of {', '.join(RESOURCE_TYPES)}")
    required = RELATION_TYPE_MATRIX[relation_type]
    if required == "*same*" and from_type != to_type:
        raise ValueError(f"{relation_type} requires both endpoints to be the same type")
    if required not in (None, "*same*") and to_type != required:
        raise ValueError(f"{relation_type} requires the object type to be {required}")


def add_relation(
    db: Session,
    instance: KBInstance,
    *,
    from_type: str,
    from_id: str,
    relation_type: str,
    to_type: str,
    to_id: str,
    origin: str = "human",
    status: str = "confirmed",
    note: Optional[str] = None,
    actor: str,
) -> Dict[str, Any]:
    validate_relation(from_type, to_type, relation_type)
    if origin not in RELATION_ORIGINS:
        raise ValueError(f"origin must be one of {', '.join(RELATION_ORIGINS)}")
    if status not in RELATION_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RELATION_STATUSES)}")
    if from_id == to_id:
        raise ValueError("a resource cannot relate to itself")

    existing = (
        db.query(KBResourceRelation)
        .filter(
            KBResourceRelation.instance_id == instance.id,
            KBResourceRelation.from_type == from_type,
            KBResourceRelation.from_id == from_id,
            KBResourceRelation.relation_type == relation_type,
            KBResourceRelation.to_type == to_type,
            KBResourceRelation.to_id == to_id,
        )
        .first()
    )
    if existing is not None:
        # Idempotent: re-asserting the same edge upgrades a suggestion to a
        # confirmation but never duplicates it.
        if existing.status != "confirmed" and status == "confirmed":
            existing.status = "confirmed"
            existing.origin = origin
            db.commit()
        return existing.as_dict()

    row = KBResourceRelation(
        instance_id=instance.id,
        from_type=from_type,
        from_id=from_id,
        relation_type=relation_type,
        to_type=to_type,
        to_id=to_id,
        origin=origin,
        status=status,
        note=note,
        created_by=actor,
    )
    db.add(row)
    _audit(
        db, instance.id, "relation_added", actor=actor, target_type=from_type,
        target_id=from_id,
        detail={"relation_type": relation_type, "to_type": to_type, "to_id": to_id,
                "origin": origin, "status": status},
    )
    db.commit()
    db.refresh(row)
    return row.as_dict()


def list_relations(
    db: Session, instance_id: str, *, from_type: Optional[str] = None,
    from_id: Optional[str] = None, to_type: Optional[str] = None,
    to_id: Optional[str] = None, status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    query = db.query(KBResourceRelation).filter(KBResourceRelation.instance_id == instance_id)
    if from_type:
        query = query.filter(KBResourceRelation.from_type == from_type)
    if from_id:
        query = query.filter(KBResourceRelation.from_id == from_id)
    if to_type:
        query = query.filter(KBResourceRelation.to_type == to_type)
    if to_id:
        query = query.filter(KBResourceRelation.to_id == to_id)
    if status:
        query = query.filter(KBResourceRelation.status == status)
    return [row.as_dict() for row in query.order_by(KBResourceRelation.created_at.desc()).all()]


def confirm_relation(
    db: Session, instance: KBInstance, relation_id: str, *, actor: str
) -> Dict[str, Any]:
    row = db.get(KBResourceRelation, relation_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("relation not found")
    row.status = "confirmed"
    _audit(
        db, instance.id, "relation_confirmed", actor=actor, target_type=row.from_type,
        target_id=row.from_id, detail={"relation_id": row.id},
    )
    db.commit()
    return row.as_dict()


def delete_relation(db: Session, instance: KBInstance, relation_id: str, *, actor: str) -> bool:
    row = db.get(KBResourceRelation, relation_id)
    if row is None or row.instance_id != instance.id:
        return False
    db.delete(row)
    _audit(
        db, instance.id, "relation_removed", actor=actor, target_type=row.from_type,
        target_id=row.from_id, detail={"relation_id": relation_id},
    )
    db.commit()
    return True


# ----------------------------------------------------------------------
# Freshness
# ----------------------------------------------------------------------
def add_freshness_rule(
    db: Session,
    instance: KBInstance,
    *,
    name: str,
    max_age_days: int,
    entity_type: Optional[str] = None,
    actor: str,
) -> Dict[str, Any]:
    if max_age_days < 1:
        raise ValueError("max_age_days must be positive")
    row = KBFreshnessRule(
        instance_id=instance.id,
        name=name.strip() or f"{max_age_days} days",
        max_age_days=max_age_days,
        entity_type=entity_type,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.as_dict()


def list_freshness_rules(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBFreshnessRule)
        .filter(KBFreshnessRule.instance_id == instance_id)
        .order_by(KBFreshnessRule.created_at)
        .all()
    )
    return [row.as_dict() for row in rows]


def delete_freshness_rule(db: Session, instance: KBInstance, rule_id: str) -> bool:
    row = db.get(KBFreshnessRule, rule_id)
    if row is None or row.instance_id != instance.id:
        return False
    db.query(KBResourceFreshness).filter(
        KBResourceFreshness.instance_id == instance.id,
        KBResourceFreshness.rule_id == rule_id,
    ).delete()
    db.delete(row)
    db.commit()
    return True


def evaluate_freshness(
    db: Session, instance: KBInstance, *, actor: str = "system"
) -> Dict[str, Any]:
    """Mark cards that violate an enabled rule; clear those that no longer do.

    Only approved cards are evaluated: a draft is already in the queue, and
    marking it stale would add a second, redundant reason to look at it.
    """
    rules = (
        db.query(KBFreshnessRule)
        .filter(KBFreshnessRule.instance_id == instance.id, KBFreshnessRule.enabled.is_(True))
        .all()
    )
    marked = cleared = 0
    now = _now()
    for rule in rules:
        query = db.query(KBWikiPage).filter(
            KBWikiPage.instance_id == instance.id,
            KBWikiPage.status == "approved",
        )
        if rule.entity_type:
            query = query.filter(KBWikiPage.entity_type == rule.entity_type)
        for page in query.all():
            reference = page.approved_at or page.updated_at or page.created_at
            if reference is None:
                continue
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=timezone.utc)
            is_stale = (now - reference) > timedelta(days=rule.max_age_days)
            row = (
                db.query(KBResourceFreshness)
                .filter(
                    KBResourceFreshness.page_id == page.id,
                    KBResourceFreshness.rule_id == rule.id,
                )
                .first()
            )
            if is_stale and row is None:
                db.add(
                    KBResourceFreshness(
                        instance_id=instance.id,
                        page_id=page.id,
                        rule_id=rule.id,
                        status="stale",
                        reason="rule_run",
                    )
                )
                if page.status != "stale":
                    page.status = "stale"
                marked += 1
                _audit(
                    db, instance.id, "freshness_marked", actor=actor, target_type="page",
                    target_id=page.id,
                    detail={"rule_id": rule.id, "max_age_days": rule.max_age_days},
                )
            elif not is_stale and row is not None:
                db.delete(row)
                cleared += 1
                _audit(
                    db, instance.id, "freshness_cleared", actor=actor, target_type="page",
                    target_id=page.id, detail={"rule_id": rule.id, "reason": "rule_run"},
                )
    db.commit()
    return {"marked": marked, "cleared": cleared, "rules": len(rules)}


def clear_freshness(
    db: Session, instance: KBInstance, page_id: str, *, actor: str, reason: str = "accessed"
) -> int:
    """A card that is read or edited is fresh again; drop its stale marks."""
    rows = (
        db.query(KBResourceFreshness)
        .filter(
            KBResourceFreshness.instance_id == instance.id,
            KBResourceFreshness.page_id == page_id,
        )
        .all()
    )
    for row in rows:
        row.status = "cleared"
        row.reason = reason
        row.cleared_at = _now()
        db.delete(row)
    if rows:
        _audit(
            db, instance.id, "freshness_cleared", actor=actor, target_type="page",
            target_id=page_id, detail={"count": len(rows), "reason": reason},
        )
        db.commit()
    return len(rows)


# ----------------------------------------------------------------------
# Instance settings (governance flags)
# ----------------------------------------------------------------------
DEFAULT_GOVERNANCE_SETTINGS = {
    # Verify that a cited passage supports the sentence citing it. Off by
    # default because it costs one judge call per cited passage; a deployment
    # turns it on once it has a judge model it trusts.
    "verify_citations": False,
}


def get_governance_settings(db: Session, instance_id: str) -> Dict[str, Any]:
    row = db.get(KBInstanceSettings, instance_id)
    merged = dict(DEFAULT_GOVERNANCE_SETTINGS)
    if row and row.governance:
        merged.update({k: v for k, v in row.governance.items() if v is not None})
    return merged


def update_governance_settings(
    db: Session, instance: KBInstance, payload: Dict[str, Any], *, actor: str
) -> Dict[str, Any]:
    unknown = set(payload) - set(DEFAULT_GOVERNANCE_SETTINGS)
    if unknown:
        raise ValueError(f"unknown governance setting(s): {', '.join(sorted(unknown))}")
    current = get_governance_settings(db, instance.id)
    current.update(payload)
    row = db.get(KBInstanceSettings, instance.id)
    if row is None:
        row = KBInstanceSettings(instance_id=instance.id)
        db.add(row)
    row.governance = current
    row.updated_by = actor
    _audit(
        db, instance.id, "governance_settings_updated", actor=actor,
        target_type="instance", target_id=instance.id, detail=current,
    )
    db.commit()
    return current


# ----------------------------------------------------------------------
# Search settings
# ----------------------------------------------------------------------
DEFAULT_SEARCH_SETTINGS = {
    "mode": "hybrid",
    "lexical_weight": 0.4,
    "semantic_weight": 0.6,
    "rrf_k": 60,
    # Post-processing. Recency is off by default: it changes ordering, and a
    # deployment should turn it on deliberately after seeing an evaluation run.
    "recency_weight": 0.0,
    "field_boost": 0.0,
    "min_score_percentile": 0.0,
    # "auto" uses the local cross-encoder when one is configured and skips
    # silently when none is, so a deployment that has a reranker gets it and one
    # that does not is unaffected. It shipped as "off" and stayed off for months
    # with a working reranker on :8006 — a capability nobody switched on is a
    # capability nobody has.
    "rerank": "auto",
}


def get_search_settings(db: Session, instance_id: str) -> Dict[str, Any]:
    row = db.get(KBInstanceSettings, instance_id)
    merged = dict(DEFAULT_SEARCH_SETTINGS)
    if row and row.search:
        merged.update({k: v for k, v in row.search.items() if v is not None})
    return merged


def update_search_settings(
    db: Session, instance: KBInstance, payload: Dict[str, Any], *, actor: str
) -> Dict[str, Any]:
    allowed = {
        "mode", "lexical_weight", "semantic_weight", "rrf_k",
        "recency_weight", "field_boost", "min_score_percentile", "rerank",
    }
    unknown = set(payload) - allowed
    if unknown:
        raise ValueError(f"unknown search setting(s): {', '.join(sorted(unknown))}")
    if "mode" in payload and payload["mode"] not in {"hybrid", "lexical", "semantic"}:
        raise ValueError("mode must be hybrid, lexical or semantic")
    for key in ("lexical_weight", "semantic_weight", "recency_weight"):
        if key in payload and not (0 <= float(payload[key]) <= 1):
            raise ValueError(f"{key} must be between 0 and 1")
    if "field_boost" in payload and not (0 <= float(payload["field_boost"]) <= 1):
        raise ValueError("field_boost must be between 0 and 1 (1.0 is a hard filter)")
    if "min_score_percentile" in payload and not (0 <= float(payload["min_score_percentile"]) <= 0.9):
        raise ValueError("min_score_percentile must be between 0 and 0.9")
    if "rerank" in payload and payload["rerank"] not in {"off", "auto", "local"}:
        raise ValueError("rerank must be off, auto or local")
    if "rrf_k" in payload and int(payload["rrf_k"]) < 1:
        raise ValueError("rrf_k must be a positive integer")

    current = get_search_settings(db, instance.id)
    current.update(payload)
    row = db.get(KBInstanceSettings, instance.id)
    if row is None:
        row = KBInstanceSettings(instance_id=instance.id)
        db.add(row)
    row.search = current
    row.updated_by = actor
    _audit(
        db, instance.id, "search_settings_updated", actor=actor,
        target_type="instance", target_id=instance.id, detail=current,
    )
    db.commit()
    return current


# ----------------------------------------------------------------------
# Knowledge pulse
# ----------------------------------------------------------------------
AUDIT_ACTOR_KINDS = ("service", "human", "agent", "system")


def classify_actor(actor: Optional[str]) -> str:
    """Classify an audit actor into service / human / agent / system."""
    text = (actor or "").strip()
    if not text:
        return "system"
    if text.startswith("user:"):
        return "human"
    if text in {"system", "metamorph", "auto-accept", "demo-seed", "scheduler"}:
        return "system"
    if text in {"service", "api-key", "mcp"}:
        return "service"
    if text.startswith("agent:") or text.startswith("mcp:"):
        return "agent"
    # The legacy service key is stored verbatim; anything else that reaches
    # here is a caller we cannot attribute, which is worth seeing as its own
    # bucket rather than being silently folded into "system".
    return "service"


def instance_pulse(
    db: Session, instance_id: str, *, window_hours: int = 168, limit: int = 100
) -> Dict[str, Any]:
    since = _now() - timedelta(hours=max(1, window_hours))
    rows = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.instance_id == instance_id, KBAuditEvent.created_at >= since)
        .order_by(KBAuditEvent.created_at.desc())
        .limit(limit)
        .all()
    )
    counts: Dict[str, int] = {}
    actors: Dict[str, int] = {}
    events = []
    for row in rows:
        counts[row.event_type] = counts.get(row.event_type, 0) + 1
        kind = classify_actor(row.actor)
        actors[kind] = actors.get(kind, 0) + 1
        events.append(
            {
                "id": row.id,
                "at": row.created_at.isoformat() if row.created_at else None,
                "event": row.event_type,
                "actor": row.actor,
                "actor_kind": kind,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "detail": row.detail or {},
            }
        )
    return {
        "window_hours": window_hours,
        "counts_by_event": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
        "counts_by_actor_kind": actors,
        "events": events,
    }
