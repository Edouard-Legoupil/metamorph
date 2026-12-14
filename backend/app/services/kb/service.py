"""Knowledge Base Builder service.

One module owns the journey's state transitions. The API layer is a thin
translation of HTTP into these calls, and the UI reads the same functions'
outputs. Keeping the rules here — instance isolation, hashing, suggestion
gating, auto-accept, provenance — is what makes the guarantees testable without
a browser.

Design decisions the specification asked to settle
--------------------------------------------------
* **Instance deletion** — archiving is the default (reversible, keeps the data);
  ``DELETE ?hard=true`` cascades the instance and everything it owns. Both paths
  are audited.
* **Template changes** — existing pages are kept. A template edit does not
  rewrite them; ``validate_template`` reports drift, and pages whose entity type
  or fields disappear in a new ontology version are marked ``stale``.
* **User-edited fields** — a later approved update skips any section listed in
  ``user_edited_sections`` and records the conflict on the suggestion instead of
  overwriting.
* **Document leaving the registry** — soft delete (``status='rejected'`` or
  ``'stale'``) preserves provenance; the graph keeps its nodes and the card
  keeps its source list, but facts from that document are marked ``orphaned``.
* **Auto-accept threshold** — per instance, default 0.9, adjustable from the UI.
* **Suggestion cadence** — generated per ingest and on demand; the demo runs the
  whole pipeline once, which is the batched form of the same call.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBAuditEvent,
    KBDiscoveryRun,
    KBResultRating,
    KBPageComment,
    KBPageRevision,
    KBCardTemplate,
    KBChunk,
    KBDocumentSource,
    KBDocumentVersion,
    KBEntity,
    KBInstance,
    KBOntologyVersion,
    KBReferenceSite,
    KBRegistryDocument,
    KBRelationship,
    KBSuggestion,
    KBUnmappedSignal,
    KBWikiPage,
)
from app.services import document_access
from app.services.kb import (
    compliance,
    demo,
    discovery,
    fetch_policy,
    extraction as extraction_lib,
    narrative as narrative_service,
    vectors,
)
from app.services.kb import ontology as ontology_lib

log = logging.getLogger(__name__)

ACTOR_DEFAULT = "metamorph"
UNMAPPED_THRESHOLD = 3  # recurring before it becomes an ontology proposal

# Contradiction rules. A property can be a scalar (population, status, a date)
# or a set (IATI sector codes, participating organisations, the values of the
# transactions collapsed under one node). Only the scalar case can contradict
# itself, and the ontology does not declare which is which, so the corpus is
# asked: a property is read as a set when most nodes carry more than one value
# at once, or when a single node carries so many that a scalar reading is
# impossible. Without this, sectorCode's 36 codes per activity read as 36
# sources disagreeing.
MULTIVALUED_SHARE = 0.5
MULTIVALUED_MIN_VALUES = 5
# The share is only meaningful once enough nodes carry the property. On a graph
# with one settlement, one "carrier, one multi-valued" is 100% and the only
# property that ever disagrees would be read as a set. Below this many carriers
# the evidence is not there, and the rule falls back to the value count.
MULTIVALUED_MIN_CARRIERS = 5
# A scan that proposes ten thousand contradictions has found a broken extractor,
# not ten thousand decisions worth a curator's day. The cap keeps one pass from
# flooding the queue; the suppressed counts are recorded so the operator can see
# the difference between "nothing to review" and "review was capped".
CONTRADICTION_SCAN_CAP = int(os.getenv("KB_CONTRADICTION_SCAN_CAP", "50"))


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------
def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def parse_date(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    for pattern, fmt in (
        (r"^\d{4}-\d{2}-\d{2}", "%Y-%m-%d"),
        (r"^\d{4}-\d{2}", "%Y-%m"),
        (r"^\d{4}", "%Y"),
    ):
        match = re.match(pattern, text)
        if not match:
            continue
        try:
            return datetime.strptime(match.group(0), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# Characters PostgreSQL cannot store in a text column, and characters that break
# downstream JSON: NUL is rejected outright, and the C0 controls other than the
# whitespace ones are never meaningful in extracted document text. PDF text
# extraction produces them routinely — a malformed glyph, a broken font mapping —
# and a single NUL used to fail an entire upload, because PostgreSQL raises
# `A string literal cannot contain NUL (0x00) characters` at INSERT time.
_NUL_AND_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitise_text(value: Optional[str]) -> str:
    """Text that PostgreSQL will accept, with the invalid characters removed.

    Applied at the persistence boundary rather than in the extractor, because
    every write path — crawl, upload, manual edit, re-ingest — goes through the
    same few functions and only some of them touch an extractor. Removing the
    characters rather than rejecting the document is deliberate: the rest of the
    text is real evidence, and a corpus that silently drops a 200-page report
    because one glyph was malformed is worse than one that stores it with that
    glyph gone.
    """
    if not value:
        return ""
    # Surrogates survive `str` but not UTF-8 encoding; they arrive from lenient
    # PDF decoders.
    cleaned = value.encode("utf-8", "ignore").decode("utf-8", "ignore")
    return _NUL_AND_CONTROLS.sub("", cleaned)


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or f"kb-{uuid.uuid4().hex[:6]}"


def _normalise(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def _audit(
    db: Session,
    instance_id: str,
    event_type: str,
    *,
    actor: str = "system",
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> KBAuditEvent:
    event = KBAuditEvent(
        instance_id=instance_id,
        event_type=event_type,
        actor=actor or "system",
        target_type=target_type,
        target_id=target_id,
        detail=detail or {},
    )
    db.add(event)
    return event


def get_instance(db: Session, instance_id: str) -> KBInstance:
    row = db.get(KBInstance, instance_id)
    if row is None:
        raise KeyError(f"Knowledge base instance {instance_id} not found")
    return row


def latest_ontology(db: Session, instance_id: str) -> Optional[KBOntologyVersion]:
    return (
        db.query(KBOntologyVersion)
        .filter(KBOntologyVersion.instance_id == instance_id)
        .order_by(KBOntologyVersion.version.desc())
        .first()
    )


def ontology_document(db: Session, instance_id: str) -> Dict[str, Any]:
    row = latest_ontology(db, instance_id)
    return (row.document if row else {}) or {}


def _ontology_types(document: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {t["name"]: t for t in document.get("entity_types", [])}


def _type_properties(document: Dict[str, Any], entity_type: str) -> Dict[str, Dict[str, Any]]:
    t = _ontology_types(document).get(entity_type)
    if not t:
        return {}
    props = {p["name"]: p for p in t.get("properties", [])}
    for p in document.get("global_properties", []):
        props.setdefault(p["name"], p)
    return props


def _docs_for_entity(db: Session, instance_id: str, entity: KBEntity) -> List[str]:
    docs = list((entity.provenance or {}).get("documents") or [])
    return [d for d in docs if d]


# ----------------------------------------------------------------------
# Instances
# ----------------------------------------------------------------------
def bootstrap_ontology(
    db: Session,
    instance: KBInstance,
    *,
    preset: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> None:
    """Create version 1 of a freshly provisioned instance's ontology.

    Version 1 is a **preset**, never an empty document. An empty ontology is not
    a neutral starting point: extraction can map nothing without declared types,
    card templates have no entity type to attach to, and every document silently
    produces zero facts — which reads as a broken system rather than an unset
    one.

    ``preset`` selects the starting vocabulary:

    * ``core`` (default) — the general starter in
      ``docs/ontology/core-knowledge-ontology.ttl``: 24 classes covering agents,
      places, activities, information resources, policy and context. Small enough
      to read, broad enough to extract.
    * ``unhcr`` — the 80+ class UNHCR Knowledge Ontology and its six authored
      card templates, for a deployment that is that organisation.

    Card templates follow the preset: the authored six come with ``unhcr``, and
    ``core`` generates one per card-worthy type from the ontology itself. A type
    with no template is a card the suggestion engine can never propose.

    If the artefacts are absent from the image (a stripped build), the fallback
    stays honest: an empty ontology, recorded as such.
    """
    if latest_ontology(db, instance.id) is not None:
        return

    chosen = ontology_lib.normalise_preset(preset)
    document: Dict[str, Any]
    summary: str
    try:
        loaded = ontology_lib.load_preset(chosen)
        document = {**loaded["ontology"], "preset": chosen}
        summary = (
            f"{document.get('name') or chosen} preset ({chosen}) seeded with the instance "
            f"({document.get('source') or 'authored'})."
        )
    except Exception as exc:  # missing/unparseable artefacts
        log.warning("Ontology preset %r unavailable, starting empty: %s", chosen, exc)
        document = {"entity_types": [], "relationships": [], "global_properties": []}
        summary = f"Empty ontology created with the instance ({type(exc).__name__})."
        loaded = {"templates": [], "card_types": []}

    db.add(
        KBOntologyVersion(
            instance_id=instance.id,
            version=1,
            status="published",
            document=document,
            change_summary=summary,
            created_by=actor,
        )
    )
    instance.ontology_version = 1
    # Flush so the template generator below reads the version it is attaching to.
    db.flush()

    created_templates = _seed_preset_templates(db, instance, document, loaded, version=1, actor=actor)

    _audit(
        db,
        instance.id,
        "instance_created",
        actor=actor,
        target_type="instance",
        target_id=instance.id,
        detail={
            "preset": chosen,
            "entity_types": len(document.get("entity_types") or []),
            "relationships": len(document.get("relationships") or []),
            "templates": created_templates,
        },
    )
    db.commit()
    _mirror_version(instance)


def _seed_preset_templates(
    db: Session,
    instance: KBInstance,
    document: Dict[str, Any],
    loaded: Dict[str, Any],
    *,
    version: int,
    actor: str,
) -> int:
    """Attach the card templates that belong to a preset's ontology.

    Authored templates are only valid for the ontology they were written against:
    the UNHCR six name Donor, Country, InterventionType and so on. Attaching them
    to a different vocabulary would create cards the compliance checker rejects
    on the first edit. So a preset either ships templates that match its types, or
    has them generated from its own definitions.
    """
    if not document.get("entity_types"):
        return 0

    if loaded.get("templates"):
        try:
            for template in loaded["templates"]:
                db.add(
                    KBCardTemplate(
                        instance_id=instance.id,
                        entity_type=template["entity_type"],
                        card_code=template["card_code"],
                        name=template["name"],
                        description=template["description"],
                        sections=template["sections"],
                        eligibility=template.get("eligibility") or {},
                        ontology_version=version,
                        is_default=True,
                    )
                )
            return len(loaded["templates"])
        except Exception as exc:  # noqa: BLE001 - templates are an enrichment
            log.warning("Authored card templates unavailable: %s", exc)
            return 0

    created = 0
    for entity_type in loaded.get("card_types") or []:
        try:
            ensure_default_template(db, instance, entity_type, actor=actor)
            created += 1
        except Exception as exc:  # noqa: BLE001 - one bad type must not abort the seed
            log.warning("No card template for %s: %s", entity_type, exc)
    return created


def _mirror_version(instance: KBInstance) -> None:
    """Keep the control row's ontology version in step with the instance row."""
    from . import provisioning

    provisioning.mirror_to_control(instance.id, ontology_version=instance.ontology_version)


def instance_counts(db: Session, instance_id: str) -> Dict[str, Any]:
    docs = dict(
        db.query(KBRegistryDocument.status, func.count())
        .filter(KBRegistryDocument.instance_id == instance_id)
        .group_by(KBRegistryDocument.status)
        .all()
    )
    return {
        "sites": db.query(KBReferenceSite)
        .filter(KBReferenceSite.instance_id == instance_id)
        .count(),
        "templates": db.query(KBCardTemplate)
        .filter(KBCardTemplate.instance_id == instance_id)
        .count(),
        "documents": sum(docs.values()),
        "documents_by_status": docs,
        "entities": db.query(KBEntity)
        .filter(
            KBEntity.instance_id == instance_id,
            KBEntity.status.notin_(("rejected", "mentioned")),
        )
        .count(),
        # The other two tiers, stated rather than hidden: a graph of 5,000 nodes
        # where 4,000 are names seen in passing is a different thing from 5,000
        # assertions, and a single count would let a reader believe the second.
        "entities_mentioned": db.query(KBEntity)
        .filter(KBEntity.instance_id == instance_id, KBEntity.status == "mentioned")
        .count(),
        "entities_rejected": db.query(KBEntity)
        .filter(KBEntity.instance_id == instance_id, KBEntity.status == "rejected")
        .count(),
        "relationships": db.query(KBRelationship)
        .filter(KBRelationship.instance_id == instance_id)
        .count(),
        "pages": db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id)
        .count(),
        "pending_suggestions": db.query(KBSuggestion)
        .filter(KBSuggestion.instance_id == instance_id, KBSuggestion.status == "pending")
        .count(),
        "unmapped_signals": db.query(KBUnmappedSignal)
        .filter(KBUnmappedSignal.instance_id == instance_id, KBUnmappedSignal.resolved.is_(False))
        .count(),
    }


# ----------------------------------------------------------------------
# Presets and seeding
# ----------------------------------------------------------------------
def apply_preset(
    db: Session,
    instance: KBInstance,
    *,
    preset: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Publish a preset as a new ontology version, replacing the current one.

    This is a **replacement**, not a merge: a preset defines a whole vocabulary,
    and merging two would produce a document neither preset describes. Documents
    and entities already extracted are untouched; the new version governs what
    happens next, and entities whose type no longer exists become unmapped
    signals rather than disappearing.

    Defaults to the preset this instance was created with, read from its current
    ontology's provenance summary, so "re-apply the preset" on a core instance
    does not silently install the UNHCR taxonomy.
    """
    if preset is None:
        preset = instance_preset(db, instance)
    chosen = ontology_lib.normalise_preset(preset)
    loaded = ontology_lib.load_preset(chosen)
    document = {**loaded["ontology"], "preset": chosen}

    version = instance.ontology_version + 1
    row = KBOntologyVersion(
        instance_id=instance.id,
        version=version,
        status="published",
        document=document,
        change_summary=(
            f"{document.get('name') or chosen} preset ({chosen}) applied "
            f"({document.get('source') or 'authored'})."
        ),
        created_by=actor,
    )
    db.add(row)
    instance.ontology_version = version
    db.flush()

    created = 0
    templates = loaded.get("templates") or []
    for template in templates:
        exists = (
            db.query(KBCardTemplate)
            .filter(
                KBCardTemplate.instance_id == instance.id,
                KBCardTemplate.card_code == template["card_code"],
            )
            .first()
        )
        if exists:
            exists.name = template["name"]
            exists.description = template["description"]
            exists.sections = template["sections"]
            exists.entity_type = template["entity_type"]
            exists.ontology_version = version
            exists.is_default = True
        else:
            db.add(
                KBCardTemplate(
                    instance_id=instance.id,
                    entity_type=template["entity_type"],
                    card_code=template["card_code"],
                    name=template["name"],
                    description=template["description"],
                    sections=template["sections"],
                    ontology_version=version,
                    is_default=True,
                )
            )
            created += 1

    if not templates and loaded.get("card_types"):
        created = _seed_preset_templates(
            db, instance, document, loaded, version=version, actor=actor
        )

    _audit(
        db,
        instance.id,
        "ontology_preset_applied",
        actor=actor,
        target_type="ontology",
        target_id=row.id,
        detail={"preset": chosen, "version": version, "templates": created},
    )
    db.commit()
    _mirror_version(instance)
    return {"ontology_version": version, "preset": chosen, "templates": created}


def instance_preset(db: Session, instance: KBInstance) -> str:
    """Which preset an instance's current ontology came from.

    Read from the version's change summary rather than stored in a column: the
    summary is what an operator sees anyway, and a guessed default would be worse
    than an honest one — an unrecognised document reports the default preset,
    which is also what its type names most resemble.
    """
    latest = latest_ontology(db, instance.id)
    if latest is None:
        return ontology_lib.PRESET_CORE

    # The document records its own preset, which is definitive. Falling back to
    # the change summary is a heuristic and it was wrong: a duplicate whose
    # summary said "Copied from UNHCR Humanitarian Knowledge Base" reported the
    # UNHCR preset while holding a 24-type core ontology, because the word
    # "UNHCR" appeared in a name rather than in a preset label.
    document = latest.document or {}
    declared = document.get("preset")
    if declared in ontology_lib.PRESETS:
        return declared

    # Versions written before the preset was recorded carry no label. Identify
    # them by a type only the UNHCR ontology declares — "InterventionType" is the
    # clearest marker — rather than by counting types, which would misread a
    # large custom ontology as UNHCR.
    names = {t.get("name") for t in document.get("entity_types") or []}
    if {"InterventionType", "ExComConclusion"} & names:
        return ontology_lib.PRESET_UNHCR
    return ontology_lib.PRESET_CORE


def seed_demo_instance(db: Session, instance: KBInstance, *, actor: str = "demo-seed") -> KBInstance:
    """Provision the demonstration instance.

    Idempotent at the instance level: the demo is only seeded into a brand-new
    instance, and each fixture document is deduplicated by content hash, so a
    retried request cannot double the registry.
    """
    # The demo corpus is UNHCR documents with the six authored cards; it pins its
    # preset rather than inheriting the deployment default, or a demo on a core
    # instance would have no card templates for its own documents.
    preset = apply_preset(
        db, instance, preset=ontology_lib.PRESET_UNHCR, actor=actor
    )
    version = preset["ontology_version"]

    sites: Dict[str, KBReferenceSite] = {}
    for spec in demo.DEMO_SITES:
        site = KBReferenceSite(
            instance_id=instance.id,
            name=spec["name"],
            url=spec["url"],
            scope=spec.get("scope") or {},
            discovery_mode=spec.get("discovery_mode") or "one_shot",
            schedule=spec.get("schedule"),
            status="active",
            last_discovered_at=now(),
        )
        db.add(site)
        db.flush()
        sites[spec["key"]] = site
        _audit(
            db,
            instance.id,
            "reference_site_added",
            actor=actor,
            target_type="site",
            target_id=site.id,
            detail={"url": site.url, "mode": site.discovery_mode},
        )

    documents: Dict[str, KBRegistryDocument] = {}
    for spec in demo.DEMO_DOCUMENTS:
        doc = upsert_candidate(
            db,
            instance,
            sites[spec["site_key"]],
            {
                "title": spec["title"],
                "url": spec["url"],
                "content_type": spec["content_type"],
                "publication_date": spec["publication_date"],
                "snippet": spec["snippet"],
                "content_text": spec["content_text"],
                "status": spec["status"],
                "rejection_reason": spec.get("rejection_reason"),
                "triples": spec.get("triples") or [],
                "properties": spec.get("properties") or [],
            },
            actor=actor,
            commit=False,
        )
        documents[spec["key"]] = doc

    # Same bytes, second URL: proves the hash-first identity rule.
    dup = demo.DEMO_DUPLICATE
    duplicate = upsert_candidate(
        db,
        instance,
        sites[dup["site_key"]],
        {
            "title": dup["title"],
            "url": dup["url"],
            "content_type": dup["content_type"],
            "publication_date": dup["publication_date"],
            "snippet": dup["snippet"],
            "content_text": dup["content_text"],
            "triples": [],
            "properties": [],
        },
        actor=actor,
        commit=False,
    )
    _audit(
        db,
        instance.id,
        "duplicate_candidate_suppressed",
        actor=actor,
        target_type="document",
        target_id=duplicate.id,
        detail={"canonical_url": duplicate.canonical_url, "duplicate_of": documents["kenya-operation"].id},
    )

    db.commit()

    # Ingest and index every document the fixture marked as ingested.
    for key, spec in zip(demo.DEMO_DOCUMENTS, demo.DEMO_DOCUMENTS):
        doc = documents.get(spec["key"])
        if doc is None:
            continue
        if spec["status"] == "ingested":
            ingest_document(db, instance, doc, actor=actor)
            index_document(db, instance, doc, actor=actor)

    # Signals that do not fit the ontology: the refinement loop's raw material.
    for signal in demo.DEMO_UNMAPPED:
        _record_unmapped(
            db,
            instance.id,
            signal["kind"],
            signal["label"],
            examples=signal.get("examples") or [],
            increment=signal.get("occurrences", 1),
        )
    db.commit()

    # A default template for Settlement so a card can be proposed for Kakuma.
    ensure_default_template(db, instance, "Settlement", actor=actor)
    db.commit()

    # The demo's facts are authored, not extracted, so it bypasses the evidence
    # gate; its suggestions are then accepted by the seed itself, because there
    # is no curator in a demo to review them. ``auto_accept`` is not used: it is
    # a pipeline shortcut, and creating cards is exactly what it no longer does.
    generate_suggestions(db, instance, actor=actor, enforce_eligibility=False)
    _seed_merge_suggestion(db, instance, actor=actor)
    for suggestion in (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance.id,
            KBSuggestion.status == "pending",
            KBSuggestion.suggestion_type == "new_card",
        )
        .all()
    ):
        resolve_suggestion(db, instance, suggestion.id, decision="accept", actor=actor)

    # Approve the demo's field-context card so Phase 10 has something to read.
    kenya_page = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance.id, KBWikiPage.entity_type == "Country")
        .first()
    )
    if kenya_page is not None:
        kenya_page.status = "approved"
        kenya_page.approved_at = now()
        kenya_page.approved_by = "demo-curator"
        _audit(
            db,
            instance.id,
            "card_approved",
            actor="demo-curator",
            target_type="page",
            target_id=kenya_page.id,
        )

    _audit(
        db,
        instance.id,
        "demo_seeded",
        actor=actor,
        target_type="instance",
        target_id=instance.id,
        detail={"ontology_version": version},
    )
    db.commit()
    return instance


def _seed_merge_suggestion(db: Session, instance: KBInstance, *, actor: str) -> None:
    """A seeded ambiguous entity merge, so the queue shows that case too."""

    target = (
        db.query(KBEntity)
        .filter(KBEntity.instance_id == instance.id, KBEntity.name == "Kakuma")
        .first()
    )
    if target is None:
        return
    existing = (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance.id,
            KBSuggestion.suggestion_type == "entity_merge",
            KBSuggestion.status.in_(["pending", "approved", "auto_accepted"]),
        )
        .first()
    )
    if existing:
        return
    db.add(
        KBSuggestion(
            instance_id=instance.id,
            suggestion_type="entity_merge",
            entity_type="Settlement",
            title="Merge “Kakuma Refugee Camp” into “Kakuma”",
            summary=(
                "A new mention, “Kakuma Refugee Camp”, is 0.88 similar to the existing "
                "Settlement node “Kakuma”. The pair sits in the ambiguous band, so the "
                "merge is proposed rather than applied."
            ),
            justification=(
                "Similarity 0.88 is below the 0.90 auto-merge threshold and above the "
                "0.75 new-node threshold. Review the alias before merging."
            ),
            confidence=0.81,
            payload={
                "source_name": "Kakuma Refugee Camp",
                "source_type": "Settlement",
                "target_id": target.id,
                "target_name": target.name,
            },
            evidence={"documents": _docs_for_entity(db, instance.id, target)},
            entity_id=target.id,
        )
    )
    _audit(
        db,
        instance.id,
        "suggestion_created",
        actor=actor,
        target_type="suggestion",
        detail={"type": "entity_merge", "confidence": 0.81},
    )
    db.commit()


# ----------------------------------------------------------------------
# Ontology
# ----------------------------------------------------------------------
def save_ontology(
    db: Session,
    instance: KBInstance,
    document: Dict[str, Any],
    *,
    change_summary: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    if not isinstance(document, dict):
        raise ValueError("Ontology document must be a JSON object")
    if not isinstance(document.get("entity_types"), list):
        raise ValueError("Ontology document needs an 'entity_types' list")

    names = set()
    for entity_type in document["entity_types"]:
        name = str(entity_type.get("name") or "").strip()
        if not name:
            raise ValueError("Every entity type needs a name")
        if name in names:
            raise ValueError(f"Duplicate entity type: {name}")
        names.add(name)

    for relationship in document.get("relationships") or []:
        target = relationship.get("to")
        if target and target not in names:
            # Dangling range: the template validator would later fail silently.
            raise ValueError(f"Relationship {relationship.get('name')} points at unknown type {target}")

    previous = latest_ontology(db, instance.id)
    version = (previous.version if previous else 0) + 1
    row = KBOntologyVersion(
        instance_id=instance.id,
        version=version,
        status="published",
        document=document,
        change_summary=change_summary or "Ontology updated.",
        created_by=actor,
    )
    db.add(row)
    instance.ontology_version = version

    # Policy: pages whose entity type disappeared are marked stale; everything
    # else is kept as-is. This is the "keep" template policy with an explicit
    # stale signal for the cases that cannot be kept coherent.
    if previous:
        old_types = _ontology_types(previous.document or {})
        new_types = _ontology_types(document)
        removed = set(old_types) - set(new_types)
        if removed:
            pages = (
                db.query(KBWikiPage)
                .filter(KBWikiPage.instance_id == instance.id, KBWikiPage.entity_type.in_(removed))
                .all()
            )
            for page in pages:
                page.status = "stale"
                _audit(
                    db,
                    instance.id,
                    "card_marked_stale",
                    actor=actor,
                    target_type="page",
                    target_id=page.id,
                    detail={"reason": "entity type removed", "ontology_version": version},
                )

    _audit(
        db,
        instance.id,
        "ontology_version_published",
        actor=actor,
        target_type="ontology",
        target_id=row.id,
        detail={"version": version, "summary": row.change_summary},
    )
    db.commit()
    _mirror_version(instance)
    return row.as_dict()


def ontology_population(db: Session, instance_id: str) -> Dict[str, Any]:
    document = ontology_document(db, instance_id)
    types = _ontology_types(document)

    rows = (
        db.query(KBEntity.entity_type, func.count())
        .filter(
            KBEntity.instance_id == instance_id,
            KBEntity.status.notin_(("rejected", "mentioned")),
        )
        .group_by(KBEntity.entity_type)
        .all()
    )
    type_counts = {t: n for t, n in rows}

    entities = (
        db.query(KBEntity)
        .filter(KBEntity.instance_id == instance_id)
        .all()
    )

    stats: List[Dict[str, Any]] = []
    for name, definition in types.items():
        population = type_counts.get(name, 0)
        prop_stats = []
        for prop in definition.get("properties") or []:
            count = sum(
                1
                for entity in entities
                if entity.entity_type == name and prop["name"] in (entity.properties or {})
            )
            prop_stats.append(
                {
                    "name": prop["name"],
                    "label": prop.get("label") or prop["name"],
                    "population": count,
                    "zero_population": count == 0,
                }
            )
        stats.append(
            {
                "name": name,
                "label": definition.get("label") or name,
                "parent": definition.get("parent"),
                "population": population,
                "zero_population": population == 0,
                "properties": prop_stats,
                "zero_population_properties": [p["name"] for p in prop_stats if p["zero_population"]],
            }
        )

    rel_rows = (
        db.query(KBRelationship.predicate, func.count())
        .filter(KBRelationship.instance_id == instance_id)
        .group_by(KBRelationship.predicate)
        .all()
    )
    rel_counts = {p: n for p, n in rel_rows}
    relationships = []
    for rel in document.get("relationships") or []:
        count = rel_counts.get(rel["name"], 0)
        relationships.append(
            {
                "name": rel["name"],
                "label": rel.get("label") or rel["name"],
                "from": rel.get("from"),
                "to": rel.get("to"),
                "population": count,
                "zero_population": count == 0,
            }
        )

    populated_types = sum(1 for s in stats if s["population"] > 0)
    return {
        "ontology_version": latest_ontology(db, instance_id).version if latest_ontology(db, instance_id) else 0,
        "entity_types": stats,
        "relationships": relationships,
        "global_properties": document.get("global_properties") or [],
        "concept_schemes": document.get("concept_schemes") or [],
        "summary": {
            "entity_types": len(stats),
            "populated_types": populated_types,
            "zero_population_types": [s["name"] for s in stats if s["zero_population"]],
            "coverage": round(populated_types / len(stats), 3) if stats else 0.0,
        },
    }


def _apply_ontology_patch(
    db: Session, instance: KBInstance, patch: Dict[str, Any], *, actor: str
) -> Dict[str, Any]:
    document = json.loads(json.dumps(ontology_document(db, instance.id)))
    document.setdefault("entity_types", [])
    document.setdefault("relationships", [])

    op = patch.get("op")
    if op == "add_entity_type":
        name = patch["name"]
        if any(t["name"] == name for t in document["entity_types"]):
            raise ValueError(f"Entity type {name} already exists")
        document["entity_types"].append(
            {
                "name": name,
                "label": patch.get("label") or name,
                "description": patch.get("description") or "",
                "parent": patch.get("parent"),
                "properties": patch.get("properties") or [],
                "relationships": [],
            }
        )
    elif op == "add_relationship":
        document["relationships"].append(
            {
                "name": patch["name"],
                "label": patch.get("label") or patch["name"],
                "description": patch.get("description") or "",
                "from": patch.get("from"),
                "to": patch.get("to"),
                "cardinality": patch.get("cardinality") or "many-to-many",
            }
        )
    elif op == "add_property":
        target = next(
            (t for t in document["entity_types"] if t["name"] == patch.get("entity_type")), None
        )
        if target is None:
            raise ValueError(f"Unknown entity type {patch.get('entity_type')}")
        target.setdefault("properties", []).append(
            {
                "name": patch["name"],
                "label": patch.get("label") or patch["name"],
                "type": "literal",
                "datatype": patch.get("datatype") or "string",
                "required": bool(patch.get("required", False)),
                "description": patch.get("description") or "",
            }
        )
    else:
        raise ValueError(f"Unsupported ontology patch: {op}")

    return save_ontology(
        db,
        instance,
        document,
        change_summary=f"Applied refinement: {op} {patch.get('name')}",
        actor=actor,
    )


# ----------------------------------------------------------------------
# Card templates
# ----------------------------------------------------------------------
def list_templates(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBCardTemplate)
        .filter(KBCardTemplate.instance_id == instance_id)
        .order_by(KBCardTemplate.card_code)
        .all()
    )
    return [row.as_dict() for row in rows]


def _cards_for_template(db: Session, instance_id: str, template_id: str) -> List[Dict[str, Any]]:
    """Existing pages built from a template, with the section keys they hold."""
    rows = (
        db.query(KBWikiPage)
        .filter(
            KBWikiPage.instance_id == instance_id,
            KBWikiPage.template_id == template_id,
        )
        .all()
    )
    return [
        {
            "id": row.id,
            "title": row.title,
            "sections": list((row.sections or {}).keys()),
        }
        for row in rows
    ]


def validate_template(
    db: Session,
    instance: KBInstance,
    template: Dict[str, Any],
    *,
    template_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compliance report for a proposed template.

    Beyond "does it parse", this answers the question an editor actually has:
    will this template still produce compliant cards, and what does changing it
    do to the cards that already exist?
    """
    document = ontology_document(db, instance.id)

    existing: List[Dict[str, Any]] = []
    known_keys: Optional[set] = None
    if template_id:
        row = db.get(KBCardTemplate, template_id)
        if row is not None and row.instance_id == instance.id:
            existing = _cards_for_template(db, instance.id, template_id)
            known_keys = {s.get("key") for s in (row.sections or []) if s.get("key")}

    return compliance.check_template(
        template, document, existing_cards=existing, known_section_keys=known_keys
    )


_ELIGIBILITY_KEYS = {
    "required_any_properties",
    "required_any_relationships",
    "required_concepts",
    "min_documents",
}


def _normalise_eligibility(value: Any) -> Dict[str, Any]:
    """Keep only the contract keys, with list values as lists of strings.

    An unknown key is dropped rather than stored: a typo ("required_property")
    would otherwise sit in the row looking like a rule that runs.
    """
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValueError("eligibility must be an object")
    out: Dict[str, Any] = {}
    for key, raw in value.items():
        if key not in _ELIGIBILITY_KEYS:
            continue
        if key == "min_documents":
            out[key] = max(0, int(raw or 0))
        else:
            out[key] = [str(item) for item in (raw or []) if str(item).strip()]
    return out


def create_template(db: Session, instance: KBInstance, payload: Dict[str, Any], *, actor: str) -> Dict[str, Any]:
    template = {
        "entity_type": payload.get("entity_type"),
        "card_code": payload.get("card_code") or f"T-{uuid.uuid4().hex[:4].upper()}",
        "name": payload.get("name") or "Untitled card template",
        "description": payload.get("description") or "",
        "sections": payload.get("sections") or [],
    }
    eligibility_contract = payload.get("eligibility")
    if eligibility_contract is not None and not isinstance(eligibility_contract, dict):
        raise ValueError("eligibility must be an object")
    report = validate_template(db, instance, template)
    if not report["valid"]:
        raise ValueError("; ".join(item["message"] for item in report["errors"]))

    row = KBCardTemplate(
        instance_id=instance.id,
        entity_type=template["entity_type"],
        card_code=template["card_code"],
        name=template["name"],
        description=template["description"],
        sections=template["sections"],
        eligibility=_normalise_eligibility(payload.get("eligibility")),
        ontology_version=instance.ontology_version,
        version=1,
        updated_by=actor,
        is_default=bool(payload.get("is_default", False)),
    )
    db.add(row)
    db.flush()
    _audit(
        db,
        instance.id,
        "template_created",
        actor=actor,
        target_type="template",
        target_id=row.id,
        detail={
            "card_code": row.card_code,
            "entity_type": row.entity_type,
            "warnings": len(report["warnings"]),
        },
    )
    db.commit()
    return row.as_dict()


def update_template(
    db: Session,
    instance: KBInstance,
    template_id: str,
    payload: Dict[str, Any],
    *,
    actor: str = ACTOR_DEFAULT,
    acknowledge_impact: bool = False,
) -> Dict[str, Any]:
    """Edit a template under strict control.

    Nothing is saved unless the proposal passes compliance. When the edit would
    change cards that already exist — a section removed or added — the caller must
    acknowledge it explicitly; acknowledging marks those cards ``stale`` and
    records which template version they were built from, so the change is visible
    in the card rather than discovered later.
    """
    row = db.get(KBCardTemplate, template_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Template not found")

    proposed = {
        "entity_type": payload.get("entity_type", row.entity_type),
        "name": payload.get("name", row.name),
        "description": payload.get("description", row.description),
        "sections": payload.get("sections", row.sections),
    }
    if "eligibility" in payload:
        row.eligibility = _normalise_eligibility(payload.get("eligibility"))

    report = validate_template(db, instance, proposed, template_id=template_id)
    if not report["valid"]:
        messages = "; ".join(item["message"] for item in report["errors"])
        raise ValueError(f"Template is not compliant: {messages}")

    if report["impact"] and not acknowledge_impact:
        raise ValueError(
            "This edit changes cards that already exist. Review the impact and confirm: "
            + " ".join(item["message"] for item in report["impact"])
        )

    changed_fields = [
        field
        for field in ("name", "description", "sections", "entity_type")
        if proposed[field] != getattr(row, field)
    ]
    if not changed_fields:
        return {**row.as_dict(), "compliance": report, "changed": False}

    row.sections = proposed["sections"]
    row.name = proposed["name"]
    row.description = proposed["description"]
    row.entity_type = proposed["entity_type"]
    row.ontology_version = instance.ontology_version
    row.version = (row.version or 1) + 1
    row.updated_by = actor

    # Mark affected cards stale, so a template edit is visible on the cards it
    # changed rather than only in an audit log.
    affected_ids = [
        card["id"]
        for item in report["impact"]
        for card in item.get("affected_cards", [])
    ]
    for page_id in dict.fromkeys(affected_ids):
        page = db.get(KBWikiPage, page_id)
        if page is None:
            continue
        page.status = "stale"
        _audit(
            db,
            instance.id,
            "card_marked_stale",
            actor=actor,
            target_type="page",
            target_id=page.id,
            detail={"reason": "template changed", "template_version": row.version},
        )

    _audit(
        db,
        instance.id,
        "template_updated",
        actor=actor,
        target_type="template",
        target_id=row.id,
        detail={
            "version": row.version,
            "changed": changed_fields,
            "warnings": len(report["warnings"]),
            "impact": [item["code"] for item in report["impact"]],
            "cards_marked_stale": len(affected_ids),
        },
    )
    db.commit()
    db.refresh(row)
    return {
        **row.as_dict(),
        "compliance": report,
        "changed": True,
        "cards_marked_stale": len(affected_ids),
    }


def ensure_default_template(
    db: Session, instance: KBInstance, entity_type: str, *, actor: str = ACTOR_DEFAULT
) -> KBCardTemplate:
    existing = (
        db.query(KBCardTemplate)
        .filter(
            KBCardTemplate.instance_id == instance.id,
            KBCardTemplate.entity_type == entity_type,
        )
        .order_by(KBCardTemplate.is_default.desc())
        .first()
    )
    if existing:
        return existing

    document = ontology_document(db, instance.id)
    types = _ontology_types(document)
    definition = types.get(entity_type)
    if definition is None:
        raise ValueError(f"Unknown entity type {entity_type}")

    properties = definition.get("properties") or []
    outgoing = definition.get("relationships") or []
    sections = [
        {
            "key": "overview",
            "name": "Overview",
            "word_limit": 400,
            "graph_sources": ["entity properties"],
            "instructions": f"Summarise what is known about this {definition.get('label') or entity_type}.",
            "fields": [p["name"] for p in properties],
        },
        {
            "key": "properties",
            "name": "Properties & Figures",
            "word_limit": 600,
            "graph_sources": ["entity properties"],
            "instructions": "Report each populated property with its value, date and source.",
            "fields": [p["name"] for p in properties],
        },
        {
            "key": "relationships",
            "name": "Relationships",
            "word_limit": 600,
            "graph_sources": [r["name"] for r in outgoing],
            "instructions": "Describe the entity's relationships and their provenance.",
            "fields": [r["name"] for r in outgoing],
        },
        {
            "key": "evidence",
            "name": "Evidence & Sources",
            "word_limit": 400,
            "graph_sources": ["source documents"],
            "instructions": "List the documents that support the statements above.",
            "fields": [],
        },
    ]
    row = KBCardTemplate(
        instance_id=instance.id,
        entity_type=entity_type,
        card_code=f"AUTO-{re.sub(r'[^A-Z0-9]', '', entity_type.upper())[:12]}",
        name=f"{definition.get('label') or entity_type} Card",
        description=f"Default template generated for the {entity_type} entity type.",
        sections=sections,
        eligibility={},
        ontology_version=instance.ontology_version,
        is_default=True,
    )
    db.add(row)
    db.flush()
    _audit(
        db,
        instance.id,
        "default_template_generated",
        actor=actor,
        target_type="template",
        target_id=row.id,
        detail={"entity_type": entity_type},
    )
    return row


def generate_default_templates(db: Session, instance: KBInstance, *, actor: str) -> List[Dict[str, Any]]:
    document = ontology_document(db, instance.id)
    created = []
    for entity_type in _ontology_types(document):
        before = (
            db.query(KBCardTemplate)
            .filter(
                KBCardTemplate.instance_id == instance.id,
                KBCardTemplate.entity_type == entity_type,
            )
            .count()
        )
        if before:
            continue
        created.append(ensure_default_template(db, instance, entity_type, actor=actor).as_dict())
    db.commit()
    return created


# ----------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------
def reference_kind(url: str) -> str:
    """Whether a reference is a crawled website or an uploaded file set.

    Derived from the URL rather than stored as a new column: an upload has been
    recorded as ``upload:<name>`` since the first version, and a boolean column
    would let the two disagree after a migration. What a reference *is* never
    changes, so a derivation cannot drift.
    """
    return "upload" if (url or "").startswith("upload:") else "site"


def _reference_document_stats(db: Session, instance_id: str) -> Dict[str, Dict[str, Any]]:
    """Per-reference document counts, by status.

    "How many documents does this reference cover, and how many are actually in
    the knowledge base?" was unanswerable from the reference list: it showed a
    mode and a last-discovery date, which says nothing about yield.

    Membership is the union of the legacy ``kb_registry_documents.site_id``
    column and the ``kb_document_sources`` join row, because a document found by
    two references belongs to both and must be counted under each. A plain
    GROUP BY over the join table would miss legacy rows; a plain GROUP BY over
    the column would miss second sources. UNION then COUNT(DISTINCT) covers both
    without double-counting a document that has a row and a column value.
    """
    legacy = db.query(
        KBRegistryDocument.id.label("document_id"),
        KBRegistryDocument.site_id.label("site_id"),
        KBRegistryDocument.status.label("status"),
    ).filter(
        KBRegistryDocument.instance_id == instance_id,
        KBRegistryDocument.site_id.isnot(None),
    )
    joined = (
        db.query(
            KBDocumentSource.document_id.label("document_id"),
            KBDocumentSource.site_id.label("site_id"),
            KBRegistryDocument.status.label("status"),
        )
        .join(KBRegistryDocument, KBRegistryDocument.id == KBDocumentSource.document_id)
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.site_id.isnot(None),
        )
    )
    membership = legacy.union(joined).subquery()
    rows = (
        db.query(
            membership.c.site_id,
            membership.c.status,
            func.count(func.distinct(membership.c.document_id)),
        )
        .group_by(membership.c.site_id, membership.c.status)
        .all()
    )

    stats: Dict[str, Dict[str, Any]] = {}
    for site_id, status, count in rows:
        entry = stats.setdefault(site_id, {"total": 0, "by_status": {}})
        entry["by_status"][status or "unknown"] = int(count)
        entry["total"] += int(count)

    # When a reference last contributed anything, which is the only recency
    # signal an upload has: it never has a discovery run.
    activity = dict(
        db.query(KBDocumentSource.site_id, func.max(KBDocumentSource.last_seen_at))
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.site_id.isnot(None),
        )
        .group_by(KBDocumentSource.site_id)
        .all()
    )
    for site_id, entry in stats.items():
        entry["last_activity_at"] = (
            activity[site_id].isoformat() if activity.get(site_id) else None
        )
    return stats


def reference_totals(db: Session, instance_id: str) -> Dict[str, Any]:
    """Corpus totals, stated so they cannot be misread as a sum of references.

    Per-reference counts overlap: a document found by two references is one
    document counted under each. Adding those counts therefore does not give the
    corpus size, and presenting the sum as "N documents" invites exactly the
    arithmetic that does not add up -- the header said 2191 while a filter
    returned 200 of 1494 candidates.

    So the corpus is counted from the documents table, independently of any
    reference, and the overlap is reported as its own number.
    """
    by_status = dict(
        db.query(KBRegistryDocument.status, func.count(KBRegistryDocument.id))
        .filter(KBRegistryDocument.instance_id == instance_id)
        .group_by(KBRegistryDocument.status)
        .all()
    )
    total = sum(int(count) for count in by_status.values())

    membership = (
        db.query(KBDocumentSource.document_id)
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.site_id.isnot(None),
        )
        .distinct()
        .subquery()
    )
    linked_documents = db.query(func.count()).select_from(membership).scalar() or 0

    # Documents belonging to more than one reference. This, not the sum of the
    # per-reference counts, is what explains why those counts exceed the corpus.
    per_document = (
        db.query(
            KBDocumentSource.document_id,
            func.count(func.distinct(KBDocumentSource.site_id)).label("refs"),
        )
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.site_id.isnot(None),
        )
        .group_by(KBDocumentSource.document_id)
        .subquery()
    )
    multi_reference = (
        db.query(func.count()).select_from(per_document).filter(per_document.c.refs > 1).scalar()
        or 0
    )

    return {
        "documents": total,
        "by_status": {key or "unknown": int(value) for key, value in by_status.items()},
        "ingested": int(by_status.get("ingested", 0)),
        "candidate": int(by_status.get("candidate", 0)),
        "linked_documents": int(linked_documents),
        "unlinked_documents": max(0, total - int(linked_documents)),
        "documents_in_multiple_references": int(multi_reference),
    }


def list_sites(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBReferenceSite)
        .filter(KBReferenceSite.instance_id == instance_id)
        .order_by(KBReferenceSite.created_at.asc())
        .all()
    )
    stats = _reference_document_stats(db, instance_id)
    out = []
    for row in rows:
        data = row.as_dict()
        credential = document_access.resolve_credentials(
            row.cf_access_client_id, row.cf_access_client_secret, row.cf_token_url
        )
        # Two different questions, two different fields:
        #   has_cloudflare_credentials — does THIS SITE carry a secret? The edit
        #     form uses it to decide whether a blank secret means "keep".
        #   cloudflare_source / cloudflare_effective — will a fetch actually be
        #     authenticated, and whose credential is it? A deployment credential
        #     applies to every site, so "configured" alone would be ambiguous.
        data["cloudflare_source"] = credential["source"]
        data["cloudflare_effective"] = bool(
            credential["client_id"] and credential["client_secret"]
        )
        # What this reference *is* and what it has produced. An upload is not a
        # site with an empty URL, and the list should not present it as one.
        data["kind"] = reference_kind(row.url)
        entry = stats.get(row.id, {"total": 0, "by_status": {}})
        by_status = entry.get("by_status", {})
        data["counts"] = {
            "documents": entry.get("total", 0),
            "ingested": by_status.get("ingested", 0),
            "candidate": by_status.get("candidate", 0),
            "validated": by_status.get("validated", 0),
            "rejected": by_status.get("rejected", 0),
            "stale": by_status.get("stale", 0),
            "failed": by_status.get("failed", 0),
        }
        data["last_activity_at"] = entry.get("last_activity_at") or (
            row.last_discovered_at.isoformat() if row.last_discovered_at else None
        )
        out.append(data)
    return out


def add_site(db: Session, instance: KBInstance, payload: Dict[str, Any], *, actor: str) -> Dict[str, Any]:
    url = str(payload.get("url") or "").strip()
    if not url:
        raise ValueError("A reference site needs a URL")

    def _already_declared() -> "KBReferenceSite | None":
        return (
            db.query(KBReferenceSite)
            .filter(KBReferenceSite.instance_id == instance.id, KBReferenceSite.url == url)
            .first()
        )

    # Declaring the same URL twice would now violate a unique constraint, which
    # would reach the caller as a 500. A curator who adds a reference they already
    # have wants to be told so and pointed at it, not shown a server error.
    clash = _already_declared()
    if clash is not None:
        raise ValueError(
            f"This URL is already declared as '{clash.name}'. "
            "Edit that reference instead of adding a second one."
        )

    mode = payload.get("discovery_mode") or "one_shot"
    site = KBReferenceSite(
        instance_id=instance.id,
        name=payload.get("name") or url,
        url=url,
        scope=payload.get("scope") or {},
        discovery_mode=mode,
        schedule=(payload.get("schedule") or None) if mode == "recurring" else None,
        cf_access_client_id=(payload.get("cf_access_client_id") or None),
        cf_access_client_secret=(payload.get("cf_access_client_secret") or None),
        cf_token_url=(payload.get("cf_token_url") or None),
        # Unknown values resolve to the polite profile rather than erroring: a
        # site must never be crawled harder than the operator asked for because
        # of a typo.
        crawl_profile=fetch_policy.normalise(payload.get("crawl_profile")),
    )
    db.add(site)
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        # The check above cannot survive two curators adding the same URL at
        # once; the constraint can. Report it the same way.
        if site in db:
            db.expunge(site)
        raise ValueError(
            "This URL is already declared for this knowledge base."
        ) from None
    _audit(
        db,
        instance.id,
        "reference_site_added",
        actor=actor,
        target_type="site",
        target_id=site.id,
        detail={"url": url, "mode": site.discovery_mode},
    )
    db.commit()
    return site.as_dict()


def remove_site(db: Session, instance: KBInstance, site_id: str, *, actor: str) -> None:
    site = db.get(KBReferenceSite, site_id)
    if site is None or site.instance_id != instance.id:
        raise KeyError("Reference site not found")
    db.delete(site)
    _audit(
        db,
        instance.id,
        "reference_site_removed",
        actor=actor,
        target_type="site",
        target_id=site_id,
    )
    db.commit()


SITE_MODES = {"one_shot", "recurring"}


def update_site(
    db: Session,
    instance: KBInstance,
    site_id: str,
    payload: Dict[str, Any],
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Edit a declared reference site.

    The declaration is the thing a curator gets wrong first: a URL typo, a scope
    that is too broad, a one-shot that should have been weekly. Without this,
    correcting it meant deleting the site and re-adding it, which nulls the
    ``site_id`` on every document already discovered there and erases the link
    between a document and the source it came from.

    Unset fields are left alone; an explicit ``null`` for ``schedule`` clears it.
    """
    site = db.get(KBReferenceSite, site_id)
    if site is None or site.instance_id != instance.id:
        raise KeyError("Reference site not found")

    changed: Dict[str, Any] = {}

    if "name" in payload:
        name = (payload.get("name") or "").strip()
        if name != site.name:
            site.name = name or site.url
            changed["name"] = site.name

    if "url" in payload:
        url = (payload.get("url") or "").strip()
        if not url:
            raise ValueError("A reference site needs a URL")
        if url != site.url:
            site.url = url
            changed["url"] = url

    if "scope" in payload:
        scope = payload.get("scope")
        if scope is not None and not isinstance(scope, dict):
            raise ValueError("Scope must be an object")
        if (scope or {}) != (site.scope or {}):
            site.scope = scope or {}
            changed["scope"] = site.scope

    if "discovery_mode" in payload and payload["discovery_mode"] is not None:
        mode = str(payload["discovery_mode"])
        if mode not in SITE_MODES:
            raise ValueError(f"Discovery mode must be one of {sorted(SITE_MODES)}")
        if mode != site.discovery_mode:
            site.discovery_mode = mode
            changed["discovery_mode"] = mode

    if "schedule" in payload:
        # A one-shot site cannot carry a schedule; clearing the mode clears it.
        if site.discovery_mode == "one_shot":
            schedule = None
        else:
            schedule = (payload.get("schedule") or "").strip() or None
        if schedule != site.schedule:
            site.schedule = schedule
            changed["schedule"] = schedule

    # Cloudflare access. The secret is write-only: sending an empty string
    # removes it, omitting the field leaves it alone, and the value is never
    # echoed back (``as_dict`` reports presence only). Without this a site behind
    # an Access application answers with a login page, which looks like a site
    # with no documents.
    if "cf_access_client_id" in payload:
        value = (payload.get("cf_access_client_id") or "").strip() or None
        if value != site.cf_access_client_id:
            site.cf_access_client_id = value
            changed["cf_access_client_id"] = bool(value)
    if "cf_access_client_secret" in payload:
        value = (payload.get("cf_access_client_secret") or "").strip() or None
        if value:
            site.cf_access_client_secret = value
            changed["cf_access_client_secret_set"] = True
        else:
            site.cf_access_client_secret = None
            changed["cf_access_client_secret_set"] = False
    if "cf_token_url" in payload:
        value = (payload.get("cf_token_url") or "").strip() or None
        if value != site.cf_token_url:
            site.cf_token_url = value
            changed["cf_token_url"] = value

    if "crawl_profile" in payload and payload.get("crawl_profile") is not None:
        value = fetch_policy.normalise(payload.get("crawl_profile"))
        if value != site.crawl_profile:
            site.crawl_profile = value
            changed["crawl_profile"] = value

    if not changed:
        return site.as_dict()

    _audit(
        db,
        instance.id,
        "reference_site_updated",
        actor=actor,
        target_type="site",
        target_id=site.id,
        detail=changed,
    )
    db.commit()
    return site.as_dict()


def edit_document_content(
    db: Session,
    instance: KBInstance,
    document_id: str,
    content_text: str,
    *,
    title: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Correct the text of a registry document.

    This is the curator's escape hatch for a bad extraction: a PDF that parsed
    with scrambled columns, a table that lost its headings, a section that was
    truncated. Editing the text is editing the source of every fact derived from
    it, so the operation is versioned and the previously derived chunks and
    vectors are dropped.

    Status policy, one rule per starting state:

    * ``validated`` / ``ingested`` / ``stale`` — becomes ``validated``, because a
      human who corrected the text has, by that act, reviewed it. The pipeline
      re-ingests it on the next run.
    * ``rejected`` — re-opens as ``candidate``. A rejected document is usually
      rejected for what it said or how it parsed; correcting that is exactly the
      reason to look at it again. It returns to the review queue rather than
      straight to ingestion, so the decision to admit it is still a separate,
      recorded act. The old ``rejection_reason`` is retained as history.
    * ``failed`` — re-opens as ``candidate`` for the same reason: the fix is
      usually what makes it ingestible.
    * ``candidate`` — stays ``candidate``.

    Editing therefore never moves a document further along than review; it can
    only put it back into the queue.
    """
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")

    # Sanitise before hashing: the hash is the document's identity, and it must
    # describe the text that is actually stored.
    text = sanitise_text(content_text).strip()
    if not text:
        raise ValueError("Document content cannot be empty")

    new_hash = content_hash(text)
    new_title = (title or "").strip() or doc.title
    if new_hash == doc.content_hash and new_title == doc.title:
        return {"document": doc.as_dict(include_content=True), "changed": False, "versions": document_versions(db, instance.id, doc.id)}

    previous_text = doc.content_text or ""
    diff = "\n".join(
        difflib.unified_diff(
            previous_text.splitlines()[:400],
            text.splitlines()[:400],
            fromfile=f"v{doc.version}",
            tofile=f"v{doc.version + 1}",
            lineterm="",
        )
    )

    previous_status = doc.status
    doc.version = (doc.version or 1) + 1
    doc.content_hash = new_hash
    doc.content_text = text
    doc.title = sanitise_text(new_title) or doc.title

    # Explicit map rather than a chain of conditionals: a status added later
    # must be given a policy deliberately, not inherit the previous one.
    STATUS_AFTER_EDIT = {
        "validated": "validated",
        "ingested": "validated",
        "stale": "validated",
        "rejected": "candidate",
        "failed": "candidate",
        "candidate": "candidate",
    }
    doc.status = STATUS_AFTER_EDIT.get(previous_status, "candidate")
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "indexed": False,
        "diff": diff[:8000],
        "edited_by": actor,
    }
    doc.extraction_state = "pending"
    doc.extraction_error = None

    db.add(
        KBDocumentVersion(
            instance_id=instance.id,
            document_id=doc.id,
            content_hash=new_hash,
            version=doc.version,
            content_text=text,
            change_summary=(diff[:2000] or f"Content edited by {actor}."),
        )
    )

    # The old chunks described text that no longer exists. Dropping them (and
    # their vectors) is what makes the re-ingest re-embed rather than skip.
    db.query(KBChunk).filter(KBChunk.document_id == doc.id).delete()
    vectors.delete_document(db, f"{instance.id}:{doc.id}")

    _audit(
        db,
        instance.id,
        "document_content_edited",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={
            "version": doc.version,
            "previous_status": previous_status,
            "status": doc.status,
            "reopened_for_review": doc.status == "candidate" and previous_status != "candidate",
        },
    )
    db.commit()
    return {
        "document": doc.as_dict(include_content=True),
        "changed": True,
        "versions": document_versions(db, instance.id, doc.id),
    }


def ingest_and_index_document(
    db: Session,
    instance: KBInstance,
    document_id: str,
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Re-ingest one document and index it, without touching the rest of the queue."""
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")
    ingestion = ingest_document(db, instance, doc, actor=actor)
    indexing = index_document(db, instance, doc, actor=actor)
    return {"ingestion": ingestion, "indexing": indexing, "document": doc.as_dict()}


def record_document_source(
    db: Session,
    instance: KBInstance,
    document: KBRegistryDocument,
    site: Optional[KBReferenceSite],
    *,
    url: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Tuple[Optional[KBDocumentSource], bool]:
    """Record that a source included this document. Returns ``(row, is_new)``.

    Called for every candidate, not only for new ones: a document already known
    from source A and now found on source B must appear under both, or source B
    looks as though its crawl found nothing. The expensive work — chunking,
    embedding, extraction — stays tied to the one document row.

    Idempotent on ``(document, source)``: a re-crawl of the same site refreshes
    ``last_seen_at`` rather than adding a row. Deduplication is done here rather
    than by a unique constraint because PostgreSQL treats NULLs as distinct, so a
    constraint would not stop two rows for "no source", and a partial index would
    behave differently on the SQLite the unit tests use.
    """
    document_id = document.id
    site_id = site.id if site else None

    existing = (
        db.query(KBDocumentSource)
        .filter(
            KBDocumentSource.instance_id == instance.id,
            KBDocumentSource.document_id == document_id,
            KBDocumentSource.site_id.is_(None) if site_id is None
            else KBDocumentSource.site_id == site_id,
        )
        .first()
    )
    if existing is not None:
        existing.last_seen_at = func.now()
        if url and not existing.url:
            existing.url = url
        return existing, False

    row = KBDocumentSource(
        instance_id=instance.id,
        document_id=document_id,
        site_id=site_id,
        url=url or document.canonical_url,
        run_id=run_id,
    )
    db.add(row)
    return row, True


def document_sources(
    db: Session, instance_id: str, document_id: str
) -> List[Dict[str, Any]]:
    """Every source that included one document, with the site's name."""
    rows = (
        db.query(KBDocumentSource, KBReferenceSite)
        .outerjoin(KBReferenceSite, KBReferenceSite.id == KBDocumentSource.site_id)
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.document_id == document_id,
        )
        .order_by(KBDocumentSource.first_seen_at)
        .all()
    )
    out = []
    for row, site in rows:
        data = row.as_dict()
        data["site_name"] = site.name if site else None
        data["site_url"] = site.url if site else None
        out.append(data)
    return out


def _find_by_content_hash(
    db: Session, instance_id: str, digest: str
) -> Optional[KBRegistryDocument]:
    """The document already holding these bytes, if any.

    A named seam rather than an inline query because this check cannot be the
    whole duplicate story -- a concurrent writer can pass it for the same bytes
    at the same time, and an archive can carry one file twice -- and the test
    that covers the resulting unique-constraint violation has to be able to make
    this check miss on demand.
    """
    return (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.content_hash == digest,
        )
        .first()
    )


def _surrender_to_existing(
    db: Session,
    instance: KBInstance,
    existing: KBRegistryDocument,
    site: Optional[KBReferenceSite],
    candidate: Dict[str, Any],
    actor: str,
    *,
    commit: bool,
) -> KBRegistryDocument:
    """Record the new source for an already-known document and return it.

    The bytes are already registered, so no second document row and no second
    set of embeddings. But the *source* is new information: without this row a
    second site that found the same PDF looks as though its crawl found nothing.
    Shared by the up-front duplicate check and by the unique-constraint recovery,
    so both paths leave the same trace.
    """
    _source, linked = record_document_source(
        db, instance, existing, site, url=candidate.get("url")
    )
    _audit(
        db,
        instance.id,
        "duplicate_candidate_suppressed",
        actor=actor,
        target_type="document",
        target_id=existing.id,
        detail={
            "url": candidate.get("url"),
            "site_id": site.id if site else None,
            # Distinguished so the log answers "did this crawl add anything?"
            # rather than showing one undifferentiated duplicate event.
            "source_linked": linked,
        },
    )
    if commit:
        db.commit()
    return existing


def upsert_candidate(
    db: Session,
    instance: KBInstance,
    site: Optional[KBReferenceSite],
    candidate: Dict[str, Any],
    *,
    actor: str,
    commit: bool = True,
) -> KBRegistryDocument:
    # The crawler supplies a hash of the fetched text; only a caller with no
    # content at all falls back to hashing the URL, and that caller is a test.
    # Sanitised before hashing, so a re-crawl of the same document produces the
    # same digest whether or not the extractor emitted a stray control character
    # this time.
    text = sanitise_text(candidate.get("content_text"))
    digest = candidate.get("content_hash") or content_hash(
        text or candidate.get("snippet") or candidate.get("url") or ""
    )
    canonical = (candidate.get("canonical_url") or candidate.get("url") or "").strip()

    existing = _find_by_content_hash(db, instance.id, digest)
    if existing is not None:
        return _surrender_to_existing(
            db, instance, existing, site, candidate, actor, commit=commit
        )

    # Same canonical URL, changed bytes: this is a new version of a known
    # document, not a new document. Keep one registry entry, append a version,
    # compute a diff, and mark it stale so it must be re-validated before the
    # next ingestion can use it.
    same_url = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.canonical_url == canonical,
        )
        .first()
    )
    if same_url is not None and same_url.content_hash != digest:
        previous_hash_value = same_url.content_hash
        previous_text = same_url.content_text or ""
        diff = "\n".join(
            difflib.unified_diff(
                previous_text.splitlines()[:200],
                (text or "").splitlines()[:200],
                fromfile=f"v{same_url.version}",
                tofile=f"v{same_url.version + 1}",
                lineterm="",
            )
        )
        same_url.version = (same_url.version or 1) + 1
        same_url.content_hash = digest
        same_url.content_text = text or same_url.content_text
        same_url.title = candidate.get("title") or same_url.title
        same_url.snippet = candidate.get("snippet") or same_url.snippet
        same_url.content_type = candidate.get("content_type") or same_url.content_type
        same_url.publication_date = parse_date(candidate.get("publication_date")) or same_url.publication_date
        same_url.crawl_metadata = {
            **(same_url.crawl_metadata or {}),
            "triples": candidate.get("triples") or [],
            "properties": candidate.get("properties") or [],
            "indexed": False,
            "diff": diff[:5000],
        }
        same_url.extraction_state = "pending"
        same_url.extraction_error = None
        same_url.status = "stale"
        db.add(
            KBDocumentVersion(
                instance_id=instance.id,
                document_id=same_url.id,
                content_hash=digest,
                version=same_url.version,
                content_text=same_url.content_text,
                change_summary=diff[:2000] or "Content changed on re-crawl.",
            )
        )
        record_document_source(db, instance, same_url, site, url=candidate.get("url"))
        _audit(
            db,
            instance.id,
            "document_new_version",
            actor=actor,
            target_type="document",
            target_id=same_url.id,
            detail={"version": same_url.version, "previous_hash": previous_hash_value},
        )
        if commit:
            db.commit()
        return same_url

    doc = KBRegistryDocument(
        instance_id=instance.id,
        site_id=site.id if site else None,
        canonical_url=canonical,
        content_hash=digest,
        title=sanitise_text(candidate.get("title")) or candidate.get("url") or "Untitled document",
        content_type=candidate.get("content_type") or "text/html",
        snippet=sanitise_text(candidate.get("snippet")) or None,
        publication_date=parse_date(candidate.get("publication_date")),
        status=candidate.get("status") or "candidate",
        content_text=text or None,
        crawl_metadata={
            "triples": candidate.get("triples") or [],
            "properties": candidate.get("properties") or [],
            "discovered_from": site.url if site else None,
            "requested_url": candidate.get("requested_url"),
            "language": candidate.get("language"),
            **(candidate.get("crawl_metadata") or {}),
        },
    )
    if doc.status == "rejected":
        doc.rejection_reason = candidate.get("rejection_reason")
    if doc.status in {"validated", "ingested"}:
        doc.validated_at = now()
    # The SELECT above cannot be the whole duplicate story: two writers can pass
    # it for the same bytes at the same time, and an archive can carry the same
    # file twice, in which case the second member's SELECT runs before the first
    # member's row is visible. The unique constraint is the real invariant, so a
    # violation means "that document already exists", not "this import failed".
    # The savepoint keeps the failed INSERT from aborting the caller's
    # transaction -- the same failure mode that turned an embedding error into a
    # discarded document.
    try:
        with db.begin_nested():
            db.add(doc)
            db.flush()
    except IntegrityError:
        # The savepoint rollback usually removes the failed pending object on its
        # own; expunge it only when it survived, or expunge raises
        # InvalidRequestError and hides the duplicate it was meant to resolve.
        if doc in db:
            db.expunge(doc)
        existing = _find_by_content_hash(db, instance.id, digest)
        if existing is None:  # not the duplicate we assumed; do not hide it
            raise
        return _surrender_to_existing(
            db, instance, existing, site, candidate, actor, commit=commit
        )
    record_document_source(db, instance, doc, site, url=candidate.get("url"))
    db.add(
        KBDocumentVersion(
            instance_id=instance.id,
            document_id=doc.id,
            content_hash=digest,
            version=1,
            content_text=doc.content_text,
            change_summary="First version discovered.",
        )
    )
    _audit(
        db,
        instance.id,
        "candidate_discovered",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"url": doc.canonical_url, "status": doc.status},
    )
    if commit:
        db.commit()
    return doc


def discover_site(
    db: Session,
    instance: KBInstance,
    site_id: str,
    *,
    candidates: Optional[List[Dict[str, Any]]] = None,
    actor: str = ACTOR_DEFAULT,
    resume_state: Optional[Dict[str, Any]] = None,
    deadline_seconds: Optional[float] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Discover candidate documents for one reference site.

    Live discovery is a real crawl: the seed page plus its same-scope links, each
    fetched and reduced to text and metadata. That is what makes re-running it
    meaningful — a page whose text changed produces a new version, a page that did
    not is a genuine duplicate, and a site that is protected or unreachable says so
    instead of returning an unchanged empty list.

    ``candidates`` remains the deterministic path used by the demo and by tests.
    """
    site = db.get(KBReferenceSite, site_id)
    if site is None or site.instance_id != instance.id:
        raise KeyError("Reference site not found")
    if site.url.startswith("upload:"):
        # An upload batch has no URL to crawl. Saying so is better than handing
        # `upload:partner-evaluations` to an HTTP client and reporting a DNS
        # failure as though the site were unreachable.
        raise ValueError(
            "This source holds uploaded files, not a website; there is nothing to crawl"
        )

    report: Dict[str, Any] = {}
    started = time.monotonic()
    if candidates:
        found = list(candidates)
        # Supplied candidates are the deterministic path used by the demo and by
        # tests; report the same fields so a run log entry has one shape.
        report = {
            "source": "supplied",
            "candidates": len(found),
            "fetched": len(found),
            "links_found": 0,
            "blocked": 0,
            "robots_denied": 0,
        }
    else:
        scope = site.scope or {}
        credential = document_access.resolve_credentials(
            site.cf_access_client_id, site.cf_access_client_secret, site.cf_token_url
        )
        outcome = discovery.discover(
            site.url,
            scope=scope,
            client_id=credential["client_id"],
            client_secret=credential["client_secret"],
            token_url=credential["token_url"],
            profile=getattr(site, "crawl_profile", None),
            max_depth=scope.get("max_depth"),
            resume_state=resume_state,
            deadline_seconds=deadline_seconds,
        )
        found = outcome["candidates"]
        report = outcome["report"]
        # The report says whether a credential was used and whose it was: "auth:
        # None" next to a 403 is the difference between a missing credential and
        # a site that refuses one.
        report["credential_source"] = credential["source"]
    report["duration_ms"] = int((time.monotonic() - started) * 1000)

    created = 0
    updated = 0
    duplicates = 0

    for candidate in found:
        canonical = (candidate.get("canonical_url") or candidate.get("url") or "").strip()
        digest = candidate.get("content_hash") or content_hash(
            candidate.get("content_text") or candidate.get("snippet") or candidate.get("url") or ""
        )

        same_hash = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance.id,
                KBRegistryDocument.content_hash == digest,
            )
            .first()
        )
        if same_hash is not None:
            duplicates += 1
            _audit(
                db,
                instance.id,
                "duplicate_candidate_suppressed",
                actor=actor,
                target_type="document",
                target_id=same_hash.id,
                detail={"url": canonical},
            )
            continue

        before = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance.id,
                KBRegistryDocument.canonical_url == canonical,
            )
            .first()
        )
        previous_version = before.version if before else None
        # A savepoint per candidate, for the same reason as in uploads: one
        # document PostgreSQL cannot store must not discard the rest of a crawl.
        # The registry writes text extracted from arbitrary PDFs, and a single
        # unrepresentable character used to fail the whole run.
        try:
            with db.begin_nested():
                doc = upsert_candidate(
                    db, instance, site, candidate, actor=actor, commit=False
                )
        except Exception as exc:  # noqa: BLE001 - one document, not the crawl
            skipped = (report.get("skipped_unstorable") or [])
            skipped.append({"url": canonical, "reason": type(exc).__name__})
            report["skipped_unstorable"] = skipped
            log.warning("candidate %s could not be stored: %s", canonical, exc)
            continue
        if previous_version is None:
            created += 1
        elif doc.version != previous_version:
            updated += 1
        else:
            duplicates += 1

    site.last_discovered_at = now()
    _audit(
        db,
        instance.id,
        "site_discovery_run",
        actor=actor,
        target_type="site",
        target_id=site.id,
        detail={
            "created": created,
            "updated": updated,
            "duplicates": duplicates,
            "fetched": report.get("fetched"),
            "blocked": report.get("blocked"),
            "mode": site.discovery_mode,
        },
    )

    outcome = _discovery_outcome(report, created + updated, blocked=report.get("blocked") or 0)

    # ``run_id`` is passed by the background worker, which owns the run row and
    # writes progress to it. Without it this is the synchronous path (the demo and
    # the tests), which records its own single-chunk run.
    if run_id is None:
        run = KBDiscoveryRun(
            instance_id=instance.id,
            site_id=site.id,
            trigger="scheduled" if actor == "scheduler" else "manual",
            actor=actor,
            status="completed",
            outcome=outcome,
            chunks=1,
            remaining=int(report.get("remaining") or 0),
            discovered=len(found),
            created=created,
            updated=updated,
            duplicates=duplicates,
            fetched=report.get("fetched") or 0,
            blocked=report.get("blocked") or 0,
            robots_denied=report.get("robots_denied") or 0,
            duration_ms=report.get("duration_ms"),
            report=report,
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id
    else:
        # Round-trip the run id so the caller can poll it.
        existing = db.get(KBDiscoveryRun, run_id)
        if existing is not None:
            existing.created = (existing.created or 0) + created
            existing.updated = (existing.updated or 0) + updated
            existing.duplicates = (existing.duplicates or 0) + duplicates
            db.commit()

    return {
        "site_id": site.id,
        "run_id": run_id,
        "outcome": outcome,
        "created": created,
        "updated": updated,
        "duplicates": duplicates,
        "discovered": len(found),
        "mode": site.discovery_mode,
        "schedule": site.schedule,
        "report": report,
    }


def _discovery_outcome(report: Dict[str, Any], produced: int, *, blocked: int) -> str:
    """Classify a run so the UI can show a status instead of a count of zero.

    Each value answers a different question a curator has:

    * ``ok`` — worked, and new documents arrived;
    * ``empty`` — worked, nothing new;
    * ``partial`` — stopped early on its time or fetch budget. Not a failure: a
      polite crawl of a large site takes longer than one request can wait, and
      re-running resumes because collected documents are deduplicated by hash.
      This must not be reported as an error, or a working crawl looks broken.
    * ``blocked`` — the site refused us (auth, robots, 403);
    * ``error`` — the crawl could not run at all.
    """
    if report.get("truncated"):
        return "partial"
    seed_failed = report.get("seed_status") in (None,)
    if seed_failed or (report.get("errors") and blocked and produced == 0):
        return "blocked" if blocked else "error"
    if blocked and produced == 0:
        return "blocked"
    if report.get("errors") and produced == 0 and not report.get("fetched"):
        return "error"
    if produced == 0:
        return "empty"
    return "ok"


def list_discovery_runs(
    db: Session,
    instance: KBInstance,
    *,
    site_id: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    query = db.query(KBDiscoveryRun).filter(KBDiscoveryRun.instance_id == instance.id)
    if site_id:
        query = query.filter(KBDiscoveryRun.site_id == site_id)
    rows = query.order_by(KBDiscoveryRun.started_at.desc()).limit(limit).all()
    return [row.as_dict() for row in rows]


def _filtered_documents_query(
    db: Session,
    instance_id: str,
    *,
    status: Optional[str] = None,
    site_id: Optional[str] = None,
):
    """The document query for one set of filters, before ordering or paging.

    Shared by the page and its count so the two can never disagree: a count built
    from a slightly different filter is how "showing 200 of 1494" becomes a lie.
    """
    query = db.query(KBRegistryDocument).filter(KBRegistryDocument.instance_id == instance_id)
    if status:
        query = query.filter(KBRegistryDocument.status == status)
    if site_id:
        if site_id == "none":
            # Neither a legacy column value nor a join row: a document that
            # belongs to no source at all.
            # "No source" means no *named* source. Every document has a link row
            # now — a sourceless one has a row with a NULL site_id — so asking
            # for "any row at all" would return nothing.
            sourced = db.query(KBDocumentSource.document_id).filter(
                KBDocumentSource.instance_id == instance_id,
                KBDocumentSource.site_id.isnot(None),
            )
            query = query.filter(
                KBRegistryDocument.site_id.is_(None),
                ~KBRegistryDocument.id.in_(sourced),
            )
        else:
            # Membership, not the legacy column: a document found by two sources
            # now belongs to both, and filtering by either must return it.
            sourced = db.query(KBDocumentSource.document_id).filter(
                KBDocumentSource.instance_id == instance_id,
                KBDocumentSource.site_id == site_id,
            )
            query = query.filter(
                or_(
                    KBRegistryDocument.site_id == site_id,
                    KBRegistryDocument.id.in_(sourced),
                )
            )
    return query


def list_document_ids(
    db: Session,
    instance_id: str,
    *,
    status: Optional[str] = None,
    site_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Every document id matching the filters, unpaged.

    For "select all matching". Kept separate from the page so the caller can act
    on the whole filtered set without transferring the records themselves.
    """
    rows = (
        _filtered_documents_query(db, instance_id, status=status, site_id=site_id)
        .with_entities(KBRegistryDocument.id)
        .order_by(KBRegistryDocument.discovered_at.desc())
        .all()
    )
    ids = [row[0] for row in rows]
    return {"ids": ids, "total": len(ids)}


def needs_reconversion(document: "KBRegistryDocument") -> bool:
    """Whether this document's text came from a converter that kept no structure.

    Every document ingested before the Markdown converters existed holds text
    that was flattened to one line, and its `parser_used` is absent because
    nothing recorded one. That is the condition to detect — not "the text looks
    flat", which would also match a genuinely short document.
    """
    return not ((document.crawl_metadata or {}).get("parser_used"))


def upgrade_from_original(
    db: Session,
    instance: KBInstance,
    document: "KBRegistryDocument",
    data: bytes,
    filename: str,
    content_type: str,
    *,
    stored_name: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Re-convert a document from its original bytes and re-ingest it.

    Exists because the first version of the pipeline threw the originals away, so
    the only way to give those documents structure is to see the file again. A
    re-upload of the same archive therefore must not be reported as "duplicate, "
    nothing to do" and discarded — that is the one action that can repair them.

    The document keeps its id, its sources and its place in the registry: the
    bytes did not change, only our ability to read them. Only the derived state
    is replaced — text, hash, chunks, embeddings, extraction.
    """
    from app.services.kb import markdown as markdown_lib

    markdown, parser_used, note = markdown_lib.to_markdown(data, content_type, filename)
    if not markdown.strip():
        return {"document_id": document.id, "upgraded": False, "reason": "no text recovered"}

    outcome = _replace_document_text(
        db,
        instance,
        document,
        markdown,
        parser_used=parser_used,
        note=note,
        filename=filename,
        byte_count=len(data),
        stored_name=stored_name,
        actor=actor,
    )
    if not outcome.get("upgraded"):
        return outcome
    return {**outcome, "ingestion": outcome.pop("_ingestion", None)}


def _replace_document_text(
    db: Session,
    instance: KBInstance,
    document: "KBRegistryDocument",
    markdown: str,
    *,
    parser_used: str,
    note: Optional[str],
    filename: Optional[str],
    byte_count: Optional[int],
    stored_name: Optional[str],
    actor: str,
    source: str = "original",
) -> Dict[str, Any]:
    """Swap a document's text for a better conversion and re-ingest it.

    The one place that knows how to update a document in place, shared by the two
    ways a better conversion can arrive: the original file (a re-upload) and a
    re-fetch of its source URL.

    The document keeps its id, its sources and its place in the registry. Only the
    derived state is replaced — text, hash, chunks, embeddings, extraction —
    because what changed is our ability to read the bytes, not the bytes.
    """
    previous_length = len(document.content_text or "")
    new_hash = content_hash(markdown)
    if new_hash != document.content_hash:
        # The hash is the hash of the stored text, so it moves with it. A clash
        # means another document already holds this exact text — the same document
        # by definition — and it must not be overwritten.
        clash = (
            db.query(KBRegistryDocument.id)
            .filter(
                KBRegistryDocument.instance_id == instance.id,
                KBRegistryDocument.content_hash == new_hash,
                KBRegistryDocument.id != document.id,
            )
            .first()
        )
        if clash is not None:
            return {
                "document_id": document.id,
                "upgraded": False,
                "reason": "another document already holds this text",
            }

    metadata = dict(document.crawl_metadata or {})
    metadata.update(
        {
            "parser_used": parser_used,
            "extraction_note": note,
            "reconverted": True,
            "reconverted_from": source,
            "previous_text_bytes": previous_length,
            # Cleared so `ingest_document` does not see "content unchanged" and
            # skip the work: the content genuinely changed.
            "ingested_hash": None,
        }
    )
    if filename:
        metadata["original_filename"] = metadata.get("original_filename") or filename
        metadata["link_text"] = metadata.get("link_text") or filename
    if byte_count is not None:
        metadata["bytes"] = byte_count
    metadata["text_bytes"] = len(markdown)
    if stored_name:
        metadata["originals_path"] = stored_name

    document.content_text = markdown
    document.content_hash = new_hash
    document.crawl_metadata = metadata
    db.flush()

    # Only a document that is in the knowledge base gets chunked and embedded. A
    # candidate has not been validated yet, and embedding it here would put an
    # unapproved document into search — the one decision validation exists to
    # make. Its text is improved now and ingested when a curator accepts it.
    ingestion: Optional[Dict[str, Any]] = None
    if document.status in {"ingested", "validated", "stale"}:
        ingestion = ingest_document(db, instance, document, actor=actor)
    _audit(
        db,
        instance.id,
        "document_reconverted",
        actor=actor,
        target_type="document",
        target_id=document.id,
        detail={
            "parser_used": parser_used,
            "source": source,
            "previous_text_bytes": previous_length,
            "text_bytes": len(markdown),
        },
    )
    db.commit()
    return {
        "document_id": document.id,
        "upgraded": True,
        "parser_used": parser_used,
        "previous_text_bytes": previous_length,
        "text_bytes": len(markdown),
        "reingested": ingestion is not None,
        "_ingestion": ingestion,
    }


def reconvert_from_source(
    db: Session, instance: KBInstance, document: "KBRegistryDocument", *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    """Re-fetch a crawled document from its URL and re-convert it.

    The counterpart of `upgrade_from_original` for documents that came from the
    web: their "original" is a URL, and it can be fetched again — through the
    outbound policy, robots.txt, the site's crawl profile and its crawl-delay, not
    a bare GET.

    Refuses uploads, whose source is not addressable, and documents whose URL is
    not http(s). Reports a robots denial rather than working around it.
    """
    from app.services.kb import discovery

    url = (document.canonical_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {
            "document_id": document.id,
            "upgraded": False,
            "reason": "this document has no fetchable source URL",
        }

    site = db.get(KBReferenceSite, document.site_id) if document.site_id else None
    fetched = discovery.refetch_document(
        url,
        profile=getattr(site, "crawl_profile", None),
        # The Accept header must match the URL's actual kind. A crawler asks for a
        # document with `Accept: application/pdf`; asking that of a page is a
        # header no browser sends on navigation, and some CDNs answer it with
        # something that converts to nothing.
        expect_document=not (document.content_type or "").startswith("text/html"),
        # The site's own Access credentials, or the deployment's: a protected site
        # answers 403 without them, and re-reading a document we hold is not a
        # reason to bypass the authentication the crawl had to present.
        cf_access_client_id=getattr(site, "cf_access_client_id", None),
        cf_access_client_secret=getattr(site, "cf_access_client_secret", None),
        cf_token_url=getattr(site, "cf_token_url", None),
    )
    if "error" in fetched:
        return {"document_id": document.id, "upgraded": False, "error": fetched["error"]}

    from app.services.kb import markdown as markdown_lib

    filename = url.rsplit("/", 1)[-1] or document.title
    markdown, parser_used, note = markdown_lib.to_markdown(
        fetched["content"], fetched.get("content_type", ""), filename
    )
    if not markdown.strip() and "pdf" in (fetched.get("content_type") or "").lower():
        # A scanned PDF has no text layer. The old pipeline recovered those with
        # tesseract, so a document that had text before must not come back empty:
        # OCR is the last step of the ingestion cascade, and re-conversion has to
        # walk the same one.
        ocr_text, ocr_note = discovery.ocr_pdf(fetched["content"])
        if ocr_text:
            markdown = discovery.plain_text_to_markdown(ocr_text)
            parser_used = "ocr"
            note = ocr_note
    if not markdown.strip():
        return {"document_id": document.id, "upgraded": False, "reason": "no text recovered"}

    outcome = _replace_document_text(
        db,
        instance,
        document,
        markdown,
        parser_used=parser_used,
        note=note,
        filename=None,
        byte_count=len(fetched["content"]),
        stored_name=None,
        actor=actor,
        source="refetch",
    )
    if not outcome.get("upgraded"):
        return outcome
    return {**outcome, "ingestion": outcome.pop("_ingestion", None)}


def document_original_link(instance_id: str, document: "KBRegistryDocument") -> Dict[str, Any]:
    """Where a reader can open this document's source.

    Every document has one, and it is one of two shapes:

    * a **website** — the canonical URL, opened directly;
    * an **upload** — the retained original, served by this API, because the file
      lives on the server and has no public address.

    Returns ``label``, which is the page's own words for the file when the site
    provided them: a curator searching the registry recognises "Kenya WASH
    evaluation 2024" and not ``report-final-v3-2.pdf``.
    """
    meta = document.crawl_metadata or {}
    url = (document.canonical_url or "").strip()
    label = meta.get("link_text") or meta.get("original_filename") or document.title
    if url.startswith("upload:"):
        from app.services.kb import uploads

        stored = meta.get("originals_path")
        return {
            "kind": "upload",
            "label": label,
            "filename": meta.get("original_filename") or document.title,
            "available": bool(stored and uploads.original_path(instance_id, stored)),
            # Served by this API rather than linked on disk: a browser cannot read
            # a server path, and exposing one would leak the filesystem layout.
            "url": f"/api/v1/kb/instances/{instance_id}/documents/{document.id}/original",
            "stored_name": stored,
        }
    return {
        "kind": "website",
        "label": label,
        "filename": None,
        "available": bool(url),
        "url": url or None,
        "stored_name": None,
    }


def document_original(
    db: Session, instance_id: str, document_id: str
) -> Tuple[Optional[str], str, str]:
    """Absolute path of a retained original, its filename, and its content type.

    ``(None, …)`` when nothing is held: an upload imported before originals were
    kept, or a document fetched from the web, whose "original" is its URL.
    """
    row = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.id == document_id,
        )
        .first()
    )
    if row is None:
        raise KeyError("Document not found")
    from app.services.kb import uploads

    meta = row.crawl_metadata or {}
    path = uploads.original_path(instance_id, meta.get("originals_path") or "")
    if path is None:
        return None, "", row.content_type or "application/octet-stream"
    filename = meta.get("original_filename") or os.path.basename(path)
    return path, filename, row.content_type or "application/octet-stream"


def document_detail(db: Session, instance_id: str, document_id: str) -> Dict[str, Any]:
    """One document with every piece of metadata the pipeline holds for it.

    The preview showed a snippet and a handful of badges. A curator deciding
    whether to trust a document needs the rest, and it was all already stored —
    split between columns, `crawl_metadata`, the graph and the chunk table. Two
    groups, because they answer different questions:

    * **inherited** — what we received: where it came from, what it is, when it was
      published and discovered, how it was converted.
    * **created** — what we derived from it: chunks, embeddings, section types,
      extraction version, the facts written to the graph.

    Every value is read, never inferred. A key that was never recorded is absent
    rather than shown as zero, because "0 chunks" and "chunks never counted" are
    different facts and the second one is a bug.
    """
    row = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.id == document_id,
        )
        .first()
    )
    if row is None:
        raise KeyError("Document not found")

    meta = row.crawl_metadata or {}
    site = db.get(KBReferenceSite, row.site_id) if row.site_id else None

    links = (
        db.query(KBDocumentSource, KBReferenceSite)
        .outerjoin(KBReferenceSite, KBReferenceSite.id == KBDocumentSource.site_id)
        .filter(
            KBDocumentSource.instance_id == instance_id,
            KBDocumentSource.document_id == row.id,
        )
        .all()
    )
    sources = [
        {
            "site_id": link.site_id,
            "site_name": site_row.name if site_row else None,
            "url": link.url,
            "first_seen_at": iso(link.first_seen_at),
            "last_seen_at": iso(link.last_seen_at),
            "reference_kind": reference_kind(site_row.url) if site_row else None,
        }
        for link, site_row in links
    ]

    # What this document put into the graph. Provenance on the entity records the
    # document it came from, so this is exact rather than a guess from the text.
    # One query over (id, type, provenance), filtered in Python: reading each
    # entity individually would be one round-trip per node in the graph.
    graph_entities = [
        (entity_id, entity_type)
        for entity_id, entity_type, provenance in db.query(
            KBEntity.id, KBEntity.entity_type, KBEntity.provenance
        ).filter(
            KBEntity.instance_id == instance_id,
            KBEntity.status != "rejected",
        )
        if row.id in ((provenance or {}).get("documents") or [])
    ]
    extraction = meta.get("extraction") or {}
    extraction_stats = extraction.get("stats") or {}

    def inherited(key: str, label: str, value: Any, **extra: Any) -> Dict[str, Any]:
        return {"key": key, "label": label, "value": value, "group": "inherited", **extra}

    def created(key: str, label: str, value: Any, **extra: Any) -> Dict[str, Any]:
        return {"key": key, "label": label, "value": value, "group": "created", **extra}

    fields: List[Dict[str, Any]] = []

    # -- inherited ------------------------------------------------------
    fields.append(inherited("title", "Title", row.title))
    fields.append(
        inherited(
            "canonical_url",
            "Source location",
            row.canonical_url,
            link=row.canonical_url if str(row.canonical_url).startswith(("http",)) else None,
        )
    )
    if meta.get("original_filename"):
        fields.append(inherited("original_filename", "Original filename", meta["original_filename"]))
    fields.append(inherited("content_type", "Content type", row.content_type))
    fields.append(inherited("language", "Language", meta.get("language")))
    fields.append(inherited("publication_date", "Publication date", iso(row.publication_date)))
    fields.append(inherited("discovered_at", "Discovered", iso(row.discovered_at)))
    fields.append(inherited("validated_at", "Validated", iso(row.validated_at)))
    fields.append(inherited("ingested_at", "Ingested", iso(row.ingested_at)))
    fields.append(inherited("status", "Status", row.status))
    fields.append(inherited("version", "Content version", row.version))
    fields.append(
        inherited(
            "sources",
            "Reference(s)",
            ", ".join(item["site_name"] or "no source" for item in sources) or None,
            detail=sources,
        )
    )
    fields.append(inherited("content_hash", "Content hash", row.content_hash, mono=True))
    if meta.get("bytes") is not None:
        fields.append(
            inherited(
                "bytes",
                "File size",
                meta["bytes"],
                detail="bytes" if meta.get("bytes") else None,
            )
        )
    if meta.get("text_bytes") is not None:
        fields.append(inherited("text_bytes", "Extracted text", meta["text_bytes"], detail="bytes"))
    if meta.get("http_status") is not None:
        fields.append(inherited("http_status", "HTTP status", meta["http_status"]))
    if meta.get("fetched_at"):
        fields.append(inherited("fetched_at", "Fetched", meta["fetched_at"]))
    if meta.get("kind"):
        fields.append(inherited("kind", "Received as", meta["kind"]))
    if meta.get("parser_used"):
        fields.append(
            inherited(
                "parser_used",
                "Converter",
                meta["parser_used"],
                detail="which extractor produced the Markdown above",
            )
        )
    if meta.get("uploaded_by"):
        fields.append(inherited("uploaded_by", "Uploaded by", meta["uploaded_by"]))
    if meta.get("extraction_note"):
        fields.append(inherited("extraction_note", "Converter note", meta["extraction_note"]))
    if meta.get("canonical_ignored"):
        fields.append(
            inherited(
                "canonical_ignored",
                "Declared canonical ignored",
                meta["canonical_ignored"],
                detail="a canonical pointing off this site is not trusted",
            )
        )
    if meta.get("depth") is not None:
        fields.append(inherited("depth", "Crawl depth", meta["depth"]))
    if row.rejection_reason:
        fields.append(inherited("rejection_reason", "Rejection reason", row.rejection_reason))

    # -- created --------------------------------------------------------
    fields.append(created("extraction_state", "Extraction state", row.extraction_state))
    fields.append(created("extraction_version", "Extraction version", row.extraction_version))
    if row.extraction_error:
        fields.append(created("extraction_error", "Extraction error", row.extraction_error))
    if meta.get("chunks") is not None:
        fields.append(created("chunks", "Chunks", meta["chunks"]))
    if meta.get("embedded") is not None:
        fields.append(created("embedded", "Embedded chunks", meta["embedded"]))
    if meta.get("chunk_tokens") is not None:
        fields.append(created("chunk_tokens", "Chunk tokens", meta["chunk_tokens"]))
    if meta.get("embedding_errors"):
        fields.append(
            created(
                "embedding_errors",
                "Embedding errors",
                len(meta["embedding_errors"]),
                detail=meta["embedding_errors"][:3],
            )
        )
    if meta.get("sections"):
        fields.append(
            created(
                "sections",
                "Section types",
                ", ".join(f"{name} ×{count}" for name, count in sorted(meta["sections"].items())),
                detail="how each chunk was classified for filtering and card sections",
            )
        )
    if meta.get("footnotes_inlined") is not None:
        fields.append(created("footnotes_inlined", "Footnotes attached", meta["footnotes_inlined"]))
    if extraction:
        fields.append(created("extraction_method", "Extraction method", extraction.get("method")))
        fields.append(
            created(
                "ontology_version",
                "Ontology version used",
                extraction.get("ontology_version") or meta.get("ontology_version"),
            )
        )
        fields.append(created("entities", "Entities extracted", extraction_stats.get("entities")))
        fields.append(created("triples", "Triples extracted", extraction_stats.get("triples")))
        fields.append(
            created("properties_extracted", "Property facts", extraction_stats.get("properties"))
        )
        if extraction_stats.get("unmapped"):
            fields.append(
                created(
                    "unmapped",
                    "Unmapped signals",
                    extraction_stats["unmapped"],
                    detail="facts the ontology has no type for; they feed the refinement queue",
                )
            )
        if extraction.get("degraded"):
            fields.append(created("degraded", "Extraction degraded", extraction["degraded"]))
    if meta.get("indexed") is not None:
        fields.append(created("indexed", "Written to the graph", bool(meta["indexed"])))
    if meta.get("ingested_hash"):
        fields.append(
            created(
                "ingested_hash",
                "Hash at ingestion",
                meta["ingested_hash"],
                mono=True,
                detail="compared next time to decide whether re-embedding could change anything",
            )
        )

    return {
        "document": row.as_dict(include_content=True),
        "original": document_original_link(instance_id, row),
        "metadata": {
            "inherited": [item for item in fields if item["group"] == "inherited"],
            "created": [item for item in fields if item["group"] == "created"],
            "sources": sources,
            "site": site.name if site else None,
            "graph": {
                "entities_in_graph": len(graph_entities),
                "entity_types": sorted({entity_type for _id, entity_type in graph_entities}),
            },
        },
    }


def list_documents_page(
    db: Session,
    instance_id: str,
    *,
    status: Optional[str] = None,
    site_id: Optional[str] = None,
    include_content: bool = False,
    limit: int = 200,
    offset: int = 0,
    sort: str = "discovered_at",
    direction: str = "desc",
) -> Dict[str, Any]:
    """One page of documents plus the total that page belongs to.

    The list used to be capped at 200 with no way to tell. A knowledge base with
    1494 candidates returned 200 and said nothing, so the Candidates tab showed a
    fraction of the review queue and looked complete — the worst kind of wrong,
    because it silently hides most of the work.

    ``total`` counts the same filters as the page, so "showing 200 of 1494" is
    true rather than an estimate. It is a COUNT, not a fetch.

    Ordering is applied here rather than in the browser for the same reason:
    sorting a page sorts the page, so a column header would reorder the visible
    200 and leave the rest untouched — which reads as "these are the oldest
    documents" while they are only the oldest of an arbitrary slice.
    """
    total = _filtered_documents_query(
        db, instance_id, status=status, site_id=site_id
    ).count()
    documents = list_documents(
        db,
        instance_id,
        status=status,
        site_id=site_id,
        include_content=include_content,
        limit=limit,
        offset=offset,
        sort=sort,
        direction=direction,
    )
    return {
        "documents": documents,
        "total": total,
        "offset": offset,
        "limit": limit,
        "returned": len(documents),
        "truncated": offset + len(documents) < total,
        "sort": sort,
        "direction": direction,
    }


# The columns a list may be ordered by. A whitelist, not a passthrough: the
# parameter arrives from the query string, and an unmapped attribute would be an
# AttributeError at best.
_DOCUMENT_SORT_COLUMNS = {
    "title": KBRegistryDocument.title,
    "type": KBRegistryDocument.content_type,
    "status": KBRegistryDocument.status,
    "publication_date": KBRegistryDocument.publication_date,
    "discovered_at": KBRegistryDocument.discovered_at,
}


def list_documents(
    db: Session,
    instance_id: str,
    *,
    status: Optional[str] = None,
    site_id: Optional[str] = None,
    include_content: bool = False,
    limit: Optional[int] = 200,
    offset: int = 0,
    sort: str = "discovered_at",
    direction: str = "desc",
) -> List[Dict[str, Any]]:
    """Documents in one instance, optionally filtered.

    ``site_id`` is how a curator answers "what did this source give us?" — asked
    with an explicit sentinel, because "no filter" and "the null source" are
    different questions and a missing parameter would answer the second one.
    """
    query = _filtered_documents_query(db, instance_id, status=status, site_id=site_id)
    column = _DOCUMENT_SORT_COLUMNS.get(sort, KBRegistryDocument.discovered_at)
    ordered = column.desc() if direction != "asc" else column.asc()
    # Undated documents last in both directions: an empty date is not the oldest
    # date, and putting it first reads as "the most recent".
    rows = query.order_by(ordered.nulls_last(), KBRegistryDocument.id.asc())
    if offset:
        rows = rows.offset(max(0, offset))
    if limit is not None:
        rows = rows.limit(limit)
    rows = rows.all()
    documents = [row.as_dict(include_content=include_content) for row in rows]
    # Every row carries where to open its source, so the table can always show a
    # link — a website URL or the retained original of an upload.
    for document, row in zip(documents, rows):
        document["original"] = document_original_link(instance_id, row)

    # Attach the source lineage in one query rather than one per document: a list
    # of 200 would otherwise be 200 round trips, and the count is what tells a
    # curator "this PDF was found by two sites" at a glance.
    if documents:
        ids = [doc["id"] for doc in documents]
        rows_by_document: Dict[str, List[Dict[str, Any]]] = {}
        links = (
            db.query(KBDocumentSource, KBReferenceSite)
            .outerjoin(KBReferenceSite, KBReferenceSite.id == KBDocumentSource.site_id)
            .filter(
                KBDocumentSource.instance_id == instance_id,
                KBDocumentSource.document_id.in_(ids),
            )
            .order_by(KBDocumentSource.first_seen_at)
            .all()
        )
        for link, site in links:
            rows_by_document.setdefault(link.document_id, []).append(
                {
                    "site_id": link.site_id,
                    "site_name": site.name if site else None,
                    "url": link.url,
                }
            )
        for document in documents:
            entries = rows_by_document.get(document["id"], [])
            document["source_count"] = len(entries)
            document["sources"] = entries
    return documents


def set_document_status(
    db: Session,
    instance: KBInstance,
    document_id: str,
    decision: str,
    *,
    reason: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")
    if decision not in {"validated", "rejected", "candidate"}:
        raise ValueError("Decision must be validated, rejected, or candidate")

    previous = doc.status
    doc.status = decision
    if decision == "validated":
        doc.validated_at = now()
        doc.rejection_reason = None
    elif decision == "rejected":
        doc.rejection_reason = reason or "Rejected by curator"
        # Provenance-preserving soft delete: facts already derived stay in the
        # graph, but they are flagged orphaned so cards can show the loss.
        _mark_document_facts_orphaned(db, instance.id, doc.id, True)
    elif decision == "candidate":
        _mark_document_facts_orphaned(db, instance.id, doc.id, False)

    _audit(
        db,
        instance.id,
        "document_status_changed",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"from": previous, "to": decision, "reason": reason},
    )
    db.commit()
    return doc.as_dict()


def bulk_set_document_status(
    db: Session,
    instance: KBInstance,
    document_ids: List[str],
    decision: str,
    *,
    reason: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    results = []
    for document_id in document_ids:
        try:
            results.append(set_document_status(db, instance, document_id, decision, reason=reason, actor=actor))
        except Exception as exc:  # one bad id must not abort the batch
            results.append({"id": document_id, "error": str(exc)})
    return {"updated": len([r for r in results if "error" not in r]), "results": results}


def remove_document(
    db: Session, instance: KBInstance, document_id: str, *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    """Provenance-preserving removal.

    The registry row is kept with status ``stale``; nothing the document fed into
    the graph or a card is deleted. Facts derived from it are flagged
    ``orphaned`` so a curator can see which statements lost their source. This is
    the soft-delete policy the specification asks to decide; hard deletion is not
    offered per document because it would silently rewrite approved cards.
    """
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")
    doc.status = "stale"
    _mark_document_facts_orphaned(db, instance.id, doc.id, True)
    _audit(
        db,
        instance.id,
        "document_removed",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"policy": "soft delete, provenance preserved"},
    )
    db.commit()
    return doc.as_dict()


def document_versions(db: Session, instance_id: str, document_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBDocumentVersion)
        .filter(
            KBDocumentVersion.instance_id == instance_id,
            KBDocumentVersion.document_id == document_id,
        )
        .order_by(KBDocumentVersion.version.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "version": row.version,
            "content_hash": row.content_hash,
            "change_summary": row.change_summary,
            "crawled_at": iso(row.crawled_at),
        }
        for row in rows
    ]


def recrawl_document(
    db: Session,
    instance: KBInstance,
    document_id: str,
    content_text: str,
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Apply a re-crawl result: changed hash creates a new version and a diff."""
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")
    site = db.get(KBReferenceSite, doc.site_id) if doc.site_id else None
    previous_hash = doc.content_hash
    updated = upsert_candidate(
        db,
        instance,
        site,
        {
            "title": doc.title,
            "url": doc.canonical_url,
            "content_type": doc.content_type,
            "snippet": doc.snippet,
            "content_text": content_text,
            "publication_date": iso(doc.publication_date),
            "status": "stale",
        },
        actor=actor,
    )
    return {
        "document": updated.as_dict(),
        "changed": updated.content_hash != previous_hash,
        "versions": document_versions(db, instance.id, doc.id),
    }


def _mark_document_facts_orphaned(db: Session, instance_id: str, document_id: str, orphaned: bool) -> None:
    entities = db.query(KBEntity).filter(KBEntity.instance_id == instance_id).all()
    for entity in entities:
        provenance = dict(entity.provenance or {})
        docs = list(provenance.get("documents") or [])
        if document_id not in docs:
            continue
        orphaned_docs = set(provenance.get("orphaned_documents") or [])
        if orphaned:
            orphaned_docs.add(document_id)
        else:
            orphaned_docs.discard(document_id)
        provenance["orphaned_documents"] = sorted(orphaned_docs)
        entity.provenance = provenance
    db.flush()


# ----------------------------------------------------------------------
# Ingestion
# ----------------------------------------------------------------------
def _chunk_text(text: str, size: int = 900) -> List[str]:
    """Backwards-compatible chunk list.

    Retained because callers outside ``ingest_document`` still expect strings.
    The real chunker is ``chunking.chunk_text`` — token-budgeted, footnote-aware,
    with a substance floor. ``size`` is ignored beyond a rough token estimate so
    an old call cannot silently keep the character heuristic.
    """
    from app.services.kb import chunking

    return chunking.chunk_text_plain(text)



def extract_document_record(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    *,
    actor: str = ACTOR_DEFAULT,
    force: bool = False,
    commit: bool = True,
) -> Dict[str, Any]:
    """Run extraction over one document and store the facts it produced.

    This is the step the pipeline was missing: ``index_document`` has always
    read ``crawl_metadata["triples"]``, but nothing wrote that key for a real
    document. Extraction is idempotent (re-running replaces the derived facts)
    and versioned (``extraction_version`` increments), so an ontology change can
    be re-applied to the whole registry without ambiguity about what ran last.

    ``force`` re-extracts a document that is already marked extracted; the
    normal path skips it. A failure is recorded on the document and re-raised so
    the caller can report it without losing the audit trail.
    """
    if doc.status not in {"validated", "ingested", "stale"} and not force:
        raise ValueError(
            f"Document {doc.id} is {doc.status}; validate it before extracting"
        )

    # Explicit facts win over derived ones. A caller that supplies curated
    # triples (the demo seed, an operator's corrected import, a test fixture)
    # has stated what the document says; re-deriving over that would silently
    # discard a human decision. Re-extraction stays available through
    # ``force``, which is what the ontology-change path uses.
    existing_triples = (doc.crawl_metadata or {}).get("triples") or []
    already_analysed = (doc.crawl_metadata or {}).get("extraction") is not None
    if existing_triples and not force and not already_analysed:
        doc.extraction_state = "extracted"
        doc.crawl_metadata = {
            **(doc.crawl_metadata or {}),
            "extraction": {
                "method": "provided",
                "degraded": None,
                "stats": {
                    "triples": len(existing_triples),
                    "properties": len((doc.crawl_metadata or {}).get("properties") or []),
                    "entities": len((doc.crawl_metadata or {}).get("entities") or []),
                    "unmapped": 0,
                },
            },
        }
        _audit(
            db,
            instance.id,
            "document_extraction_skipped",
            actor=actor,
            target_type="document",
            target_id=doc.id,
            detail={"reason": "explicit facts supplied", "triples": len(existing_triples)},
        )
        if commit:
            db.commit()
        return {
            "document_id": doc.id,
            "extraction": doc.crawl_metadata["extraction"],
            "version": doc.extraction_version,
        }

    text = doc.content_text or doc.snippet or ""
    title = doc.title or doc.canonical_url or "document"
    try:
        document = ontology_document(db, instance.id)
        result = extraction_lib.extract_document(
            text,
            document,
            document_title=title,
            ontology_version=instance.ontology_version,
        )
    except Exception as exc:
        doc.extraction_state = "failed"
        doc.extraction_error = f"{type(exc).__name__}: {exc}"[:500]
        doc.crawl_metadata = {
            **(doc.crawl_metadata or {}),
            "indexed": False,
            "extraction_error": doc.extraction_error,
        }
        _audit(
            db,
            instance.id,
            "document_extraction_failed",
            actor=actor,
            target_type="document",
            target_id=doc.id,
            detail={"error": doc.extraction_error},
        )
        if commit:
            db.commit()
        raise

    payload = result.as_dict()
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "triples": payload["triples"],
        "properties": payload["properties"],
        "entities": payload["entities"],
        "extraction": payload,
        "indexed": False,
    }
    # A document in a language the deployment did not declare is flagged, not
    # failed: the facts found are still real, but an empty graph now has an
    # explanation an operator can read.
    if not payload.get("language_supported", True):
        doc.crawl_metadata["extraction_language_unsupported"] = payload.get("language")
        log.warning(
            "Document %s is in %s, outside KB_EXTRACTION_LANGUAGES",
            doc.id,
            payload.get("language"),
        )
    else:
        doc.crawl_metadata.pop("extraction_language_unsupported", None)
    doc.extraction_state = "extracted"
    doc.extraction_error = result.degraded
    doc.extraction_version = (doc.extraction_version or 0) + 1

    for signal in payload["unmapped"]:
        _record_unmapped(
            db,
            instance.id,
            signal.get("kind") or "property",
            signal.get("label") or "",
            examples=signal.get("examples") or [title],
            entity_type=signal.get("entity_type"),
        )

    _audit(
        db,
        instance.id,
        "document_extracted",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={
            **payload["stats"],
            "method": payload["method"],
            "degraded": payload.get("degraded"),
            "extraction_version": doc.extraction_version,
        },
    )
    if commit:
        db.commit()
    return {"document_id": doc.id, "extraction": payload, "version": doc.extraction_version}


def ingest_document(
    db: Session, instance: KBInstance, doc: KBRegistryDocument, *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    if doc.status not in {"validated", "ingested", "stale"}:
        raise ValueError(f"Document {doc.id} is {doc.status}; only validated documents are ingested")

    existing_chunks = (
        db.query(KBChunk).filter(KBChunk.document_id == doc.id).count()
    )

    # Has this exact content already been ingested? Decided by hash, not by
    # status. A status-only check ("ingested and has chunks → skip") looked
    # equivalent and is not: a document whose bytes changed while its status was
    # still `ingested` would never re-embed, so a corrected PDF kept the old
    # vectors forever.
    #
    # When the hash matches, the whole pipeline is skipped: this is what stops the
    # same PDF — found again by a second source, re-uploaded under another name,
    # or re-queued after a version bump that did not change its content — from
    # paying the embedding cost twice.
    ingested_hash = (doc.crawl_metadata or {}).get("ingested_hash")
    # The key's *presence* distinguishes an explicitly invalidated document from
    # a legacy one. ``_replace_document_text`` clears the value to None when it
    # has a better conversion to ingest; reading that as "no hash recorded" made
    # the reconversion a no-op — the new text was stored, the old chunks were
    # kept, and the document was reported upgraded while nothing was re-read.
    hash_known = "ingested_hash" in (doc.crawl_metadata or {})
    if existing_chunks and ingested_hash and ingested_hash == doc.content_hash:
        _audit(
            db,
            instance.id,
            "ingestion_skipped",
            actor=actor,
            target_type="document",
            target_id=doc.id,
            detail={"reason": "content unchanged", "chunks": existing_chunks},
        )
        doc.status = "ingested"
        db.commit()
        return {
            "document_id": doc.id,
            "status": "ingested",
            "chunks": existing_chunks,
            "skipped": True,
            "reason": "content unchanged; embeddings already stored",
        }
    if doc.status == "ingested" and existing_chunks and not hash_known:
        # Legacy rows ingested before this hash was recorded: no way to prove the
        # content is unchanged, so keep the historical behaviour rather than
        # re-embedding every old document on the next pass.
        return {
            "document_id": doc.id,
            "status": "ingested",
            "chunks": existing_chunks,
            "skipped": True,
            "reason": "already ingested (no content hash recorded)",
        }

    text = doc.content_text or doc.snippet or ""
    if not text.strip():
        doc.status = "failed"
        doc.crawl_metadata = {**(doc.crawl_metadata or {}), "error": "No content to ingest"}
        _audit(
            db,
            instance.id,
            "ingestion_failed",
            actor=actor,
            target_type="document",
            target_id=doc.id,
            detail={"reason": "empty content"},
        )
        db.commit()
        return {"document_id": doc.id, "status": "failed", "error": "empty content"}

    # Re-ingest replaces chunks; the content hash did not change, so identity is
    # stable and the operation is idempotent.
    db.query(KBChunk).filter(KBChunk.document_id == doc.id).delete()
    vectors.delete_document(db, f"{instance.id}:{doc.id}")

    from app.services.kb import chunking

    specs = chunking.chunk_text(text)
    chunks = [spec.text for spec in specs]
    # The instance's embedding provider (base_url + model), so two knowledge
    # bases can embed with different models. Falls back to the environment.
    embed_config: Dict[str, Any] = {}
    try:
        from app.services.kb import providers

        resolved = providers.resolve(db, instance.id, "embedding")
        embed_config = {"base_url": resolved.get("base_url"), "model": resolved.get("model")}
    except Exception:  # noqa: BLE001 - provider lookup is an enhancement
        embed_config = {}
    chunk_rows: List[KBChunk] = []
    embedded = 0
    embedding_errors: List[str] = []
    for index, spec in enumerate(specs):
        chunk = spec.text
        vector_ref = f"{instance.id}:{doc.id}:{index}"
        try:
            # One savepoint per chunk. In PostgreSQL a failed statement aborts the
            # whole transaction: the exception can be caught, but every later
            # statement then fails with "current transaction is aborted". Without
            # this, one over-long value failed a chunk's embedding, poisoned the
            # session, failed the flush that inserts the chunk rows, and surfaced
            # as a PendingRollbackError that discarded an otherwise good document.
            # The savepoint confines the damage to the chunk that caused it.
            with db.begin_nested():
                status = vectors.store_embedding(
                    db,
                    document_id=vector_ref,
                    content=chunk,
                    document_type=doc.content_type or "kb-document",
                    document_source=doc.canonical_url,
                    embed_config=embed_config,
                    metadata={
                        "instance_id": instance.id,
                        "document_id": doc.id,
                        "content_hash": doc.content_hash,
                        "canonical_url": doc.canonical_url,
                        "site_id": doc.site_id,
                        "title": doc.title,
                        "publication_date": iso(doc.publication_date),
                        "chunk_index": index,
                        "ontology_version": instance.ontology_version,
                        "token_count": spec.token_count,
                        "footnotes_inlined": spec.footnotes_inlined,
                    },
                )
        except Exception as exc:
            status = "failed"
            reason = f"{type(exc).__name__}: {exc}"[:300]
            if len(embedding_errors) < 5:
                embedding_errors.append(reason)
            log.warning("Embedding store failed for %s: %s", vector_ref, exc)
        if status == "embedded":
            embedded += 1

        chunk_row = KBChunk(
            instance_id=instance.id,
            document_id=doc.id,
            chunk_index=index,
            content=chunk,
            embedding_ref=vector_ref,
            embedding_status=status,
        )
        db.add(chunk_row)
        chunk_rows.append(chunk_row)

    doc.status = "ingested"
    doc.ingested_at = now()
    # Section typing runs on the persisted rows so a reader can filter by it;
    # failure here must not fail an otherwise good ingestion. A human correction
    # is applied afterwards and wins over the inferred label, keyed on content
    # hash and chunk index so it survives this re-ingestion.
    section_counts: Dict[str, int] = {}
    correction_summary: Dict[str, Any] = {}
    try:
        from app.services.kb import corrections, section_typing

        if section_typing.section_typing_enabled() and chunk_rows:
            db.flush()
            section_counts = section_typing.apply_to_chunks(
                db, chunk_rows, instance_id=instance.id
            )
        if chunk_rows:
            db.flush()
            correction_summary = corrections.apply_corrections(
                db, instance.id, doc, chunk_rows
            )
    except Exception as exc:  # noqa: BLE001 - typing is an enrichment
        log.warning("Section typing skipped for %s: %s", doc.id, exc)

    inlined = sum(len(spec.footnotes_inlined) for spec in specs)
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "chunks": len(chunks),
        "embedded": embedded,
        # Why the rest did not embed, so a degraded document is diagnosable from
        # the document itself rather than only from the service log.
        "embedding_errors": embedding_errors,
        "chunk_tokens": sum(spec.token_count for spec in specs),
        "footnotes_inlined": inlined,
        "footnote_stats": chunking.footnote_stats(text),
        "sections": section_counts,
        "section_corrections": correction_summary,
        # The content hash this ingestion ran against. Compared next time to
        # decide whether re-embedding could change anything.
        "ingested_hash": doc.content_hash,
    }
    db.flush()

    # Extraction is part of ingestion, not a separate chore for the operator.
    # A document that is ingested but never extracted leaves the graph empty and
    # every card downstream thin, which is precisely the failure this closes.
    extraction_summary: Optional[Dict[str, Any]] = None
    if (os.getenv("KB_EXTRACTION_ON_INGEST") or "on").strip().lower() not in {
        "off",
        "0",
        "false",
        "no",
    }:
        try:
            extraction_summary = extract_document_record(
                db, instance, doc, actor=actor, commit=False
            )
        except Exception as exc:  # recorded on the document by the helper
            log.warning("Extraction failed for %s: %s", doc.id, exc)
            extraction_summary = {
                "document_id": doc.id,
                "error": doc.extraction_error or str(exc)[:300],
            }

    stats = (extraction_summary or {}).get("extraction", {}).get("stats") or {}
    _audit(
        db,
        instance.id,
        "document_ingested",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"chunks": len(chunks), "embedded": embedded, "extraction": stats},
    )
    db.commit()
    return {
        "document_id": doc.id,
        "status": "ingested",
        "chunks": len(chunks),
        "embedded": embedded,
        "skipped": False,
        "extraction": (extraction_summary or {}).get("extraction"),
    }


def ingest_validated(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Ingest every validated document, reporting progress one document at a time.

    `on_progress(stage, done, total)` fires after each document, not at the end.
    The stage-level reporting this replaced left a 2,675-document pipeline sitting
    at "0 of 2675" for hours — long enough to be indistinguishable from a hang,
    which is exactly how it was reported.
    """
    instance_id = instance.id
    docs = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status == "validated",
        )
        .all()
    )
    total = len(docs)
    if on_progress:
        on_progress(f"ingesting {total} document(s)", 0, total)
    results = []
    for position, doc in enumerate(docs, start=1):
        doc_id = doc.id
        title = (doc.title or "")[:60]
        try:
            results.append(ingest_document(db, instance, doc, actor=actor))
        except Exception as exc:
            # A failed statement aborts the transaction in PostgreSQL. Marking the
            # document failed and auditing that are themselves writes, so the
            # session must be rolled back first: without this they raised
            # PendingRollbackError and one uningestable document failed the whole
            # batch, which is how a single DOCX took down a 900-document run.
            db.rollback()
            failed = db.get(KBRegistryDocument, doc_id)
            if failed is not None:
                failed.status = "failed"
                failed.crawl_metadata = {
                    **(failed.crawl_metadata or {}),
                    "error": str(exc)[:1000],
                }
                _audit(
                    db,
                    instance_id,
                    "ingestion_failed",
                    actor=actor,
                    target_type="document",
                    target_id=doc_id,
                    detail={"reason": str(exc)[:300]},
                )
            db.commit()
            results.append(
                {"document_id": doc_id, "status": "failed", "error": str(exc)[:1000]}
            )
        if on_progress:
            # After every document, success or failure: a bar that only moves on
            # success would stall on a run that is failing every document.
            on_progress(f"ingested {position} of {total} — {title}", position, total)
    return {"ingested": len([r for r in results if r.get("status") == "ingested"]), "results": results}


# ----------------------------------------------------------------------
# Indexing and entity resolution
# ----------------------------------------------------------------------
def index_document(
    db: Session, instance: KBInstance, doc: KBRegistryDocument, *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    if doc.status != "ingested":
        raise ValueError("Only ingested documents are indexed")
    if (doc.crawl_metadata or {}).get("indexed"):
        return {"document_id": doc.id, "skipped": True, "entities": 0, "relationships": 0}

    # A fresh candidate cache for this document: the run adds nodes, and the
    # cache must reflect the ones already created inside it.
    db.info.pop("kb_entity_candidates", None)
    document = ontology_document(db, instance.id)
    types = _ontology_types(document)
    provenance_base = {
        "document_id": doc.id,
        "title": doc.title,
        "url": doc.canonical_url,
        "publication_date": iso(doc.publication_date),
        "site_id": doc.site_id,
    }

    extraction = (doc.crawl_metadata or {}).get("extraction") or {}
    triples = (doc.crawl_metadata or {}).get("triples") or []
    property_facts = (doc.crawl_metadata or {}).get("properties") or []
    declared_entities = (doc.crawl_metadata or {}).get("entities") or []

    # The index boundary checks the facts it is given, not only the extractor
    # that made them. Extraction validates its own output, but the registry
    # also holds facts written before that check existed, and facts a caller
    # supplied by hand — neither has been through it.
    from app.services.kb import entity_validation

    concepts = entity_validation.concepts_by_type(document)

    def _fits(name: Any, entity_type: Any) -> bool:
        return entity_validation.validate_name(
            str(name or ""), entity_type, concepts_by_type=concepts
        ).ok

    declared_before = (len(declared_entities), len(triples), len(property_facts))

    def _keep_declarations(items: List[Any]) -> List[Any]:
        return [
            item
            for item in items
            if _fits((item or {}).get("name"), (item or {}).get("entity_type"))
        ]

    def _keep_triples(items: List[Any]) -> List[Any]:
        kept = []
        for item in items:
            # Two shapes exist in the registry: the documented object form and a
            # legacy positional list. Reading ``.get`` here crashed on every
            # seeded document until this ran against a real database — which is
            # why the unpackers exist and are used rather than assumed.
            subject, subject_type, _predicate, obj, object_type, _confidence = _unpack_triple(item)
            if _fits(subject, subject_type) and _fits(obj, object_type):
                kept.append(item)
        return kept

    def _keep_properties(items: List[Any]) -> List[Any]:
        kept = []
        for item in items:
            entity_name, entity_type = _unpack_property(item)[:2]
            if _fits(entity_name, entity_type):
                kept.append(item)
        return kept

    declared_entities = _keep_declarations(declared_entities)
    triples = _keep_triples(triples)
    property_facts = _keep_properties(property_facts)

    entities_created = 0
    relationships_created = 0
    mentioned: Dict[str, KBEntity] = {}

    # Entities the extractor declared outright (a heading "Country: Kenya", a
    # definition sentence, a table's name column) must exist even when no
    # relationship mentions them; otherwise a table of one entity yields facts
    # for a node that was never created.
    for declaration in declared_entities:
        name = (declaration or {}).get("name")
        entity_type = (declaration or {}).get("entity_type")
        if not name or entity_type not in types:
            _record_unmapped(db, instance.id, "entity", str(name or ""), examples=[doc.title])
            continue
        mentioned[name] = _resolve_entity(
            db,
            instance,
            name,
            entity_type,
            provenance={**provenance_base, "confidence": declaration.get("confidence")},
            confidence=float(declaration.get("confidence") or 0.7),
            actor=actor,
            # A name found by the vocabulary scan is recorded as mentioned: it
            # is how search finds the document, not a claim the document makes.
            status="mentioned" if declaration.get("basis") == "gazetteer" else "proposed",
        )
        entities_created += 1

    for triple in triples:
        subject_name, subject_type, predicate, object_name, object_type, confidence = _unpack_triple(triple)
        if not subject_name or not object_name:
            continue
        if subject_type not in types or object_type not in types:
            _record_unmapped(
                db,
                instance.id,
                "entity",
                subject_name if subject_type not in types else object_name,
                examples=[doc.title],
            )
            continue
        subject = _resolve_entity(
            db,
            instance,
            subject_name,
            subject_type,
            provenance={**provenance_base, "confidence": confidence},
            confidence=float(confidence or 0.8),
            actor=actor,
        )
        object_entity = _resolve_entity(
            db,
            instance,
            object_name,
            object_type,
            provenance={**provenance_base, "confidence": confidence},
            confidence=float(confidence or 0.8),
            actor=actor,
        )
        if _upsert_relationship(db, instance, subject, predicate, object_entity, provenance_base, confidence, doc):
            relationships_created += 1
        entities_created += 1
        mentioned[subject.name] = subject
        mentioned[object_name] = object_entity

    for fact in property_facts:
        entity_name, entity_type, prop_name, value, datatype, fact_date, confidence = _unpack_property(fact)
        if entity_type not in types:
            _record_unmapped(db, instance.id, "entity", entity_name, examples=[doc.title])
            continue
        props = _type_properties(document, entity_type)
        if prop_name not in props:
            _record_unmapped(
                db,
                instance.id,
                "property",
                prop_name,
                examples=[doc.title],
                entity_type=entity_type,
            )
            continue
        entity = _resolve_entity(
            db,
            instance,
            entity_name,
            entity_type,
            provenance={**provenance_base, "confidence": confidence},
            confidence=float(confidence or 0.8),
            actor=actor,
        )
        _apply_property_fact(
            db,
            instance,
            entity,
            prop_name,
            value,
            datatype=datatype,
            fact_date=fact_date or iso(doc.publication_date),
            source=provenance_base,
            confidence=float(confidence or 0.8),
        )
        mentioned[entity_name] = entity

    _record_mentions(db, instance, doc, mentioned)

    doc.crawl_metadata = {**(doc.crawl_metadata or {}), "indexed": True}
    doc.extraction_state = "extracted" if extraction else doc.extraction_state
    _audit(
        db,
        instance.id,
        "document_indexed",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={
            "entities": entities_created,
            "relationships": relationships_created,
            "withheld": {
                "entities": declared_before[0] - len(declared_entities),
                "triples": declared_before[1] - len(triples),
                "properties": declared_before[2] - len(property_facts),
            },
        },
    )
    db.commit()
    return {
        "document_id": doc.id,
        "skipped": False,
        "entities": entities_created,
        "relationships": relationships_created,
    }


def _word_boundary_pattern(name: str) -> "re.Pattern[str]":
    """A pattern that matches a name as words, not as a substring.

    ``ILIKE '%US%'`` matched "because". A name is a sequence of tokens, so the
    boundary is on the outside of the whole phrase and flexible whitespace is
    allowed inside it.
    """
    parts = [re.escape(part) for part in (name or "").split() if part]
    if not parts:
        return re.compile(r"(?!x)x")  # matches nothing
    body = r"\s+".join(parts)
    return re.compile(rf"(?<![\w]){body}(?![\w])", re.IGNORECASE | re.UNICODE)


def _record_mentions(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    entities: Dict[str, KBEntity],
) -> None:
    """Record where each resolved entity is actually named in this document.

    A mention is evidence a card can count on, unlike a substring search at
    suggestion time: it is computed here, once, against the text extraction
    actually read. Existing rows for this document are replaced so a
    re-indexing cannot inflate the count.
    """
    from app.models.sql.kb import KBChunk, KBEntityMention

    if not entities:
        return
    text = doc.content_text or doc.snippet or ""
    db.query(KBEntityMention).filter(
        KBEntityMention.instance_id == instance.id,
        KBEntityMention.document_id == doc.id,
    ).delete(synchronize_session=False)

    chunk_rows = (
        db.query(KBChunk.id, KBChunk.content)
        .filter(KBChunk.instance_id == instance.id, KBChunk.document_id == doc.id)
        .all()
    )

    for entity in entities.values():
        pattern = _word_boundary_pattern(entity.name)
        matches = list(pattern.finditer(text[:400_000])) if text else []
        if not matches:
            continue
        first = matches[0]
        snippet = text[max(0, first.start() - 40) : first.end() + 40].strip()
        chunk_id = None
        for chunk_id_value, content in chunk_rows:
            if content and pattern.search(content):
                chunk_id = chunk_id_value
                break
        db.add(
            KBEntityMention(
                instance_id=instance.id,
                entity_id=entity.id,
                document_id=doc.id,
                chunk_id=chunk_id,
                occurrence=len(matches),
                snippet=snippet[:500],
            )
        )
    db.flush()


def _unpack_triple(triple: Any) -> Tuple[Any, ...]:
    if isinstance(triple, dict):
        return (
            triple.get("subject"),
            triple.get("subject_type"),
            triple.get("predicate"),
            triple.get("object"),
            triple.get("object_type"),
            triple.get("confidence", 0.8),
        )
    values = list(triple) + [None] * (6 - len(triple))
    return tuple(values[:6])


def _unpack_property(fact: Any) -> Tuple[Any, ...]:
    if isinstance(fact, dict):
        return (
            fact.get("entity"),
            fact.get("entity_type"),
            fact.get("property"),
            fact.get("value"),
            fact.get("datatype", "string"),
            fact.get("fact_date"),
            fact.get("confidence", 0.8),
        )
    values = list(fact) + [None] * (7 - len(fact))
    return tuple(values[:7])


def _source_document_ids(provenance: Dict[str, Any]) -> List[str]:
    doc_id = provenance.get("document_id")
    return [doc_id] if doc_id else []


def _resolve_entity(
    db: Session,
    instance: KBInstance,
    name: str,
    entity_type: str,
    *,
    provenance: Dict[str, Any],
    confidence: float,
    actor: str,
    status: str = "proposed",
) -> KBEntity:
    name = (name or "").strip()
    target = _normalise(name)

    # One query per (instance, type) per session, not per call. A record file
    # asserts thousands of nodes of one type; re-reading the whole type for each
    # was quadratic and made indexing a 4,000-node document run for hours without
    # writing a row. The cache lives on the session and is dropped whenever a
    # new entity is added, so it can never serve a stale list to another caller.
    cache = db.info.setdefault("kb_entity_candidates", {})
    key = (instance.id, entity_type)
    candidates = cache.get(key)
    if candidates is None:
        candidates = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == instance.id, KBEntity.entity_type == entity_type)
            .all()
        )
        cache[key] = candidates
    exact = next((c for c in candidates if _normalise(c.name) == target), None)
    if exact is not None:
        _merge_provenance(db, instance, exact, provenance, confidence, actor)
        # An assertion outranks a mention: a node first seen only as a name in
        # a document becomes a real entity the moment something is asserted
        # about it.
        if status == "proposed" and exact.status == "mentioned":
            exact.status = "proposed"
        return exact

    # A declared alias is an identity, and merging on it is safe. String
    # similarity is not: at 0.9 it merged "UN's work" into "EU's work",
    # "UN personnel" into "UNHCR personnel" and "18. If the ad hoc SRM" into
    # "If the ad hoc SRM". Those are *proposals* for a curator, and the merge
    # queue exists precisely for them, so nothing here auto-merges on similarity.
    best: Optional[KBEntity] = None
    best_ratio = 0.0
    # The similarity answer only sets an advisory flag (``low_confidence_merge``),
    # so it does not need every name in the type: a name that would score near
    # 0.75 shares its first character with the target. The prefilter keeps the
    # loop linear in the type size instead of quadratic across a document.
    head = target[:1]
    for candidate in candidates:
        normalised = _normalise(candidate.name)
        if head and normalised[:1] != head:
            continue
        ratio = difflib.SequenceMatcher(None, normalised, target).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best = candidate

    aliases = [c for c in candidates if target in _declared_aliases(c)]
    if aliases:
        target_entity = min(aliases, key=lambda c: len(c.name))
        _merge_provenance(db, instance, target_entity, provenance, confidence, actor)
        _audit(
            db,
            instance.id,
            "entity_merged",
            actor=actor,
            target_type="entity",
            target_id=target_entity.id,
            detail={"alias": name, "matched": target_entity.name, "basis": "declared alias"},
        )
        return target_entity

    entity = KBEntity(
        instance_id=instance.id,
        entity_type=entity_type,
        name=name,
        properties={},
        provenance={
            "documents": _source_document_ids(provenance),
            "sources": [provenance] if provenance else [],
            "orphaned_documents": [],
        },
        confidence=confidence,
        status=status,
        low_confidence_merge=bool(best is not None and best_ratio >= 0.75),
    )
    savepoint = db.begin_nested()
    db.add(entity)
    try:
        savepoint.commit()
    except IntegrityError:
        # The name is unique per (instance, type). A duplicate here means the
        # same node was reached twice — a document that asserts an entity in a
        # declaration, a triple and a property, or two passes over one record
        # file. Failing the whole document for that is wrong: resolve to the row
        # that exists and continue.
        savepoint.rollback()
        existing = (
            db.query(KBEntity)
            .filter(
                KBEntity.instance_id == instance.id,
                KBEntity.entity_type == entity_type,
                KBEntity.name == name,
            )
            .one_or_none()
        )
        if existing is None:
            raise
        cache.setdefault(key, []).append(existing)
        _merge_provenance(db, instance, existing, provenance, confidence, actor)
        return existing
    # The candidate list is cached for this session, so a node created here must
    # be visible to the next call or the same name is resolved twice.
    cache.setdefault(key, []).append(entity)

    # Similarity alone proposed "UN's work" → "EU's work": two strings can be
    # close and name different things. Require a shared substantive token or a
    # prefix relationship before spending a curator's attention on it.
    if (
        status == "proposed"
        and best is not None
        and best_ratio >= 0.85
        and _names_related(name, best.name)
    ):
        pending_merges = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance.id,
                KBSuggestion.suggestion_type == "entity_merge",
                KBSuggestion.status == "pending",
            )
            .all()
        )
        exists = any(
            (s.payload or {}).get("target_id") == best.id
            and (s.payload or {}).get("source_name") == name
            for s in pending_merges
        )
        if not exists:
            db.add(
                KBSuggestion(
                    instance_id=instance.id,
                    suggestion_type="entity_merge",
                    entity_type=entity_type,
                    title=f"Merge “{name}” into “{best.name}”",
                    summary=(
                        f"Similarity {best_ratio:.2f} is in the ambiguous band. The new node "
                        f"was created with a low-confidence flag; confirm or reject the merge."
                    ),
                    justification="Entity resolution produced an ambiguous candidate match.",
                    confidence=round(best_ratio, 3),
                    payload={
                        "source_id": entity.id,
                        "source_name": name,
                        "source_type": entity_type,
                        "target_id": best.id,
                        "target_name": best.name,
                    },
                    entity_id=entity.id,
                )
            )

    _audit(
        db,
        instance.id,
        "entity_created",
        actor=actor,
        target_type="entity",
        target_id=entity.id,
        detail={"name": name, "type": entity_type, "confidence": confidence},
    )
    return entity


def _names_related(left: str, right: str) -> bool:
    """Whether two similar strings plausibly name the same thing.

    A merge proposal is cheap to make and expensive to read, and the queue
    filled with pairs that only shared an apostrophe or a suffix. Two names are
    related when one contains the other or they share a token of three or more
    characters.
    """
    a, b = _normalise(left), _normalise(right)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return bool({t for t in a.split() if len(t) >= 3} & {t for t in b.split() if len(t) >= 3})


def _declared_aliases(entity: KBEntity) -> set:
    """Normalised strings an entity has been declared to also be called."""
    prov = entity.provenance or {}
    raw = prov.get("aliases") or []
    if isinstance(raw, str):
        raw = [raw]
    return {_normalise(value) for value in raw if value} | {_normalise(entity.name)}


def _merge_provenance(
    db: Session, instance: KBInstance, entity: KBEntity, provenance: Dict[str, Any], confidence: float, actor: str
) -> None:
    prov = dict(entity.provenance or {})
    docs = list(prov.get("documents") or [])
    for doc_id in _source_document_ids(provenance):
        if doc_id and doc_id not in docs:
            docs.append(doc_id)
    prov["documents"] = docs
    sources = list(prov.get("sources") or [])
    if provenance:
        sources.append(provenance)
    prov["sources"] = sources[-50:]
    entity.provenance = prov
    if confidence:
        entity.confidence = max(entity.confidence or 0.0, confidence)
    db.flush()


def _upsert_relationship(
    db: Session,
    instance: KBInstance,
    subject: KBEntity,
    predicate: str,
    object_entity: KBEntity,
    provenance: Dict[str, Any],
    confidence: float,
    doc: KBRegistryDocument,
) -> bool:
    existing = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance.id,
            KBRelationship.subject_id == subject.id,
            KBRelationship.object_id == object_entity.id,
            KBRelationship.predicate == predicate,
        )
        .first()
    )
    if existing is not None:
        prov = dict(existing.provenance or {})
        docs = list(prov.get("documents") or [])
        if doc.id not in docs:
            docs.append(doc.id)
        prov["documents"] = docs
        existing.provenance = prov
        existing.confidence = max(existing.confidence or 0.0, float(confidence or 0.0))
        return False

    db.add(
        KBRelationship(
            instance_id=instance.id,
            subject_id=subject.id,
            predicate=predicate,
            object_id=object_entity.id,
            properties={},
            provenance={**provenance, "documents": [doc.id]},
            confidence=float(confidence or 0.0),
        )
    )
    return True


def _apply_property_fact(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    prop_name: str,
    value: Any,
    *,
    datatype: str,
    fact_date: Optional[str],
    source: Dict[str, Any],
    confidence: float,
) -> None:
    properties = dict(entity.properties or {})
    history = list(properties.get(prop_name) or [])

    fact = {
        "value": value,
        "datatype": datatype,
        "date": fact_date,
        "source_document_id": source.get("document_id"),
        "source_title": source.get("title"),
        "source_url": source.get("url"),
        "confidence": confidence,
        "stale": False,
        "orphaned": False,
    }

    # Contradiction: same date, different value. Supersession: newer date, so the
    # older fact is stale rather than contradictory.
    for previous in history:
        if str(previous.get("value")) == str(value):
            previous["stale"] = False
            properties[prop_name] = history
            entity.properties = properties
            db.flush()
            return
        if previous.get("date") and fact_date and previous["date"] == fact_date:
            _record_contradiction(db, instance, entity, prop_name, previous, fact)
        elif previous.get("date") and fact_date and str(previous["date"]) < str(fact_date):
            previous["stale"] = True

    history.append(fact)
    properties[prop_name] = history
    entity.properties = properties
    db.flush()


def _fact_value_text(value: Any) -> str:
    """A value's identity for comparison: whitespace collapsed, stringified."""
    return re.sub(r"\s+", " ", ("" if value is None else str(value)).strip())


def _contradiction_signature(facts: Sequence[Dict[str, Any]]) -> frozenset:
    """The set of values a contradiction is about.

    Two suggestions about the same entity and property are the same question
    only when they are about the same values. A third source stating a third
    value is new information, and must be reviewable even if the first pair was
    already dismissed.
    """
    return frozenset(
        text for text in (_fact_value_text(fact.get("value")) for fact in facts) if text
    )


def _contradiction_suggestion(
    instance: KBInstance,
    entity: KBEntity,
    prop_name: str,
    facts: Sequence[Dict[str, Any]],
    *,
    basis: str,
    confidence: float,
) -> KBSuggestion:
    """One reviewable row for a property whose sources do not agree.

    The payload shape is the one the resolve path already understands: the facts
    that disagree, and the values a curator may keep. ``basis`` says whether the
    disagreement is decisive (the sources state the same date) or merely
    observed (no source says when its value holds).
    """
    options: List[Any] = []
    seen: set = set()
    for fact in facts:
        text = _fact_value_text(fact.get("value"))
        if not text or text in seen:
            continue
        seen.add(text)
        options.append(fact.get("value"))

    statements = [
        f"{_fact_value_text(fact.get('value'))} "
        f"({fact.get('source_title') or fact.get('source_document_id') or 'unknown source'})"
        for fact in facts
    ]
    if basis == "same_date":
        lead = f"Two sources disagree for the same date ({facts[0].get('date') if facts else 'unknown'})"
    else:
        lead = "Sources state different values for the same property"
    summary = f"{lead}: " + " vs ".join(statements[:4])
    if len(statements) > 4:
        summary += f" and {len(statements) - 4} more"
    summary += "."

    return KBSuggestion(
        instance_id=instance.id,
        suggestion_type="contradiction",
        entity_type=entity.entity_type,
        title=f"Contradiction on {entity.name} · {prop_name}",
        summary=summary,
        justification=(
            "Same entity, same property, same fact date, different values."
            if basis == "same_date"
            else (
                "Same entity, same property, different values. No source states a "
                "validity date, so this may be a change over time rather than a "
                "disagreement."
            )
        ),
        confidence=confidence,
        payload={
            "entity_id": entity.id,
            "property": prop_name,
            "facts": list(facts),
            "options": options,
            "basis": basis,
        },
        evidence=[
            {"title": fact.get("source_title"), "url": fact.get("source_url")} for fact in facts
        ],
        entity_id=entity.id,
    )


def _contradiction_known(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    prop_name: str,
    facts: Sequence[Dict[str, Any]],
) -> bool:
    """Whether this exact disagreement has already been put to a curator.

    Matched on the value set, not on the property: a suggestion the curator
    already dismissed is not re-litigated, but a third source bringing a third
    value is a new question and is queued.
    """
    rows = (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance.id,
            KBSuggestion.suggestion_type == "contradiction",
            KBSuggestion.entity_id == entity.id,
        )
        .all()
    )
    signature = _contradiction_signature(facts)
    for row in rows:
        payload = row.payload or {}
        if payload.get("property") != prop_name:
            continue
        known = [fact for fact in (payload.get("facts") or []) if isinstance(fact, dict)]
        known_signature = _contradiction_signature(known)
        if known_signature == signature:
            return True
        # An open question about an overlapping set of values already asks the
        # curator about this property. Queueing the other set beside it would
        # present one decision as two. A *dismissed* row is narrower on purpose:
        # it is only re-litigated when the values themselves are new.
        if row.status == "pending" and known_signature and (
            known_signature < signature or signature < known_signature
        ):
            return True
    return False


def _record_contradiction(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    prop_name: str,
    existing: Dict[str, Any],
    incoming: Dict[str, Any],
) -> None:
    """Queue a same-date disagreement seen while indexing a new fact."""
    if _contradiction_known(db, instance, entity, prop_name, [existing, incoming]):
        return
    db.add(
        _contradiction_suggestion(
            instance,
            entity,
            prop_name,
            [existing, incoming],
            basis="same_date",
            confidence=0.95,
        )
    )
    _audit(
        db,
        instance.id,
        "contradiction_detected",
        actor="system",
        target_type="entity",
        target_id=entity.id,
        detail={"property": prop_name, "basis": "same_date"},
    )


def _entity_property_facts(entity: KBEntity) -> Dict[str, List[Dict[str, Any]]]:
    """The property history, keeping only entries that are fact records."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for prop, raw in (entity.properties or {}).items():
        values = raw if isinstance(raw, list) else [raw]
        facts = [value for value in values if isinstance(value, dict)]
        if facts:
            out[str(prop)] = facts
    return out


def _property_value_shape(
    entities: Sequence[KBEntity],
) -> Dict[Tuple[str, str], Tuple[int, int, int]]:
    """(entity_type, property) → (carriers, carriers with >1 value, max values).

    Read from the graph rather than the ontology because the ontology does not
    say whether a property is single-valued. The graph shows it.
    """
    stats: Dict[Tuple[str, str], Tuple[int, int, int]] = {}
    for entity in entities:
        for prop, facts in _entity_property_facts(entity).items():
            values = {
                text
                for text in (_fact_value_text(fact.get("value")) for fact in facts)
                if text
            }
            if not values:
                continue
            key = (entity.entity_type, prop)
            carriers, multi, largest = stats.get(key, (0, 0, 0))
            stats[key] = (
                carriers + 1,
                multi + (1 if len(values) > 1 else 0),
                max(largest, len(values)),
            )
    return stats


def find_fact_contradictions(
    db: Session, instance: KBInstance
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Disagreements already stored in the graph, and why others were dropped.

    Detection at ingest only fires when a *new* fact arrives, so a queue scanned
    before the extractor produced cross-document facts never re-examines what is
    already there. This pass does, and it is read-only: it returns candidates and
    writes nothing, so a test can assert the rule without a queue.

    Three cases are deliberately not contradictions:

    * a property the corpus uses as a set (see ``MULTIVALUED_SHARE``);
    * values that come from a single document, which is the extractor
      disagreeing with itself, not two sources disagreeing;
    * values every one of which carries a different date, which is change over
      time and is already recorded by marking the older fact stale.
    """
    entities = (
        db.query(KBEntity)
        .filter(
            KBEntity.instance_id == instance.id,
            KBEntity.status.notin_(("rejected",)),
        )
        .all()
    )
    shape = _property_value_shape(entities)
    suppressed = {"multi_valued": 0, "single_source": 0, "superseded": 0}
    candidates: List[Dict[str, Any]] = []

    for entity in entities:
        for prop, facts in _entity_property_facts(entity).items():
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for fact in facts:
                text = _fact_value_text(fact.get("value"))
                if text:
                    grouped.setdefault(text, []).append(fact)
            if len(grouped) < 2:
                continue

            carriers, multi, largest = shape.get((entity.entity_type, prop), (0, 0, 0))
            if (
                carriers >= MULTIVALUED_MIN_CARRIERS
                and multi / carriers >= MULTIVALUED_SHARE
            ) or largest >= MULTIVALUED_MIN_VALUES:
                suppressed["multi_valued"] += 1
                continue

            documents = {
                fact.get("source_document_id")
                for fact in facts
                if fact.get("source_document_id")
            }
            if len(documents) < 2:
                suppressed["single_source"] += 1
                continue

            dated = [fact.get("date") for fact in facts if fact.get("date")]
            if len(dated) == len(facts):
                if len({str(value) for value in dated}) != 1:
                    suppressed["superseded"] += 1
                    continue
                basis, confidence = "same_date", 0.95
            else:
                # At least one source does not say when its value holds. The
                # disagreement is real; its interpretation is not certain, and
                # the row says so.
                basis, confidence = "undated", 0.7

            # One representative per value: the queue shows each statement, and
            # duplicates from repeated ingestion add nothing to the decision.
            representatives = [entries[0] for entries in grouped.values()]
            candidates.append(
                {
                    "entity": entity,
                    "property": prop,
                    "facts": representatives,
                    "basis": basis,
                    "confidence": confidence,
                }
            )

    return candidates, suppressed


def _record_unmapped(
    db: Session,
    instance_id: str,
    kind: str,
    label: str,
    *,
    examples: Optional[List[str]] = None,
    increment: int = 1,
    entity_type: Optional[str] = None,
) -> None:
    label = (label or "").strip()
    if not label:
        return
    row = (
        db.query(KBUnmappedSignal)
        .filter(
            KBUnmappedSignal.instance_id == instance_id,
            KBUnmappedSignal.kind == kind,
            KBUnmappedSignal.label == label,
        )
        .first()
    )
    if row is None:
        db.add(
            KBUnmappedSignal(
                instance_id=instance_id,
                kind=kind,
                label=label,
                entity_type=entity_type,
                occurrences=increment,
                examples=examples or [],
                last_seen_at=now(),
            )
        )
    else:
        row.occurrences = (row.occurrences or 0) + increment
        if entity_type and not row.entity_type:
            row.entity_type = entity_type
        merged = list(dict.fromkeys(list(row.examples or []) + (examples or [])))[:20]
        row.examples = merged
        row.last_seen_at = now()
    db.flush()


def index_ingested(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    docs = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.status == "ingested",
        )
        .all()
    )
    total = len(docs)
    if on_progress:
        on_progress(f"indexing {total} document(s)", 0, total)
    results = []
    for position, doc in enumerate(docs, start=1):
        try:
            if (doc.extraction_state or "pending") != "extracted" and (
                doc.content_text or doc.snippet
            ):
                extract_document_record(db, instance, doc, actor=actor, commit=False)
            results.append(index_document(db, instance, doc, actor=actor))
        except Exception as exc:
            _audit(
                db,
                instance.id,
                "indexing_failed",
                actor=actor,
                target_type="document",
                target_id=doc.id,
                detail={"reason": str(exc)[:300]},
            )
            db.commit()
            results.append({"document_id": doc.id, "skipped": True, "error": str(exc)})
        if on_progress:
            on_progress(
                f"indexed {position} of {total} — {(doc.title or '')[:60]}", position, total
            )
    return {
        "indexed": len([r for r in results if not r.get("skipped")]),
        "results": results,
    }


# ----------------------------------------------------------------------
# Embedding lifecycle
# ----------------------------------------------------------------------
def embedding_coverage(db: Session, instance: KBInstance) -> Dict[str, Any]:
    """How much of this instance is embedded, and what is still pending.

    A coverage number is what turns "search feels bad" into a diagnosis: either
    the documents are not embedded yet (a backlog), or they are embedded with a
    model that no longer matches the query vector (a re-index), or the corpus is
    simply small.
    """
    total_chunks = (
        db.query(func.count(KBChunk.id))
        .filter(KBChunk.instance_id == instance.id)
        .scalar()
        or 0
    )
    by_status = dict(
        db.query(KBChunk.embedding_status, func.count(KBChunk.id))
        .filter(KBChunk.instance_id == instance.id)
        .group_by(KBChunk.embedding_status)
        .all()
    )
    embedded = by_status.get("embedded", 0)
    vector_rows = 0
    try:
        vector_rows = int(
            db.execute(
                text("SELECT count(*) FROM document_embeddings WHERE document_id LIKE :p"),
                {"p": f"{instance.id}:%"},
            ).scalar()
            or 0
        )
    except Exception:  # table absent on a partially provisioned database
        vector_rows = 0

    documents = dict(
        db.query(KBRegistryDocument.status, func.count())
        .filter(KBRegistryDocument.instance_id == instance.id)
        .group_by(KBRegistryDocument.status)
        .all()
    )
    return {
        "instance_id": instance.id,
        "chunks": {
            "total": total_chunks,
            "embedded": embedded,
            "pending": by_status.get("pending", 0),
            "by_status": {str(k): v for k, v in by_status.items()},
            "ratio": round(embedded / total_chunks, 3) if total_chunks else None,
        },
        "vector_rows": vector_rows,
        "documents": {str(k): v for k, v in documents.items()},
        "embedding_model": os.getenv("EMBEDDING_MODEL") or "bge-m3",
        "dimensions": int(os.getenv("VECTOR_DIMENSIONS", "1024")),
    }


def reindex_embeddings(
    db: Session, instance: KBInstance, *, confirm: str, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    """Drop this instance's vectors and re-embed every ingested document.

    Destructive by design, so it demands the instance slug as confirmation. It
    is the operation an operator needs after changing the embedding model or its
    dimensions — without it, the only way to re-embed is to drop tables by hand,
    which is both undocumented and unrecoverable if the wrong table is chosen.

    Scoped to this instance: the delete matches only vector ids prefixed with
    this instance's id, so a neighbouring knowledge base is untouched.
    """
    if (confirm or "").strip() != instance.slug:
        raise ValueError(
            f"confirmation required: pass confirm={instance.slug!r} to re-embed this instance"
        )

    documents = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.status == "ingested",
        )
        .all()
    )
    deleted_chunks = (
        db.query(KBChunk).filter(KBChunk.instance_id == instance.id).delete()
    )
    try:
        vectors.delete_prefix(db, f"{instance.id}:")
    except Exception as exc:
        log.warning("Vector prefix delete failed for %s: %s", instance.slug, exc)

    embedded = failures = 0
    results = []
    for doc in documents:
        try:
            outcome = ingest_document(db, instance, doc, actor=actor)
            embedded += int(outcome.get("embedded") or 0)
            results.append({"document_id": doc.id, "embedded": outcome.get("embedded")})
        except Exception as exc:
            failures += 1
            results.append({"document_id": doc.id, "error": str(exc)[:200]})

    _audit(
        db,
        instance.id,
        "embeddings_reindexed",
        actor=actor,
        target_type="instance",
        target_id=instance.id,
        detail={
            "documents": len(documents),
            "deleted_chunks": int(deleted_chunks or 0),
            "embedded_chunks": embedded,
            "failures": failures,
        },
    )
    db.commit()
    return {
        "instance_id": instance.id,
        "documents": len(documents),
        "deleted_chunks": int(deleted_chunks or 0),
        "embedded_chunks": embedded,
        "failures": failures,
        "coverage": embedding_coverage(db, instance),
        "results": results,
    }


# ----------------------------------------------------------------------
# Suggestions
# ----------------------------------------------------------------------
def _document_briefs(
    db: Session, instance_id: str, ids: List[str]
) -> List[Dict[str, Any]]:
    """Resolve document ids to the fields a curator can judge evidence by."""
    wanted = [doc_id for doc_id in dict.fromkeys(ids) if doc_id]
    if not wanted:
        return []
    rows = (
        db.query(
            KBRegistryDocument.id,
            KBRegistryDocument.title,
            KBRegistryDocument.status,
            KBRegistryDocument.content_type,
            KBRegistryDocument.canonical_url,
            KBRegistryDocument.publication_date,
            KBRegistryDocument.snippet,
        )
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.id.in_(wanted),
        )
        .all()
    )
    by_id = {
        row.id: {
            "document_id": row.id,
            "title": row.title,
            "status": row.status,
            "content_type": row.content_type,
            "canonical_url": row.canonical_url,
            "publication_date": iso(row.publication_date),
            "snippet": (row.snippet or "")[:280] or None,
        }
        for row in rows
    }
    # Preserve the order the caller supplied: "the newest document" is only
    # meaningful if it is displayed first.
    return [by_id[doc_id] for doc_id in wanted if doc_id in by_id]


def describe_suggestion(
    db: Session, instance: KBInstance, suggestion: KBSuggestion
) -> Dict[str, Any]:
    """Why this suggestion exists, what it rests on, and what accepting will do.

    A curator is asked to accept or dismiss an action that changes the knowledge
    base. "Recurring entity with no card" is not enough to decide that, so the
    reasoning is assembled here — at read time, not at creation time — so the
    suggestions already in the queue gain it too.

    Nothing here is invented: every number is read from the graph, the registry
    or the payload, and a value that cannot be established is reported as
    unknown rather than guessed.
    """
    payload = suggestion.payload or {}
    kind = suggestion.suggestion_type
    evidence: List[Dict[str, Any]] = []
    checks: List[Dict[str, Any]] = []
    caveats: List[str] = []
    trigger = suggestion.summary or suggestion.title
    confidence_basis = "Base confidence for this rule; no per-item adjustment recorded."
    impact = "Records the decision; no further change is described for this type."
    reversible = False

    if kind == "new_card":
        entity = db.get(KBEntity, payload.get("entity_id")) if payload.get("entity_id") else None
        template = (
            db.get(KBCardTemplate, payload.get("template_id"))
            if payload.get("template_id")
            else None
        )
        if template is None and suggestion.template_id:
            template = db.get(KBCardTemplate, suggestion.template_id)
        doc_ids = [
            item.get("document_id")
            for item in (suggestion.evidence or [])
            if isinstance(item, dict) and item.get("document_id")
        ]
        if entity is not None:
            doc_ids += _docs_for_entity(db, instance.id, entity)
        evidence = _document_briefs(db, instance.id, doc_ids)
        relationships = 0
        property_values = 0
        if entity is not None:
            relationships = (
                db.query(KBRelationship)
                .filter(
                    KBRelationship.instance_id == instance.id,
                    or_(
                        KBRelationship.subject_id == entity.id,
                        KBRelationship.object_id == entity.id,
                    ),
                )
                .count()
            )
            property_values = sum(
                len(value) if isinstance(value, list) else 1
                for value in (entity.properties or {}).values()
            )
        sections = (template.sections if template else []) or []
        trigger = (
            f"'{entity.name if entity else payload.get('entity_name')}' is a "
            f"{suggestion.entity_type or 'graph'} entity mentioned in {len(evidence)} "
            f"document(s) and joined by {relationships} relationship(s), but no card "
            "exists for it yet."
        )
        confidence_basis = (
            "0.72 base, +0.04 per supporting document, +0.02 per relationship "
            "(capped at 5), never above 0.97 — a heuristic, not a model score."
        )
        if template:
            impact = (
                f"Creates one {template.card_code} card ('{template.name}') with "
                f"{len(sections)} section(s), pre-filled from the evidence below. "
                "The card starts as a draft for a curator to review."
            )
        else:
            impact = (
                "Creates one card from the entity's template, pre-filled from the "
                "evidence below. The card starts as a draft for a curator to review."
            )
        reversible = True
        checks = [
            {"label": "Supporting documents", "value": str(len(evidence)), "detail": "Provenance plus textual mentions of the entity name."},
            {"label": "Graph relationships", "value": str(relationships), "detail": "Edges where this entity is subject or object."},
            {"label": "Recorded property values", "value": str(property_values), "detail": "Numbers, dates and facts attached to the entity."},
            {"label": "Template sections", "value": str(len(sections)), "detail": "Sections the generated card will have."},
        ]
        if property_values == 0:
            caveats.append(
                "No property values are recorded for this entity, so the card will be "
                "mostly narrative from the source documents."
            )
        if len(evidence) <= 1:
            caveats.append(
                "Only one document supports this entity; a card built on a single "
                "source cannot show agreement or disagreement across the corpus."
            )

    elif kind == "card_update":
        page = db.get(KBWikiPage, payload.get("page_id")) if payload.get("page_id") else None
        new_ids = payload.get("new_document_ids") or []
        evidence = _document_briefs(db, instance.id, new_ids)
        cited = list((page.source_document_ids if page else []) or [])
        title = page.title if page else payload.get("page_id")
        trigger = (
            f"A document that informs this entity is not cited by the existing card "
            f"'{title}', so the card may be out of date."
        )
        confidence_basis = "Fixed 0.82 for 'new evidence not yet cited' — the rule is narrow, the score is constant."
        impact = (
            "Regenerates the card from the full evidence set and adds one version. "
            "The previous sections are kept, so Revert restores them exactly."
        )
        reversible = True
        checks = [
            {"label": "New documents", "value": str(len(evidence)), "detail": "Not currently cited by the card."},
            {"label": "Sources already cited", "value": str(len(cited)), "detail": "The evidence set the card was last built from."},
            {"label": "Current card version", "value": str(page.version if page else "—"), "detail": "A new version is appended; history is not rewritten."},
        ]

    elif kind == "ontology_refinement":
        patch = payload.get("patch") or {}
        signal = (
            db.get(KBUnmappedSignal, payload.get("unmapped_id"))
            if payload.get("unmapped_id")
            else None
        )
        label = patch.get("label") or patch.get("name") or ""
        occurrences = signal.occurrences if signal else None
        examples = list((signal.examples if signal else []) or [])
        evidence = [{"example": example} for example in examples[:10]]
        matching_docs = 0
        if label:
            matching_docs = (
                db.query(KBRegistryDocument.id)
                .filter(
                    KBRegistryDocument.instance_id == instance.id,
                    KBRegistryDocument.content_text.ilike(f"%{label}%"),
                )
                .count()
            )
        op = patch.get("op", "change")
        target = (
            f" on {patch.get('entity_type')}" if patch.get("entity_type") else ""
        )
        trigger = (
            f"'{label}' was extracted {occurrences if occurrences is not None else 'several'} "
            f"time(s) as a{target} {payload.get('kind', 'signal')}, and the current "
            "ontology declares no mapping for it, so those facts were dropped."
        )
        confidence_basis = (
            "0.70 base, +0.03 per recurrence, capped at 0.95. Recurrence alone is "
            "evidence of usefulness, not of correctness."
        )
        impact = (
            f"Publishes ontology version {instance.ontology_version + 1} with {op} "
            f"'{patch.get('name') or label}'{target}. Existing entities are unchanged; "
            "the rejected facts become mappable on the next extraction pass."
        )
        reversible = True
        checks = [
            {"label": "Occurrences", "value": str(occurrences if occurrences is not None else "—"), "detail": "Extractions this rule would have mapped."},
            {"label": "Documents containing the string", "value": str(matching_docs), "detail": "A proxy for how much of the corpus this affects."},
            {"label": "Current ontology version", "value": str(instance.ontology_version), "detail": "The new version is published separately; the old one stays readable."},
            {"label": "Operation", "value": str(op), "detail": "What the patch does to the ontology document."},
        ]
        if matching_docs and occurrences is not None and occurrences > matching_docs * 50:
            caveats.append(
                "Occurrences far exceed the documents containing the string, which "
                "usually means the label is generic. Consider a narrower term."
            )

    elif kind == "entity_merge":
        target = (
            db.get(KBEntity, payload.get("target_id")) if payload.get("target_id") else None
        )
        raw_evidence = suggestion.evidence
        if isinstance(raw_evidence, dict):
            doc_ids = list(raw_evidence.get("documents") or [])
        else:
            doc_ids = [
                item.get("document_id")
                for item in (raw_evidence or [])
                if isinstance(item, dict) and item.get("document_id")
            ]
        if target is not None:
            doc_ids += _docs_for_entity(db, instance.id, target)
        evidence = _document_briefs(db, instance.id, doc_ids)
        trigger = (
            f"'{payload.get('source_name')}' looks like the same thing as the existing "
            f"{payload.get('source_type') or ''} '{payload.get('target_name')}'."
        )
        confidence_basis = (
            "Similarity below the auto-merge threshold and above the new-node "
            "threshold; the confidence reflects the ambiguous band, not a probability."
        )
        impact = (
            f"Merges '{payload.get('source_name')}' into '{payload.get('target_name')}': "
            "relationships and provenance combine on the target, which keeps its id. "
            "Reversible with Revert."
        )
        reversible = True
        checks = [
            {"label": "Target entity", "value": str(payload.get("target_name") or "—"), "detail": "The entity that survives the merge."},
            {"label": "Target documents", "value": str(len(evidence)), "detail": "Evidence already attached to the target."},
            {"label": "Rule", "value": "similarity band", "detail": suggestion.justification or ""},
        ]
        caveats.append(
            "A merge cannot be judged from similarity alone: check that the two names "
            "refer to the same place, person or organisation and not to a parent/child pair."
        )

    elif kind == "contradiction":
        facts = [fact for fact in (payload.get("facts") or []) if isinstance(fact, dict)]
        evidence = [
            {
                "title": fact.get("source_title"),
                "canonical_url": fact.get("source_url"),
                "value": fact.get("value"),
                "date": fact.get("date"),
                "document_id": fact.get("source_document_id"),
            }
            for fact in facts
        ]
        entity = db.get(KBEntity, payload.get("entity_id")) if payload.get("entity_id") else None
        basis = payload.get("basis") or (
            "same_date"
            if facts and all(fact.get("date") for fact in facts)
            and len({str(fact.get("date")) for fact in facts}) == 1
            else "undated"
        )
        subject = entity.name if entity else "the same entity"
        if basis == "same_date":
            trigger = (
                f"Two sources state different values for '{payload.get('property')}' on "
                f"'{subject}' for the same date."
            )
            confidence_basis = (
                "Fixed 0.95: the conflict is observed directly. Confidence is in the "
                "detection, not in either value."
            )
            same_date_check = "yes"
        else:
            trigger = (
                f"Sources state different values for '{payload.get('property')}' on "
                f"'{subject}', and no source states when its value holds."
            )
            confidence_basis = (
                "0.70: the disagreement is observed, but without a validity date it "
                "may be a change over time rather than a conflict. Lower than the "
                "0.95 a same-date disagreement earns."
            )
            same_date_check = "unknown — no source states a date"
        if basis != "same_date":
            caveats.append(
                "A property can legitimately hold several values. If both statements are "
                "true at once (a list of partners, several sector codes), dismiss this "
                "and the pair is not raised again."
            )
        impact = (
            f"Records which value you keep for '{payload.get('property')}'. Both facts "
            "stay in the property history, the rejected one marked as not arbitrated — "
            "nothing is deleted, so the disagreement remains auditable."
        )
        reversible = True
        checks = [
            {"label": "Conflicting values", "value": str(len(facts)), "detail": "Each with its own source and date."},
            {"label": "Property", "value": str(payload.get("property") or "—"), "detail": "The field the disagreement is about."},
            {"label": "Same fact date", "value": same_date_check, "detail": "Different dates are a change over time, not a contradiction."},
            {"label": "Independent sources", "value": str(len({fact.get("source_document_id") for fact in facts if fact.get("source_document_id")})), "detail": "Distinct documents; one document disagreeing with itself is an extraction defect, not a contradiction."},
        ]

    return {
        "trigger": trigger,
        "confidence_basis": confidence_basis,
        "impact": impact,
        "reversible": reversible,
        "evidence": evidence,
        "checks": checks,
        "caveats": caveats,
    }


def list_suggestions(
    db: Session, instance_id: str, *, status: Optional[str] = None, suggestion_type: Optional[str] = None
) -> List[Dict[str, Any]]:
    query = db.query(KBSuggestion).filter(KBSuggestion.instance_id == instance_id)
    if status:
        query = query.filter(KBSuggestion.status == status)
    if suggestion_type:
        query = query.filter(KBSuggestion.suggestion_type == suggestion_type)
    # Strongest first. A queue ordered by creation time buries the best
    # proposal under whatever ran last, and confidence is now an evidence score,
    # so it is the order a curator wants to work in.
    rows = query.order_by(
        KBSuggestion.confidence.desc(), KBSuggestion.created_at.desc()
    ).all()
    instance = db.get(KBInstance, instance_id)
    out = []
    for row in rows:
        data = row.as_dict()
        # The reasoning is computed per row at read time, so a suggestion created
        # before this existed still explains itself.
        if instance is not None:
            data["reasoning"] = describe_suggestion(db, instance, row)
        out.append(data)
    return out


def _evidence_document_ids(db: Session, instance_id: str, entity: KBEntity) -> List[str]:
    """Documents that genuinely support an entity.

    This used to search the registry with ``content_text ILIKE '%name%'``. For
    a short or generic name that matches most of the corpus, so the count
    saturated and every such entity scored as maximally supported — which is how
    a date and a person became 0.97-confidence card proposals.

    Evidence is now what the pipeline actually recorded: the documents
    extraction ran over (``provenance``) plus verified mentions on word
    boundaries. A name that appears only as a substring of unrelated words is not
    support.
    """
    from app.services.kb import eligibility

    return eligibility.supporting_documents(db, instance_id, entity)


def promote_corroborated_mentions(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    min_documents: int = 5,
) -> Dict[str, Any]:
    """Turn a well-attested name into an assertion.

    The ``mentioned`` tier exists so that a name seen once is not treated as a
    fact. But a name that hundreds of documents independently use *is* a fact
    about the corpus: Kenya is a country this knowledge base is about, and saying
    so is not a guess.

    Promotion is the honest bridge between the two tiers, and it is deliberately
    narrow:

    * the name must already have passed type validation, so nothing that cannot
      be a thing of its type is promoted;
    * it must appear on word boundaries in ``min_documents`` distinct documents,
      not as a substring;
    * the promotion is audited with the count, and the basis is recorded on the
      entity, so a reader can tell an asserted-but-uncorroborated node from a
      corroborated one.

    What it does not do is invent a property or a relationship. A promoted entity
    carries mentions, not facts, and the card that may follow is written from the
    passages that mention it.
    """
    from app.models.sql.kb import KBEntityMention

    rows = (
        db.query(
            KBEntity.id,
            KBEntity.name,
            KBEntity.entity_type,
            func.count(func.distinct(KBEntityMention.document_id)).label("documents"),
        )
        .join(KBEntityMention, KBEntityMention.entity_id == KBEntity.id)
        .filter(
            KBEntity.instance_id == instance.id,
            KBEntity.status == "mentioned",
            KBEntityMention.instance_id == instance.id,
        )
        .group_by(KBEntity.id, KBEntity.name, KBEntity.entity_type)
        .having(func.count(func.distinct(KBEntityMention.document_id)) >= min_documents)
        .all()
    )

    promoted = []
    for entity_id, name, entity_type, documents in rows:
        entity = db.get(KBEntity, entity_id)
        if entity is None:
            continue
        entity.status = "proposed"
        provenance = dict(entity.provenance or {})
        provenance["promotion"] = {
            "basis": "corroborated mentions",
            "documents": int(documents),
            "actor": actor,
        }
        entity.provenance = provenance
        promoted.append({"name": name, "entity_type": entity_type, "documents": int(documents)})

    if promoted:
        _audit(
            db,
            instance.id,
            "mentions_promoted",
            actor=actor,
            target_type="instance",
            target_id=instance.id,
            detail={"count": len(promoted), "min_documents": min_documents},
        )
    db.commit()
    return {"promoted": len(promoted), "entities": promoted[:50]}


def generate_suggestions(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    enforce_eligibility: bool = True,
) -> List[Dict[str, Any]]:
    """Propose reviewable actions: new cards, updates, merges, refinements.

    ``enforce_eligibility`` is the admission gate. It is off only for the demo
    fixture, whose facts are authored rather than extracted and whose documents
    are a handful of seeded pages — a corpus that a real evidence threshold
    would rightly refuse.
    """
    created: List[Dict[str, Any]] = []

    templates_by_type: Dict[str, KBCardTemplate] = {}
    for template in (
        db.query(KBCardTemplate)
        .filter(KBCardTemplate.instance_id == instance.id)
        .order_by(KBCardTemplate.is_default.desc())
        .all()
    ):
        templates_by_type.setdefault(template.entity_type, template)

    pages_by_entity = {
        page.entity_id: page
        for page in db.query(KBWikiPage).filter(KBWikiPage.instance_id == instance.id).all()
        if page.entity_id
    }

    # Asserted nodes only: a name found by the vocabulary scan is not a claim
    # the corpus makes, so it cannot carry a card about itself.
    entities = (
        db.query(KBEntity)
        .filter(
            KBEntity.instance_id == instance.id,
            KBEntity.status.notin_(("rejected", "mentioned")),
        )
        .all()
    )
    from app.services.kb import eligibility, entity_validation

    # Loaded once for the whole pass. The ontology does not change while a
    # suggestion run is in flight, and re-reading it per entity — then again per
    # template contract — made a pass over hundreds of nodes thousands of
    # identical reads.
    ontology = ontology_document(db, instance.id)
    concepts = entity_validation.concepts_by_type(ontology)

    skipped: Dict[str, int] = {}
    for entity in entities:
        template = templates_by_type.get(entity.entity_type)
        if template is None:
            continue

        page = pages_by_entity.get(entity.id)
        if page is None:
            if _has_open_suggestion(db, instance.id, "new_card", entity.id):
                continue
            # The admission gate. A node can exist in the graph on the strength
            # of one mention; a card is a claim that the corpus has something to
            # say about a concept, and that needs a name that fits its type and
            # facts from more than one document.
            admission = eligibility.evaluate(
                db,
                instance.id,
                entity,
                template,
                ontology=ontology,
                concepts=concepts,
            )
            if enforce_eligibility and not admission.ok:
                # Counted, not recorded row by row. The summary audit below says
                # why the queue is empty; one row per withheld entity added 1,600
                # rows to an audit table that is meant to be read.
                reason = admission.reasons[0] if admission.reasons else "insufficient evidence"
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            # The evidence list is needed only for a suggestion that is actually
            # created, so it is read here rather than for every candidate.
            docs = _evidence_document_ids(db, instance.id, entity)
            confidence = eligibility.suggestion_confidence(admission.signals)
            suggestion = KBSuggestion(
                instance_id=instance.id,
                suggestion_type="new_card",
                entity_type=entity.entity_type,
                title=f"Create {template.card_code} card for {entity.name}",
                summary=(
                    f"{entity.name} is a {entity.entity_type} supported by "
                    f"{admission.signals.get('documents', len(docs))} document(s), "
                    f"{admission.signals.get('properties', 0)} propert(ies) and "
                    f"{admission.signals.get('relationships', 0)} "
                    "relationship(s), and has no card."
                ),
                justification="Entity clears the evidence gate and has no card.",
                confidence=round(confidence, 3),
                payload={
                    "entity_id": entity.id,
                    "entity_name": entity.name,
                    "template_id": template.id,
                    "card_code": template.card_code,
                    "signals": admission.signals,
                },
                evidence=[{"document_id": d} for d in docs],
                template_id=template.id,
                entity_id=entity.id,
            )
            db.add(suggestion)
            created.append({"type": "new_card", "title": suggestion.title, "confidence": suggestion.confidence})
            _audit(
                db,
                instance.id,
                "suggestion_created",
                actor=actor,
                target_type="entity",
                target_id=entity.id,
                detail={"type": "new_card", "confidence": suggestion.confidence},
            )
        else:
            docs = _evidence_document_ids(db, instance.id, entity)
            newest_doc = docs[-1] if docs else None
            if newest_doc and newest_doc not in (page.source_document_ids or []) and not _has_open_suggestion(
                db, instance.id, "card_update", entity.id
            ):
                suggestion = KBSuggestion(
                    instance_id=instance.id,
                    suggestion_type="card_update",
                    entity_type=entity.entity_type,
                    title=f"Update card for {entity.name} with new evidence",
                    summary=f"A document not cited by the current card informs {entity.name}.",
                    justification="New supporting document since the card was last generated.",
                    confidence=0.82,
                    payload={
                        "entity_id": entity.id,
                        "page_id": page.id,
                        "new_document_ids": [newest_doc],
                    },
                    evidence=[{"document_id": newest_doc}],
                    template_id=page.template_id,
                    entity_id=entity.id,
                )
                db.add(suggestion)
                created.append({"type": "card_update", "title": suggestion.title, "confidence": 0.82})

    if skipped:
        # One audit row, not one per entity: the reason a queue is empty is
        # worth recording, but a thousand identical rows are not.
        _audit(
            db,
            instance.id,
            "suggestions_withheld_summary",
            actor=actor,
            target_type="instance",
            target_id=instance.id,
            detail={"reasons": skipped},
        )

    # Contradictions already in the graph. Indexing raises one when a new fact
    # disagrees with a stored one; this pass re-reads what is stored, so a queue
    # scanned after the extractor improved does not stay blind to disagreements
    # that were never raised at ingest time.
    db.flush()
    contradiction_candidates, contradiction_suppressed = find_fact_contradictions(db, instance)
    contradictions_created = 0
    for candidate in contradiction_candidates:
        if contradictions_created >= CONTRADICTION_SCAN_CAP:
            break
        entity = candidate["entity"]
        if _contradiction_known(
            db, instance, entity, candidate["property"], candidate["facts"]
        ):
            continue
        suggestion = _contradiction_suggestion(
            instance,
            entity,
            candidate["property"],
            candidate["facts"],
            basis=candidate["basis"],
            confidence=candidate["confidence"],
        )
        db.add(suggestion)
        contradictions_created += 1
        created.append(
            {
                "type": "contradiction",
                "title": suggestion.title,
                "confidence": suggestion.confidence,
            }
        )
    if contradiction_candidates or any(contradiction_suppressed.values()):
        # The suppressed counts are the difference between a queue that is empty
        # because the corpus agrees and one that is empty because every
        # candidate was filtered. They are recorded once, not per entity.
        _audit(
            db,
            instance.id,
            "contradiction_scan",
            actor=actor,
            target_type="instance",
            target_id=instance.id,
            detail={
                "candidates": len(contradiction_candidates),
                "created": contradictions_created,
                "suppressed": contradiction_suppressed,
                "cap": CONTRADICTION_SCAN_CAP,
            },
        )

    # Ontology refinements from recurring unmapped signals.
    ontology_types = _ontology_types(ontology_document(db, instance.id))
    signals = (
        db.query(KBUnmappedSignal)
        .filter(
            KBUnmappedSignal.instance_id == instance.id,
            KBUnmappedSignal.resolved.is_(False),
            KBUnmappedSignal.occurrences >= UNMAPPED_THRESHOLD,
        )
        .all()
    )
    for signal in signals:
        if _has_open_suggestion(db, instance.id, "ontology_refinement", None, key=signal.label):
            continue
        if signal.kind == "entity":
            patch = {
                "op": "add_entity_type",
                "name": signal.label.replace(" ", ""),
                "label": signal.label,
                "description": f"Proposed from {signal.occurrences} unmapped extractions.",
                "parent": "Entity",
                "properties": [],
            }
        elif signal.kind == "relationship":
            patch = {
                "op": "add_relationship",
                "name": signal.label,
                "label": signal.label,
                "from": "Entity",
                "to": "Entity",
                "cardinality": "many-to-many",
                "description": f"Proposed from {signal.occurrences} unmapped extractions.",
            }
        else:
            # A column read under a concrete type is evidence for that type's
            # schema. Without a type the label is a word in prose, and adding
            # it to the abstract root produced proposals like "Attach
            # 'Reviewer Comments' to every Entity", which nobody can judge.
            target_type = signal.entity_type
            if target_type not in ontology_types:
                continue
            patch = {
                "op": "add_property",
                "entity_type": target_type,
                "name": signal.label,
                "label": signal.label,
                "datatype": "string",
                "description": f"Proposed from {signal.occurrences} unmapped extractions.",
            }
        suggestion = KBSuggestion(
            instance_id=instance.id,
            suggestion_type="ontology_refinement",
            entity_type=None,
            title=f"Refine ontology: {signal.kind} “{signal.label}”",
            summary=(
                f"“{signal.label}” recurred {signal.occurrences} times without a mapping "
                f"in the current ontology."
            ),
            justification="Unmapped extraction above the recurrence threshold.",
            confidence=round(min(0.95, 0.7 + 0.03 * signal.occurrences), 3),
            payload={"patch": patch, "unmapped_id": signal.id, "kind": signal.kind},
            evidence=[{"example": e} for e in signal.examples],
        )
        db.add(suggestion)
        created.append({"type": "ontology_refinement", "title": suggestion.title, "confidence": suggestion.confidence})

    db.commit()
    return created


def _has_open_suggestion(
    db: Session,
    instance_id: str,
    suggestion_type: str,
    entity_id: Optional[str],
    key: Optional[str] = None,
    *,
    respect_dismissal: bool = True,
) -> bool:
    """Whether this proposal is already queued, or was already turned down.

    A dismissal is a decision, and re-proposing the same card on the next run
    made the queue re-litigate it every time — a curator dismissed 21 cards and
    had them proposed again. ``dismissed`` therefore counts as "answered" unless
    the caller explicitly asks to ignore it (a manual re-run may want to).
    """
    statuses = ["pending", "approved", "auto_accepted"]
    if respect_dismissal:
        statuses.append("dismissed")
    query = db.query(KBSuggestion).filter(
        KBSuggestion.instance_id == instance_id,
        KBSuggestion.suggestion_type == suggestion_type,
        KBSuggestion.status.in_(statuses),
    )
    if entity_id:
        query = query.filter(KBSuggestion.entity_id == entity_id)
    if key:
        query = query.filter(KBSuggestion.title.contains(key))
    return query.first() is not None


def resolve_suggestion(
    db: Session,
    instance: KBInstance,
    suggestion_id: str,
    *,
    decision: str,
    reason: Optional[str] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    suggestion = db.get(KBSuggestion, suggestion_id)
    if suggestion is None or suggestion.instance_id != instance.id:
        raise KeyError("Suggestion not found")
    if suggestion.status not in {"pending"}:
        raise ValueError(f"Suggestion is already {suggestion.status}")

    if decision == "dismiss":
        suggestion.status = "dismissed"
        suggestion.resolution_reason = reason or "Dismissed by curator"
    elif decision == "accept":
        _apply_suggestion(db, instance, suggestion, actor=actor, auto=False)
    elif decision == "revert":
        return revert_suggestion(db, instance, suggestion_id, actor=actor, reason=reason)
    else:
        raise ValueError("Decision must be accept, dismiss, or revert")

    suggestion.resolved_at = now()
    suggestion.resolved_by = actor
    if reason:
        suggestion.resolution_reason = reason
    _audit(
        db,
        instance.id,
        f"suggestion_{suggestion.status}",
        actor=actor,
        target_type="suggestion",
        target_id=suggestion.id,
        detail={"type": suggestion.suggestion_type, "reason": reason},
    )
    db.commit()
    return suggestion.as_dict()


def auto_accept(db: Session, instance: KBInstance, *, actor: str = "auto-accept") -> Dict[str, Any]:
    """Apply the suggestions that are safe to apply without a curator.

    Creating a card is not one of them. A new card asserts that a concept exists
    and that the corpus has something to say about it; only a person can weigh
    that, and auto-accepting it put 59 unreviewed cards into a knowledge base.
    Updating an existing card from new evidence is different: the card, its
    subject and the curator's approval of it already exist.

    ``new_card`` suggestions stay available to the queue with their confidence,
    which is now an evidence score rather than a mention count.
    """
    threshold = instance.auto_accept_threshold or 0.9
    pending = (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance.id,
            KBSuggestion.status == "pending",
            KBSuggestion.confidence >= threshold,
            KBSuggestion.suggestion_type.in_(["card_update"]),
        )
        .all()
    )
    accepted = []
    for suggestion in pending:
        _apply_suggestion(db, instance, suggestion, actor=actor, auto=True)
        suggestion.status = "auto_accepted"
        suggestion.auto_accepted = True
        suggestion.resolved_at = now()
        suggestion.resolved_by = actor
        suggestion.resolution_reason = f"Auto-accepted at confidence {suggestion.confidence} >= {threshold}"
        _audit(
            db,
            instance.id,
            "suggestion_auto_accepted",
            actor=actor,
            target_type="suggestion",
            target_id=suggestion.id,
            detail={"type": suggestion.suggestion_type, "confidence": suggestion.confidence},
        )
        accepted.append(suggestion.id)
    db.commit()
    return {"threshold": threshold, "accepted": accepted}


def _apply_suggestion(
    db: Session, instance: KBInstance, suggestion: KBSuggestion, *, actor: str, auto: bool
) -> None:
    payload = dict(suggestion.payload or {})
    if suggestion.suggestion_type == "new_card":
        page = _create_page(db, instance, suggestion, actor=actor)
        payload["page_id"] = page.id
        payload["page_snapshot"] = {"sections": page.sections}
        suggestion.payload = payload
        suggestion.status = "applied"
    elif suggestion.suggestion_type == "card_update":
        page = db.get(KBWikiPage, payload.get("page_id"))
        if page is None:
            raise ValueError("Target page no longer exists")
        payload["previous_sections"] = page.sections
        payload["previous_source_document_ids"] = page.source_document_ids
        payload["previous_version"] = page.version
        _update_page(db, instance, page, suggestion, actor=actor)
        suggestion.payload = payload
        suggestion.status = "applied"
    elif suggestion.suggestion_type == "entity_merge":
        _apply_entity_merge(db, instance, suggestion, actor=actor)
        suggestion.status = "applied"
    elif suggestion.suggestion_type == "ontology_refinement":
        patch = payload.get("patch") or {}
        previous = latest_ontology(db, instance.id)
        payload["previous_version"] = previous.version if previous else None
        payload["published_version"] = _apply_ontology_patch(db, instance, patch, actor=actor).get("version")
        suggestion.payload = payload
        if payload.get("unmapped_id"):
            signal = db.get(KBUnmappedSignal, payload["unmapped_id"])
            if signal:
                signal.resolved = True
        suggestion.status = "applied"
    elif suggestion.suggestion_type == "contradiction":
        # Resolution is an explicit arbitration. Keep the evidence and record the
        # chosen value without destroying the rejected one.
        entity = db.get(KBEntity, payload.get("entity_id"))
        chosen = payload.get("chosen_value")
        if entity is not None and chosen is not None:
            properties = dict(entity.properties or {})
            history = list(properties.get(payload.get("property")) or [])
            for fact in history:
                fact["arbitrated"] = str(fact.get("value")) == str(chosen)
            properties[payload.get("property")] = history
            entity.properties = properties
        suggestion.status = "applied"
    else:
        suggestion.status = "applied"


def revert_suggestion(
    db: Session, instance: KBInstance, suggestion_id: str, *, actor: str = ACTOR_DEFAULT, reason: Optional[str] = None
) -> Dict[str, Any]:
    suggestion = db.get(KBSuggestion, suggestion_id)
    if suggestion is None or suggestion.instance_id != instance.id:
        raise KeyError("Suggestion not found")
    if suggestion.status not in {"approved", "auto_accepted", "applied"}:
        raise ValueError(f"Cannot revert a {suggestion.status} suggestion")

    payload = dict(suggestion.payload or {})
    if suggestion.suggestion_type == "new_card":
        page = db.get(KBWikiPage, payload.get("page_id"))
        if page is not None:
            db.delete(page)
    elif suggestion.suggestion_type == "card_update":
        page = db.get(KBWikiPage, payload.get("page_id"))
        if page is not None and payload.get("previous_sections") is not None:
            page.sections = payload["previous_sections"]
            page.source_document_ids = payload.get("previous_source_document_ids") or page.source_document_ids
            # A revert is a new version whose content equals an older one, not a
            # rewind: the history is append-only, so decrementing the counter
            # would collide with the revision already recorded at that number.
            previous_version = payload.get("previous_version")
            page.version = (page.version or 1) + 1
            _snapshot_page(
                db,
                page,
                change_type="suggestion_reverted",
                actor=actor,
                summary=f"Reverted suggestion {suggestion.id}; content restored to version {previous_version}.",
                changed_sections=list((page.sections or {}).keys()),
            )
    elif suggestion.suggestion_type == "entity_merge":
        _revert_entity_merge(db, instance, suggestion, actor=actor)
    elif suggestion.suggestion_type == "ontology_refinement":
        previous_version = payload.get("previous_version")
        if previous_version:
            previous = (
                db.query(KBOntologyVersion)
                .filter(
                    KBOntologyVersion.instance_id == instance.id,
                    KBOntologyVersion.version == previous_version,
                )
                .first()
            )
            if previous:
                new_version = instance.ontology_version + 1
                db.add(
                    KBOntologyVersion(
                        instance_id=instance.id,
                        version=new_version,
                        status="published",
                        document=previous.document,
                        change_summary=f"Reverted refinement from suggestion {suggestion.id}.",
                        created_by=actor,
                    )
                )
                instance.ontology_version = new_version

    suggestion.status = "reverted"
    suggestion.resolved_at = now()
    suggestion.resolved_by = actor
    suggestion.resolution_reason = reason or "Reverted by curator"
    _audit(
        db,
        instance.id,
        "suggestion_reverted",
        actor=actor,
        target_type="suggestion",
        target_id=suggestion.id,
        detail={"type": suggestion.suggestion_type, "reason": reason},
    )
    db.commit()
    if suggestion.suggestion_type == "ontology_refinement":
        _mirror_version(instance)
    return suggestion.as_dict()


def _apply_entity_merge(
    db: Session, instance: KBInstance, suggestion: KBSuggestion, *, actor: str
) -> None:
    payload = dict(suggestion.payload or {})
    target_id = payload.get("target_id")
    source_id = payload.get("source_id")
    target = db.get(KBEntity, target_id)
    if target is None:
        raise ValueError("Merge target no longer exists")

    source = db.get(KBEntity, source_id) if source_id else None
    if source is None:
        # The seeded merge suggestion names a mention that was not persisted as
        # a node; create it on acceptance so the merge is real, then merge.
        source = KBEntity(
            instance_id=instance.id,
            entity_type=payload.get("source_type") or target.entity_type,
            name=payload.get("source_name") or "Unknown",
            properties={},
            provenance={"documents": []},
            confidence=suggestion.confidence,
            low_confidence_merge=True,
        )
        db.add(source)
        db.flush()
        payload["source_id"] = source.id
        suggestion.payload = payload

    moved = []
    relationships = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance.id,
            or_(KBRelationship.subject_id == source.id, KBRelationship.object_id == source.id),
        )
        .all()
    )
    for rel in relationships:
        moved.append({"id": rel.id, "subject_id": rel.subject_id, "object_id": rel.object_id})
        if rel.subject_id == source.id:
            rel.subject_id = target.id
        if rel.object_id == source.id:
            rel.object_id = target.id

    target_props = dict(target.properties or {})
    for key, values in (source.properties or {}).items():
        target_props.setdefault(key, []).extend(values if isinstance(values, list) else [values])
    target.properties = target_props

    prov = dict(target.provenance or {})
    docs = list(prov.get("documents") or [])
    for doc_id in (source.provenance or {}).get("documents") or []:
        if doc_id not in docs:
            docs.append(doc_id)
    prov["documents"] = docs
    target.provenance = prov

    payload["merge_snapshot"] = {
        "source": {
            "id": source.id,
            "name": source.name,
            "entity_type": source.entity_type,
            "properties": source.properties,
            "provenance": source.provenance,
            "confidence": source.confidence,
        },
        "moved_relationships": moved,
    }
    suggestion.payload = payload

    db.delete(source)
    _audit(
        db,
        instance.id,
        "entity_merge_applied",
        actor=actor,
        target_type="entity",
        target_id=target.id,
        detail={"source_name": payload.get("source_name"), "suggestion_id": suggestion.id},
    )


def _revert_entity_merge(
    db: Session, instance: KBInstance, suggestion: KBSuggestion, *, actor: str
) -> None:
    payload = dict(suggestion.payload or {})
    snapshot = payload.get("merge_snapshot") or {}
    source_data = snapshot.get("source")
    if not source_data:
        return
    source = KBEntity(
        instance_id=instance.id,
        name=source_data["name"],
        entity_type=source_data["entity_type"],
        properties=source_data.get("properties") or {},
        provenance=source_data.get("provenance") or {},
        confidence=source_data.get("confidence"),
    )
    db.add(source)
    db.flush()

    old_source_id = source_data.get("id")
    for moved in snapshot.get("moved_relationships") or []:
        rel = db.get(KBRelationship, moved["id"])
        if rel is None:
            continue
        # Relationships were re-pointed at the merge target; restore the original
        # endpoints, mapping the deleted source id to the recreated node.
        rel.subject_id = (
            source.id if moved["subject_id"] == old_source_id else moved["subject_id"]
        )
        rel.object_id = (
            source.id if moved["object_id"] == old_source_id else moved["object_id"]
        )

    payload["reverted_source_id"] = source.id
    suggestion.payload = payload
    _audit(
        db,
        instance.id,
        "entity_merge_reverted",
        actor=actor,
        target_type="entity",
        target_id=source.id,
        detail={"suggestion_id": suggestion.id},
    )


def _snapshot_page(
    db: Session,
    page: KBWikiPage,
    *,
    change_type: str,
    actor: str,
    summary: Optional[str] = None,
    changed_sections: Optional[List[str]] = None,
) -> KBPageRevision:
    """Record the page's current state as a revision.

    Called after every mutation, with the version the page now carries. Writing
    the snapshot *after* the change means the newest revision always equals the
    live card, which is what makes the history trustworthy.
    """
    # A revision is keyed by (page_id, version). Two code paths that change a
    # page without bumping its version — a status change, for instance — would
    # collide with the revision already recorded at that number and fail on the
    # unique constraint. Bumping here is the backstop; callers should still bump
    # deliberately so the version means something.
    existing = (
        db.query(KBPageRevision)
        .filter(
            KBPageRevision.page_id == page.id,
            KBPageRevision.version == (page.version or 1),
        )
        .first()
    )
    if existing is not None:
        page.version = (page.version or 1) + 1

    revision = KBPageRevision(
        instance_id=page.instance_id,
        page_id=page.id,
        version=page.version or 1,
        change_type=change_type,
        summary=(summary or "")[:2000] or None,
        changed_sections=list(changed_sections or []),
        status=page.status,
        sections=page.sections or {},
        user_edited_sections=page.user_edited_sections or [],
        source_document_ids=page.source_document_ids or [],
        created_by=actor,
    )
    db.add(revision)
    return revision


def backfill_baseline_revisions(db: Session, instance_id: str) -> int:
    """Give every card without history a baseline revision.

    Revision recording begins when the feature ships. Without this, the cards
    that already exist — including approved ones — would show an empty history
    until their next edit, which reads as a broken feature rather than a new one.
    The baseline is labelled as such so nobody mistakes it for a recorded change.
    """
    pages = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id)
        .all()
    )
    created = 0
    for page in pages:
        exists = (
            db.query(KBPageRevision)
            .filter(KBPageRevision.page_id == page.id)
            .first()
        )
        if exists is not None:
            continue
        db.add(
            KBPageRevision(
                instance_id=instance_id,
                page_id=page.id,
                version=page.version or 1,
                change_type="baseline",
                summary="Baseline captured when revision history was enabled.",
                changed_sections=list((page.sections or {}).keys()),
                status=page.status,
                sections=page.sections or {},
                user_edited_sections=page.user_edited_sections or [],
                source_document_ids=page.source_document_ids or [],
                created_by="system",
            )
        )
        created += 1
    if created:
        db.commit()
    return created


def list_revisions(
    db: Session, instance: KBInstance, page_id: str, *, limit: int = 50
) -> List[Dict[str, Any]]:
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance.id:
        raise KeyError("Page not found")
    rows = (
        db.query(KBPageRevision)
        .filter(KBPageRevision.page_id == page_id)
        .order_by(KBPageRevision.version.desc())
        .limit(limit)
        .all()
    )
    return [row.as_dict() for row in rows]


def get_revision(
    db: Session, instance: KBInstance, page_id: str, version: int
) -> Dict[str, Any]:
    row = (
        db.query(KBPageRevision)
        .filter(
            KBPageRevision.page_id == page_id,
            KBPageRevision.version == version,
            KBPageRevision.instance_id == instance.id,
        )
        .first()
    )
    if row is None:
        raise KeyError("Revision not found")
    return row.as_dict(include_sections=True)


def restore_revision(
    db: Session,
    instance: KBInstance,
    page_id: str,
    version: int,
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Make an older revision the current content, as a new version.

    A restore is not a rewind: the history stays append-only, so the state that
    was replaced is still inspectable and a mistaken restore can itself be
    reverted. Manual-edit markers are cleared for sections whose text changed,
    because the restored text is not the curator's later hand edit.
    """
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance.id:
        raise KeyError("Page not found")
    revision = (
        db.query(KBPageRevision)
        .filter(KBPageRevision.page_id == page_id, KBPageRevision.version == version)
        .first()
    )
    if revision is None:
        raise KeyError("Revision not found")

    before = dict(page.sections or {})
    restored = dict(revision.sections or {})
    changed = [key for key in restored if (before.get(key) or {}).get("content") != (restored.get(key) or {}).get("content")]

    page.sections = restored
    page.source_document_ids = revision.source_document_ids or page.source_document_ids
    page.user_edited_sections = [k for k in (page.user_edited_sections or []) if k not in changed]
    page.version = (page.version or 1) + 1

    _audit(
        db,
        instance.id,
        "card_revision_restored",
        actor=actor,
        target_type="page",
        target_id=page.id,
        detail={"restored_version": version, "changed_sections": changed},
    )
    _snapshot_page(
        db,
        page,
        change_type="restored",
        actor=actor,
        summary=f"Restored content of version {version}.",
        changed_sections=changed,
    )
    db.commit()
    db.refresh(page)
    return page.as_dict()


def add_comment(
    db: Session,
    instance: KBInstance,
    page_id: str,
    body: str,
    *,
    section_key: Optional[str] = None,
    kind: str = "note",
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Attach a question or issue to a card, optionally to one section."""
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance.id:
        raise KeyError("Page not found")
    text = (body or "").strip()
    if not text:
        raise ValueError("A comment needs text")
    if section_key and section_key not in (page.sections or {}):
        raise ValueError("Unknown section")
    if kind not in {"note", "issue", "decision"}:
        raise ValueError("Kind must be note, issue or decision")

    comment = KBPageComment(
        instance_id=instance.id,
        page_id=page.id,
        section_key=section_key,
        body=text[:8000],
        kind=kind,
        created_by=actor,
    )
    db.add(comment)
    _audit(
        db,
        instance.id,
        "card_comment_added",
        actor=actor,
        target_type="page",
        target_id=page.id,
        detail={"section": section_key, "kind": kind},
    )
    db.commit()
    db.refresh(comment)
    return comment.as_dict()


def list_comments(
    db: Session, instance: KBInstance, page_id: str, *, include_resolved: bool = True
) -> List[Dict[str, Any]]:
    page = db.get(KBWikiPage, page_id)
    if page is None or page.instance_id != instance.id:
        raise KeyError("Page not found")
    query = db.query(KBPageComment).filter(KBPageComment.page_id == page_id)
    if not include_resolved:
        query = query.filter(KBPageComment.resolved.is_(False))
    rows = query.order_by(KBPageComment.created_at.asc()).all()
    return [row.as_dict() for row in rows]


def set_comment_resolved(
    db: Session,
    instance: KBInstance,
    page_id: str,
    comment_id: str,
    resolved: bool,
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    comment = db.get(KBPageComment, comment_id)
    if comment is None or comment.instance_id != instance.id or comment.page_id != page_id:
        raise KeyError("Comment not found")
    comment.resolved = bool(resolved)
    comment.resolved_at = now() if resolved else None
    comment.resolved_by = actor if resolved else None
    _audit(
        db,
        instance.id,
        "card_comment_resolved" if resolved else "card_comment_reopened",
        actor=actor,
        target_type="page",
        target_id=page_id,
        detail={"comment_id": comment_id},
    )
    db.commit()
    db.refresh(comment)
    return comment.as_dict()


def _create_page(
    db: Session, instance: KBInstance, suggestion: KBSuggestion, *, actor: str
) -> KBWikiPage:
    payload = dict(suggestion.payload or {})
    entity = db.get(KBEntity, payload.get("entity_id"))
    if entity is None:
        raise ValueError("Entity no longer exists")
    template = db.get(KBCardTemplate, payload.get("template_id"))
    if template is None:
        template = ensure_default_template(db, instance, entity.entity_type, actor=actor)
        db.flush()

    sections = {}
    source_documents: List[str] = []
    for section in template.sections or []:
        # Deterministic rendering here on purpose. Creating a card happens inside
        # an interactive request (accepting a suggestion); ten sections of
        # generation would hold that request open for minutes. The card is
        # created immediately in `evidence` mode and the UI summarises it right
        # after, one section per request, where progress can be shown.
        rendered = _render_section(db, instance, entity, section, narrative=False)
        sections[section["key"]] = rendered
        for source_id in rendered.get("source_document_ids") or []:
            if source_id not in source_documents:
                source_documents.append(source_id)

    page = KBWikiPage(
        instance_id=instance.id,
        entity_id=entity.id,
        template_id=template.id,
        card_code=template.card_code,
        entity_type=entity.entity_type,
        title=f"{template.name}: {entity.name}",
        status="draft",
        sections=sections,
        user_edited_sections=[],
        source_document_ids=source_documents,
        confidence=suggestion.confidence,
        ontology_version=instance.ontology_version,
    )
    db.add(page)
    db.flush()
    _audit(
        db,
        instance.id,
        "card_created",
        actor=actor,
        target_type="page",
        target_id=page.id,
        detail={"entity": entity.name, "template": template.card_code, "suggestion_id": suggestion.id},
    )
    _snapshot_page(
        db,
        page,
        change_type="created",
        actor=actor,
        summary=f"Card created from {template.card_code} (suggestion {suggestion.id}).",
        changed_sections=list(sections.keys()),
    )
    return page


def _update_page(
    db: Session, instance: KBInstance, page: KBWikiPage, suggestion: KBSuggestion, *, actor: str
) -> None:
    entity = db.get(KBEntity, page.entity_id) if page.entity_id else None
    if entity is None:
        return
    template = db.get(KBCardTemplate, page.template_id) if page.template_id else None
    sections = dict(page.sections or {})
    edited = set(page.user_edited_sections or [])
    conflicts: List[str] = []
    sources = list(page.source_document_ids or [])

    for section in (template.sections if template else []) or []:
        key = section["key"]
        if key in edited:
            conflicts.append(key)
            continue
        # Same reasoning as card creation: an update runs inside a review action.
        rendered = _render_section(db, instance, entity, section, narrative=False)
        sections[key] = rendered
        for source_id in rendered.get("source_document_ids") or []:
            if source_id not in sources:
                sources.append(source_id)

    page.sections = sections
    page.source_document_ids = sources
    page.version = (page.version or 1) + 1
    payload = dict(suggestion.payload or {})
    payload["conflicts"] = conflicts
    suggestion.payload = payload
    _audit(
        db,
        instance.id,
        "card_updated",
        actor=actor,
        target_type="page",
        target_id=page.id,
        detail={"suggestion_id": suggestion.id, "conflicts": conflicts},
    )
    _snapshot_page(
        db,
        page,
        change_type="suggestion_applied",
        actor=actor,
        summary=f"Updated from suggestion {suggestion.id}"
        + (f"; kept manual edits in {', '.join(conflicts)}" if conflicts else "."),
        changed_sections=[key for key in sections.keys() if key not in edited],
    )


# Which graph entity types make a template section meaningful. The authored
# templates describe sections in prose; this map lets the generator decide which
# nearby facts belong to a section without inventing content. It is deliberately
# conservative: an unmapped section stays a visible coverage gap.
SECTION_TYPE_MAP = {
    "protection": {"LegalFramework", "Policy", "SOP", "NationalLaw", "ExComConclusion", "ProtectionIncident", "Claim", "CanonicalFact"},
    "legal": {"LegalFramework", "Policy", "SOP", "NationalLaw", "ExComConclusion", "PledgeCommitment"},
    "population": {"Country", "Region", "Settlement", "PopulationGroup", "HouseholdProfile", "VulnerabilityProfile", "RegistrationCohort"},
    "demographic": {"PopulationGroup", "HouseholdProfile", "VulnerabilityProfile", "RegistrationCohort"},
    "socio": {"Indicator", "StandardIndicator", "Assessment", "Dataset", "EvidenceFinding", "VulnerabilityProfile", "HouseholdProfile"},
    "economic": {"Indicator", "StandardIndicator", "Assessment", "Dataset", "EvidenceFinding", "VulnerabilityProfile", "HouseholdProfile"},
    "stakeholder": {"Organisation", "UNAgency", "NGOPartner", "GovernmentAuthority", "ImplementingPartner", "Person", "FocalPoint", "ClusterSector"},
    "partnership": {"Organisation", "UNAgency", "NGOPartner", "GovernmentAuthority", "ImplementingPartner", "ClusterSector"},
    "durable": {"LessonsLearned", "Project", "Programme", "Evaluation", "EvidenceFinding", "Policy"},
    "solution": {"LessonsLearned", "Project", "Programme", "Evaluation", "EvidenceFinding", "Policy"},
    "climate": {"HazardEvent", "DisasterZone", "AccessConstraint", "Situation", "ConflictEvent"},
    "environment": {"HazardEvent", "DisasterZone", "AccessConstraint", "Situation"},
    "disaster": {"HazardEvent", "DisasterZone", "AccessConstraint", "Situation", "ConflictEvent"},
    "institutional": {"Operation", "SubOffice", "Programme", "Project", "Policy", "StandardIndicator"},
    "positioning": {"Operation", "SubOffice", "Programme", "Project", "Policy", "StandardIndicator"},
    "programme": {"Programme", "Project", "Activity", "Operation"},
    "portfolio": {"Programme", "Project", "Activity", "Operation"},
    "coordination": {"ClusterSector", "UNAgency", "Organisation", "FundingAppeal", "Policy", "Operation"},
    "architecture": {"ClusterSector", "UNAgency", "Organisation", "FundingAppeal", "Policy"},
    "nexus": {"Programme", "Project", "UNAgency", "Policy", "Operation", "ContextCondition"},
    "risk": {"AccessConstraint", "ConflictEvent", "HazardEvent", "ProtectionIncident", "Situation"},
    "assumption": {"AccessConstraint", "ConflictEvent", "HazardEvent", "ProtectionIncident", "Situation"},
}


def _section_allowed_types(section_tokens: set) -> set:
    allowed = set()
    for key, types in SECTION_TYPE_MAP.items():
        if key in section_tokens or f"{key}s" in section_tokens or f"{key}es" in section_tokens:
            allowed |= types
    return allowed


def _render_section_facts(
    db: Session, instance: KBInstance, entity: KBEntity, section: Dict[str, Any]
) -> Dict[str, Any]:
    """Deterministic evidence rendering: the fallback when no model is reachable.

    This is what the card used to show for every section. It is accurate and
    unreadable: one line per graph edge and property. It stays because a card
    must still exist when the reasoning server is down, but it is now labelled
    ``mode = "evidence"`` so it is never mistaken for a summary.
    """
    name = section.get("name") or "Section"
    keyword = _normalise(name)
    lines: List[str] = []
    source_documents: List[str] = []
    stale_facts: List[str] = []

    section_tokens = set(re.findall(r"[a-z]+", keyword))
    include_all_properties = bool(
        section_tokens
        & {"overview", "properties", "figures", "population", "demographics", "profile", "summary"}
    )

    # Entity properties (figures with dates and source titles).
    for prop_name, history in (entity.properties or {}).items():
        prop_label = prop_name
        prop_tokens = set(re.findall(r"[a-z]+", prop_name.lower()))
        if not include_all_properties and not (section_tokens & prop_tokens):
            continue
        for fact in history if isinstance(history, list) else []:
            value = fact.get("value")
            date = fact.get("date") or "undated"
            title = fact.get("source_title") or "source document"
            stale = " **(stale — superseded by a newer dated fact)**" if fact.get("stale") else ""
            if fact.get("orphaned"):
                stale += " **(orphaned — source left the registry)**"
            lines.append(f"- **{prop_label}**: {value} ({date}; {title}){stale}")
            if fact.get("source_document_id") and fact["source_document_id"] not in source_documents:
                source_documents.append(fact["source_document_id"])
            if fact.get("stale"):
                stale_facts.append(f"{entity.name}.{prop_name}")

    # Relationships in both directions, plus one hop out from each neighbour so a
    # fact attached to a settlement (e.g. its legal framework) can inform a
    # country-level section. Nothing is inferred beyond an existing graph edge.
    allowed_types = _section_allowed_types(section_tokens)
    seen: set = set()

    def _add_edge(rel: KBRelationship, focus: KBEntity, via: Optional[KBEntity] = None) -> None:
        other_id = rel.object_id if rel.subject_id == focus.id else rel.subject_id
        other = db.get(KBEntity, other_id)
        if other is None or other.id == entity.id:
            return
        key = (rel.id, focus.id)
        if key in seen:
            return
        seen.add(key)
        direction = "→" if rel.subject_id == focus.id else "←"
        prefix = f"via **{via.name}** " if via is not None else ""
        lines.append(
            f"- {prefix}{direction} **{rel.predicate}** {other.entity_type}: **{other.name}**"
        )
        for doc_id in (rel.provenance or {}).get("documents") or []:
            if doc_id not in source_documents:
                source_documents.append(doc_id)

    # Breadth-first walk from the entity, bounded in both depth and breadth. A
    # direct edge is included when its label matches the section; a deeper edge
    # is included when its far node's type belongs to the section. Three hops is
    # enough for Settlement → PopulationGroup → LegalFramework, which is the
    # shape most of the authored sections need.
    from collections import deque

    relationships_by_node: Dict[str, List[KBRelationship]] = {}

    def _edges(node_id: str) -> List[KBRelationship]:
        if node_id not in relationships_by_node:
            relationships_by_node[node_id] = (
                db.query(KBRelationship)
                .filter(
                    KBRelationship.instance_id == instance.id,
                    or_(
                        KBRelationship.subject_id == node_id,
                        KBRelationship.object_id == node_id,
                    ),
                )
                .limit(40)
                .all()
            )
        return relationships_by_node[node_id]

    visited = {entity.id}
    queue = deque([(entity, 0)])
    while queue and len(lines) < 14:
        node, depth = queue.popleft()
        if depth >= 3:
            continue
        for rel in _edges(node.id):
            other_id = rel.object_id if rel.subject_id == node.id else rel.subject_id
            other = db.get(KBEntity, other_id)
            if other is None or other.id == entity.id:
                continue
            rel_tokens = set(
                re.findall(r"[a-z]+", f"{rel.predicate} {other.entity_type} {other.name}".lower())
            )
            matches = (depth == 0 and bool(section_tokens & rel_tokens)) or (
                bool(allowed_types) and other.entity_type in allowed_types
            )
            if matches:
                _add_edge(rel, node, via=node if node.id != entity.id else None)
            if other.id not in visited and len(visited) < 60:
                visited.add(other.id)
                queue.append((other, depth + 1))

    # Population-relevant sections get a direct settlement figure list.
    if "population" in keyword or "demographic" in keyword:
        settlements = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == instance.id, KBEntity.entity_type == "Settlement")
            .all()
        )
        for settlement in settlements:
            history = (settlement.properties or {}).get("populationFigure") or []
            if history:
                latest = sorted(history, key=lambda f: f.get("date") or "")[-1]
                lines.append(
                    f"- **{settlement.name} population**: {latest.get('value')} "
                    f"({latest.get('date')}; {latest.get('source_title')})"
                )

    if not lines:
        content = (
            f"No indexed evidence yet for “{name}”. This is recorded as a coverage gap: "
            "add a reference document that speaks to this section, or refine the ontology "
            "so the extractor can map the facts."
        )
    else:
        content = (
            f"Generated from {len(lines)} indexed fact(s). Every line cites the source "
            "document it came from; unverified assertions are deliberately omitted.\n\n"
            + "\n".join(lines)
        )

    return {
        "name": name,
        "content": content,
        "word_limit": section.get("word_limit") or 0,
        "source_document_ids": source_documents,
        "stale_facts": sorted(set(stale_facts)),
        "generated": True,
        "mode": "evidence",
        "citations": [],
        "citation_map": {
            "markers": [], "resolved": [], "dangling": [], "documents": [],
            "evidence_items": 0,
        },
    }


def _render_section(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    section: Dict[str, Any],
    *,
    narrative: bool = True,
    siblings: Optional[List[Dict[str, Any]]] = None,
    evidence: Optional[Any] = None,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Render one section, preferring generated prose.

    Prose is the product: a card section that says "via Kakuma ← hostedBy
    PopulationGroup" has recorded a graph edge, not what the reader needs to
    know. Generation is attempted first and the deterministic rendering is the
    documented fallback — never a silent one, because ``mode`` travels with the
    content to the UI.
    """
    if narrative and narrative_service.available():
        rendered = narrative_service.summarise_section(
            db, instance, entity, section, siblings=siblings, evidence=evidence, actor=actor
        )
        if rendered.get("mode") == "narrative" and rendered.get("content"):
            return rendered
        # ``gap`` is a real answer (no evidence at all) and is returned as-is;
        # ``unavailable`` means fall through to the deterministic rendering.
        if rendered.get("mode") == "gap":
            return rendered
        fallback = _render_section_facts(db, instance, entity, section)
        fallback["narrative_error"] = rendered.get("error")
        return fallback

    return _render_section_facts(db, instance, entity, section)


# ----------------------------------------------------------------------
# Wiki pages / consumption
# ----------------------------------------------------------------------
def list_pages(db: Session, instance_id: str, *, search: Optional[str] = None) -> List[Dict[str, Any]]:
    query = db.query(KBWikiPage).filter(KBWikiPage.instance_id == instance_id)
    if search:
        query = query.filter(KBWikiPage.title.ilike(f"%{search}%"))
    rows = query.order_by(KBWikiPage.entity_type.asc(), KBWikiPage.title.asc()).all()
    return [row.as_dict() for row in rows]


def get_page(db: Session, instance_id: str, page_id: str) -> Dict[str, Any]:
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance_id:
        raise KeyError("Page not found")
    data = row.as_dict()
    entities = {}
    for doc_id in row.source_document_ids or []:
        doc = db.get(KBRegistryDocument, doc_id)
        if doc:
            entities[doc_id] = {
                "id": doc.id,
                "title": doc.title,
                "url": doc.canonical_url,
                "status": doc.status,
            }
    data["sources"] = list(entities.values())
    return data


def list_page_sections(db: Session, instance_id: str, page_id: str) -> Dict[str, Any]:
    """Every section of one card, in template order, with its state.

    A card's sections are the unit a reader, a curator and an agent actually work
    with, so they get first-class routes rather than being a key inside one large
    page document. Each entry carries what a screen needs to render it without a
    second call: the template's guidance, the rendered content, whether a human
    edited it, whether it is narrative or facts-only, and how many citations it
    makes.

    Order comes from the card's template when one is still attached; otherwise the
    stored dictionary order is used, which is the order it was generated in.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance_id:
        raise KeyError("Page not found")

    sections = row.sections or {}
    order: List[str] = []
    template = db.get(KBCardTemplate, row.template_id) if row.template_id else None
    if template is not None:
        for section in template.sections or []:
            key = section.get("key")
            if key and key in sections:
                order.append(key)
    for key in sections:
        if key not in order:
            order.append(key)

    guidance = {
        s.get("key"): s for s in ((template.sections if template else []) or [])
    }
    edited = set(row.user_edited_sections or [])

    out = []
    for key in order:
        section = sections.get(key) or {}
        content = section.get("content") or ""
        spec = guidance.get(key) or {}
        out.append(
            {
                "key": key,
                "name": spec.get("name") or section.get("name") or key,
                "content": content,
                "word_limit": spec.get("word_limit"),
                "instructions": spec.get("instructions"),
                # `mode` is the honesty flag the UI renders: a section that could
                # not be summarised is `facts` or `empty`, never silently blank.
                "mode": section.get("mode") or ("narrative" if content else "empty"),
                "generated": section.get("generated"),
                "edited_by": section.get("edited_by"),
                "edited": key in edited,
                "citations": section.get("citations") or [],
                "citation_count": len(section.get("citations") or []),
                "updated_at": section.get("updated_at"),
            }
        )

    return {
        "page": {
            "id": row.id,
            "title": row.title,
            "entity_type": row.entity_type,
            "card_code": row.card_code,
            "status": row.status,
            "version": row.version,
        },
        "sections": out,
    }


def get_page_section(
    db: Session, instance_id: str, page_id: str, section_key: str
) -> Dict[str, Any]:
    """One section, with the card it belongs to for context."""
    listing = list_page_sections(db, instance_id, page_id)
    for section in listing["sections"]:
        if section["key"] == section_key:
            return {"page": listing["page"], "section": section}
    raise KeyError("Section not found")


def regenerate_section(
    db: Session,
    instance: KBInstance,
    page_id: str,
    section_key: str,
    *,
    force: bool = False,
    verify: bool = False,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Rewrite one section as narrative prose from the current evidence.

    Manual edits are protected by default: a section whose text a curator wrote
    is not silently replaced. ``force`` is the explicit override, and it is what
    the UI's confirmation asks for.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")

    sections = dict(row.sections or {})
    if section_key not in sections:
        raise KeyError("Section not found")

    was_manual_edit = section_key in (row.user_edited_sections or [])
    if was_manual_edit and not force:
        raise ValueError(
            "This section was edited by hand. Regenerating would discard that edit; "
            "confirm to replace it."
        )

    entity = db.get(KBEntity, row.entity_id) if row.entity_id else None
    if entity is None:
        raise ValueError("This card is not attached to a graph entity, so it cannot be regenerated")

    template = db.get(KBCardTemplate, row.template_id) if row.template_id else None
    definition = next(
        (s for s in (template.sections if template else []) if s.get("key") == section_key),
        {"key": section_key, "name": sections[section_key].get("name") or section_key},
    )

    siblings = list(template.sections or []) if template else [definition]
    rendered = _render_section(db, instance, entity, definition, siblings=siblings, actor=actor)
    rendered = _maybe_verify_citations(
        db, instance, rendered, page_id=row.id, verify=verify, actor=actor
    )
    previous = sections[section_key]
    sections[section_key] = rendered
    row.sections = sections

    edited = [key for key in (row.user_edited_sections or []) if key != section_key]
    row.user_edited_sections = edited
    row.version = (row.version or 1) + 1

    sources = list(row.source_document_ids or [])
    for doc_id in rendered.get("source_document_ids") or []:
        if doc_id not in sources:
            sources.append(doc_id)
    row.source_document_ids = sources

    _audit(
        db,
        instance.id,
        "card_section_regenerated",
        actor=actor,
        target_type="page",
        target_id=row.id,
        detail={
            "section": section_key,
            "mode": rendered.get("mode"),
            "previous_mode": previous.get("mode"),
            "was_manual_edit": was_manual_edit,
            "forced": force,
        },
    )
    _snapshot_page(
        db,
        row,
        change_type="section_regenerated",
        actor=actor,
        summary=f"Regenerated “{definition.get('name') or section_key}” ({rendered.get('mode')})"
        + (" replacing a manual edit." if was_manual_edit else "."),
        changed_sections=[section_key],
    )
    db.commit()
    db.refresh(row)
    return {"page": row.as_dict(), "section": rendered, "version": row.version}


def _maybe_verify_citations(
    db: Session, instance: KBInstance, rendered: Dict[str, Any], *,
    page_id: str, verify: bool, actor: str
) -> Dict[str, Any]:
    """Attach a citation check to a rendered section when it is wanted.

    Runs when the caller asks (``verify=True``) or the instance has enabled it.
    A section that is not narrative prose has no claims to judge and is left
    unmarked rather than marked "verified".
    """
    from app.services.kb import citation_check, governance

    if rendered.get("mode") != "narrative" or not rendered.get("content"):
        return rendered
    if not verify:
        settings = governance.get_governance_settings(db, instance.id)
        if not settings.get("verify_citations"):
            return rendered

    check = citation_check.verify_passages(
        rendered.get("content") or "",
        rendered.get("citation_map") or {},
        instance_id=instance.id,
        actor=actor,
    )
    rendered = {**rendered, "citation_check": check}
    if check.get("status") in {"partial", "unverified"}:
        _raise_citation_suggestion(
            db, instance, rendered, check, page_id=page_id, actor=actor
        )
    return rendered


def _raise_citation_suggestion(
    db: Session, instance: KBInstance, rendered: Dict[str, Any],
    check: Dict[str, Any], *, page_id: str, actor: str
) -> None:
    """Surface a weak citation as a reviewable suggestion, never a silent edit.

    The card text is not changed: the system proposes, a curator decides. This is
    the same invariant every other automated change follows.
    """
    flagged = [
        r for r in (check.get("results") or []) if r.get("verdict") in
        ("partially_supported", "unsupported", "cannot_assess")
    ]
    if not flagged:
        return
    db.add(
        KBSuggestion(
            instance_id=instance.id,
            suggestion_type="citation_issue",
            title=f"Citation check flagged {len(flagged)} passage(s)",
            summary=(
                "A cited passage was not shown to support the sentence citing it. "
                "Review the section and either re-source the claim or remove it."
            ),
            justification="Automated citation verification.",
            confidence=0.6,
            payload={"page_id": page_id, "flagged": flagged[:10],
                     "status": check.get("status")},
            status="pending",
        )
    )
    _audit(
        db, instance.id, "citation_check_flagged", actor=actor,
        target_type="page", target_id=page_id or "",
        detail={"flagged": len(flagged), "status": check.get("status")},
    )


def verify_section(
    db: Session, instance: KBInstance, page_id: str, section_key: str, *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    """Run the citation check on an existing section and store the result."""
    from app.services.kb import citation_check

    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")
    sections = dict(row.sections or {})
    if section_key not in sections:
        raise KeyError("Section not found")
    section = dict(sections[section_key])
    check = citation_check.verify_passages(
        section.get("content") or "",
        section.get("citation_map") or {},
        instance_id=instance.id,
        actor=actor,
    )
    section["citation_check"] = check
    sections[section_key] = section
    row.sections = sections
    _audit(
        db, instance.id, "citation_check_run", actor=actor, target_type="page",
        target_id=row.id, detail={"section": section_key, "status": check.get("status")},
    )
    db.commit()
    return {"section": section, "check": check}


def regenerate_page(
    db: Session,
    instance: KBInstance,
    page_id: str,
    *,
    force: bool = False,
    actor: str = ACTOR_DEFAULT,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Regenerate every section of a card, as one operation.

    Runs section by section internally so one failure does not cost the whole
    card, and returns a per-section report. Manual edits are skipped unless
    ``force``.

    This is the whole-card primitive. The interface used to have only a
    browser-side loop of one request per section, which stopped the moment the
    curator changed page — the same failure as a long upload held in a request.
    Exposed through a job, it reports ``on_progress(stage, done, total)`` per
    section and finishes whether or not anyone is watching.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")
    entity = db.get(KBEntity, row.entity_id) if row.entity_id else None
    if entity is None:
        raise ValueError("This card is not attached to a graph entity")

    template = db.get(KBCardTemplate, row.template_id) if row.template_id else None
    definitions = list(template.sections or []) if template else [
        {"key": key, "name": value.get("name") or key}
        for key, value in (row.sections or {}).items()
    ]

    sections = dict(row.sections or {})
    edited = list(row.user_edited_sections or [])
    report: List[Dict[str, Any]] = []
    sources = list(row.source_document_ids or [])

    # One pool, one partition: each fact belongs to a single section, which is
    # what stops the same population figure appearing in every section.
    assigned: Dict[str, Any] = {}
    if narrative_service.available():
        try:
            assigned = narrative_service.assign(
                narrative_service.build_pool(db, instance, entity), definitions
            )
        except Exception as exc:  # assignment must not fail the whole card
            log.warning("Evidence assignment failed: %s", exc)
            assigned = {}

    position = 0

    for definition in definitions:
        key = definition.get("key")
        if not key:
            continue
        if key not in sections and not template:
            continue
        position += 1
        if on_progress:
            on_progress(
                f"{(definition.get('name') or key)} — {position} of {len(definitions)}",
                position,
                len(definitions),
            )
        if key in edited and not force:
            report.append({"key": key, "status": "skipped_manual_edit"})
            continue
        rendered = _render_section(
            db, instance, entity, definition, siblings=definitions, evidence=assigned.get(key)
        )
        sections[key] = rendered
        if key in edited:
            edited = [k for k in edited if k != key]
        for doc_id in rendered.get("source_document_ids") or []:
            if doc_id not in sources:
                sources.append(doc_id)
        report.append(
            {
                "key": key,
                "status": rendered.get("mode"),
                "words": len((rendered.get("content") or "").split()),
            }
        )

    row.sections = sections
    row.user_edited_sections = edited
    row.source_document_ids = sources
    row.version = (row.version or 1) + 1

    _audit(
        db,
        instance.id,
        "card_regenerated",
        actor=actor,
        target_type="page",
        target_id=row.id,
        detail={
            "sections": {item["key"]: item["status"] for item in report},
            "forced": force,
        },
    )
    _snapshot_page(
        db,
        row,
        change_type="regenerated",
        actor=actor,
        summary="Rewrote all sections from current evidence.",
        changed_sections=[item["key"] for item in report if item["status"] != "skipped_manual_edit"],
    )
    db.commit()
    db.refresh(row)
    return {"page": row.as_dict(), "report": report}


def cards_needing_refresh(
    db: Session, instance_id: str
) -> List[Dict[str, Any]]:
    """Cards whose evidence has grown since they were last built.

    "Needs regeneration" is a specific, checkable condition, not a guess: the
    documents that inform a card's entity are now a superset of the ones the card
    cites. That is the same test the `card_update` suggestion uses, asked directly
    instead of waiting for a curator to accept a proposal.

    Two things are deliberately excluded:

    * a card a human has signed off — approval is the one thing an automatic pass
      must not quietly overwrite, so an approved card with new evidence is
      reported as needing review rather than rewritten;
    * a card with nothing new — regenerating it spends model time to produce the
      same text.
    """
    pages = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id)
        .all()
    )
    out: List[Dict[str, Any]] = []
    for page in pages:
        if not page.entity_id:
            continue
        entity = db.get(KBEntity, page.entity_id)
        if entity is None:
            continue
        # Provenance, not textual mentions. `_evidence_document_ids` also greps
        # every document for the entity's name, which is right for scoring a
        # suggestion and wrong here twice over: it is an ILIKE scan per card (too
        # slow for a check the interface runs on every load), and "a document
        # mentions this name" is not "this document informs this card". A fact
        # attributed to the entity in the graph is.
        evidence = set(_docs_for_entity(db, instance_id, entity))
        cited = set(page.source_document_ids or [])
        new_ids = evidence - cited
        if not new_ids:
            continue
        out.append(
            {
                "page_id": page.id,
                "title": page.title,
                "approved": (page.status or "") == "approved",
                "new_documents": len(new_ids),
                "document_ids": sorted(new_ids)[:20],
            }
        )
    return out


def refresh_stale_cards(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = "auto-refresh",
    limit: int = 25,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Regenerate the draft cards whose evidence has changed.

    Called at the end of the pipeline, so a curator who ingests documents and
    walks away comes back to cards that already reflect them — instead of a queue
    of `card_update` suggestions each requiring a decision to reach the same
    result.

    Draft cards are rewritten in place. Approved cards are left untouched and
    returned in ``needs_review``: an approval is a human's statement that the
    card is correct, and silently replacing the text under it would make that
    statement meaningless. The existing suggestion path still offers those.

    Bounded by ``limit``: a corpus that suddenly gained a thousand documents
    should not turn one pipeline run into an hour of model calls. Whatever is left
    is picked up next time.
    """
    candidates = cards_needing_refresh(db, instance.id)
    needs_review = [item for item in candidates if item["approved"]]
    drafts = [item for item in candidates if not item["approved"]][: max(0, limit)]

    refreshed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for position, item in enumerate(drafts, start=1):
        if on_progress:
            on_progress(
                f"refreshing {item['title'][:50]} — {position} of {len(drafts)}",
                position,
                len(drafts),
            )
        try:
            result = regenerate_page(
                db, instance, item["page_id"], force=False, actor=actor
            )
            refreshed.append(
                {
                    "page_id": item["page_id"],
                    "title": item["title"],
                    "version": (result.get("page") or {}).get("version"),
                    "new_documents": item["new_documents"],
                }
            )
        except Exception as exc:  # one card must not stop the sweep
            failed.append({"page_id": item["page_id"], "error": str(exc)[:200]})
            log.warning("auto-refresh failed for %s: %s", item["page_id"], exc)

    return {
        "refreshed": len(refreshed),
        "cards": refreshed,
        "needs_review": [
            {"page_id": i["page_id"], "title": i["title"], "new_documents": i["new_documents"]}
            for i in needs_review
        ],
        "deferred": max(0, len(candidates) - len(needs_review) - len(refreshed)),
        "failed": failed,
    }


def cards_needing_refresh_endpoint_payload(
    db: Session, instance_id: str
) -> Dict[str, Any]:
    """What the UI shows: which cards are out of date, and which need a human."""
    candidates = cards_needing_refresh(db, instance_id)
    return {
        "stale": len(candidates),
        "refreshable": len([item for item in candidates if not item["approved"]]),
        "needs_review": len([item for item in candidates if item["approved"]]),
        "cards": candidates,
    }


# ----------------------------------------------------------------------
# Card lifecycle: delete, bulk delete, regenerate everything
# ----------------------------------------------------------------------
def _deleted_card_note(db: Session, instance_id: str, page: KBWikiPage, *, actor: str, remember: bool) -> None:
    """Record that this card was deleted, and keep it from being re-proposed.

    A card is derived from the graph, so the suggestion engine would recreate a
    deleted one on its next run. A deletion is a curator's decision, and the
    engine already treats a dismissals as an answer; recording deletion as a
    dismissal is what makes the decision stick. ``remember=False`` is for a
    deliberate clean-out, where the point is to start from nothing.
    """
    if not remember or not page.entity_id:
        return
    entity = db.get(KBEntity, page.entity_id)
    exists = (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance_id,
            KBSuggestion.suggestion_type == "new_card",
            KBSuggestion.entity_id == page.entity_id,
            KBSuggestion.status.in_(["pending", "approved", "auto_accepted", "dismissed"]),
        )
        .first()
    )
    if exists is not None:
        exists.status = "dismissed"
        exists.resolved_at = now()
        exists.resolved_by = actor
        exists.resolution_reason = "card deleted by a curator"
        return
    db.add(
        KBSuggestion(
            instance_id=instance_id,
            suggestion_type="new_card",
            entity_type=page.entity_type,
            title=f"Create {page.card_code or 'card'} for {entity.name if entity else 'entity'}",
            summary="Withheld: the card built from this entity was deleted by a curator.",
            justification="A deleted card is not proposed again.",
            confidence=0.0,
            status="dismissed",
            auto_accepted=False,
            resolved_at=now(),
            resolved_by=actor,
            resolution_reason="card deleted by a curator",
            payload={"entity_id": page.entity_id, "withheld": True},
            entity_id=page.entity_id,
            template_id=page.template_id,
        )
    )


def delete_page(
    db: Session,
    instance: KBInstance,
    page_id: str,
    *,
    actor: str = ACTOR_DEFAULT,
    remember: bool = True,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete one card, keeping the record that it existed.

    The entity, its facts and its sources are untouched: a card is a view built
    from the graph, and deleting the view must not delete the knowledge. Comments,
    revisions, freshness marks and embeddings go with it through their foreign
    keys. The audit event carries the card's identity and content size so the
    deletion is answerable later without the row.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")

    detail = {
        "title": row.title,
        "card_code": row.card_code,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "status": row.status,
        "sections": len(row.sections or {}),
        "source_documents": len(row.source_document_ids or []),
        "reason": reason,
    }
    _deleted_card_note(db, instance.id, row, actor=actor, remember=remember)
    page_id_value, title = row.id, row.title
    db.delete(row)
    db.flush()
    _audit(
        db,
        instance.id,
        "card_deleted",
        actor=actor,
        target_type="page",
        target_id=page_id_value,
        detail=detail,
    )
    db.commit()
    return {"deleted": True, "page_id": page_id_value, "title": title}


def delete_pages(
    db: Session,
    instance: KBInstance,
    page_ids: Sequence[str],
    *,
    actor: str = ACTOR_DEFAULT,
    remember: bool = True,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete a set of cards in one transaction.

    Bulk cleanup is the operation a curator needs after a corpus turns out to
    have produced the wrong cards, and doing it one request at a time meant
    both a slow UI and a half-cleaned knowledge base when one id was wrong. An
    unknown id is reported, not fatal: the set is what the caller meant, and the
    rest of it should still go.
    """
    wanted = [page_id for page_id in dict.fromkeys(page_ids or []) if page_id]
    deleted: List[Dict[str, Any]] = []
    missing: List[str] = []
    for page_id in wanted:
        row = db.get(KBWikiPage, page_id)
        if row is None or row.instance_id != instance.id:
            missing.append(page_id)
            continue
        _deleted_card_note(db, instance.id, row, actor=actor, remember=remember)
        deleted.append(
            {
                "page_id": row.id,
                "title": row.title,
                "card_code": row.card_code,
                "entity_type": row.entity_type,
            }
        )
        db.delete(row)
    db.flush()
    _audit(
        db,
        instance.id,
        "cards_deleted",
        actor=actor,
        target_type="instance",
        target_id=instance.id,
        detail={
            "count": len(deleted),
            "cards": deleted,
            "missing": missing,
            "reason": reason,
        },
    )
    db.commit()
    return {"deleted": len(deleted), "cards": deleted, "missing": missing}


def regenerate_all_cards(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    force: bool = False,
    include_approved: bool = False,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Rewrite every section of every card in one operation.

    Regenerating one card leaves the other sixty inconsistent with the corpus
    that has moved on, and doing it by hand is not a workflow. Cards are
    processed one at a time and each reports its own section results, so one bad
    card costs that card and not the run.

    Approved cards are skipped unless ``include_approved`` — replacing the text
    under an approval voids the approval, and that must be asked for explicitly.
    Hand-edited sections are skipped inside each card unless ``force``.
    """
    rows = (
        db.query(KBWikiPage.id, KBWikiPage.title, KBWikiPage.status)
        .filter(KBWikiPage.instance_id == instance.id)
        .order_by(KBWikiPage.entity_type.asc(), KBWikiPage.title.asc())
        .all()
    )
    # Ids, not ORM instances. A run over a large corpus takes minutes, and a
    # curator may delete a card while it runs; holding detached instances made
    # the run write a revision for a page that no longer existed and abort with a
    # foreign-key error on the *next* card, because the failed flush left the
    # session in a rollback-only state. Looking each card up as it is reached
    # makes "this card is gone" an ordinary outcome.
    targets = [(row.id, row.title) for row in rows if include_approved or row.status != "approved"]
    skipped_approved = len(rows) - len(targets)

    results: List[Dict[str, Any]] = []
    sections_total = 0
    failures = 0
    deleted = 0
    for position, (page_id, title) in enumerate(targets, start=1):
        if on_progress:
            on_progress(f"Regenerating “{title}” ({position} of {len(targets)})", position, len(targets))
        if db.get(KBWikiPage, page_id) is None:
            deleted += 1
            results.append({"page_id": page_id, "title": title, "status": "deleted"})
            continue
        try:
            result = regenerate_page(db, instance, page_id, force=force, actor=actor)
            sections = len(result.get("report") or [])
            sections_total += sections
            results.append(
                {"page_id": page_id, "title": title, "status": "regenerated", "sections": sections}
            )
        except Exception as exc:  # one card must not stop the run
            # A failed flush leaves the session unusable until it is rolled back;
            # without this, the *next* card failed with PendingRollbackError and
            # took the whole run with it.
            db.rollback()
            # The card may have been deleted between being reached and being
            # written. A revision for a page that no longer exists is a foreign
            # key violation, and that is a deletion, not a failure — the run was
            # asked to rewrite a card that someone else removed.
            if db.get(KBWikiPage, page_id) is None:
                deleted += 1
                results.append({"page_id": page_id, "title": title, "status": "deleted"})
                continue
            failures += 1
            log.warning("Card %s could not be regenerated: %s: %s", page_id, type(exc).__name__, exc)
            results.append(
                {
                    "page_id": page_id,
                    "title": title,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
            )

    _audit(
        db,
        instance.id,
        "cards_regenerated_all",
        actor=actor,
        target_type="instance",
        target_id=instance.id,
        detail={
            "cards": len(targets),
            "sections": sections_total,
            "failed": failures,
            "deleted_during_run": deleted,
            "skipped_approved": skipped_approved,
            "forced": force,
        },
    )
    db.commit()
    return {
        "cards": len(targets),
        "regenerated": len(targets) - failures - deleted,
        "failed": failures,
        "deleted": deleted,
        "skipped_approved": skipped_approved,
        "sections": sections_total,
        "results": results,
    }


def edit_page_section(
    db: Session, instance: KBInstance, page_id: str, section_key: str, content: str, *, actor: str
) -> Dict[str, Any]:
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")
    sections = dict(row.sections or {})
    if section_key not in sections:
        raise KeyError("Section not found")
    section = dict(sections[section_key])
    section["content"] = content
    section["generated"] = False
    section["edited_by"] = actor
    sections[section_key] = section
    row.sections = sections
    edited = list(row.user_edited_sections or [])
    if section_key not in edited:
        edited.append(section_key)
    row.user_edited_sections = edited
    row.version = (row.version or 1) + 1
    _audit(
        db,
        instance.id,
        "card_section_edited",
        actor=actor,
        target_type="page",
        target_id=row.id,
        detail={"section": section_key},
    )
    _snapshot_page(
        db,
        row,
        change_type="section_edited",
        actor=actor,
        summary=f"Manual edit of “{sections[section_key].get('name') or section_key}”.",
        changed_sections=[section_key],
    )
    db.commit()
    db.refresh(row)
    return row.as_dict()


def approve_page(db: Session, instance: KBInstance, page_id: str, *, actor: str) -> Dict[str, Any]:
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")
    row.status = "approved"
    row.approved_at = now()
    row.approved_by = actor
    row.version = (row.version or 1) + 1
    _audit(
        db,
        instance.id,
        "card_approved",
        actor=actor,
        target_type="page",
        target_id=row.id,
    )
    _snapshot_page(
        db,
        row,
        change_type="approved",
        actor=actor,
        summary="Card approved.",
    )
    db.commit()
    db.refresh(row)
    return row.as_dict()


def _normalise_property_values(raw: Any) -> List[Dict[str, Any]]:
    """Turn one property's stored value into rows a reader can check.

    The property store is open by design: ``properties[name]`` is either a bare
    scalar or a list of ``{value, date, source_document_id, confidence, …}`` so a
    card can mark a fact stale against a newer one. A details view has to render
    both, so both normalise to a list of dicts here rather than in the browser.
    """
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            out.append(
                {
                    "value": item.get("value"),
                    "datatype": item.get("datatype"),
                    "date": item.get("date"),
                    "source_document_id": item.get("source_document_id"),
                    "source_title": item.get("source_title"),
                    "source_url": item.get("source_url"),
                    "confidence": item.get("confidence"),
                    "stale": bool(item.get("stale")),
                    "orphaned": bool(item.get("orphaned")),
                }
            )
        else:
            out.append({"value": item})
    return out


def list_entity_records(
    db: Session,
    instance_id: str,
    *,
    entity_type: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """The entities actually recorded in the graph for one ontology type.

    The ontology workspace answers "what vocabulary exists?". This answers the
    next question a curator asks, and which the panel could not answer at all:
    "what did we actually record under this type, from which document, and how
    sure are we?" Population is a number; a number is not evidence.
    """
    query = db.query(KBEntity).filter(KBEntity.instance_id == instance_id)
    if entity_type:
        query = query.filter(KBEntity.entity_type == entity_type)
    if search:
        query = query.filter(KBEntity.name.ilike(f"%{search}%"))

    total = query.count()
    rows = (
        query.order_by(KBEntity.name.asc())
        .offset(max(0, offset))
        .limit(max(1, min(limit, 200)))
        .all()
    )

    ids = [row.id for row in rows]
    # One query for every edge touching the page, rather than two per entity:
    # a details view of 50 entities would otherwise issue 100 round-trips.
    edges: List[KBRelationship] = []
    if ids:
        edges = (
            db.query(KBRelationship)
            .filter(
                KBRelationship.instance_id == instance_id,
                or_(
                    KBRelationship.subject_id.in_(ids),
                    KBRelationship.object_id.in_(ids),
                ),
            )
            .all()
        )
    other_ids = {e.subject_id for e in edges} | {e.object_id for e in edges}
    other_ids -= set(ids)
    names: Dict[str, Dict[str, Any]] = {}
    if other_ids:
        for other in (
            db.query(KBEntity.id, KBEntity.name, KBEntity.entity_type)
            .filter(KBEntity.id.in_(other_ids))
            .all()
        ):
            names[other.id] = {"name": other.name, "entity_type": other.entity_type}

    # Citing documents, resolved in one query. Provenance stores ids; a reader
    # needs the title to judge whether the record is worth trusting.
    source_docs: Dict[str, Dict[str, Any]] = {}
    doc_ids = set()
    for row in rows:
        doc_ids.update(_docs_for_entity(db, instance_id, row))
        for source in (row.provenance or {}).get("sources") or []:
            if isinstance(source, dict) and source.get("document_id"):
                doc_ids.add(source["document_id"])
    if doc_ids:
        for doc in (
            db.query(
                KBRegistryDocument.id,
                KBRegistryDocument.title,
                KBRegistryDocument.status,
                KBRegistryDocument.content_type,
                KBRegistryDocument.canonical_url,
            )
            .filter(KBRegistryDocument.id.in_(doc_ids))
            .all()
        ):
            source_docs[doc.id] = {
                "id": doc.id,
                "title": doc.title,
                "status": doc.status,
                "content_type": doc.content_type,
                "canonical_url": doc.canonical_url,
            }

    entities_out: List[Dict[str, Any]] = []
    for row in rows:
        outgoing = [
            {
                "predicate": edge.predicate,
                "direction": "out",
                "other": names.get(edge.object_id, {}).get("name"),
                "other_type": names.get(edge.object_id, {}).get("entity_type"),
                "other_id": edge.object_id,
                "confidence": edge.confidence,
            }
            for edge in edges
            if edge.subject_id == row.id
        ]
        incoming = [
            {
                "predicate": edge.predicate,
                "direction": "in",
                "other": names.get(edge.subject_id, {}).get("name"),
                "other_type": names.get(edge.subject_id, {}).get("entity_type"),
                "other_id": edge.subject_id,
                "confidence": edge.confidence,
            }
            for edge in edges
            if edge.object_id == row.id
        ]
        doc_refs = list(dict.fromkeys(_docs_for_entity(db, instance_id, row)))
        for source in (row.provenance or {}).get("sources") or []:
            if isinstance(source, dict) and source.get("document_id"):
                doc_refs.append(source["document_id"])
        doc_refs = list(dict.fromkeys(doc_refs))
        entities_out.append(
            {
                **row.as_dict(),
                "properties": [
                    {"name": key, "values": _normalise_property_values(value)}
                    for key, value in (row.properties or {}).items()
                ],
                "relationships": outgoing + incoming,
                "documents": [
                    source_docs[doc_id]
                    for doc_id in doc_refs
                    if doc_id in source_docs
                ],
            }
        )

    return {
        "entity_type": entity_type,
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, 200)),
        "entities": entities_out,
    }


def restore_entity(
    db: Session, instance: KBInstance, entity_id: str, *, actor: str = ACTOR_DEFAULT
) -> Dict[str, Any]:
    """Undo a rejection.

    Rejection is a heuristic's judgement about a name, and a heuristic is
    sometimes wrong. A curator who disagrees must be able to put the node back
    without editing the database, so the fact that it was once rejected stays in
    its provenance and the decision is answerable either way.
    """
    entity = db.get(KBEntity, entity_id)
    if entity is None or entity.instance_id != instance.id:
        raise KeyError("Entity not found")
    if entity.status != "rejected":
        return entity.as_dict()
    entity.status = "proposed"
    provenance = dict(entity.provenance or {})
    rejection = provenance.pop("rejection", None)
    if rejection:
        restores = list(provenance.get("restorations") or [])
        restores.append({**rejection, "restored_by": actor, "restored_at": iso(now())})
        provenance["restorations"] = restores
        provenance["aliases"] = sorted(
            set(provenance.get("aliases") or []) | {entity.name}
        )
    entity.provenance = provenance
    _audit(
        db,
        instance.id,
        "entity_restored",
        actor=actor,
        target_type="entity",
        target_id=entity.id,
        detail={"name": entity.name, "type": entity.entity_type},
    )
    db.commit()
    db.refresh(entity)
    return entity.as_dict()


def graph_view(
    db: Session,
    instance_id: str,
    *,
    limit: int = 200,
    include_rejected: bool = False,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    # A rejected node is one a curator (or the type check) has decided is not a
    # thing of this corpus. It stays in the table so the decision is auditable,
    # but the graph a reader sees is the accepted one.
    query = db.query(KBEntity).filter(KBEntity.instance_id == instance_id)
    if status:
        query = query.filter(KBEntity.status == status)
    elif not include_rejected:
        query = query.filter(KBEntity.status.notin_(("rejected", "mentioned")))
    entities = (
        query.order_by(KBEntity.entity_type, KBEntity.name).limit(limit).all()
    )
    ids = {e.id for e in entities}
    relationships = [
        r.as_dict()
        for r in db.query(KBRelationship)
        .filter(KBRelationship.instance_id == instance_id)
        .limit(limit * 3)
        .all()
        if r.subject_id in ids and r.object_id in ids
    ]
    return {
        "entities": [e.as_dict() for e in entities],
        "relationships": relationships,
        "count": {"entities": len(entities), "relationships": len(relationships)},
    }


def search_chunks(
    db: Session, instance_id: str, query: str, *, limit: int = 10
) -> Dict[str, Any]:
    """Semantic search over this instance's own vector index.

    The index lives in the instance database, so no cross-instance filter is
    needed. When the embedding server is unavailable the caller gets an explicit
    ``degraded`` reason rather than an empty list that looks like "no matches".
    """
    outcome = vectors.search(db, query, limit=limit)
    if outcome["degraded"]:
        return {"results": [], "degraded": outcome["degraded"]}

    results = []
    for hit in outcome["results"]:
        metadata = hit["metadata"] or {}
        doc = db.get(KBRegistryDocument, metadata.get("document_id"))
        chunk = (
            db.query(KBChunk)
            .filter(
                KBChunk.document_id == metadata.get("document_id"),
                KBChunk.chunk_index == metadata.get("chunk_index"),
            )
            .first()
        )
        results.append(
            {
                "document_id": metadata.get("document_id"),
                "title": (doc.title if doc else metadata.get("title")),
                "url": (doc.canonical_url if doc else metadata.get("canonical_url")),
                "snippet": (chunk.content if chunk else "")[:400],
                "similarity": hit["similarity"],
                "chunk_index": metadata.get("chunk_index"),
            }
        )
    return {"results": results, "degraded": None}



# ----------------------------------------------------------------------
# Ratings
# ----------------------------------------------------------------------
def rate_result(
    db: Session, instance: KBInstance, *, query: str, result_kind: str,
    result_id: str, rating: int, comment: Optional[str], rater: str,
) -> Dict[str, Any]:
    """Record a 1-5 rating of one search result.

    Idempotent per rater: rating the same result for the same query again
    updates the row rather than adding a second opinion from the same person.
    Feedback only — nothing here changes ranking.
    """
    if not 1 <= int(rating) <= 5:
        raise ValueError("rating must be between 1 and 5")
    existing = (
        db.query(KBResultRating)
        .filter(
            KBResultRating.instance_id == instance.id,
            KBResultRating.query == query,
            KBResultRating.result_kind == result_kind,
            KBResultRating.result_id == result_id,
            KBResultRating.rater == rater,
        )
        .first()
    )
    if existing is None:
        existing = KBResultRating(
            instance_id=instance.id, query=query, result_kind=result_kind,
            result_id=result_id, rating=int(rating), comment=comment, rater=rater,
        )
        db.add(existing)
    else:
        existing.rating = int(rating)
        existing.comment = comment
    _audit(
        db, instance.id, "result_rated", actor=rater, target_type=result_kind,
        target_id=result_id, detail={"rating": int(rating), "query": query[:120]},
    )
    db.commit()
    db.refresh(existing)
    return existing.as_dict()


def rating_summary(db: Session, instance_id: str) -> Dict[str, Any]:
    rows = (
        db.query(KBResultRating)
        .filter(KBResultRating.instance_id == instance_id)
        .all()
    )
    by_kind: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        bucket = by_kind.setdefault(row.result_kind, {"count": 0, "total": 0})
        bucket["count"] += 1
        bucket["total"] += row.rating
    for bucket in by_kind.values():
        bucket["mean"] = round(bucket["total"] / bucket["count"], 2) if bucket["count"] else None
        del bucket["total"]
    return {
        "total": len(rows),
        "by_kind": by_kind,
        "note": "Feedback only; ratings do not change ranking.",
    }


# ----------------------------------------------------------------------
# Metrics, journey, audit
# ----------------------------------------------------------------------
def metrics(db: Session, instance_id: str) -> Dict[str, Any]:
    suggestions = db.query(KBSuggestion).filter(KBSuggestion.instance_id == instance_id).all()

    by_type: Dict[str, Dict[str, int]] = {}
    by_band = {"0.0-0.6": 0, "0.6-0.75": 0, "0.75-0.9": 0, "0.9-1.0": 0}
    for s in suggestions:
        bucket = by_type.setdefault(s.suggestion_type, {"total": 0, "accepted": 0, "dismissed": 0, "pending": 0})
        bucket["total"] += 1
        if s.status in {"approved", "auto_accepted", "applied"}:
            bucket["accepted"] += 1
        elif s.status == "dismissed":
            bucket["dismissed"] += 1
        elif s.status == "pending":
            bucket["pending"] += 1
        score = s.confidence or 0
        if score < 0.6:
            by_band["0.0-0.6"] += 1
        elif score < 0.75:
            by_band["0.6-0.75"] += 1
        elif score < 0.9:
            by_band["0.75-0.9"] += 1
        else:
            by_band["0.9-1.0"] += 1

    accepted = sum(1 for s in suggestions if s.status in {"approved", "auto_accepted", "applied"})
    dismissed = sum(1 for s in suggestions if s.status == "dismissed")
    auto = [s for s in suggestions if s.auto_accepted]
    auto_reverted = [s for s in auto if s.status == "reverted"]

    merges = (
        db.query(KBAuditEvent)
        .filter(
            KBAuditEvent.instance_id == instance_id,
            KBAuditEvent.event_type.in_(["entity_merged", "entity_merge_applied"]),
        )
        .count()
    )
    merge_reverts = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.instance_id == instance_id, KBAuditEvent.event_type == "entity_merge_reverted")
        .count()
    )
    low_confidence = (
        db.query(KBEntity)
        .filter(KBEntity.instance_id == instance_id, KBEntity.low_confidence_merge.is_(True))
        .count()
    )

    population = ontology_population(db, instance_id)
    unmapped = (
        db.query(KBUnmappedSignal)
        .filter(KBUnmappedSignal.instance_id == instance_id, KBUnmappedSignal.resolved.is_(False))
        .all()
    )
    extracted = db.query(KBEntity).filter(KBEntity.instance_id == instance_id).count()
    unmapped_occurrences = sum(s.occurrences or 0 for s in unmapped)

    docs = dict(
        db.query(KBRegistryDocument.status, func.count())
        .filter(KBRegistryDocument.instance_id == instance_id)
        .group_by(KBRegistryDocument.status)
        .all()
    )

    pages = db.query(KBWikiPage).filter(KBWikiPage.instance_id == instance_id).all()

    return {
        "suggestions": {
            "total": len(suggestions),
            "acceptance_rate": round(accepted / (accepted + dismissed), 3) if (accepted + dismissed) else 0.0,
            "accepted": accepted,
            "dismissed": dismissed,
            "pending": sum(1 for s in suggestions if s.status == "pending"),
            "by_type": by_type,
            "by_confidence_band": by_band,
        },
        "auto_accept": {
            "threshold": None,  # filled by the caller from the instance
            "accepted": len(auto),
            "reverted": len(auto_reverted),
            "precision": round(1 - (len(auto_reverted) / len(auto)), 3) if auto else 1.0,
        },
        "entity_resolution": {
            "merges": merges,
            "reverted_merges": merge_reverts,
            "precision": round(1 - (merge_reverts / merges), 3) if merges else 1.0,
            "low_confidence_nodes": low_confidence,
            # The three tiers, stated separately. A node total alone let a graph
            # of names-read-in-passing look like a graph of assertions.
            "asserted": db.query(KBEntity)
            .filter(KBEntity.instance_id == instance_id, KBEntity.status == "proposed")
            .count(),
            "mentioned": db.query(KBEntity)
            .filter(KBEntity.instance_id == instance_id, KBEntity.status == "mentioned")
            .count(),
            "rejected": db.query(KBEntity)
            .filter(KBEntity.instance_id == instance_id, KBEntity.status == "rejected")
            .count(),
        },
        "ontology": {
            "entity_types": population["summary"]["entity_types"],
            "populated_types": population["summary"]["populated_types"],
            "coverage": population["summary"]["coverage"],
            "zero_population_types": population["summary"]["zero_population_types"],
            "unmapped_signals": len(unmapped),
            "unmapped_occurrences": unmapped_occurrences,
            "unmapped_share": round(unmapped_occurrences / (extracted + unmapped_occurrences), 3)
            if (extracted + unmapped_occurrences)
            else 0.0,
        },
        "registry": {
            "documents": sum(docs.values()),
            "by_status": docs,
            "ingestion_failures": docs.get("failed", 0),
            "indexing_failures": db.query(KBAuditEvent)
            .filter(KBAuditEvent.instance_id == instance_id, KBAuditEvent.event_type == "indexing_failed")
            .count(),
        },
        "wiki": {
            "pages": len(pages),
            "approved": sum(1 for p in pages if p.status == "approved"),
            "stale": sum(1 for p in pages if p.status == "stale"),
            "user_edited": sum(1 for p in pages if p.user_edited_sections),
        },
    }


def journey(db: Session, instance_id: str) -> Dict[str, Any]:
    instance = get_instance(db, instance_id)
    population = ontology_population(db, instance_id)
    counts = instance_counts(db, instance_id)
    docs = counts["documents_by_status"]
    suggestions = db.query(KBSuggestion).filter(KBSuggestion.instance_id == instance_id).all()
    resolved = [s for s in suggestions if s.status in {"approved", "auto_accepted", "applied", "reverted"}]
    unmapped = counts["unmapped_signals"]

    phases = [
        {
            "id": 1,
            "key": "instance",
            "title": "Create KB instance",
            "status": "complete",
            "detail": "Instance exists and is isolated by instance_id.",
        },
        {
            "id": 2,
            "key": "ontology",
            "title": "Define seed ontology",
            "status": "complete" if population["summary"]["entity_types"] else "pending",
            "detail": f"{population['summary']['entity_types']} entity types, "
            f"{len(population['relationships'])} relationships.",
            "next_action": "Apply the UNHCR preset or add entity types.",
        },
        {
            "id": 3,
            "key": "templates",
            "title": "Define card templates",
            "status": "complete" if counts["templates"] else "pending",
            "detail": f"{counts['templates']} templates.",
            "next_action": "Generate default templates for entity types.",
        },
        {
            "id": 4,
            "key": "registry",
            "title": "Registry wizard: reference sites",
            "status": "complete" if counts["sites"] and counts["documents"] else ("partial" if counts["sites"] else "pending"),
            "detail": f"{counts['sites']} sites, {counts['documents']} documents.",
            "next_action": "Add a site and run discovery.",
        },
        {
            "id": 5,
            "key": "validation",
            "title": "Validate candidate documents",
            "status": "complete" if (docs.get("validated", 0) + docs.get("ingested", 0)) else "pending",
            "detail": f"{docs.get('candidate', 0)} candidates awaiting review.",
            "next_action": "Accept or reject candidates.",
        },
        {
            "id": 6,
            "key": "ingestion",
            "title": "Ingest into the vector store",
            "status": "complete" if docs.get("ingested", 0) else "pending",
            "detail": f"{docs.get('ingested', 0)} ingested documents.",
            "next_action": "Run ingestion on validated documents.",
        },
        {
            "id": 7,
            "key": "indexing",
            "title": "Automatic indexing and entity resolution",
            "status": "complete" if counts["entities"] else "pending",
            "detail": f"{counts['entities']} entities, {counts['relationships']} relationships.",
            "next_action": "Index ingested documents.",
        },
        {
            "id": 8,
            "key": "refinement",
            "title": "Ontology refinement loop",
            "status": "complete"
            if any(s.suggestion_type == "ontology_refinement" and s.status in {"applied", "approved", "auto_accepted"} for s in suggestions)
            else ("partial" if unmapped else "pending"),
            "detail": f"ontology v{instance.ontology_version}; {unmapped} unmapped signal(s).",
            "next_action": "Review ontology refinement proposals.",
        },
        {
            "id": 9,
            "key": "suggestions",
            "title": "Suggestion queue and card creation",
            "status": "complete"
            if resolved and not any(s.status == "pending" for s in suggestions)
            else ("partial" if suggestions else "pending"),
            "detail": f"{len(suggestions)} suggestions, {len(resolved)} resolved, "
            f"{sum(1 for s in suggestions if s.status == 'pending')} pending.",
            "next_action": "Review the suggestion queue.",
        },
        {
            "id": 10,
            "key": "consumption",
            "title": "Consumption and iteration",
            "status": "complete" if counts["pages"] else "pending",
            "detail": f"{counts['pages']} wiki pages.",
            "next_action": "Open the wiki and edit a card.",
        },
    ]
    completed = sum(1 for p in phases if p["status"] == "complete")
    return {
        "instance_id": instance_id,
        "phases": phases,
        "completed": completed,
        "total": len(phases),
        "progress": round(completed / len(phases), 3),
        "next_phase": next((p for p in phases if p["status"] != "complete"), None),
    }


def audit_trail(db: Session, instance_id: str, *, limit: int = 100) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.instance_id == instance_id)
        .order_by(KBAuditEvent.created_at.desc())
        .limit(limit)
        .all()
    )
    return [row.as_dict() for row in rows]


def run_pipeline(
    db: Session,
    instance: KBInstance,
    *,
    actor: str = ACTOR_DEFAULT,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """The automatic part of the journey: ingest → index → suggest → auto-accept.

    Four stages over however many documents are waiting, which is minutes on a
    real corpus — so it is run as a job and this reports progress as it goes. Each
    stage names itself and its position, because "working…" for six minutes tells
    a person nothing they can act on.
    """
    def report(stage: str, done: int, total: int) -> None:
        if on_progress:
            on_progress(stage, done, total)

    pending = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.status == "validated",
        )
        .count()
    )
    unindexed = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.status == "ingested",
        )
        .count()
    )
    total = pending + unindexed + 2  # plus suggestions and auto-accept
    report("starting", 0, total)

    # Per-document callbacks, offset so the bar advances across the whole run
    # rather than resetting at each stage. Without this the pipeline sat at
    # "0 of 2675" until ingestion finished — hours of a UI that looked hung.
    def ingest_progress(stage: str, done: int, _total: int) -> None:
        report(stage, min(done, pending), total)

    ingestion = ingest_validated(db, instance, actor=actor, on_progress=ingest_progress)
    report(f"ingested {ingestion.get('ingested', 0)}", pending, total)

    def index_progress(stage: str, done: int, _total: int) -> None:
        report(stage, min(pending + done, pending + unindexed), total)

    indexing = index_ingested(db, instance, actor=actor, on_progress=index_progress)
    report(f"indexed {indexing.get('indexed', 0)}", pending + unindexed, total)

    suggestions = generate_suggestions(db, instance, actor=actor)
    report(f"{len(suggestions)} suggestion(s)", pending + unindexed + 1, total)

    auto = auto_accept(db, instance, actor=actor)

    # Last, and automatically: a card that predates the documents just ingested
    # is out of date the moment the run finishes. Regenerating here means a
    # curator who ingests and walks away returns to cards that already reflect the
    # new evidence, rather than to a queue of proposals that would reach the same
    # result one approval at a time.
    def refresh_progress(stage: str, done: int, _total: int) -> None:
        # The refresh count is not known until the candidates are computed, so
        # the bar sits at the last step while this stage runs. The stage text
        # carries the per-card position, which is what a reader actually reads.
        report(stage, total - 1, total)

    refresh = refresh_stale_cards(
        db, instance, actor="auto-refresh", on_progress=refresh_progress
    )
    report(
        f"refreshed {refresh['refreshed']} card(s)",
        total,
        total,
    )

    return {
        "ingestion": ingestion,
        "indexing": indexing,
        "suggestions_created": suggestions,
        "auto_accept": auto,
        "cards_refreshed": refresh["refreshed"],
        "cards_needing_review": len(refresh["needs_review"]),
    }
