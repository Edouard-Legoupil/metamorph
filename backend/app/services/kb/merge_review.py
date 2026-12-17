"""Second-turn model review of similarity-based merge candidates.

Name similarity finds candidates; it cannot decide identity. Two strings can be
0.88 similar and still name different things — "Chad Annual Results Report
2025" and "Colombia Annual Results Report 2025", "African Development Bank" and
"African Development Fund". A merge proposal therefore gets a second turn: a
model is asked whether the two nodes refer to the same entity, given only their
type and names (plus optional context), before the proposal may enter the
curation queue.

The review is deliberately conservative:

* ``merge`` — the two names refer to the same entity; the proposal may be
  queued, with the model's rationale kept on it.
* ``distinct`` — the names refer to different things; no proposal is made and
  the decision is audited.
* ``uncertain`` or no usable reply (model unavailable, non-JSON, unknown
  verdict) — no proposal is made; the candidate stays a low-confidence flag on
  the entity and the reason is audited.

The prompt is domain-agnostic: the entity type is whatever the selected ontology
says, not a hardcoded IATI or humanitarian vocabulary. Every call goes through
:mod:`app.services.kb.llm`, so usage is recorded with the other model calls.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

VERDICTS = ("merge", "distinct", "uncertain")
UNREVIEWED = "unreviewed"

SYSTEM_PROMPT = (
    "You decide whether two knowledge-graph nodes refer to the same real-world "
    "entity and should be merged. Similar spelling is not evidence: two "
    "different countries, organisations, documents, places or people can have "
    "near-identical names, and a qualifier such as a year, a parent, a unit or "
    "an identifier usually makes them distinct. "
    "Reply with JSON only, no prose: "
    '{"verdict": "merge|distinct|uncertain", "rationale": str}. '
    "Use merge only when both names clearly denote the same thing; distinct "
    "when they clearly denote different things; uncertain when the names alone "
    "do not settle it."
)


def available(instance_id: Optional[str] = None, db: Optional[Any] = None) -> bool:
    """Whether a review model is configured for this instance or deployment.

    Mirrors the environment fallback used by extraction: a deployment with no
    model endpoint configured must not make a network call per candidate, and a
    model server is an enhancement, not a hard dependency. An instance-level
    provider row is also honoured when ``db`` is supplied.
    """
    if os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_API_BASE"):
        return True
    if instance_id and db is not None:
        try:
            from app.models.sql.kb import KBModelProvider

            return (
                db.query(KBModelProvider)
                .filter(
                    KBModelProvider.instance_id == instance_id,
                    KBModelProvider.kind == "llm",
                )
                .first()
                is not None
            )
        except Exception as exc:  # a missing table must not break indexing
            log.debug("merge review provider lookup failed: %s", exc)
    return False


def build_prompt(
    source_name: str,
    target_name: str,
    entity_type: str,
    *,
    context: Optional[str] = None,
) -> str:
    lines = [
        f"Entity type: {entity_type or 'unknown'}",
        f"New node name: {source_name}",
        f"Existing node name: {target_name}",
    ]
    if context:
        lines.append("Additional context (may be empty):")
        lines.append(str(context)[:2000])
    return "\n".join(lines)


def review(
    source_name: str,
    target_name: str,
    entity_type: str,
    *,
    instance_id: Optional[str] = None,
    actor: Optional[str] = None,
    context: Optional[str] = None,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """Ask the review model whether two similar names denote the same thing.

    Never raises. The returned dict always carries ``verdict`` (one of
    :data:`VERDICTS` or ``unreviewed``), ``rationale`` and ``checked``; an
    unusable reply returns ``unreviewed`` with the reason so the caller can
    decline to queue a similarity-only merge.
    """
    from app.services.kb import llm

    completion = llm.chat(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_prompt(
                    source_name, target_name, entity_type, context=context
                ),
            },
        ],
        temperature=0.0,
        timeout=timeout,
        json_mode=True,
        operation="merge_review",
        instance_id=instance_id,
        actor=actor,
    )
    if completion is None:
        return {
            "verdict": UNREVIEWED,
            "rationale": "review model unavailable",
            "checked": False,
            "model": None,
        }
    parsed = llm.parse_json(completion.text)
    if parsed is None:
        return {
            "verdict": UNREVIEWED,
            "rationale": "review reply was not JSON",
            "checked": False,
            "model": completion.model,
        }
    verdict = str(parsed.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return {
            "verdict": UNREVIEWED,
            "rationale": f"review verdict invalid: {verdict or 'missing'}",
            "checked": False,
            "model": completion.model,
        }
    rationale = str(parsed.get("rationale") or "").strip()[:1000]
    return {
        "verdict": verdict,
        "rationale": rationale,
        "checked": True,
        "model": completion.model,
    }
