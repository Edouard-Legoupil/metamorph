"""Human corrections to a chunk's section label, made to survive re-ingestion.

Section typing is a guess: rules first, a model for the ambiguous remainder. A
wrong label quietly misroutes evidence — a "Findings" chunk labelled *methodology*
is skipped by a mapping run that prefers findings. iomeval lets a curator fix the
heading; Metamorph assigns labels and had no way to correct one.

The correction is stored keyed on ``(document_id, content_hash, chunk_index)``,
not on the chunk row's id. Re-ingesting unchanged content creates new chunk rows,
and a correction that vanished on re-ingest would be worse than no correction at
all. Deliberately: a *changed* document keeps its corrections only for chunks
whose index still lines up; anything else falls back to the fresh label, because
a label attached to different text would be a lie.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBAuditEvent,
    KBChunk,
    KBChunkCorrection,
    KBRegistryDocument,
)
from app.services.kb import section_typing

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _document(db: Session, instance_id: str, document_id: str) -> KBRegistryDocument:
    document = db.get(KBRegistryDocument, document_id)
    if document is None or document.instance_id != instance_id:
        raise KeyError("document not found")
    return document


def set_section_type(
    db: Session,
    instance_id: str,
    document_id: str,
    chunk_id: str,
    section_type: str,
    *,
    actor: str = "system",
) -> Dict[str, Any]:
    """Label one chunk as a human decision, and remember it for re-ingestion."""
    label = (section_type or "").strip().lower()
    if label not in section_typing.VOCABULARY:
        raise ValueError(
            f"section_type must be one of: {', '.join(section_typing.VOCABULARY)}"
        )

    document = _document(db, instance_id, document_id)
    chunk = db.get(KBChunk, chunk_id)
    if chunk is None or chunk.instance_id != instance_id or chunk.document_id != document_id:
        raise KeyError("chunk not found")

    previous = chunk.section_type
    chunk.section_type = label
    chunk.section_type_source = "human"

    correction = (
        db.query(KBChunkCorrection)
        .filter(
            KBChunkCorrection.instance_id == instance_id,
            KBChunkCorrection.document_id == document_id,
            KBChunkCorrection.content_hash == document.content_hash,
            KBChunkCorrection.chunk_index == chunk.chunk_index,
        )
        .first()
    )
    if correction is None:
        correction = KBChunkCorrection(
            instance_id=instance_id,
            document_id=document_id,
            content_hash=document.content_hash,
            chunk_index=chunk.chunk_index,
            section_type=label,
            previous_type=previous,
            corrected_by=actor,
        )
        db.add(correction)
    else:
        correction.section_type = label
        correction.previous_type = previous
        correction.corrected_by = actor

    db.add(
        KBAuditEvent(
            instance_id=instance_id,
            event_type="chunk_section_corrected",
            actor=actor,
            target_type="chunk",
            target_id=chunk.id,
            detail={
                "document_id": document_id,
                "chunk_index": chunk.chunk_index,
                "previous_type": previous,
                "section_type": label,
            },
        )
    )
    db.commit()
    db.refresh(chunk)
    db.refresh(correction)
    return {"chunk": chunk.as_dict() if hasattr(chunk, "as_dict") else _chunk_row(chunk),
            "correction": correction.as_dict()}


def _chunk_row(chunk: KBChunk) -> Dict[str, Any]:
    return {
        "id": chunk.id,
        "document_id": chunk.document_id,
        "chunk_index": chunk.chunk_index,
        "section_type": chunk.section_type,
        "section_type_source": chunk.section_type_source,
        "content": chunk.content,
    }


def apply_corrections(
    db: Session,
    instance_id: str,
    document: KBRegistryDocument,
    chunks: List[KBChunk],
) -> Dict[str, Any]:
    """Re-apply stored corrections to freshly typed chunk rows.

    Called after section typing during ingestion. Returns what was applied so the
    ingestion summary says how many labels came from a person rather than a rule.
    """
    if not chunks:
        return {"applied": 0, "by_section": {}}
    rows = (
        db.query(KBChunkCorrection)
        .filter(
            KBChunkCorrection.instance_id == instance_id,
            KBChunkCorrection.document_id == document.id,
            KBChunkCorrection.content_hash == document.content_hash,
        )
        .all()
    )
    if not rows:
        return {"applied": 0, "by_section": {}}

    by_index = {row.chunk_index: row for row in rows}
    applied = 0
    by_section: Dict[str, int] = {}
    for chunk in chunks:
        correction = by_index.get(chunk.chunk_index)
        if correction is None:
            continue
        if correction.section_type not in section_typing.VOCABULARY:
            # A label from a vocabulary this deployment no longer accepts must
            # not be written back; the fresh label stands.
            log.warning(
                "Ignoring correction %s: unknown section type %r",
                correction.id,
                correction.section_type,
            )
            continue
        chunk.section_type = correction.section_type
        chunk.section_type_source = "human"
        applied += 1
        by_section[correction.section_type] = by_section.get(correction.section_type, 0) + 1
    return {"applied": applied, "by_section": by_section}


def list_corrections(
    db: Session, instance_id: str, document_id: str
) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBChunkCorrection)
        .filter(
            KBChunkCorrection.instance_id == instance_id,
            KBChunkCorrection.document_id == document_id,
        )
        .order_by(KBChunkCorrection.chunk_index)
        .all()
    )
    return [row.as_dict() for row in rows]
