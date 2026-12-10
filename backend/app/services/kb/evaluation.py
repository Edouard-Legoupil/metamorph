"""Evaluation: measuring whether the output is any good.

Metamorph's test suite proves the code does what the code says. It does not prove
a card section is *useful*, that retrieval found the right document, or that a
model change helped. This module is the harness that answers those questions, and
it is the reason every later retrieval or generation change in this work can carry
a number instead of an opinion.

Shape
-----
A **dataset** holds cases (inputs only). An **experiment** binds a dataset to a
definition of "good" and a run configuration. A **run** executes the experiment
against the live services and stores one **result** per case.

Two rules that matter:

* **The runner calls the real services** — ``search.hybrid_search``,
  ``narrative`` generation, ``extraction`` — so a change to any of them changes
  the experiment. Reimplementing the logic here would measure a copy.
* **A judge that fails is a run error, not a zero.** A model reply that does not
  parse to the verdict schema marks the run ``failed`` and writes no result rows;
  a zero would quietly look like bad output and libel a working system.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBEvalCase,
    KBEvalDataset,
    KBEvalExperiment,
    KBEvalResult,
    KBEvalRun,
    KBInstance,
    KBWikiPage,
)

log = logging.getLogger(__name__)

CAPABILITIES = ("retrieval", "card_section", "extraction")
VERDICTS = ("supported", "partially_supported", "unsupported", "cannot_assess")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CaseIn(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    expected: Dict[str, Any] = Field(default_factory=dict)
    filters: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    notes: Optional[str] = None


class JudgeVerdict(BaseModel):
    """The only shape a judge reply may take."""

    score: float = Field(ge=0.0, le=1.0)
    rationale: str = ""
    supported: List[str] = Field(default_factory=list)
    unsupported_claims: List[str] = Field(default_factory=list)


# ----------------------------------------------------------------------
# Datasets and cases
# ----------------------------------------------------------------------
def create_dataset(
    db: Session,
    instance: KBInstance,
    *,
    name: str,
    capability: str,
    description: Optional[str] = None,
    cases: Optional[List[CaseIn]] = None,
    origin: str = "human",
    actor: str = "system",
) -> Dict[str, Any]:
    if capability not in CAPABILITIES:
        raise ValueError(f"capability must be one of {', '.join(CAPABILITIES)}")
    name = (name or "").strip()
    if not name:
        raise ValueError("a dataset needs a name")

    dataset = KBEvalDataset(
        instance_id=instance.id,
        name=name,
        capability=capability,
        description=description,
        created_by=actor,
    )
    db.add(dataset)
    db.flush()
    for case in cases or []:
        db.add(
            KBEvalCase(
                instance_id=instance.id,
                dataset_id=dataset.id,
                capability=capability,
                query=case.query,
                filters=case.filters,
                expected=case.expected,
                tags=case.tags,
                notes=case.notes,
                origin=origin,
            )
        )
    db.commit()
    db.refresh(dataset)
    data = dataset.as_dict()
    data["case_count"] = len(cases or [])
    return data


def list_datasets(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBEvalDataset)
        .filter(KBEvalDataset.instance_id == instance_id)
        .order_by(KBEvalDataset.created_at.desc())
        .all()
    )
    out = []
    for row in rows:
        data = row.as_dict()
        data["case_count"] = (
            db.query(KBEvalCase).filter(KBEvalCase.dataset_id == row.id).count()
        )
        out.append(data)
    return out


def list_cases(db: Session, instance_id: str, dataset_id: str) -> List[Dict[str, Any]]:
    dataset = _dataset(db, instance_id, dataset_id)
    rows = (
        db.query(KBEvalCase)
        .filter(KBEvalCase.dataset_id == dataset.id)
        .order_by(KBEvalCase.created_at, KBEvalCase.id)
        .all()
    )
    return [row.as_dict() for row in rows]


def _dataset(db: Session, instance_id: str, dataset_id: str) -> KBEvalDataset:
    row = db.get(KBEvalDataset, dataset_id)
    if row is None or row.instance_id != instance_id:
        raise KeyError("dataset not found")
    return row


# ----------------------------------------------------------------------
# Experiments
# ----------------------------------------------------------------------
DEFAULT_CONFIG: Dict[str, Any] = {
    "mode": "hybrid",
    "limit": 5,
    "judge_threshold": 0.7,
    # The judge must not be the generating model unless the deployment has only
    # one; when it is, the run records circular=true rather than hiding it.
    "judge_model": None,
    "model": None,
}


def create_experiment(
    db: Session,
    instance: KBInstance,
    *,
    dataset_id: str,
    name: str,
    config: Optional[Dict[str, Any]] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    dataset = _dataset(db, instance.id, dataset_id)
    merged = dict(DEFAULT_CONFIG)
    merged.update({k: v for k, v in (config or {}).items() if v is not None})
    if "judge_threshold" in merged and not (0 <= float(merged["judge_threshold"]) <= 1):
        raise ValueError("judge_threshold must be between 0 and 1")
    row = KBEvalExperiment(
        instance_id=instance.id,
        dataset_id=dataset.id,
        name=(name or "").strip() or f"{dataset.name} experiment",
        config=merged,
        created_by=actor,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.as_dict()


def list_experiments(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBEvalExperiment)
        .filter(KBEvalExperiment.instance_id == instance_id)
        .order_by(KBEvalExperiment.created_at.desc())
        .all()
    )
    return [row.as_dict() for row in rows]


# ----------------------------------------------------------------------
# Running
# ----------------------------------------------------------------------
JUDGE_SYSTEM = (
    "You are judging whether a knowledge-base output is supported by the evidence "
    "it cites. Reply with JSON only: "
    '{"score": 0..1, "rationale": str, "supported": [str], "unsupported_claims": [str]}. '
    "Score 1 when every claim is supported by the cited evidence and the expected "
    "points are present; 0 when the output is unsupported or empty."
)


def _judge(prompt: str, *, config: Dict[str, Any], instance_id: str) -> JudgeVerdict:
    """Ask the judge model. Raises ``JudgeError`` when it cannot produce a verdict."""
    from app.services.kb import llm

    completion = llm.chat(
        [
            {"role": "system", "content": JUDGE_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        model=config.get("judge_model"),
        json_mode=True,
        operation="judge",
        instance_id=instance_id,
    )
    if completion is None:
        raise JudgeError("judge model unavailable")
    parsed = llm.parse_json(completion.text)
    if parsed is None:
        raise JudgeError(f"judge reply was not JSON: {completion.text[:160]!r}")
    try:
        return JudgeVerdict(
            score=parsed.get("score"),
            rationale=str(parsed.get("rationale") or ""),
            supported=list(parsed.get("supported") or []),
            unsupported_claims=list(parsed.get("unsupported_claims") or []),
        )
    except Exception as exc:
        raise JudgeError(f"judge verdict invalid: {exc}") from exc


class JudgeError(RuntimeError):
    pass


def _retrieval_case(db: Session, instance: KBInstance, case: KBEvalCase,
                    config: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.kb import search

    outcome = search.hybrid_search(
        db,
        instance.id,
        case.query,
        limit=int(config.get("limit", 5)),
        mode=config.get("mode"),
        settings={"mode": config.get("mode") or "hybrid"},
    )
    got = [
        hit.get("document_id") or hit.get("page_id")
        for hit in outcome.get("results", [])
        if hit.get("kind") == "document" or hit.get("document_id")
    ]
    expected = [d for d in (case.expected.get("doc_ids") or []) if d]
    hits = sum(1 for doc in expected if doc in got)
    recall = hits / len(expected) if expected else 0.0
    # Reciprocal rank of the first expected document.
    rr = 0.0
    for rank, doc in enumerate(got, start=1):
        if doc in expected:
            rr = 1.0 / rank
            break
    return {
        "score": round(0.5 * recall + 0.5 * rr, 4),
        "verdict": {"recall": recall, "reciprocal_rank": round(rr, 4),
                    "expected": expected, "returned": got[:20],
                    "degraded": outcome.get("degraded")},
        "output": {"results": outcome.get("results", [])[:20]},
    }


def _card_section_case(db: Session, instance: KBInstance, case: KBEvalCase,
                      config: Dict[str, Any]) -> Dict[str, Any]:
    """Regenerate one section with the real pipeline and judge it.

    Calls ``service.regenerate_section`` — the same function the UI's
    "regenerate" button calls — so the experiment measures production output.
    """
    from app.services.kb import service

    page_id = (case.filters or {}).get("page_id")
    section_key = (case.filters or {}).get("section_key") or case.query
    if not page_id:
        raise ValueError("card_section case needs filters.page_id")
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance.id:
        raise ValueError("card_section case page_id is not a card in this instance")
    if section_key not in (page.sections or {}):
        raise ValueError(f"card has no section {section_key!r}")

    service.regenerate_section(
        db, instance, page_id, section_key, force=True, actor="evaluation"
    )
    db.refresh(page)
    rendered = (page.sections or {}).get(section_key) or {}
    body = (rendered or {}).get("content") or ""
    mode = (rendered or {}).get("mode")
    sources = (rendered or {}).get("source_document_ids") or []
    markers = sorted({int(m) for m in re.findall(r"\[(\d+)\]", body)})
    citations = {
        "resolved": [m for m in markers if 1 <= m <= len(sources)],
        "dangling": [m for m in markers if m < 1 or m > len(sources)],
        "mode": mode,
    }

    expected_points = case.expected.get("points") or []
    if mode != "narrative" or not body.strip():
        # A gap or facts rendering has no claims to judge; score it on coverage
        # of the expected points and say why it was not judged.
        covered = sum(1 for point in expected_points if point.lower() in body.lower())
        score = covered / len(expected_points) if expected_points else 0.0
        return {
            "score": round(score, 4),
            "verdict": {"kind": mode, "coverage": round(score, 4),
                        "note": "no narrative; scored on coverage only",
                        "citations": citations},
            "output": {"content": body[:2000], "citations": citations},
        }

    prompt = (
        f"SECTION: {section_key}\n"
        f"EXPECTED POINTS: {expected_points}\n"
        f"OUTPUT:\n{body}\n\n"
        f"RESOLVED CITATIONS: {citations['resolved']}\n"
        f"DANGLING CITATIONS: {citations['dangling']}\n"
    )
    verdict = _judge(prompt, config=config, instance_id=instance.id)
    return {
        "score": verdict.score,
        "verdict": {**verdict.model_dump(), "citations": citations},
        "output": {"content": body[:4000], "citations": citations},
    }


def _extraction_case(db: Session, instance: KBInstance, case: KBEvalCase,
                     config: Dict[str, Any]) -> Dict[str, Any]:
    """Run extraction on a fixture text and compare to expected triples."""
    from app.services.kb import extraction, service

    ontology = service.ontology_document(db, instance.id)
    outcome = extraction.extract_document(
        case.query, ontology, document_title=case.notes or "eval", mode="rules"
    )
    got = {
        (t["subject"].lower(), t["predicate"].lower(), t["object"].lower())
        for t in outcome.triples
    }
    expected = {
        (t.get("subject", "").lower(), t.get("predicate", "").lower(), t.get("object", "").lower())
        for t in (case.expected.get("triples") or [])
        if t.get("subject")
    }
    matched = len(got & expected)
    precision = matched / len(got) if got else 0.0
    recall = matched / len(expected) if expected else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "score": round(f1, 4),
        "verdict": {"precision": round(precision, 4), "recall": round(recall, 4),
                    "matched": matched, "expected": len(expected), "got": len(got)},
        "output": {"triples": outcome.triples[:50],
                   "stats": (outcome.as_dict().get("stats") or {})},
    }


_RUNNERS = {
    "retrieval": _retrieval_case,
    "card_section": _card_section_case,
    "extraction": _extraction_case,
}


def run_experiment(
    db: Session,
    instance: KBInstance,
    experiment_id: str,
    *,
    actor: str = "system",
) -> Dict[str, Any]:
    """Execute every case and persist one result per case.

    Synchronous on purpose: an experiment is an operator action on a small
    dataset, and a background queue would need its own failure handling. A run
    is recorded as ``running`` before the first case so a crash mid-run is
    visible rather than leaving a phantom ``queued`` row.
    """
    experiment = db.get(KBEvalExperiment, experiment_id)
    if experiment is None or experiment.instance_id != instance.id:
        raise KeyError("experiment not found")
    dataset = db.get(KBEvalDataset, experiment.dataset_id)
    cases = (
        db.query(KBEvalCase)
        .filter(KBEvalCase.dataset_id == dataset.id)
        .order_by(KBEvalCase.created_at, KBEvalCase.id)
        .all()
    )
    if not cases:
        raise ValueError("the experiment's dataset has no cases")

    config = dict(DEFAULT_CONFIG)
    config.update(experiment.config or {})
    runner = _RUNNERS.get(dataset.capability)
    if runner is None:
        raise ValueError(f"no runner for capability {dataset.capability!r}")

    run = KBEvalRun(
        instance_id=instance.id,
        experiment_id=experiment.id,
        status="running",
        summary={"model": config.get("model"), "judge_model": config.get("judge_model")},
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    results: List[KBEvalResult] = []
    threshold = float(config.get("judge_threshold", 0.7))
    error: Optional[str] = None
    try:
        for case in cases:
            started = time.perf_counter()
            try:
                outcome = runner(db, instance, case, config)
            except JudgeError as exc:
                # A judge failure poisons the run: stop, record why, write no
                # zero-scored rows for the remaining cases.
                error = f"judge failed on case {case.id}: {exc}"
                break
            except Exception as exc:  # a case-level error is recorded, not fatal
                failed = KBEvalResult(
                    instance_id=instance.id,
                    run_id=run.id,
                    case_id=case.id,
                    score=None,
                    passed=False,
                    verdict={},
                    output={},
                    error=f"{type(exc).__name__}: {exc}"[:500],
                    latency_ms=int((time.perf_counter() - started) * 1000),
                )
                db.add(failed)
                # Count it as a case that ran and failed: excluding it from the
                # summary made a run of one failing case report "0 cases scored"
                # with no error, which reads as success with no data.
                results.append(failed)
                continue
            latency = int((time.perf_counter() - started) * 1000)
            result = KBEvalResult(
                instance_id=instance.id,
                run_id=run.id,
                case_id=case.id,
                score=outcome.get("score"),
                passed=bool((outcome.get("score") or 0) >= threshold),
                verdict=outcome.get("verdict") or {},
                output=outcome.get("output") or {},
                latency_ms=latency,
            )
            db.add(result)
            results.append(result)
        db.commit()
    except Exception as exc:
        db.rollback()
        error = f"{type(exc).__name__}: {exc}"[:500]

    scored = [r for r in results if r.score is not None]
    summary = {
        "capability": dataset.capability,
        "cases": len(cases),
        "scored": len(scored),
        "passed": sum(1 for r in scored if r.passed),
        "failed_cases": sum(1 for r in results if r.score is None),
        "errors": [r.error for r in results if r.error][:10],
        "mean_score": round(sum(r.score for r in scored) / len(scored), 4) if scored else None,
        "model": config.get("model"),
        "judge_model": config.get("judge_model"),
        "circular": bool(
            config.get("judge_model")
            and config.get("model")
            and config["judge_model"] == config["model"]
        ),
    }
    run.status = "failed" if error or not scored else "complete"
    run.error = error
    run.summary = summary
    run.finished_at = _now()
    db.commit()
    db.refresh(run)
    data = run.as_dict()
    data["results"] = [r.as_dict() for r in results]
    return data


def list_runs(db: Session, instance_id: str, *, experiment_id: Optional[str] = None) -> List[Dict[str, Any]]:
    query = db.query(KBEvalRun).filter(KBEvalRun.instance_id == instance_id)
    if experiment_id:
        query = query.filter(KBEvalRun.experiment_id == experiment_id)
    return [row.as_dict() for row in query.order_by(KBEvalRun.started_at.desc()).limit(200).all()]


def get_run(db: Session, instance_id: str, run_id: str) -> Dict[str, Any]:
    run = db.get(KBEvalRun, run_id)
    if run is None or run.instance_id != instance_id:
        raise KeyError("run not found")
    data = run.as_dict()
    results = (
        db.query(KBEvalResult)
        .filter(KBEvalResult.run_id == run.id)
        .order_by(KBEvalResult.created_at)
        .all()
    )
    data["results"] = [r.as_dict() for r in results]
    return data
