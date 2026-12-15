"""Score how strongly a document addresses each component of a framework.

The capability iomeval has and Metamorph lacked: a document is not only "what it
asserts", it is also "which strategic objectives it is evidence for, and how
strongly". This module produces that, with three properties iomeval does not have:

* **Bands are derived by code** (`bands.band_for`), never accepted from the model.
  The score is the measurement; the band is its interpretation, and it must be
  the same interpretation everywhere.
* **A score above PERIPHERAL carries the passage it rests on**, verified against
  the text the model actually read (`citation_check.quote_in_excerpt`). An
  unverifiable quote leaves the score but marks it unverified — coverage is kept,
  trust is not overstated.
* **A failed run is a failure, not a zero.** A reply that does not parse, names an
  unknown component, or is unavailable marks the run `failed` with the reason.
  A zero would read as "irrelevant" and libel a document the model never saw.

Every call goes through `services/kb/llm.py`, so it is recorded in `kb_llm_usage`
and resolves the instance's own model when one is configured.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBDocumentMapping,
    KBFramework,
    KBFrameworkComponent,
    KBMappingRun,
    KBInstance,
)
from app.services.kb import bands, frameworks

log = logging.getLogger(__name__)

MAX_COMPONENTS = 120
DEFAULT_MAX_TOKENS = 8000


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ----------------------------------------------------------------------
# Prompt
# ----------------------------------------------------------------------
RUBRIC = """## ROLE

You are a triage assistant supporting evaluation synthesis specialists. You are not
making a definitive judgement; you are helping them prioritise which reports are
worth an expert's attention for each component.

## TERMINOLOGY

{multilingual}
- Do not use the word "finding" in your own analysis: in evaluation reports it has
  a specific formal meaning and using it loosely causes confusion.

## TASK

For each component, assess how useful this report would be to someone synthesising
evidence on that component. Score each from 0.00 to 1.00.

## BANDS

{bands}

## CALIBRATION

Only 2 to 4 components should score 0.66 or above for a typical report. Before you
finalise: count how many components you scored at or above 0.66. If it is more than
4, revisit — you are almost certainly spreading relevance too thin. Adjust so the
scores reflect a true hierarchy.

## EVIDENCE

For every component you score at or above 0.34, quote VERBATIM a passage from the
text that supports the score. If nothing in the text supports it, return an empty
quote and score it below 0.34. Never invent a quote.

## OUTPUT

Return JSON only: {{"scores": [{{"component_code": "...", "score": 0.0,
"reasoning": "...", "quote": "..."}}]}} — one entry per component listed.
"""


def render_rubric() -> str:
    """The rubric with its band table, so the prompt and the code cannot drift."""
    from app.services.kb.prompts import MULTILINGUAL_RULE

    lines = []
    for band in bands.describe():
        lines.append(
            f"- **{band['name']}** ({band['lower']:.2f}–{band['upper']:.2f}): {band['description']}"
        )
    return RUBRIC.format(bands="\n".join(lines), multilingual=MULTILINGUAL_RULE)


def render_components(components: Sequence[Dict[str, Any]]) -> str:
    """Components as markdown, in the shape iomeval's prompts expect."""
    blocks = []
    by_id = {c["id"]: c for c in components}
    for component in components:
        header = f"## {component['code']}: {component['title']}"
        lines = [header]
        if component.get("parent_id") and component["parent_id"] in by_id:
            parent = by_id[component["parent_id"]]
            lines.append(f"**Parent:** {parent['code']} — {parent['title']}")
        if component.get("description"):
            lines.append(str(component["description"]))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ----------------------------------------------------------------------
# Document text selection (F3.3 hook)
# ----------------------------------------------------------------------
@dataclass
class DocumentText:
    """What the model will read, and which chunks it came from."""

    text: str
    chunk_ids: List[str] = field(default_factory=list)
    token_estimate: int = 0
    truncated: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "chunk_ids": self.chunk_ids,
            "token_estimate": self.token_estimate,
            "truncated": self.truncated,
            "chars": len(self.text),
        }


def document_text(
    db: Session, instance_id: str, document_id: str, *, budget_tokens: Optional[int] = None
) -> DocumentText:
    """The text a mapping run reads for one document.

    Uses the budgeted section selection when a budget is given, so the model reads
    the report's core sections rather than a whole PDF — cheaper, and focused on
    where a report states what matters.
    """
    if budget_tokens:
        from app.services.kb import section_select

        selection = section_select.select_sections(
            db, instance_id, document_id, budget_tokens=budget_tokens
        )
        return DocumentText(
            text=selection.text,
            chunk_ids=selection.chunk_ids,
            token_estimate=selection.token_estimate,
            truncated=selection.truncated,
        )

    from app.models.sql.kb import KBRegistryDocument

    document = db.get(KBRegistryDocument, document_id)
    if document is None or document.instance_id != instance_id:
        raise KeyError("document not found")
    text = (document.content_text or document.snippet or "").strip()
    return DocumentText(text=text, chunk_ids=[], token_estimate=len(text) // 4)


# ----------------------------------------------------------------------
# Reply validation
# ----------------------------------------------------------------------
class MappingError(RuntimeError):
    """A mapping run could not produce a trustworthy result."""


@dataclass
class Scored:
    component_code: str
    score: float
    band: str
    reasoning: str
    quote: str
    evidence: Dict[str, Any] = field(default_factory=dict)


def parse_scores(
    payload: Any, components: Sequence[Dict[str, Any]]
) -> List[Scored]:
    """Validate a model reply against the component list.

    Unknown component codes are an error, not ignored: a reply naming a component
    that does not exist means the model misread the vocabulary, and silently
    dropping it would make a partial result look complete.
    """
    if not isinstance(payload, dict):
        raise MappingError("model reply was not a JSON object")
    raw_scores = payload.get("scores")
    if not isinstance(raw_scores, list):
        raise MappingError("model reply has no 'scores' array")

    known = {c["code"].upper(): c for c in components}
    seen: Dict[str, Scored] = {}
    for item in raw_scores:
        if not isinstance(item, dict):
            continue
        code = str(item.get("component_code") or "").strip().upper()
        if not code:
            continue
        if code not in known:
            raise MappingError(f"model returned unknown component code {code!r}")
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            raise MappingError(f"component {code} has a non-numeric score")
        score = min(1.0, max(0.0, score))
        seen[code] = Scored(
            component_code=code,
            score=score,
            band=bands.band_for(score),
            reasoning=str(item.get("reasoning") or "")[:4000],
            quote=str(item.get("quote") or "")[:2000],
        )
    if not seen:
        raise MappingError("model returned no usable scores")

    missing = [c["code"] for c in components if c["code"].upper() not in seen]
    if missing:
        # A partial reply is a failure: the components it skipped would be
        # indistinguishable from ones scored zero.
        raise MappingError(
            f"model omitted {len(missing)} of {len(components)} components "
            f"(first: {missing[0]})"
        )
    return [seen[c["code"].upper()] for c in components]


# ----------------------------------------------------------------------
# Evidence verification
# ----------------------------------------------------------------------
def attach_evidence(
    scored: Scored, *, text: str, document_id: str, chunks: Optional[List[Any]] = None
) -> None:
    """Verify the model's quote against the text it was given.

    The score is kept even when the quote is unverifiable — the model did see the
    text — but the mapping is marked unverified so a reader is not told more than
    the system can support.
    """
    from app.services.kb.citation_check import quote_in_excerpt

    verified: Optional[bool]
    reason: Optional[str] = None
    chunk_id: Optional[str] = None
    if not scored.quote.strip():
        verified = False
        reason = "no quote supplied"
    else:
        verified = quote_in_excerpt(scored.quote, text)
        if not verified:
            reason = "quote not found in the text supplied to the model"
        elif chunks:
            chunk_id = _chunk_containing(scored.quote, chunks)

    scored.evidence = {
        "quote": scored.quote,
        "verified": bool(verified),
        "reason": reason,
        "document_id": document_id,
        "chunk_id": chunk_id,
    }


def _chunk_containing(quote: str, chunks: Sequence[Any]) -> Optional[str]:
    from app.services.kb.citation_check import quote_in_excerpt

    for chunk in chunks:
        if quote_in_excerpt(quote, getattr(chunk, "content", "") or ""):
            return getattr(chunk, "id", None)
    return None


# ----------------------------------------------------------------------
# Running
# ----------------------------------------------------------------------
def create_run(
    db: Session,
    instance: KBInstance,
    *,
    framework_id: str,
    document_ids: List[str],
    config: Optional[Dict[str, Any]] = None,
    scope: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    framework = frameworks._framework(db, instance.id, framework_id)
    if framework.status != "published":
        raise ValueError(
            f"framework {framework.slug} v{framework.version} is {framework.status}; "
            "publish it before scoring against it"
        )
    run = KBMappingRun(
        instance_id=instance.id,
        framework_id=framework.id,
        status="queued",
        scope={**(scope or {}), "document_ids": document_ids},
        config=config or {},
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run.as_dict()


def _call_model(
    *, rubric: str, components_md: str, text: str, instance_id: str, model: Optional[str],
    actor: str,
) -> Optional[Tuple[Any, str]]:
    """One mapping call: ``(parsed JSON, model actually used)`` or None.

    The resolved model is returned alongside the reply because ``llm.chat`` picks
    it (an instance provider row wins over the process default). Storing the
    caller's ``None`` would make every mapping row's ``model`` column empty, which
    is exactly the provenance a re-run comparison needs.
    """
    from app.services.kb import llm

    completion = llm.chat(
        [
            {"role": "system", "content": f"## Report to analyse\n\n{text}"},
            {"role": "user", "content": f"{rubric}\n\n## Components\n\n{components_md}"},
        ],
        model=model,
        temperature=0.0,
        json_mode=True,
        operation="mapping",
        instance_id=instance_id,
        actor=actor,
        max_tokens=DEFAULT_MAX_TOKENS,
        cache_prefix=True,
    )
    if completion is None:
        return None
    parsed = llm.parse_json(completion.text)
    if parsed is None:
        raise MappingError(f"model reply was not JSON: {completion.text[:200]!r}")
    return parsed, completion.model


def _leading(scored: Sequence[Scored], *, threshold: float, limit: int = 3) -> List[str]:
    """The components that scored at or above the threshold, strongest first.

    The run summary calls this "top". Taking the first three in component order
    made it read as a ranking while being an artefact of the vocabulary's order —
    the strongest component could be missing from its own summary.
    """
    above = [item for item in scored if item.score >= threshold]
    ranked = sorted(above, key=lambda item: item.score, reverse=True)
    return [item.component_code for item in ranked[:limit]]


def score_document(
    db: Session,
    instance: KBInstance,
    *,
    run_id: str,
    document_id: str,
    components: List[Dict[str, Any]],
    text: DocumentText,
    model: Optional[str] = None,
    actor: str = "system",
    chunks: Optional[List[Any]] = None,
    threshold: Optional[float] = None,
    verify_evidence: bool = True,
) -> List[Scored]:
    """Score one document against one component list and persist the mappings."""
    rubric = render_rubric()
    reply = _call_model(
        rubric=rubric,
        components_md=render_components(components),
        text=text.text,
        instance_id=instance.id,
        model=model,
        actor=actor,
    )
    if reply is None:
        raise MappingError("model unavailable")
    payload, used_model = reply

    scored = parse_scores(payload, components)
    framework_id = db.get(KBMappingRun, run_id).framework_id
    by_code = {c["code"].upper(): c["id"] for c in components}

    for item in scored:
        if verify_evidence and bands.at_least(item.band, bands.PERIPHERAL):
            attach_evidence(item, text=text.text, document_id=document_id, chunks=chunks)
        else:
            item.evidence = {
                "verified": None,
                "reason": "score below the evidence threshold",
                "document_id": document_id,
            }
        db.add(
            KBDocumentMapping(
                instance_id=instance.id,
                document_id=document_id,
                framework_id=framework_id,
                component_id=by_code[item.component_code],
                run_id=run_id,
                score=item.score,
                band=item.band,
                reasoning=item.reasoning,
                evidence=item.evidence,
                model=used_model,
            )
        )
    db.commit()
    return scored


def run_mapping(
    db: Session,
    instance: KBInstance,
    run_id: str,
    *,
    level: Optional[int] = None,
    component_ids: Optional[List[str]] = None,
    budget_tokens: Optional[int] = None,
    narrow: Optional[Dict[str, Any]] = None,
    model: Optional[str] = None,
    actor: str = "system",
    threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute a run: select components, score each document, summarise.

    ``narrow`` implements coarse-to-fine: score the coarse level, take the top
    component(s) at or above the threshold, follow the crosswalk, then score only
    the linked fine components. Without it, the run scores the component set
    exactly as given.
    """
    run = db.get(KBMappingRun, run_id)
    if run is None or run.instance_id != instance.id:
        raise KeyError("run not found")
    framework = db.get(KBFramework, run.framework_id)
    run.status = "running"
    db.commit()

    cut = threshold
    if cut is None:
        cut = (framework.settings or {}).get("relevant_threshold") or bands.DEFAULT_RELEVANT_THRESHOLD

    document_ids = list((run.scope or {}).get("document_ids") or [])
    error: Optional[str] = None
    per_document: List[Dict[str, Any]] = []
    all_scores: List[float] = []
    unverified = 0
    scored_count = 0

    try:
        if component_ids:
            selected = [
                c for c in frameworks.components(db, instance.id, framework.id)
                if c["id"] in set(component_ids)
            ]
        elif level is not None:
            selected = frameworks.components(db, instance.id, framework.id, level=level)
        else:
            selected = frameworks.components(db, instance.id, framework.id)
        if not selected:
            raise MappingError("no components selected for this run")

        for document_id in document_ids:
            text = document_text(db, instance.id, document_id, budget_tokens=budget_tokens)
            if not text.text.strip():
                raise MappingError(f"document {document_id} has no text to score")
            chunks = _chunks_for(db, instance.id, document_id)

            coarse = selected
            narrowed = False
            if narrow:
                coarse_level = int(narrow.get("coarse_level", 1))
                coarse = [
                    c for c in selected if c["level"] == coarse_level
                ] or frameworks.components(db, instance.id, framework.id, level=coarse_level)
                coarse_scored = score_document(
                    db, instance, run_id=run.id, document_id=document_id,
                    components=coarse[:MAX_COMPONENTS], text=text, model=model,
                    actor=actor, chunks=chunks, threshold=cut,
                )
                top = [
                    s.component_code
                    for s in sorted(coarse_scored, key=lambda s: s.score, reverse=True)
                    if s.score >= float(cut)
                ][: int(narrow.get("from_top", 1))]
                if not top:
                    per_document.append(
                        {"document_id": document_id, "narrowed": False,
                         "reason": "no coarse component reached the threshold",
                         "coarse": [s.component_code for s in coarse_scored]}
                    )
                    all_scores.extend(s.score for s in coarse_scored)
                    scored_count += len(coarse_scored)
                    continue
                top_ids = [
                    c["id"] for c in frameworks.components(db, instance.id, framework.id)
                    if c["code"].upper() in {t.upper() for t in top}
                ]
                fine_ids = frameworks.successors(db, instance.id, top_ids)
                fine = [
                    c for c in frameworks.components(db, instance.id, framework.id)
                    if c["id"] in set(fine_ids)
                ]
                if not fine:
                    per_document.append(
                        {"document_id": document_id, "narrowed": True,
                         "reason": "no linked fine components", "coarse": top}
                    )
                    all_scores.extend(s.score for s in coarse_scored)
                    scored_count += len(coarse_scored)
                    continue
                selected_for_doc = fine
                narrowed = True
            else:
                coarse_scored = []
                selected_for_doc = coarse

            scored = score_document(
                db, instance, run_id=run.id, document_id=document_id,
                components=selected_for_doc[:MAX_COMPONENTS], text=text, model=model,
                actor=actor, chunks=chunks, threshold=cut,
            )
            all_scores.extend(s.score for s in scored)
            all_scores.extend(s.score for s in coarse_scored)
            scored_count += len(scored) + len(coarse_scored)
            unverified += sum(
                1 for s in list(scored) + list(coarse_scored)
                if s.evidence.get("verified") is False
            )
            per_document.append(
                {
                    "document_id": document_id,
                    "narrowed": narrowed,
                    "components": len(selected_for_doc),
                    "top": _leading(scored, threshold=float(cut)),
                    "text": text.as_dict(),
                }
            )
    except MappingError as exc:
        error = str(exc)
    except Exception as exc:  # a document-level failure must be recorded
        error = f"{type(exc).__name__}: {exc}"[:500]

    inflation = bands.inflation_suspected(all_scores, threshold=float(cut))
    run.status = "failed" if error else "complete"
    run.error = error
    run.finished_at = _now()
    run.summary = {
        "documents": len(per_document),
        "scores": scored_count,
        "unverified_evidence": unverified,
        "threshold": float(cut),
        "bands": bands.distribution(all_scores),
        "inflation": inflation,
        "per_document": per_document,
    }
    db.commit()
    db.refresh(run)
    return run.as_dict()


def _chunks_for(db: Session, instance_id: str, document_id: str) -> List[Any]:
    from app.models.sql.kb import KBChunk

    return (
        db.query(KBChunk)
        .filter(KBChunk.instance_id == instance_id, KBChunk.document_id == document_id)
        .order_by(KBChunk.chunk_index)
        .all()
    )


# ----------------------------------------------------------------------
# Reading results
# ----------------------------------------------------------------------
def _document_titles(db: Session, instance_id: str, document_ids: Sequence[str]) -> Dict[str, str]:
    from app.models.sql.kb import KBRegistryDocument

    ids = [doc_id for doc_id in set(document_ids) if doc_id]
    if not ids:
        return {}
    rows = (
        db.query(KBRegistryDocument.id, KBRegistryDocument.title)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.id.in_(ids),
        )
        .all()
    )
    return {row.id: row.title for row in rows}


def _component_labels(db: Session, component_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    ids = [component_id for component_id in set(component_ids) if component_id]
    if not ids:
        return {}
    rows = (
        db.query(KBFrameworkComponent.id, KBFrameworkComponent.code, KBFrameworkComponent.title)
        .filter(KBFrameworkComponent.id.in_(ids))
        .all()
    )
    return {row.id: {"code": row.code, "title": row.title} for row in rows}


def document_mappings(
    db: Session, instance_id: str, document_id: str, *, run_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Scores for one document, enriched with the component it was scored against.

    The raw mapping row holds a component id; a reader of the document needs the
    component code and title, or the score is a number against an opaque id.
    """
    query = db.query(KBDocumentMapping).filter(
        KBDocumentMapping.instance_id == instance_id,
        KBDocumentMapping.document_id == document_id,
    )
    if run_id:
        query = query.filter(KBDocumentMapping.run_id == run_id)
    rows = query.order_by(KBDocumentMapping.score.desc()).all()
    labels = _component_labels(db, [row.component_id for row in rows])
    titles = _document_titles(db, instance_id, [document_id])
    out: List[Dict[str, Any]] = []
    for row in rows:
        data = row.as_dict()
        label = labels.get(row.component_id) or {}
        data["component_code"] = label.get("code")
        data["component_title"] = label.get("title")
        data["document_title"] = titles.get(row.document_id)
        out.append(data)
    return out


def component_documents(
    db: Session,
    instance_id: str,
    component_id: str,
    *,
    min_band: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Documents scored against one component — the question the capability exists for."""
    query = db.query(KBDocumentMapping).filter(
        KBDocumentMapping.instance_id == instance_id,
        KBDocumentMapping.component_id == component_id,
    )
    if min_band:
        allowed = [b for b in bands.BANDS if bands.at_least(b, min_band)]
        query = query.filter(KBDocumentMapping.band.in_(allowed))
    rows = query.order_by(KBDocumentMapping.score.desc()).limit(limit).all()
    titles = _document_titles(db, instance_id, [row.document_id for row in rows])
    out: List[Dict[str, Any]] = []
    for row in rows:
        data = row.as_dict()
        data["document_title"] = titles.get(row.document_id)
        out.append(data)
    return out
