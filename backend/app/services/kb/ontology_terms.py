"""Queryable projection of an ontology version.

The published ontology is an immutable JSON document per version (types,
properties, relationships, concept schemes). That is the right storage for a
versioned snapshot — it can be diffed and exported as a whole — but it is not a
shape SQL can join: "every property inherited by Country" or "all subclasses of
Organisation" meant walking the JSON in Python.

``kb_ontology_terms`` holds one row per term for a version: entity types with
their direct parent and ordered ancestors, properties and relationships with
their declaration payload. It is written when a version is published and
backfilled by provisioning for existing versions.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models.sql.kb import KBOntologyTerm


def _ancestors(types: Dict[str, Dict[str, Any]], name: Optional[str]) -> List[str]:
    chain: List[str] = []
    parent = (types.get(name or "") or {}).get("parent")
    guard = 0
    while parent and parent in types and parent not in chain and guard < 50:
        chain.append(parent)
        parent = (types.get(parent) or {}).get("parent")
        guard += 1
    return chain


def materialize_ontology_terms(
    db: Session,
    instance_id: str,
    version: int,
    document: Optional[Dict[str, Any]],
) -> int:
    """Replace the term rows for one ontology version. Returns the row count."""
    document = document or {}
    db.query(KBOntologyTerm).filter(
        KBOntologyTerm.instance_id == instance_id,
        KBOntologyTerm.ontology_version == version,
    ).delete(synchronize_session=False)
    types = {
        t.get("name"): t
        for t in document.get("entity_types") or []
        if isinstance(t, dict) and t.get("name")
    }
    rows: List[KBOntologyTerm] = []
    for name, entity_type in types.items():
        rows.append(
            KBOntologyTerm(
                instance_id=instance_id,
                ontology_version=version,
                kind="entity_type",
                name=name,
                label=entity_type.get("label"),
                parent=entity_type.get("parent"),
                ancestors=_ancestors(types, name),
                payload={
                    "description": entity_type.get("description"),
                    "properties": [p.get("name") for p in entity_type.get("properties") or []],
                    "relationships": [
                        r.get("name") for r in entity_type.get("relationships") or []
                    ],
                },
            )
        )
        for prop in entity_type.get("properties") or []:
            if not isinstance(prop, dict) or not prop.get("name"):
                continue
            rows.append(
                KBOntologyTerm(
                    instance_id=instance_id,
                    ontology_version=version,
                    kind="property",
                    name=str(prop["name"]),
                    label=prop.get("label"),
                    parent=name,
                    ancestors=[],
                    payload={
                        "entity_type": name,
                        "datatype": prop.get("datatype"),
                        "description": prop.get("description"),
                    },
                )
            )
    for prop in document.get("global_properties") or []:
        if not isinstance(prop, dict) or not prop.get("name"):
            continue
        rows.append(
            KBOntologyTerm(
                instance_id=instance_id,
                ontology_version=version,
                kind="property",
                name=str(prop["name"]),
                label=prop.get("label"),
                parent=None,
                ancestors=[],
                payload={
                    "entity_type": None,
                    "datatype": prop.get("datatype"),
                    "description": prop.get("description"),
                    "global": True,
                },
            )
        )
    for relation in document.get("relationships") or []:
        if not isinstance(relation, dict) or not relation.get("name"):
            continue
        rows.append(
            KBOntologyTerm(
                instance_id=instance_id,
                ontology_version=version,
                kind="relationship",
                name=str(relation["name"]),
                label=relation.get("label"),
                parent=relation.get("from"),
                ancestors=[],
                payload={
                    "from": relation.get("from"),
                    "to": relation.get("to"),
                    "cardinality": relation.get("cardinality"),
                    "inverse_of": relation.get("inverse_of"),
                    "symmetric": bool(relation.get("symmetric")),
                    "description": relation.get("description"),
                },
            )
        )
    for scheme in document.get("concept_schemes") or []:
        if not isinstance(scheme, dict) or not scheme.get("name"):
            continue
        rows.append(
            KBOntologyTerm(
                instance_id=instance_id,
                ontology_version=version,
                kind="concept_scheme",
                name=str(scheme["name"]),
                label=scheme.get("label"),
                parent=None,
                ancestors=[],
                payload={"concepts": scheme.get("concepts") or []},
            )
        )
    # Property rows repeat a property name across types; the unique key includes
    # kind+name only, so make the property name unique per type by suffixing.
    seen: set = set()
    unique_rows = []
    for row in rows:
        key = (row.kind, row.name, row.parent)
        if key in seen:
            continue
        seen.add(key)
        if row.kind == "property" and row.parent:
            row.name = f"{row.parent}.{row.name}"
        unique_rows.append(row)
    # Deduplicate after renaming (global property may share a name with a typed one).
    final: List[KBOntologyTerm] = []
    names: set = set()
    for row in unique_rows:
        key = (row.kind, row.name)
        if key in names:
            continue
        names.add(key)
        final.append(row)
    db.add_all(final)
    db.flush()
    return len(final)


def backfill_ontology_terms(engine: Engine) -> int:
    """Populate term rows for ontology versions that have none yet (idempotent)."""
    from sqlalchemy.orm import sessionmaker

    SessionLocal = sessionmaker(bind=engine)
    inserted = 0
    with engine.connect() as conn:
        versions = conn.execute(
            text(
                "SELECT v.instance_id, v.version, v.document FROM kb_ontology_versions v "
                "WHERE NOT EXISTS (SELECT 1 FROM kb_ontology_terms t "
                "WHERE t.instance_id = v.instance_id AND t.ontology_version = v.version)"
            )
        ).fetchall()
    if not versions:
        return 0
    db = SessionLocal()
    try:
        for instance_id, version, document in versions:
            import json

            if isinstance(document, str):
                try:
                    document = json.loads(document)
                except ValueError:
                    document = {}
            inserted += materialize_ontology_terms(db, instance_id, version, document)
        db.commit()
    finally:
        db.close()
    return inserted
