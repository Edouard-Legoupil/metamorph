"""Normalised, queryable property facts.

``KBEntity.properties`` is a JSON history array — convenient to read as a whole
entity, expensive to query across the corpus. ``kb_facts`` is the same history
as rows: one row per (entity, property, value, source document, validity date)
with indexes on entity/property, property/value and source document. The JSON
history is kept as the materialised view the API, cards and narrative read; the
rows are what contradiction scans, coverage and audits query.

Both are written together by ``sync_property_facts`` at the only place a fact is
applied (``service._apply_property_fact``). A migration backfills existing
entities.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session


def fact_value_text(value: Any) -> str:
    """A fact value's identity for comparison: whitespace collapsed."""
    return re.sub(r"\s+", " ", ("" if value is None else str(value)).strip())


def fact_value_numeric(value: Any, datatype: Optional[str] = None) -> Optional[float]:
    """A numeric rendering of a fact value when one can be read unambiguously."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text_value = fact_value_text(value).replace(",", "").replace("\u00a0", "")
    if not text_value:
        return None
    # A clean number (optionally followed by a unit/percent) is comparable;
    # prose that merely contains a digit is not.
    match = re.fullmatch(r"[+-]?\d+(?:\.\d+)?\s*(?:%|percent|people|persons|USD|usd)?", text_value)
    if not match:
        return None
    try:
        return float(re.match(r"[+-]?\d+(?:\.\d+)?", text_value).group(0))  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        return None


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def fact_arbitration(fact: Dict[str, Any]) -> Optional[str]:
    """The fact's curation outcome: 'chosen', 'rejected', or None."""
    arbitration = fact.get("arbitration")
    if arbitration in {"chosen", "rejected"}:
        return str(arbitration)
    if fact.get("arbitrated") is True:
        return "chosen"
    if fact.get("arbitrated") is False:
        return "rejected"
    return None


def fact_row(
    entity,
    prop_name: str,
    fact: Dict[str, Any],
) -> Dict[str, Any]:
    """One ``kb_facts`` row for a fact from an entity's property history."""
    value = fact.get("value")
    return {
        "instance_id": entity.instance_id,
        "entity_id": entity.id,
        "entity_type": entity.entity_type,
        "property": str(prop_name),
        "value_text": fact_value_text(value),
        "value_numeric": fact_value_numeric(value, fact.get("datatype")),
        "datatype": str(fact.get("datatype") or "string"),
        "fact_date": str(fact.get("date") or ""),
        "source_document_id": str(fact.get("source_document_id") or ""),
        "source_title": fact.get("source_title"),
        "source_url": fact.get("source_url"),
        "confidence": fact.get("confidence"),
        "stale": bool(fact.get("stale")),
        "orphaned": bool(fact.get("orphaned")),
        "arbitration": fact_arbitration(fact),
        "arbitration_suggestion_id": fact.get("arbitration_suggestion_id"),
        "arbitrated_at": _parse_datetime(fact.get("arbitrated_at")),
        "arbitrated_by": fact.get("arbitrated_by"),
        "evidence_text": fact.get("evidence"),
        "evidence_status": fact.get("evidence_status"),
        "evidence_method": fact.get("evidence_method"),
        "evidence_chunk": fact.get("chunk_index"),
        "valid_from": fact.get("valid_from"),
        "valid_until": fact.get("valid_until"),
    }


def _fact_id(entity_id: str, prop_name: str, row: Dict[str, Any]) -> str:
    material = "|".join(
        [
            entity_id,
            prop_name,
            row["value_text"],
            row["source_document_id"],
            row["fact_date"],
        ]
    )
    return "kbf_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def sync_property_facts(db: Session, entity, prop_name: str, history: Iterable[Dict[str, Any]]) -> None:
    """Replace an entity/property's fact rows with the current JSON history.

    Called on every property write. Delete + insert per (entity, property) is
    small (a property has a handful of facts) and guarantees the row table and
    the JSON history cannot diverge.
    """
    from app.models.sql.kb import KBFact

    db.query(KBFact).filter(
        KBFact.entity_id == entity.id,
        KBFact.property == str(prop_name),
    ).delete(synchronize_session=False)
    for fact in history or []:
        if not isinstance(fact, dict):
            continue
        row = fact_row(entity, prop_name, fact)
        row["id"] = _fact_id(entity.id, prop_name, row)
        db.add(KBFact(**row))


def facts_for_entity(db: Session, entity_id: str) -> List[Dict[str, Any]]:
    """Current fact rows for an entity (for diagnostics/tests)."""
    from app.models.sql.kb import KBFact

    rows = (
        db.query(KBFact)
        .filter(KBFact.entity_id == entity_id)
        .order_by(KBFact.property, KBFact.fact_date, KBFact.value_text)
        .all()
    )
    return [
        {
            "property": row.property,
            "value": row.value_text,
            "fact_date": row.fact_date,
            "source_document_id": row.source_document_id,
            "stale": row.stale,
            "orphaned": row.orphaned,
            "arbitration": row.arbitration,
            "arbitration_suggestion_id": row.arbitration_suggestion_id,
            "arbitrated_by": row.arbitrated_by,
            "evidence_text": row.evidence_text,
            "evidence_status": row.evidence_status,
            "evidence_method": row.evidence_method,
            "evidence_chunk": row.evidence_chunk,
            "valid_from": row.valid_from,
            "valid_until": row.valid_until,
        }
        for row in rows
    ]


def backfill_from_entities(engine: Engine) -> int:
    """Populate ``kb_facts`` from every entity's JSON property history.

    Idempotent: rows already present for (entity, property) are left alone and
    only missing facts are inserted. Reads entities in pages so a large corpus
    does not load into memory at once.
    """
    from sqlalchemy import text as sql
    from app.models.sql.kb import KBBase, KBEntity, KBFact

    table = KBBase.metadata.tables["kb_facts"]
    table.create(bind=engine, checkfirst=True)
    inserted = 0
    with engine.connect() as read_conn:
        # A populated fact table is the normal state after the first backfill;
        # every write since has gone through sync_property_facts. Skipping when
        # rows exist keeps startup cheap on a large corpus.
        existing_facts = read_conn.execute(sql("SELECT count(*) FROM kb_facts")).scalar() or 0
        if existing_facts:
            return 0
        total = read_conn.execute(sql("SELECT count(*) FROM kb_entities")).scalar() or 0
    page = 500
    for offset in range(0, total, page):
        with engine.connect() as conn:
            rows = conn.execute(
                sql(
                    "SELECT id, instance_id, entity_type, properties "
                    "FROM kb_entities ORDER BY id LIMIT :limit OFFSET :offset"
                ),
                {"limit": page, "offset": offset},
            ).fetchall()
        if not rows:
            continue
        batch: List[Dict[str, Any]] = []
        for entity_id, instance_id, entity_type, properties in rows:
            if isinstance(properties, str):
                import json

                try:
                    properties = json.loads(properties)
                except ValueError:
                    properties = {}
            if not isinstance(properties, dict):
                continue
            for prop_name, raw in properties.items():
                values = raw if isinstance(raw, list) else [raw]
                for fact in values:
                    if not isinstance(fact, dict):
                        continue
                    value = fact.get("value")
                    row = {
                        "id": "",
                        "instance_id": instance_id,
                        "entity_id": entity_id,
                        "entity_type": entity_type,
                        "property": str(prop_name),
                        "value_text": fact_value_text(value),
                        "value_numeric": fact_value_numeric(value, fact.get("datatype")),
                        "datatype": str(fact.get("datatype") or "string"),
                        "fact_date": str(fact.get("date") or ""),
                        "source_document_id": str(fact.get("source_document_id") or ""),
                        "source_title": fact.get("source_title"),
                        "source_url": fact.get("source_url"),
                        "confidence": fact.get("confidence"),
                        "stale": bool(fact.get("stale")),
                        "orphaned": bool(fact.get("orphaned")),
                        "arbitration": fact_arbitration(fact),
                        "arbitration_suggestion_id": fact.get("arbitration_suggestion_id"),
                        "arbitrated_at": _parse_datetime(fact.get("arbitrated_at")),
                        "arbitrated_by": fact.get("arbitrated_by"),
                        "evidence_text": fact.get("evidence"),
                        "evidence_status": fact.get("evidence_status"),
                        "evidence_method": fact.get("evidence_method"),
                        "evidence_chunk": fact.get("chunk_index"),
                        "valid_from": fact.get("valid_from"),
                        "valid_until": fact.get("valid_until"),
                    }
                    row["id"] = _fact_id(entity_id, prop_name, row)
                    batch.append(row)
        if not batch:
            continue
        # Insert only facts that do not exist yet, keyed on the unique
        # (entity, property, value, source, date) tuple.
        with engine.begin() as conn:
            for row in batch:
                result = conn.execute(
                    text(
                        """
                        INSERT INTO kb_facts
                            (id, instance_id, entity_id, entity_type, property,
                             value_text, value_numeric, datatype, fact_date,
                             source_document_id, source_title, source_url,
                             confidence, stale, orphaned, arbitration,
                             arbitration_suggestion_id, arbitrated_at, arbitrated_by,
                             evidence_text, evidence_status, evidence_method, evidence_chunk,
                             valid_from, valid_until)
                        VALUES
                            (:id, :instance_id, :entity_id, :entity_type, :property,
                             :value_text, :value_numeric, :datatype, :fact_date,
                             :source_document_id, :source_title, :source_url,
                             :confidence, :stale, :orphaned, :arbitration,
                             :arbitration_suggestion_id, :arbitrated_at, :arbitrated_by,
                             :evidence_text, :evidence_status, :evidence_method, :evidence_chunk,
                             :valid_from, :valid_until)
                        ON CONFLICT (entity_id, property, value_text,
                                     source_document_id, fact_date)
                        DO NOTHING
                        """
                    ),
                    row,
                )
                inserted += max(0, result.rowcount or 0)
    return inserted


def _chunks(rows: List[Any], size: int):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def sync_property_facts_bulk(db: Session, entities: Iterable[Any], *, chunk_size: int = 1000) -> int:
    """Replace the fact rows for every property of the given entities, in bulk.

    During document indexing a single document can add tens of thousands of
    facts across thousands of entities. Calling ``sync_property_facts`` per
    (entity, property) issued one DELETE and one INSERT per property — 37,000
    property writes produced 37,000 round-trips. Here the touched entities are
    cleared with one DELETE per chunk and every current fact is inserted with
    Core executemany. The entity JSON history remains the source of truth; this
    rewrites its projection for the touched entities.
    """
    from sqlalchemy import insert

    from app.models.sql.kb import KBFact

    entities = list(entities)
    if not entities:
        return 0
    entity_ids = [entity.id for entity in entities]
    for chunk in _chunks(entity_ids, 400):
        db.query(KBFact).filter(KBFact.entity_id.in_(chunk)).delete(synchronize_session=False)

    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for entity in entities:
        for prop_name, raw in (entity.properties or {}).items():
            values = raw if isinstance(raw, list) else [raw]
            for fact in values:
                if not isinstance(fact, dict):
                    continue
                row = fact_row(entity, prop_name, fact)
                key = (
                    entity.id,
                    str(prop_name),
                    row["value_text"],
                    row["source_document_id"],
                    row["fact_date"],
                )
                if key in seen:
                    continue
                seen.add(key)
                row["id"] = _fact_id(entity.id, str(prop_name), row)
                rows.append(row)
    table = KBFact.__table__
    for chunk in _chunks(rows, chunk_size):
        db.execute(insert(table), chunk)
    return len(rows)
