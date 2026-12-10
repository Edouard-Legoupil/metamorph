"""Propose evaluation cases from what an instance already holds.

The bottleneck on an evaluation harness is never the runner, it is the labelling.
This module lowers the cost of the first forty cases by proposing drafts from the
instance's own data: a card title becomes a question, its source documents become
the expected retrieval set, its entity becomes an extraction case. Every proposal
is marked ``origin="seeded"`` and is a **draft** — a human reviews and corrects it,
because a machine-generated expectation measuring a machine is a closed loop.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import KBEntity, KBRegistryDocument, KBWikiPage
from app.services.kb import evaluation

log = logging.getLogger(__name__)


def propose_retrieval_cases(db: Session, instance_id: str, *, limit: int = 20) -> List[Dict[str, Any]]:
    """Questions from card titles, expected docs from each card's sources."""
    cases: List[Dict[str, Any]] = []
    pages = (
        db.query(KBWikiPage)
        .filter(
            KBWikiPage.instance_id == instance_id,
            KBWikiPage.status.in_(["approved", "stale"]),
        )
        .order_by(KBWikiPage.updated_at.desc())
        .limit(limit)
        .all()
    )
    for page in pages:
        sources = [doc for doc in (page.source_document_ids or []) if doc]
        if not sources:
            continue
        title = (page.title or "").strip()
        if not title:
            continue
        # "Field Context Card: Kenya" -> "what is the field context for Kenya"
        subject = title.split(":", 1)[-1].strip() or title
        cases.append(
            {
                "query": f"what is the field context for {subject}",
                "expected": {"doc_ids": sources[:5]},
                "tags": ["seeded", "retrieval", page.entity_type or "unknown"],
                "notes": f"Proposed from card {page.id}.",
            }
        )
    return cases


def propose_extraction_cases(db: Session, instance_id: str, *, limit: int = 10) -> List[Dict[str, Any]]:
    """Sentences from ingested documents, with entities the graph already knows."""
    cases: List[Dict[str, Any]] = []
    documents = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status == "ingested",
            KBRegistryDocument.content_text.isnot(None),
        )
        .limit(limit)
        .all()
    )
    names = {
        name
        for (name,) in db.query(KBEntity.name)
        .filter(KBEntity.instance_id == instance_id)
        .limit(200)
        .all()
    }
    for document in documents:
        text = (document.content_text or "").strip()
        if not text:
            continue
        sentences = [s.strip() for s in text.split(".") if s.strip()]
        sentence = next((s for s in sentences if any(n and n in s for n in names)), None)
        if sentence is None:
            continue
        cases.append(
            {
                "query": sentence + ".",
                "expected": {"triples": []},  # the labeler fills this in
                "tags": ["seeded", "extraction"],
                "notes": f"From document {document.id}; add the expected triples.",
            }
        )
    return cases


def seed_dataset(
    db: Session,
    instance,
    *,
    capability: str,
    name: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Create a dataset of draft cases for one capability."""
    if capability == "retrieval":
        proposals = propose_retrieval_cases(db, instance.id)
    elif capability == "extraction":
        proposals = propose_extraction_cases(db, instance.id)
    elif capability == "card_section":
        # A card-section case needs a human to say what the section *should* say;
        # proposing the question is still useful, the expectation is left blank.
        pages = (
            db.query(KBWikiPage)
            .filter(KBWikiPage.instance_id == instance.id)
            .limit(10)
            .all()
        )
        proposals = [
            {
                "query": "overview",
                "expected": {"points": []},
                "filters": {"page_id": page.id, "section_key": "overview"}
                if "overview" in (page.sections or {})
                else {"page_id": page.id, "section_key": next(iter(page.sections or {}), "overview")},
                "tags": ["seeded", "card_section"],
                "notes": "Add the points this section must make.",
            }
            for page in pages
        ]
    else:
        raise ValueError("capability must be retrieval, card_section or extraction")

    if not proposals:
        raise ValueError(
            "nothing to propose: the instance has no approved cards or ingested "
            "documents yet. Seed the demo or ingest a document first."
        )

    return evaluation.create_dataset(
        db,
        instance,
        name=name or f"{capability.title()} baseline (draft)",
        capability=capability,
        description="Draft cases proposed from this instance's own data; review before relying on them.",
        cases=[evaluation.CaseIn(**proposal) for proposal in proposals],
        origin="seeded",
        actor=actor,
    )
