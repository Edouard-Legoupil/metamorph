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

import copy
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

from sqlalchemy import func, insert, or_, text, tuple_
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
    KBFact,
    KBInstance,
    KBOntologyVersion,
    KBReferenceSite,
    KBRegistryDocument,
    KBRelationship,
    KBSuggestion,
    KBUnmappedSignal,
    KBWikiPage,
    new_id,
)
from app.core import runtime_settings
from app.services import document_access
from app.services.kb import (
    compliance,
    demo,
    discovery,
    facts as facts_lib,
    fetch_policy,
    extraction as extraction_lib,
    merge_review,
    narrative as narrative_service,
    template_io,
    vectors,
)
from app.services.kb import ontology as ontology_lib
from app.services.kb import ontology_terms as ontology_terms_lib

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
# Similarity proposes a merge candidate; it does not confirm one. When on, a
# second model turn must say the two names denote the same entity before the
# proposal enters the curation queue. Off keeps the old similarity-only queue.
MERGE_REVIEW = runtime_settings.get_bool("KB_MERGE_REVIEW", True)


def _refresh_settings() -> None:
    global CONTRADICTION_SCAN_CAP, MERGE_REVIEW
    CONTRADICTION_SCAN_CAP = runtime_settings.get_int("KB_CONTRADICTION_SCAN_CAP", 50)
    MERGE_REVIEW = runtime_settings.get_bool("KB_MERGE_REVIEW", True)


runtime_settings.register(_refresh_settings)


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


# ----------------------------------------------------------------------
# Ontology identity keys (owl:hasKey / :keys)
# ----------------------------------------------------------------------
def _stable_entity_id(entity_type: str, key_values: Dict[str, Any]) -> str:
    """A deterministic entity id from (type, key values).

    The same order/activity/organisation described in two documents gets the
    same node id, so re-ingestion and cross-document merges do not depend on a
    random id or on the display name being identical.
    """
    material = json.dumps(
        [
            str(entity_type or ""),
            [[str(k), _normalise(str(v))] for k, v in sorted(key_values.items())],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "kbe_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _key_signature(key_values: Dict[str, Any]) -> Tuple[Tuple[str, str], ...]:
    return tuple(sorted((str(k), _normalise(str(v))) for k, v in (key_values or {}).items()))


def _complete_key_values(keys: Sequence[str], key_values: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Only the key values when every declared key is present and non-empty."""
    if not keys or not key_values:
        return {}
    complete: Dict[str, str] = {}
    for key in keys:
        value = key_values.get(key)
        text = "" if value is None else str(value).strip()
        if not text:
            return {}
        complete[str(key)] = text
    return complete


def _entity_key_values(entity: KBEntity, keys: Sequence[str]) -> Dict[str, str]:
    """Current identity-key values read from an entity's property history."""
    if not keys:
        return {}
    prov_key = (entity.provenance or {}).get("key")
    props = entity.properties or {}
    out: Dict[str, str] = {}
    for key in keys:
        if isinstance(prov_key, dict) and str(prov_key.get(key) or "").strip():
            out[str(key)] = str(prov_key.get(key)).strip()
            continue
        history = props.get(key)
        values = history if isinstance(history, list) else ([history] if history is not None else [])
        for fact in values:
            if not isinstance(fact, dict):
                continue
            if _fact_rejected(fact) or fact.get("stale"):
                continue
            value = fact.get("value")
            text = "" if value is None else str(value).strip()
            if text:
                out[str(key)] = text
                break
    return out


def _review_merge_candidate(
    source_name: str,
    target_name: str,
    entity_type: str,
    *,
    instance_id: str,
    actor: str,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Second-turn confirmation for a similarity-based merge candidate.

    Name similarity is necessary to find a candidate and never sufficient to
    queue one: the model is asked whether the two names denote the same entity.
    A withheld candidate is audited with the verdict and reason so the queue
    stays a list of reviewed proposals, and the model being unavailable or
    uncertain never turns into a merge proposal.
    """
    if not MERGE_REVIEW:
        return {
            "verdict": "merge",
            "rationale": "merge review disabled (KB_MERGE_REVIEW=off)",
            "checked": False,
            "model": None,
        }
    if not merge_review.available(instance_id, db):
        return {
            "verdict": merge_review.UNREVIEWED,
            "rationale": "review model unavailable",
            "checked": False,
            "model": None,
        }
    try:
        return merge_review.review(
            source_name,
            target_name,
            entity_type,
            instance_id=instance_id,
            actor=actor,
        )
    except Exception as exc:  # review must never break indexing
        log.warning("merge review failed for %r -> %r: %s", source_name, target_name, exc)
        return {
            "verdict": merge_review.UNREVIEWED,
            "rationale": f"review failed: {exc}",
            "checked": False,
            "model": None,
        }


def _merge_proposal_fields(
    source_name: str,
    target_name: str,
    entity_type: str,
    similarity: float,
    review: Dict[str, Any],
) -> Dict[str, str]:
    """Summary and justification for a merge suggestion that passed review."""
    rationale = str(review.get("rationale") or "").strip()
    if review.get("checked"):
        summary = (
            f"Similarity {similarity:.2f} is in the ambiguous band; a second model "
            f"review confirmed the two names refer to the same "
            f"{entity_type or 'entity'}. Confirm or reject the merge."
        )
        justification = rationale or "Model review confirmed the candidate match."
    else:
        summary = (
            f"Similarity {similarity:.2f} is in the ambiguous band and merge review "
            f"is off. Confirm or reject the merge by hand."
        )
        justification = rationale or "Merge review disabled; candidate match from similarity."
    return {"summary": summary, "justification": justification}


def _record_alias(entity: KBEntity, alias: str) -> None:
    """Remember an alternate name when two records merge on an identity key."""
    text = (alias or "").strip()
    if not text or _normalise(text) == _normalise(entity.name):
        return
    prov = dict(entity.provenance or {})
    aliases = list(prov.get("aliases") or [])
    if not any(_normalise(existing) == _normalise(text) for existing in aliases):
        aliases.append(text)
    prov["aliases"] = aliases
    entity.provenance = prov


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


def _materialize_ontology_terms(
    db: Session,
    instance_id: str,
    version: int,
    document: Optional[Dict[str, Any]],
) -> None:
    if instance_id and version:
        ontology_terms_lib.materialize_ontology_terms(db, instance_id, version, document)


def _type_properties(document: Dict[str, Any], entity_type: str) -> Dict[str, Dict[str, Any]]:
    """Every property valid for ``entity_type``, including inherited ones.

    A property declared on a superclass (``populationFigure`` on
    :GeographicEntity, ``orgRef`` on :Organisation) applies to every subclass.
    Reading only the type's own list silently rejected those facts at index time
    and recorded them as unmapped property signals.
    """
    types = _ontology_types(document)
    t = types.get(entity_type)
    if not t:
        return {}
    props = {p["name"]: p for p in t.get("properties", [])}
    parent = t.get("parent")
    seen = {entity_type}
    guard = 0
    while parent and parent in types and parent not in seen and guard < 20:
        seen.add(parent)
        ancestor = types[parent]
        for p in ancestor.get("properties", []):
            props.setdefault(p["name"], p)
        parent = ancestor.get("parent")
        guard += 1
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
    ontology_ttl: Optional[str] = None,
    generate_templates: Optional[bool] = None,
    actor: str = ACTOR_DEFAULT,
) -> None:
    """Create version 1 of a freshly provisioned instance's ontology.

    Three ways to start, and each is an explicit choice:

    * a named ``preset``: ``core`` (default) — the general starter in
      ``docs/ontology/core-knowledge-ontology.ttl``; ``unhcr`` — the 80+ class
      UNHCR Knowledge Ontology with its six authored card templates;
    * ``preset="empty"`` — a deliberately blank knowledge base: no entity
      types and no card templates. It extracts nothing until an ontology is
      uploaded or built in the editor, which is the point of choosing it;
    * ``ontology_ttl`` — a curator's own Turtle ontology, validated by
      ``ontology.validate_ttl`` before it is accepted. A file with errors is
      refused rather than imported partially. Card templates are NOT generated
      for it by default: ``generate_templates=True`` opts in explicitly, because
      an uploaded ontology's types are the curator's own and generic templates
      may not be what they want.

    Card templates follow the ontology: the authored six come with ``unhcr``,
    ``core`` generates one per card-worthy type, and an uploaded ontology gets
    default templates for its concrete types. A type with no template is a card
    the suggestion engine can never propose.

    If the preset artefacts are absent from the image (a stripped build), the
    fallback stays honest: an empty ontology, recorded as such.
    """
    if latest_ontology(db, instance.id) is not None:
        return

    if ontology_ttl is not None:
        report = ontology_lib.validate_ttl(ontology_ttl)
        if not report["valid"]:
            raise ValueError(
                "The uploaded ontology is not valid: " + "; ".join(report["errors"][:5])
            )
        chosen = ontology_lib.PRESET_CUSTOM
        document: Dict[str, Any] = {
            **(report["document"] or {}),
            "preset": chosen,
        }
        stats = document.get("stats") or {}
        template_types = (
            ontology_lib.card_types_for_document(document) if generate_templates else []
        )
        summary = (
            f"Custom ontology “{document.get('name')}” uploaded with the instance "
            f"({stats.get('entity_types', 0)} entity types, "
            f"{stats.get('relationships', 0)} relationships)."
        )
        if template_types:
            summary += f" {len(template_types)} default card template(s) requested."
        else:
            summary += (
                " No card templates generated — create them in Card templates when ready."
            )
        loaded = {
            "templates": [],
            "card_types": template_types,
        }
    else:
        chosen = ontology_lib.normalise_preset(preset)
        document = {}
        summary = ""
        try:
            loaded = ontology_lib.load_preset(chosen)
            document = {**loaded["ontology"], "preset": chosen}
            if chosen == ontology_lib.PRESET_EMPTY:
                summary = (
                    "Blank knowledge base: no ontology or card templates yet. "
                    "Upload a Turtle ontology or add types in the Ontology panel."
                )
            else:
                summary = (
                    f"{document.get('name') or chosen} preset ({chosen}) seeded with the instance "
                    f"({document.get('source') or 'authored'})."
                )
        except Exception as exc:  # missing/unparseable artefacts
            log.warning("Ontology preset %r unavailable, starting empty: %s", chosen, exc)
            document = {
                "entity_types": [],
                "relationships": [],
                "global_properties": [],
                "preset": chosen,
            }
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
    _materialize_ontology_terms(db, instance.id, 1, document)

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
        .filter(
            KBRelationship.instance_id == instance_id,
            KBRelationship.status != "rejected",
        )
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
        if preset not in ontology_lib.PRESETS:
            raise ValueError(
                "This instance uses an uploaded ontology; choose a preset (core or unhcr) "
                "to replace it."
            )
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
    _materialize_ontology_terms(db, instance.id, version, document)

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
    if declared == ontology_lib.PRESET_CUSTOM:
        return ontology_lib.PRESET_CUSTOM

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
    db.flush()
    _materialize_ontology_terms(db, instance.id, version, document)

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


def export_ontology_ttl(
    db: Session, instance: KBInstance
) -> Dict[str, Any]:
    """The instance's current ontology as a downloadable Turtle (.ttl) file.

    Serialised from the published version's document, so what is exported is
    what the system actually uses — not the draft in an editor. The result is
    re-importable: it round-trips through the same validator the upload uses.
    """
    row = latest_ontology(db, instance.id)
    document = (row.document if row else {}) or {}
    version = row.version if row else 0
    content = ontology_lib.to_turtle(
        document,
        header_comment=(
            f"Metamorph ontology export — {instance.name}\n"
            f"Ontology version {version} · exported {now().isoformat(timespec='seconds')}\n"
            "Turtle (.ttl); re-importable into Metamorph."
        ),
    )
    return {
        "content": content,
        "filename": f"{instance.slug}-ontology-v{version}.ttl",
        "version": version,
    }


def import_ontology_ttl(
    db: Session,
    instance: KBInstance,
    ttl_text: str,
    *,
    filename: Optional[str] = None,
    change_summary: Optional[str] = None,
    generate_templates: bool = False,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Validate an uploaded Turtle ontology and publish it as a new version.

    The same validation the creation flow uses (`ontology.validate_ttl`): a
    file with errors is refused rather than imported partially. Card templates
    are not generated unless ``generate_templates`` is true: a type with no
    template is a card the suggestion engine never proposes, but turning an
    uploaded vocabulary into up to two dozen generic templates is a decision
    the curator makes explicitly (at creation, here, or from Card templates).
    """
    report = ontology_lib.validate_ttl(ttl_text, filename=filename)
    if not report["valid"]:
        raise ValueError(
            "The uploaded ontology is not valid: " + "; ".join(report["errors"][:5])
        )
    document = {**(report["document"] or {}), "preset": ontology_lib.PRESET_CUSTOM}
    stats = document.get("stats") or {}
    summary = change_summary or (
        f"Custom ontology “{document.get('name')}” imported"
        + (f" from {filename}" if filename else "")
        + f" ({stats.get('entity_types', 0)} entity types, "
        f"{stats.get('relationships', 0)} relationships)."
    )
    saved = save_ontology(
        db, instance, document, change_summary=summary, actor=actor
    )

    created = 0
    if generate_templates:
        for entity_type in ontology_lib.card_types_for_document(document):
            existing = (
                db.query(KBCardTemplate)
                .filter(
                    KBCardTemplate.instance_id == instance.id,
                    KBCardTemplate.entity_type == entity_type,
                )
                .first()
            )
            if existing:
                continue
            try:
                ensure_default_template(db, instance, entity_type, actor=actor)
                created += 1
            except Exception as exc:  # one bad type must not abort the import
                log.warning("No card template for %s: %s", entity_type, exc)
    db.commit()
    return {
        "preset": ontology_lib.PRESET_CUSTOM,
        "ontology_version": saved["version"],
        "templates": created,
        "template_types": ontology_lib.card_types_for_document(document),
    }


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
        .filter(
            KBRelationship.instance_id == instance_id,
            KBRelationship.status != "rejected",
        )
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


def _template_file_slug(value: Optional[str], fallback: str = "template") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return slug[:80] or fallback


def export_template_definition(
    db: Session,
    instance: KBInstance,
    template_id: Optional[str] = None,
) -> Dict[str, Any]:
    """A card template, or all of an instance's templates, as YAML (.yaml).

    YAML rather than JSON because a definition is mostly prose (section
    instructions, curation notes) and the authored knowledge-card definition is
    already YAML. The exported file is importable into another knowledge base
    through ``import_template_definition``.
    """
    instance_slug = _template_file_slug(instance.slug or instance.id, "kb")
    exported_at = now().isoformat(timespec="seconds")
    if template_id:
        row = db.get(KBCardTemplate, template_id)
        if row is None or row.instance_id != instance.id:
            raise KeyError("Template not found")
        header = (
            "Metamorph knowledge card definition (YAML)\n"
            f"Source: {instance.name} · {row.card_code} · template v{row.version}\n"
            f"Exported: {exported_at}\n"
            "Importable as a card template on another knowledge base."
        )
        content = template_io.export_template(row.as_dict(), header=header)
        filename = (
            f"{instance_slug}-{_template_file_slug(row.card_code, 'card')}-template.yaml"
        )
        return {"content": content, "filename": filename, "count": 1}

    rows = (
        db.query(KBCardTemplate)
        .filter(KBCardTemplate.instance_id == instance.id)
        .order_by(KBCardTemplate.card_code)
        .all()
    )
    header = (
        "Metamorph knowledge card definitions (YAML)\n"
        f"Source: {instance.name} · {len(rows)} template(s)\n"
        f"Exported: {exported_at}"
    )
    content = template_io.export_templates_bundle(
        [row.as_dict() for row in rows], header=header
    )
    return {
        "content": content,
        "filename": f"{instance_slug}-card-templates.yaml",
        "count": len(rows),
    }


def import_template_definition(
    db: Session,
    instance: KBInstance,
    yaml_text: str,
    *,
    filename: Optional[str] = None,
    dry_run: bool = False,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Validate and (unless ``dry_run``) create card templates from YAML.

    All-or-nothing: every definition is parsed and checked against the target
    instance's ontology and compliance rules before any row is written, so a
    file whose second template is invalid does not leave the first one behind.
    ``dry_run=True`` returns the same report without creating anything — what
    the UI uses to preview an import before the curator confirms.
    """
    try:
        raw_templates = template_io.parse_template_definition(yaml_text)
    except template_io.TemplateDefinitionError as exc:
        if dry_run:
            return {
                "valid": False,
                "errors": exc.errors,
                "warnings": [],
                "templates": [],
                "created": [],
                "created_count": 0,
                "filename": filename,
            }
        raise ValueError("; ".join(exc.errors))

    ontology = ontology_document(db, instance.id)
    existing_codes = {
        row.card_code
        for row in db.query(KBCardTemplate)
        .filter(KBCardTemplate.instance_id == instance.id)
        .all()
    }

    previews: List[Dict[str, Any]] = []
    all_errors: List[str] = []
    all_warnings: List[str] = []
    seen_codes: Dict[str, int] = {}

    for index, raw in enumerate(raw_templates):
        template = {
            **raw,
            "card_code": raw.get("card_code")
            or f"T-{uuid.uuid4().hex[:4].upper()}",
        }
        compliance_report = validate_template(db, instance, template)
        eligibility_errors, eligibility_warnings = template_io.validate_eligibility(
            template, ontology
        )
        errors = list(compliance_report["errors"]) + list(eligibility_errors)
        warnings = list(compliance_report["warnings"]) + list(eligibility_warnings)
        code = template["card_code"]
        if code in existing_codes:
            warnings.append(
                {
                    "code": "duplicate-card-code",
                    "message": (
                        f"Card code “{code}” already exists in this knowledge base; "
                        "the import creates a separate template with the same code."
                    ),
                    "section": "",
                }
            )
        if code in seen_codes:
            warnings.append(
                {
                    "code": "duplicate-card-code",
                    "message": f"Card code “{code}” is also used by template {seen_codes[code] + 1} in this file.",
                    "section": "",
                }
            )
        else:
            seen_codes[code] = index
        label = template.get("name") or f"template {index + 1}"
        previews.append(
            {
                "index": index,
                "name": template.get("name") or "",
                "entity_type": template.get("entity_type") or "",
                "card_code": code,
                "description": template.get("description") or "",
                "sections": len(template.get("sections") or []),
                "eligibility": template.get("eligibility") or {},
                "template": template,
                "compliance": {
                    "valid": not errors,
                    "errors": errors,
                    "warnings": warnings,
                },
            }
        )
        all_errors.extend(f"{label}: {item['message']}" for item in errors)
        all_warnings.extend(f"{label}: {item['message']}" for item in warnings)

    valid = bool(previews) and not all_errors
    result: Dict[str, Any] = {
        "valid": valid,
        "errors": all_errors,
        "warnings": all_warnings,
        "templates": previews,
        "created": [],
        "created_count": 0,
        "filename": filename,
    }
    if dry_run:
        return result
    if not valid:
        raise ValueError("; ".join(all_errors[:10]))

    created: List[Dict[str, Any]] = []
    for preview in previews:
        template = preview["template"]
        row = KBCardTemplate(
            instance_id=instance.id,
            entity_type=template["entity_type"],
            card_code=template["card_code"],
            name=template["name"],
            description=template.get("description") or "",
            sections=template.get("sections") or [],
            eligibility=_normalise_eligibility(template.get("eligibility")),
            ontology_version=instance.ontology_version,
            version=1,
            updated_by=actor,
            is_default=False,
        )
        db.add(row)
        db.flush()
        _audit(
            db,
            instance.id,
            "template_imported",
            actor=actor,
            target_type="template",
            target_id=row.id,
            detail={
                "card_code": row.card_code,
                "entity_type": row.entity_type,
                "name": row.name,
                "filename": filename,
            },
        )
        created.append(row.as_dict())
    db.commit()
    result["created"] = created
    result["created_count"] = len(created)
    return result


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
    """Create one default template for each card-worthy type that lacks one.

    Uses ``ontology.card_types_for_document`` — the concrete types with facts,
    up to 24 — rather than every declared class: abstract grouping classes
    (Agent, Place) carry no facts of their own, and a template about one would
    only ever produce an empty card.
    """
    document = ontology_document(db, instance.id)
    created = []
    for entity_type in ontology_lib.card_types_for_document(document):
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
        try:
            created.append(ensure_default_template(db, instance, entity_type, actor=actor).as_dict())
        except Exception as exc:  # one bad type must not abort the batch
            log.warning("No card template for %s: %s", entity_type, exc)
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


SITE_REGISTRY_FORMAT = "metamorph.site-registry/v1"


def export_site_registry(db: Session, instance_id: str) -> Dict[str, Any]:
    """A portable definition of the website registry for one knowledge base.

    Only website references are exported — upload references point at stored
    files that are not part of the registry file. Cloudflare client secrets are
    never included: the file is meant to be shared, and a credential stays in
    the knowledge base where it was entered. A site behind Cloudflare Access
    therefore needs its secret re-entered after import; its client id and token
    URL are carried so only the secret is missing.
    """
    rows = (
        db.query(KBReferenceSite)
        .filter(KBReferenceSite.instance_id == instance_id)
        .order_by(KBReferenceSite.created_at.asc())
        .all()
    )
    sites = []
    for row in rows:
        if reference_kind(row.url) != "site":
            continue
        sites.append(
            {
                "name": row.name,
                "url": row.url,
                "discovery_mode": row.discovery_mode,
                "schedule": row.schedule,
                "scope": row.scope or {},
                "crawl_profile": row.crawl_profile or "polite",
                "cf_access_client_id": row.cf_access_client_id,
                "cf_token_url": row.cf_token_url,
            }
        )
    return {
        "format": SITE_REGISTRY_FORMAT,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "sites": sites,
    }


def _registry_site_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise one registry entry into an add_site/update_site payload."""
    url = str(item.get("url") or "").strip()
    mode = str(item.get("discovery_mode") or "one_shot").strip() or "one_shot"
    if mode not in SITE_MODES:
        raise ValueError(f"discovery mode must be one of {sorted(SITE_MODES)}")
    scope = item.get("scope")
    if scope is not None and not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    payload: Dict[str, Any] = {
        "url": url,
        "discovery_mode": mode,
        "schedule": (str(item.get("schedule") or "").strip() or None) if mode == "recurring" else None,
        "scope": scope or {},
        "crawl_profile": fetch_policy.normalise(item.get("crawl_profile")),
        "cf_access_client_id": (str(item.get("cf_access_client_id") or "").strip() or None),
        "cf_token_url": (str(item.get("cf_token_url") or "").strip() or None),
    }
    if item.get("name") is not None:
        payload["name"] = str(item.get("name") or "").strip()[:200] or url
    secret = str(item.get("cf_access_client_secret") or "").strip()
    if secret:
        payload["cf_access_client_secret"] = secret
    return payload


def import_site_registry(
    db: Session,
    instance: KBInstance,
    definition: Any,
    *,
    update_existing: bool = False,
    dry_run: bool = False,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Bulk-import website references from a registry file.

    The file is the ``metamorph.site-registry/v1`` export format (or a plain
    object with a ``sites`` list, or the list itself). Each entry is added as a
    new reference; a URL already declared is skipped unless ``update_existing``,
    in which case its settings are updated in place. Entries are validated one
    by one so one bad URL does not discard the rest of the batch — every error
    carries its index and URL. ``dry_run`` reports what would happen without
    writing anything.
    """
    if isinstance(definition, list):
        raw_sites = definition
    elif isinstance(definition, dict):
        raw_sites = definition.get("sites")
    else:
        raise ValueError("site registry file must be a JSON/YAML object or list")
    if not isinstance(raw_sites, list) or not raw_sites:
        raise ValueError("site registry file has no sites list")

    existing = (
        db.query(KBReferenceSite)
        .filter(KBReferenceSite.instance_id == instance.id)
        .all()
    )
    by_url = {row.url: row for row in existing}
    created: List[Dict[str, Any]] = []
    updated: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    for index, item in enumerate(raw_sites):
        if not isinstance(item, dict):
            errors.append({"index": index, "url": None, "error": "entry must be an object"})
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            errors.append({"index": index, "url": None, "error": "missing url"})
            continue
        if reference_kind(url) != "site":
            errors.append(
                {
                    "index": index,
                    "url": url,
                    "error": "upload references are not part of the website registry",
                }
            )
            continue
        if not (url.startswith("http://") or url.startswith("https://")):
            errors.append(
                {
                    "index": index,
                    "url": url,
                    "error": "a website URL must start with http:// or https://",
                }
            )
            continue
        try:
            payload = _registry_site_payload(item)
        except ValueError as exc:
            errors.append({"index": index, "url": url, "error": str(exc)})
            continue

        row = by_url.get(url)
        if row is not None:
            if not update_existing:
                skipped.append({"url": url, "reason": "already declared"})
                continue
            # Only the fields the entry actually names are applied, so a sparse
            # file cannot blank settings of an existing reference.
            patch_payload = {
                key: value
                for key, value in payload.items()
                if key in item
                and key not in {"url", "cf_access_client_id", "cf_token_url"}
            }
            for key in ("cf_access_client_id", "cf_token_url"):
                if key in item:
                    patch_payload[key] = payload[key]
            if patch_payload.get("discovery_mode") == "one_shot":
                patch_payload["schedule"] = None
            if dry_run:
                updated.append({"url": url, "action": "would update"})
                continue
            try:
                updated.append(update_site(db, instance, row.id, patch_payload, actor=actor))
            except ValueError as exc:
                errors.append({"index": index, "url": url, "error": str(exc)})
            continue

        if dry_run:
            created.append({"url": url, "name": payload.get("name") or url, "action": "would create"})
            continue
        try:
            site = add_site(db, instance, payload, actor=actor)
        except ValueError as exc:
            errors.append({"index": index, "url": url, "error": str(exc)})
            continue
        created.append(site)
        by_url[url] = db.get(KBReferenceSite, site["id"])

    result = {
        "format": SITE_REGISTRY_FORMAT,
        "dry_run": bool(dry_run),
        "created": len(created),
        "updated": len(updated),
        "skipped": len(skipped),
        "failed": len(errors),
        "sites": created,
        "updated_sites": updated,
        "skipped_sites": skipped,
        "errors": errors,
    }
    if not dry_run and (created or updated):
        _audit(
            db,
            instance.id,
            "reference_sites_imported",
            actor=actor,
            target_type="site_registry",
            target_id=instance.id,
            detail={
                "created": len(created),
                "updated": len(updated),
                "skipped": len(skipped),
                "failed": len(errors),
                "urls": [site.get("url") for site in created[:50]],
            },
        )
        db.commit()
    return result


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


class _DbLlmCache:
    """Chunk-level model result cache backed by ``kb_llm_cache``.

    The prompt is hashed by the extractor; this adapter reads/writes the row in
    the instance database. Any failure degrades to a cache miss: caching is an
    optimisation, never a reason an extraction fails.
    """

    def __init__(self, db: Session, instance_id: str) -> None:
        self.db = db
        self.instance_id = instance_id
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        from app.models.sql.kb import KBLlmCache

        try:
            row = self.db.get(KBLlmCache, key)
        except Exception:
            raise
        if row is None or row.instance_id != self.instance_id:
            self.misses += 1
            return None
        self.hits += 1
        return row.response if isinstance(row.response, dict) else None

    def set(self, key: str, payload: Dict[str, Any], *, model: Optional[str] = None) -> None:
        from app.models.sql.kb import KBLlmCache

        existing = self.db.get(KBLlmCache, key)
        if existing is not None:
            return
        # A cache write must never break the extraction transaction: the insert
        # runs inside its own savepoint, so a failure rolls back only the cache
        # row and never the document/ingestion writes sharing the session.
        savepoint = self.db.begin_nested()
        try:
            self.db.add(
                KBLlmCache(
                    id=key,
                    instance_id=self.instance_id,
                    model=(model or "")[:120] or None,
                    response=payload,
                )
            )
            self.db.flush()
            savepoint.commit()
        except Exception:
            try:
                savepoint.rollback()
            except Exception:
                pass
            raise


def process_document(
    db: Session,
    instance: KBInstance,
    document_id: str,
    *,
    action: str = "ingest",
    params: Optional[Dict[str, Any]] = None,
    save_params: bool = False,
    reindex: bool = True,
    actor: str = ACTOR_DEFAULT,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Re-ingest or re-extract one document, reporting each stage and the advice.

    This is the single-document counterpart of ``run_pipeline``: the work is
    long (chunking, embedding, extraction, graph indexing) so it runs as a job
    and reports ``on_progress(stage, done, total)`` on a 0–100 scale across all
    stages, never resetting the bar. At the end it returns the extraction
    summary plus the curated advice produced by ``ingestion_advice``.

    ``action`` is ``ingest`` (chunk + embed + extract + index) or ``extract``
    (re-read the existing text + index). Both force a fresh extraction and
    graph registration so a curator pressing the button always sees the state
    that results from it, even when the content hash did not change.
    """
    if action not in {"ingest", "extract"}:
        raise ValueError(f"Unsupported document action {action!r}")
    doc = db.get(KBRegistryDocument, document_id)
    if doc is None or doc.instance_id != instance.id:
        raise KeyError("Document not found")

    phases = (
        [("ingest", 45), ("extract", 35), ("index", 15), ("advice", 5)]
        if action == "ingest"
        else [("extract", 55), ("index", 40), ("advice", 5)]
    )
    starts: Dict[str, Tuple[int, int]] = {}
    cursor = 0
    for key, weight in phases:
        starts[key] = (cursor, weight)
        cursor += weight

    last_percent = [-1]
    last_stage = [""]

    def reporter(key: str) -> Callable[[str, int, int], None]:
        def report(stage: str, done: int, total: int) -> None:
            if on_progress is None:
                return
            start, weight = starts[key]
            ratio = (float(done) / float(total)) if total else 1.0
            ratio = max(0.0, min(1.0, ratio))
            percent = int(round(start + weight * ratio))
            # A sub-stage that reports its own 0 (validation, storing) must not
            # pull the bar backwards after a later sub-stage already finished.
            percent = max(last_percent[0], min(100, percent))
            # Persist at most one update per integer percent: a large document
            # embeds thousands of chunks, and one DB write per chunk to report
            # every 1/8000th of the bar is pure overhead. A stage boundary
            # (start or end of a step) is always shown even when the rounded
            # percentage did not move.
            boundary = stage != last_stage[0] and (not total or done in (0, total))
            if percent == last_percent[0] and not boundary:
                return
            last_percent[0] = percent
            last_stage[0] = stage
            on_progress(stage, percent, 100)

        return report

    cleaned: Optional[Dict[str, Any]] = None
    if params is not None:
        cleaned = extraction_lib.normalise_document_params(params)
        if save_params:
            doc.extraction_params = cleaned
            _audit(
                db,
                instance.id,
                "document_extraction_params_updated",
                actor=actor,
                target_type="document",
                target_id=doc.id,
                detail={"overrides": cleaned},
            )
            db.flush()
    active = cleaned if params is not None else None

    ingestion: Optional[Dict[str, Any]] = None
    if action == "ingest":
        if doc.status not in {"validated", "ingested", "stale"}:
            raise ValueError(
                f"Document {doc.id} is {doc.status}; only validated/ingested documents can be re-ingested"
            )
        reporter("ingest")("starting document re-ingestion", 0, 1)
        ingestion = ingest_document(
            db,
            instance,
            doc,
            actor=actor,
            force=True,
            extract=False,
            on_progress=reporter("ingest"),
        )

    reporter("extract")("extracting facts", 0, 1)
    extract_document_record(
        db,
        instance,
        doc,
        actor=actor,
        force=True,
        commit=True,
        params=active,
        on_progress=reporter("extract"),
    )

    indexing: Optional[Dict[str, Any]] = None
    if reindex and doc.status == "ingested":
        indexing = index_document(
            db,
            instance,
            doc,
            actor=actor,
            force=True,
            on_progress=reporter("index"),
        )
    else:
        db.commit()

    reporter("advice")("preparing ingestion recommendations", 0, 1)
    detail = document_extraction_detail(doc, doc.crawl_metadata or {})
    from app.services.kb import ingestion_advice

    advice = ingestion_advice.build_document_advice(
        doc,
        detail,
        param_specs=extraction_lib.param_specs(),
        ontology=ontology_document(db, instance.id),
    )
    reporter("advice")("finished", 1, 1)

    ingestion_summary: Optional[Dict[str, Any]] = None
    if ingestion is not None:
        ingestion_summary = {
            key: ingestion.get(key)
            for key in ("document_id", "status", "chunks", "embedded", "skipped", "reason", "error")
            if key in ingestion
        }

    return {
        "document_id": doc.id,
        "action": action,
        "ingestion": ingestion_summary,
        "extraction": {
            "state": detail.get("state"),
            "version": detail.get("version"),
            "method": detail.get("method"),
            "stats": detail.get("stats") or {},
            "coverage": detail.get("coverage") or {},
            "indexed": detail.get("indexed"),
            "degraded": detail.get("degraded"),
            "error": detail.get("error"),
        },
        "indexing": indexing,
        "advice": advice,
        "extraction_params": doc.extraction_params or {},
        "effective_params": detail.get("effective_params") or {},
    }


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

    extraction_detail = document_extraction_detail(row, meta)
    param_specs = extraction_lib.param_specs()
    from app.services.kb import ingestion_advice

    advice = ingestion_advice.build_document_advice(
        row,
        extraction_detail,
        param_specs=param_specs,
        ontology=latest_ontology(db, instance_id).document if latest_ontology(db, instance_id) else None,
    )
    return {
        "document": row.as_dict(include_content=True),
        "original": document_original_link(instance_id, row),
        "extraction": extraction_detail,
        "extraction_param_specs": param_specs,
        "advice": advice,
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


def document_extraction_detail(row: KBRegistryDocument, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Everything the last extraction recorded for one document.

    This is the record a curator reads to judge extraction efficiency: what was
    tried (effective parameters and overrides), how much of the document was
    read (coverage and per-chunk yields), what was kept (triples, properties,
    entities), what was refused and why (rejected, unmapped), what reached the
    graph (graph_registration), and how the last runs compared (history).
    """
    meta = meta if meta is not None else (row.crawl_metadata or {})
    record = meta.get("extraction") or {}
    rejected: List[Dict[str, Any]] = []
    for item in record.get("rejected") or []:
        if not isinstance(item, dict):
            rejected.append({"reason": str(item), "restorable": False})
            continue
        entry = dict(item)
        kind = str(entry.get("kind") or "").strip().lower()
        has_candidate = isinstance(entry.get("candidate"), dict)
        # An entity rejection can be restored from its name and type alone;
        # a triple or property needs the stored candidate payload.
        entry["restorable"] = has_candidate or (
            kind == "entity" and bool(entry.get("name")) and bool(entry.get("entity_type"))
        )
        rejected.append(entry)
    return {
        "state": row.extraction_state,
        "version": row.extraction_version,
        "error": row.extraction_error,
        "indexed": bool(meta.get("indexed")),
        "method": record.get("method"),
        "degraded": record.get("degraded"),
        "language": record.get("language"),
        "language_supported": record.get("language_supported", True),
        "stats": record.get("stats") or {},
        "coverage": record.get("coverage") or {},
        "overrides": row.extraction_params or {},
        "effective_params": record.get("params") or extraction_lib.resolve_params(
            row.extraction_params or {}
        ),
        "triples": meta.get("triples") or record.get("triples") or [],
        "properties": meta.get("properties") or record.get("properties") or [],
        "entities": meta.get("entities") or record.get("entities") or [],
        "rejected": rejected,
        "unmapped": record.get("unmapped") or [],
        "history": meta.get("extraction_history") or [],
        "graph_registration": meta.get("graph_registration") or None,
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
    params: Optional[Dict[str, Any]] = None,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Run extraction over one document and store the facts it produced.

    This is the step the pipeline was missing: ``index_document`` has always
    read ``crawl_metadata["triples"]``, but nothing wrote that key for a real
    document. Extraction is idempotent (re-running replaces the derived facts)
    and versioned (``extraction_version`` increments), so an ontology change can
    be re-applied to the whole registry without ambiguity about what ran last.

    ``force`` re-extracts a document that is already marked extracted; the
    normal path skips it. ``params`` are per-document extraction overrides for
    this run (defaults to the document's stored ``extraction_params``). A
    failure is recorded on the document and re-raised so the caller can report
    it without losing the audit trail.
    """
    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

    try:
        active_params = extraction_lib.normalise_document_params(
            params if params is not None else (doc.extraction_params or {})
        )
    except ValueError as exc:
        log.warning("Ignoring invalid extraction_params on %s: %s", doc.id, exc)
        active_params = {}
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
    report("extracting facts", 0, 1)
    llm_cache = None
    try:
        if runtime_settings.get_bool("KB_LLM_CHUNK_CACHE", True):
            llm_cache = _DbLlmCache(db, instance.id)
    except Exception:
        llm_cache = None
    try:
        document = ontology_document(db, instance.id)
        # Measured per-chunk model latency for this instance, so the auto time
        # budget follows the model actually in service instead of a constant
        # guessed when the setting was written.
        seconds_per_chunk = None
        try:
            from app.services.kb import usage as usage_lib

            seconds_per_chunk = usage_lib.extraction_seconds_per_chunk(db, instance.id)
        except Exception:
            seconds_per_chunk = None
        result = extraction_lib.extract_document(
            text,
            document,
            document_title=title,
            ontology_version=instance.ontology_version,
            params=active_params,
            on_progress=on_progress,
            llm_cache=llm_cache,
            instance_id=instance.id,
            actor=actor,
            seconds_per_chunk=seconds_per_chunk,
        )
        _apply_restored_rejections_to_result(result, doc.crawl_metadata or {})
    except Exception as exc:
        doc.extraction_state = "failed"
        doc.extraction_error = f"{type(exc).__name__}: {exc}"[:500]
        failed_history = list((doc.crawl_metadata or {}).get("extraction_history") or [])
        failed_history.append(
            {
                "version": doc.extraction_version,
                "at": iso(now()),
                "actor": actor,
                "status": "failed",
                "error": doc.extraction_error,
                "overrides": active_params,
            }
        )
        doc.crawl_metadata = {
            **(doc.crawl_metadata or {}),
            "indexed": False,
            "extraction_error": doc.extraction_error,
            "extraction_history": failed_history[-20:],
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
    new_version = (doc.extraction_version or 0) + 1
    coverage = dict(payload.get("coverage") or {})
    history_entry = {
        "version": new_version,
        "at": iso(now()),
        "actor": actor,
        "status": "extracted",
        "method": payload.get("method"),
        "stats": payload.get("stats") or {},
        # The per-chunk detail stays on the current `extraction` record; the
        # history carries the summary so runs can be compared cheaply.
        "coverage": {key: value for key, value in coverage.items() if key != "chunk_records"},
        "degraded": payload.get("degraded"),
        "overrides": active_params,
        "effective_params": payload.get("params") or {},
    }
    previous_meta = doc.crawl_metadata or {}
    # Durable evidence that this document's rows are in the graph. Extraction
    # clears the registration record so the next index is treated as a rebuild,
    # but if that were the only marker a document indexed before `graph_indexed`
    # existed would lose it here and the rebuild would stack a second
    # contribution instead of retiring the first. Preserve the fact, not the
    # record.
    previously_indexed = bool(
        previous_meta.get("graph_indexed") or previous_meta.get("graph_registration")
    )
    previous_history = list(previous_meta.get("extraction_history") or [])
    doc.crawl_metadata = {
        **previous_meta,
        "triples": payload["triples"],
        "properties": payload["properties"],
        "entities": payload["entities"],
        "extraction": payload,
        "extraction_history": (previous_history + [history_entry])[-20:],
        # Facts changed: the next index run must rebuild this document's graph
        # registration instead of trusting an earlier run's marker.
        "indexed": False,
        "graph_registration": None,
        "graph_indexed": previously_indexed,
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
    # A degraded run is not a failed one: the facts it found are recorded and
    # complete for the chunks it read. The limitation lives in the extraction
    # record's ``degraded`` field; writing it into ``extraction_error`` made a
    # budget stop ("read 40 of 120 chunk(s)") surface as "Extraction failed" in
    # the advice panel and in the observe defect list.
    doc.extraction_error = None
    doc.extraction_version = new_version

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
            "overrides": active_params,
        },
    )
    report("storing extraction record", 1, 1)
    if commit:
        db.commit()
    return {
        "document_id": doc.id,
        "extraction": payload,
        "version": doc.extraction_version,
        "extraction_params": active_params,
    }


def set_document_extraction_params(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    params: Optional[Dict[str, Any]],
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Store (or clear) the per-document extraction overrides. Does not run extraction."""
    cleaned = extraction_lib.normalise_document_params(params or {})
    doc.extraction_params = cleaned
    _audit(
        db,
        instance.id,
        "document_extraction_params_updated",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"overrides": cleaned},
    )
    db.commit()
    return {
        "document_id": doc.id,
        "extraction_params": cleaned,
        "effective_params": extraction_lib.resolve_params(cleaned),
    }


def reextract_document(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    *,
    actor: str = ACTOR_DEFAULT,
    params: Optional[Dict[str, Any]] = None,
    save_params: bool = False,
    reindex: bool = True,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Re-extract one document (optionally saving new parameters) and re-index it.

    The curator's loop is: run with defaults, read the recorded facts, tune the
    parameters if needed, re-run. Saving the parameters, extracting and writing
    the new facts to the graph in one call is what makes that one action.
    """
    cleaned: Optional[Dict[str, Any]] = None
    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

    if params is not None:
        cleaned = extraction_lib.normalise_document_params(params)
        if save_params:
            doc.extraction_params = cleaned
    active = cleaned if cleaned is not None else None
    extraction = extract_document_record(
        db,
        instance,
        doc,
        actor=actor,
        force=True,
        commit=False,
        params=active,
        on_progress=on_progress,
    )
    if save_params and cleaned is not None:
        _audit(
            db,
            instance.id,
            "document_extraction_params_updated",
            actor=actor,
            target_type="document",
            target_id=doc.id,
            detail={"overrides": cleaned},
        )
    indexing: Optional[Dict[str, Any]] = None
    if reindex and doc.status == "ingested":
        indexing = index_document(
            db, instance, doc, actor=actor, force=True, on_progress=on_progress
        )
    else:
        db.commit()
    report("extraction complete", 1, 1)
    return {
        "document_id": doc.id,
        "extraction": extraction.get("extraction"),
        "version": extraction.get("version"),
        "indexing": indexing,
        "extraction_params": doc.extraction_params or {},
        "effective_params": extraction_lib.resolve_params(doc.extraction_params or {}),
    }


def restore_rejected_candidates(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    indices: Sequence[int],
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Restore several rejected candidates, in one call.

    Positions are validated against the current list before any restore and
    applied from the highest index down, so earlier positions remain valid as
    items are removed.
    """
    current = list(((doc.crawl_metadata or {}).get("extraction") or {}).get("rejected") or [])
    ordered: List[int] = []
    for raw in indices:
        try:
            index = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Rejected candidate positions must be integers") from exc
        if index < 0 or index >= len(current):
            raise ValueError(
                f"Rejected candidate position {index} is out of range (there are {len(current)})"
            )
        if index not in ordered:
            ordered.append(index)
    if not ordered:
        raise ValueError("No rejected candidate positions were supplied")
    restored: List[Dict[str, Any]] = []
    for index in sorted(ordered, reverse=True):
        restored.append(restore_rejected_candidate(db, instance, doc, index, actor=actor))
    restored.reverse()
    return {"restored": restored, "count": len(restored)}


def restore_rejected_candidate(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    index: int,
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Undo one extraction rejection and write the candidate into the graph.

    Validation is a heuristic and sometimes wrong. A curator who disagrees sees
    each rejection in the document modal; restoring it moves the candidate out of
    the rejected list into the accepted facts, indexes it into the graph, and
    records an override so the next extraction/re-ingestion does not reject it
    again. The reason it was rejected stays in the override record for audit.
    """
    if doc.status not in {"ingested", "validated", "stale"}:
        raise ValueError(f"Document {doc.id} is {doc.status}; it cannot be restored")
    meta = dict(doc.crawl_metadata or {})
    extraction = dict(meta.get("extraction") or {})
    rejected = list(extraction.get("rejected") or [])
    if not isinstance(index, int) or index < 0 or index >= len(rejected):
        raise ValueError("Rejected candidate not found at that position")
    item = dict(rejected[index] or {})
    kind = str(item.get("kind") or "").strip().lower()
    candidate = item.get("candidate")

    # Records written before candidates carried their payload can still restore
    # an entity (its name and type are in the rejection) but not a triple or a
    # property (the predicate or value was never stored).
    if not isinstance(candidate, dict):
        if kind == "entity" and item.get("name") and item.get("entity_type"):
            candidate = {
                "name": item.get("name"),
                "entity_type": item.get("entity_type"),
                "confidence": 0.8,
            }
        else:
            raise ValueError(
                "This rejection was recorded without the candidate itself. "
                "Re-extract the document once so rejected candidates carry their "
                "content, then restore it."
            )
    if kind not in {"entity", "triple", "property"}:
        raise ValueError("Unknown rejected candidate kind")

    document = ontology_document(db, instance.id)
    types = _ontology_types(document)
    keys_by_type = {
        type_name: ontology_lib.keys_for_type(types, type_name) for type_name in types
    }
    if kind == "entity":
        if candidate.get("entity_type") not in types:
            raise ValueError(
                f"The current ontology does not declare type {candidate.get('entity_type')!r}; "
                "restore it from the Ontology panel first."
            )
    elif kind == "triple":
        if candidate.get("subject_type") not in types or candidate.get("object_type") not in types:
            raise ValueError(
                "The current ontology does not declare the subject or object type of this "
                "triple; restore it from the Ontology panel first."
            )
    else:
        if candidate.get("entity_type") not in types:
            raise ValueError(
                f"The current ontology does not declare type {candidate.get('entity_type')!r}; "
                "restore it from the Ontology panel first."
            )
        props = _type_properties(document, candidate.get("entity_type"))
        if candidate.get("property") not in props:
            raise ValueError(
                f"Property {candidate.get('property')!r} is not declared for "
                f"{candidate.get('entity_type')!r} in the current ontology."
            )

    signature = _candidate_signature(kind, candidate)
    overrides = list(meta.get("restored_rejections") or [])
    already_overridden = any(
        isinstance(override, dict)
        and isinstance(override.get("candidate"), dict)
        and _candidate_signature(str(override.get("kind") or ""), override["candidate"]) == signature
        for override in overrides
    )
    if not already_overridden:
        overrides.append(
            {
                "kind": kind,
                "name": item.get("name"),
                "entity_type": item.get("entity_type"),
                "reason": item.get("reason"),
                "candidate": candidate,
                "restored_at": iso(now()),
                "restored_by": actor,
            }
        )
    meta["restored_rejections"] = overrides

    # Move the candidate from the rejected list into the accepted facts so the
    # modal tables and any later full re-index both see it.
    rejected.pop(index)
    extraction["rejected"] = rejected
    payload_key = {"entity": "entities", "triple": "triples", "property": "properties"}[kind]
    payload_list = list(extraction.get(payload_key) or [])
    if not any(
        isinstance(existing, dict) and _candidate_signature(kind, existing) == signature
        for existing in payload_list
    ):
        payload_list.append(candidate)
    extraction[payload_key] = payload_list

    accepted_meta = list(meta.get(payload_key) or [])
    if not any(
        isinstance(existing, dict) and _candidate_signature(kind, existing) == signature
        for existing in accepted_meta
    ):
        accepted_meta.append(candidate)
    meta[payload_key] = accepted_meta

    stats = dict(extraction.get("stats") or {})
    counter_key = {"entity": "entities", "triple": "triples", "property": "properties"}[kind]
    stats[counter_key] = int(stats.get(counter_key) or 0) + 1
    if "rejected" in stats:
        stats["rejected"] = max(0, int(stats.get("rejected") or 0) - 1)
    extraction["stats"] = stats
    meta["extraction"] = extraction
    doc.crawl_metadata = meta
    db.flush()

    provenance_base = {
        "document_id": doc.id,
        "title": doc.title,
        "url": doc.canonical_url,
        "publication_date": iso(doc.publication_date),
        "site_id": doc.site_id,
    }
    confidence = float(candidate.get("confidence") or 0.8)
    indexed: Dict[str, Any] = {}
    if kind == "entity":
        entity = _resolve_entity(
            db,
            instance,
            str(candidate.get("name") or ""),
            str(candidate.get("entity_type") or ""),
            provenance={**provenance_base, "confidence": confidence},
            confidence=confidence,
            actor=actor,
            status="mentioned" if candidate.get("basis") == "gazetteer" else "proposed",
            keys=keys_by_type.get(str(candidate.get("entity_type") or "")),
        )
        indexed = {"entity_id": entity.id, "entity_type": entity.entity_type, "name": entity.name}
    elif kind == "triple":
        subject = _resolve_entity(
            db,
            instance,
            str(candidate.get("subject") or ""),
            str(candidate.get("subject_type") or ""),
            provenance={**provenance_base, "confidence": confidence},
            confidence=confidence,
            actor=actor,
            keys=keys_by_type.get(str(candidate.get("subject_type") or "")),
        )
        object_entity = _resolve_entity(
            db,
            instance,
            str(candidate.get("object") or ""),
            str(candidate.get("object_type") or ""),
            provenance={**provenance_base, "confidence": confidence},
            confidence=confidence,
            actor=actor,
            keys=keys_by_type.get(str(candidate.get("object_type") or "")),
        )
        predicate = str(candidate.get("predicate") or "")
        created = _upsert_relationship(
            db, instance, subject, predicate, object_entity, provenance_base, confidence, doc
        )
        relations = extraction_lib.relation_index(document)
        relation = relations.get(predicate) or {}
        if relation.get("symmetric"):
            _upsert_relationship(
                db, instance, object_entity, predicate, subject, provenance_base, confidence, doc
            )
        inverse_name = relation.get("inverse_of")
        if inverse_name and inverse_name in relations:
            _upsert_relationship(
                db, instance, object_entity, str(inverse_name), subject, provenance_base, confidence, doc
            )
        indexed = {
            "subject_id": subject.id,
            "predicate": predicate,
            "object_id": object_entity.id,
            "created": created,
        }
    else:
        property_name = str(candidate.get("property") or "")
        entity_type = str(candidate.get("entity_type") or "")
        entity_keys = keys_by_type.get(entity_type) or []
        entity_key_values = (
            {property_name: candidate.get("value")}
            if property_name in entity_keys and candidate.get("value") is not None
            else None
        )
        entity = _resolve_entity(
            db,
            instance,
            str(candidate.get("entity") or ""),
            entity_type,
            provenance={**provenance_base, "confidence": confidence},
            confidence=confidence,
            actor=actor,
            keys=entity_keys,
            key_values=entity_key_values,
        )
        _apply_property_fact(
            db,
            instance,
            entity,
            str(candidate.get("property") or ""),
            candidate.get("value"),
            datatype=str(candidate.get("datatype") or "string"),
            fact_date=candidate.get("fact_date") or iso(doc.publication_date),
            source=provenance_base,
            confidence=confidence,
            evidence_fields=_evidence_from_item(candidate),
        )
        indexed = {
            "entity_id": entity.id,
            "property": candidate.get("property"),
            "value": candidate.get("value"),
        }

    _audit(
        db,
        instance.id,
        "rejected_candidate_restored",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={
            "kind": kind,
            "name": item.get("name"),
            "entity_type": item.get("entity_type"),
            "reason": item.get("reason"),
        },
    )
    db.commit()
    return {
        "document_id": doc.id,
        "kind": kind,
        "name": item.get("name"),
        "entity_type": item.get("entity_type"),
        "reason": item.get("reason"),
        "candidate": candidate,
        "indexed": indexed,
    }


def ingest_document(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    *,
    actor: str = ACTOR_DEFAULT,
    force: bool = False,
    extract: bool = True,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Chunk, embed and optionally extract one document.

    ``force`` re-runs the chunk/embedding pipeline even when the content hash
    matches what was ingested before (the explicit "re-ingest" action).
    ``extract`` controls whether extraction runs as part of ingestion; the
    document job runs extraction as its own visible stage instead.
    ``on_progress(stage, done, total)`` reports chunking, each embedded chunk,
    section typing and extraction when it runs.
    """
    if doc.status not in {"validated", "ingested", "stale"}:
        raise ValueError(f"Document {doc.id} is {doc.status}; only validated documents are ingested")

    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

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
    if not force and existing_chunks and ingested_hash and ingested_hash == doc.content_hash:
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
    if not force and doc.status == "ingested" and existing_chunks and not hash_known:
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
    report("removing previous chunks and vectors", 0, 1)
    db.query(KBChunk).filter(KBChunk.document_id == doc.id).delete()
    vectors.delete_document(db, f"{instance.id}:{doc.id}")

    from app.services.kb import chunking

    report("splitting text into chunks", 0, 1)
    specs = chunking.chunk_text(text)
    chunks = [spec.text for spec in specs]
    report(f"split into {len(specs)} chunk(s)", 1, 1)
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
    total_chunks = max(1, len(specs))
    report(f"embedding {len(specs)} chunk(s)", 0, total_chunks)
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
        report(f"embedding chunk {index + 1} of {len(specs)}", index + 1, total_chunks)

    report("labelling document sections", 0, 1)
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

    report("labelling document sections", 1, 1)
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
    if extract and (os.getenv("KB_EXTRACTION_ON_INGEST") or "on").strip().lower() not in {
        "off",
        "0",
        "false",
        "no",
    }:
        report("extracting facts", 0, 1)
        try:
            extraction_summary = extract_document_record(
                db, instance, doc, actor=actor, commit=False, on_progress=on_progress
            )
        except Exception as exc:  # recorded on the document by the helper
            log.warning("Extraction failed for %s: %s", doc.id, exc)
            extraction_summary = {
                "document_id": doc.id,
                "error": doc.extraction_error or str(exc)[:300],
            }

    report("writing ingestion record", 1, 1)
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
def _rows_chunks(rows: List[Any], size: int):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _insert_rows(
    db: Session,
    model: Any,
    rows: List[Dict[str, Any]],
    *,
    chunk_size: int = 500,
    ignore_conflicts: bool = False,
) -> int:
    """Insert dict rows with Core executemany, chunked for large documents.

    ``ignore_conflicts`` makes a unique collision a no-op (PostgreSQL and SQLite
    support ``ON CONFLICT DO NOTHING``; other dialects fall back to a plain
    insert). One statement per chunk replaces one round-trip per row.
    """
    if not rows:
        return 0
    table = getattr(model, "__table__", model)
    stmt = insert(table)
    if ignore_conflicts:
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as dialect_insert

            stmt = dialect_insert(table).on_conflict_do_nothing()
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as dialect_insert

            stmt = dialect_insert(table).on_conflict_do_nothing()
    total = 0
    for chunk in _rows_chunks(rows, chunk_size):
        result = db.execute(stmt, chunk)
        rowcount = getattr(result, "rowcount", None)
        total += rowcount if isinstance(rowcount, int) and rowcount >= 0 else len(chunk)
    return total


class _BulkEntityResolver:
    """Resolve every entity name of one indexing run with batched reads/writes.

    The per-entity resolver issued one SELECT per entity type (cached), one
    savepoint + flush per new entity and a pending-merge query per new entity;
    a 4,000-entity record file meant thousands of round-trips. This keeps the
    same identity rules (case-folded exact name, declared aliases, similarity
    only as an advisory flag / merge proposal) but:
      * loads each type's candidates once;
      * queues new entities, audits and merge proposals in memory;
      * inserts all new entities, audits and proposals in one batch at ``flush``.
    """

    def __init__(self, db: Session, instance: KBInstance, types: Dict[str, Any], actor: str):
        self.db = db
        self.instance = instance
        self.types = types
        self.actor = actor
        self.candidates: Dict[str, List[KBEntity]] = {}
        self.by_key: Dict[Tuple[str, str], KBEntity] = {}
        self._alias_index: Dict[str, Dict[str, List[KBEntity]]] = {}
        # Fuzzy-name candidates already in the graph, bucketed by first
        # character and carrying their normalised name. Scanning every
        # candidate for every new name made a document with 12k new
        # observations quadratic; an exact/by_key hit never pays this cost, and
        # names created in this same run are not fuzzy-compared with each other.
        self._fuzzy: Dict[str, Dict[str, List[Tuple[str, KBEntity]]]] = {}
        self.new_entities: List[KBEntity] = []
        self.audit_rows: List[Dict[str, Any]] = []
        self.merge_suggestions: List[Dict[str, Any]] = []
        self._merge_keys: Optional[set] = None
        # Ontology identity keys (owl:hasKey): signature -> existing entity, and
        # deterministic id -> entity. Loaded per type once and kept current as
        # new entities are created in this run.
        self._key_index: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], KBEntity] = {}
        self._id_index: Dict[str, KBEntity] = {}
        self._keys_cache: Dict[str, List[str]] = {}

    def _load_type(self, entity_type: str) -> None:
        if entity_type in self.candidates:
            return
        rows = (
            self.db.query(KBEntity)
            .filter(
                KBEntity.instance_id == self.instance.id,
                KBEntity.entity_type == entity_type,
            )
            .all()
        )
        self.candidates[entity_type] = rows
        buckets: Dict[str, List[Tuple[str, KBEntity]]] = {}
        keys = self._type_keys(entity_type)
        for row in rows:
            normalised = _normalise(row.name)
            self.by_key[(entity_type, normalised)] = row
            self._id_index[row.id] = row
            # Identifier-shaped names (generated record keys with digits or
            # separators, or a trailing ordinal) are matched exactly, by
            # declared alias and by ontology key only. Two of them can be 0.98
            # similar and still name different records, and comparing a whole
            # record family pairwise with SequenceMatcher is quadratic.
            if not _identifier_shaped_name(normalised):
                buckets.setdefault(normalised[:1], []).append((normalised, row))
            if keys:
                complete = _complete_key_values(keys, _entity_key_values(row, keys))
                if complete:
                    self._key_index[(entity_type, _key_signature(complete))] = row
        self._fuzzy[entity_type] = buckets

    def _type_keys(self, entity_type: str) -> List[str]:
        if entity_type not in self._keys_cache:
            self._keys_cache[entity_type] = ontology_lib.keys_for_type(self.types, entity_type)
        return self._keys_cache[entity_type]

    def _key_match(self, entity_type: str, key_values: Dict[str, str]) -> Optional[KBEntity]:
        """An existing node with the same declared identity key, if any."""
        signature = _key_signature(key_values)
        keyed = self._key_index.get((entity_type, signature))
        if keyed is not None and keyed.entity_type == entity_type:
            return keyed
        stable = _stable_entity_id(entity_type, key_values)
        existing = self._id_index.get(stable)
        if existing is None:
            existing = self.db.get(KBEntity, stable)
        if existing is not None and existing.entity_type == entity_type:
            self._id_index[existing.id] = existing
            self._key_index[(entity_type, signature)] = existing
            return existing
        return None

    def _aliases(self, entity_type: str) -> Dict[str, List[KBEntity]]:
        index = self._alias_index.get(entity_type)
        if index is None:
            index = {}
            for candidate in self.candidates.get(entity_type, []):
                for alias in _declared_aliases(candidate):
                    index.setdefault(alias, []).append(candidate)
            self._alias_index[entity_type] = index
        return index

    def _merge(self, entity: KBEntity, provenance: Dict[str, Any], confidence: float) -> None:
        prov = dict(entity.provenance or {})
        docs = list(prov.get("documents") or [])
        for doc_id in _source_document_ids(provenance):
            if doc_id and doc_id not in docs:
                docs.append(doc_id)
        prov["documents"] = docs
        sources = list(prov.get("sources") or [])
        # Identical source entries (the same document asserting many facts about
        # one entity) must not fill the bounded source list and evict others.
        if provenance and provenance not in sources:
            sources.append(provenance)
        prov["sources"] = sources[-50:]
        entity.provenance = prov
        if confidence:
            entity.confidence = max(entity.confidence or 0.0, float(confidence))

    def _merge_state(self, existing: KBEntity, pending: KBEntity) -> None:
        pending_prov = pending.provenance or {}
        for source in pending_prov.get("sources") or []:
            self._merge(existing, source if isinstance(source, dict) else {}, pending.confidence or 0.0)
        if not pending_prov.get("sources"):
            self._merge(existing, {}, pending.confidence or 0.0)
        if pending.status == "proposed" and existing.status == "mentioned":
            existing.status = "proposed"

    def _pending_merge_keys(self) -> set:
        if self._merge_keys is None:
            self._merge_keys = set()
            rows = (
                self.db.query(KBSuggestion)
                .filter(
                    KBSuggestion.instance_id == self.instance.id,
                    KBSuggestion.suggestion_type == "entity_merge",
                    KBSuggestion.status == "pending",
                )
                .all()
            )
            for row in rows:
                payload = row.payload or {}
                self._merge_keys.add((payload.get("target_id"), payload.get("source_name")))
        return self._merge_keys

    def resolve(
        self,
        name: str,
        entity_type: str,
        *,
        provenance: Dict[str, Any],
        confidence: float,
        actor: str,
        status: str = "proposed",
        key_values: Optional[Dict[str, Any]] = None,
    ) -> KBEntity:
        name = (name or "").strip()
        target = _normalise(name)
        self._load_type(entity_type)
        exact = self.by_key.get((entity_type, target))
        if exact is not None:
            self._merge(exact, provenance, confidence)
            if status == "proposed" and exact.status == "mentioned":
                exact.status = "proposed"
            return exact

        keys = self._type_keys(entity_type)
        complete_keys = _complete_key_values(keys, key_values)
        if complete_keys:
            keyed = self._key_match(entity_type, complete_keys)
            if keyed is not None:
                self._merge(keyed, provenance, confidence)
                if status == "proposed" and keyed.status == "mentioned":
                    keyed.status = "proposed"
                if keyed.name != name:
                    _record_alias(keyed, name)
                    alias_index = self._alias_index.get(entity_type)
                    if alias_index is not None:
                        alias_index.setdefault(target, []).append(keyed)
                return keyed

        candidates = self.candidates[entity_type]
        best: Optional[KBEntity] = None
        best_ratio = 0.0
        # Only names already stored in the graph are fuzzy candidates: a
        # document's new nodes are matched exactly (and by declared alias), and
        # comparing every new observation name against every other one made a
        # single record file quadratic. The bucket by first character keeps the
        # remaining comparison linear in names sharing the target's initial.
        fuzzy_bucket = (
            []
            if _identifier_shaped_name(target)
            else self._fuzzy.get(entity_type, {}).get(target[:1], [])
        )
        for normalised, candidate in fuzzy_bucket:
            # SequenceMatcher.ratio is bounded by 2*min(la, lb)/(la+lb). The
            # only scores that matter are >= 0.75 (advisory flag) and >= 0.85
            # (merge proposal), so skip pairs that cannot reach the threshold.
            la, lb = len(normalised), len(target)
            if la and lb:
                upper = 2.0 * min(la, lb) / (la + lb)
                if upper < max(0.75, best_ratio):
                    continue
            ratio = difflib.SequenceMatcher(None, normalised, target).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best = candidate

        alias_matches = self._aliases(entity_type).get(target) or []
        if alias_matches:
            target_entity = min(alias_matches, key=lambda c: len(c.name))
            self._merge(target_entity, provenance, confidence)
            self.audit_rows.append(
                {
                    "id": new_id("kba"),
                    "instance_id": self.instance.id,
                    "event_type": "entity_merged",
                    "actor": actor or "system",
                    "target_type": "entity",
                    "target_id": target_entity.id,
                    "detail": {
                        "alias": name,
                        "matched": target_entity.name,
                        "basis": "declared alias",
                    },
                }
            )
            return target_entity

        entity_id = new_id("kbe")
        entity_provenance: Dict[str, Any] = {
            "documents": _source_document_ids(provenance),
            "sources": [provenance] if provenance else [],
            "orphaned_documents": [],
        }
        if complete_keys:
            entity_id = _stable_entity_id(entity_type, complete_keys)
            entity_provenance["key"] = complete_keys
        entity = KBEntity(
            id=entity_id,
            instance_id=self.instance.id,
            entity_type=entity_type,
            name=name,
            properties={},
            provenance=entity_provenance,
            confidence=confidence,
            status=status,
            low_confidence_merge=bool(best is not None and best_ratio >= 0.75),
            version=1,
        )
        self.new_entities.append(entity)
        candidates.append(entity)
        self.by_key[(entity_type, target)] = entity
        self._id_index[entity.id] = entity
        if complete_keys:
            self._key_index[(entity_type, _key_signature(complete_keys))] = entity
        # Keep an already-built alias index current without rebuilding it over
        # the whole growing candidate list.
        alias_index = self._alias_index.get(entity_type)
        if alias_index is not None:
            for alias in _declared_aliases(entity):
                alias_index.setdefault(alias, []).append(entity)

        if (
            status == "proposed"
            and best is not None
            and best_ratio >= 0.85
            and _names_related(name, best.name)
        ):
            merge_keys = self._pending_merge_keys()
            key = (best.id, name)
            if key not in merge_keys:
                merge_keys.add(key)
                review = _review_merge_candidate(
                    name,
                    best.name,
                    entity_type,
                    instance_id=self.instance.id,
                    actor=actor,
                    db=self.db,
                )
                if review.get("verdict") == "merge":
                    fields = _merge_proposal_fields(
                        name, best.name, entity_type, best_ratio, review
                    )
                    self.merge_suggestions.append(
                        {
                            "id": new_id("kbsg"),
                            "instance_id": self.instance.id,
                            "suggestion_type": "entity_merge",
                            "entity_type": entity_type,
                            "title": f"Merge “{name}” into “{best.name}”",
                            "summary": fields["summary"],
                            "justification": fields["justification"],
                            "confidence": round(best_ratio, 3),
                            "status": "pending",
                            "payload": {
                                "source_id": entity.id,
                                "source_name": name,
                                "source_type": entity_type,
                                "target_id": best.id,
                                "target_name": best.name,
                                "review": review,
                            },
                            "evidence": [],
                            "auto_accepted": False,
                            "entity_id": entity.id,
                        }
                    )
                else:
                    self.audit_rows.append(
                        {
                            "id": new_id("kba"),
                            "instance_id": self.instance.id,
                            "event_type": "merge_proposal_withheld",
                            "actor": actor or "system",
                            "target_type": "entity",
                            "target_id": entity.id,
                            "detail": {
                                "source_name": name,
                                "target_name": best.name,
                                "target_id": best.id,
                                "entity_type": entity_type,
                                "similarity": round(best_ratio, 3),
                                "verdict": review.get("verdict"),
                                "rationale": review.get("rationale"),
                            },
                        }
                    )

        self.audit_rows.append(
            {
                "id": new_id("kba"),
                "instance_id": self.instance.id,
                "event_type": "entity_created",
                "actor": actor or "system",
                "target_type": "entity",
                "target_id": entity.id,
                "detail": {"name": name, "type": entity_type, "confidence": confidence},
            }
        )
        return entity

    def flush(self) -> Dict[str, KBEntity]:
        """Insert all pending entities in one flush; return old_id → existing remap.

        A unique-name collision can only come from a concurrent writer inserting
        the same node while this run was resolving. The bulk flush is retried
        per entity against the row that won, and the remapped ids are returned so
        the caller can point edges, facts and mentions at the existing node.
        """
        if not self.new_entities:
            return {}
        savepoint = self.db.begin_nested()
        try:
            self.db.add_all(self.new_entities)
            self.db.flush()
            savepoint.commit()
            self.new_entities = []
            return {}
        except IntegrityError:
            savepoint.rollback()
            remap: Dict[str, KBEntity] = {}
            pending = list(self.new_entities)
            for entity in pending:
                existing = (
                    self.db.query(KBEntity)
                    .filter(
                        KBEntity.instance_id == self.instance.id,
                        KBEntity.entity_type == entity.entity_type,
                        func.lower(KBEntity.name) == entity.name.lower(),
                    )
                    .first()
                )
                if existing is None:
                    existing = self.db.get(KBEntity, entity.id)
                if existing is not None:
                    remap[entity.id] = existing
                    self._merge_state(existing, entity)
                    continue
                individual = self.db.begin_nested()
                self.db.add(entity)
                try:
                    self.db.flush()
                    individual.commit()
                except IntegrityError:
                    individual.rollback()
                    existing = (
                        self.db.query(KBEntity)
                        .filter(
                            KBEntity.instance_id == self.instance.id,
                            KBEntity.entity_type == entity.entity_type,
                            func.lower(KBEntity.name) == entity.name.lower(),
                        )
                        .first()
                    )
                    if existing is None:
                        existing = self.db.get(KBEntity, entity.id)
                    if existing is None:
                        raise
                    remap[entity.id] = existing
                    self._merge_state(existing, entity)
            self.new_entities = []
            return remap


def _flush_unmapped_queue(
    db: Session, instance_id: str, queue: Dict[Tuple[str, str], Dict[str, Any]]
) -> None:
    """Persist aggregated unmapped-signal counts with one read and batched writes."""
    if not queue:
        return
    labels = sorted({entry["label"] for entry in queue.values()})
    kinds = sorted({entry["kind"] for entry in queue.values()})
    rows = (
        db.query(KBUnmappedSignal)
        .filter(
            KBUnmappedSignal.instance_id == instance_id,
            KBUnmappedSignal.kind.in_(kinds),
            KBUnmappedSignal.label.in_(labels),
        )
        .all()
    )
    existing = {(row.kind, row.label): row for row in rows}
    for (kind, label), entry in queue.items():
        row = existing.get((kind, label))
        if row is None:
            db.add(
                KBUnmappedSignal(
                    instance_id=instance_id,
                    kind=kind,
                    label=label,
                    entity_type=entry.get("entity_type"),
                    occurrences=entry["count"],
                    examples=entry.get("examples") or [],
                    last_seen_at=now(),
                )
            )
            continue
        row.occurrences = (row.occurrences or 0) + entry["count"]
        if entry.get("entity_type") and not row.entity_type:
            row.entity_type = entry["entity_type"]
        row.examples = list(
            dict.fromkeys(list(row.examples or []) + list(entry.get("examples") or []))
        )[:20]
        row.last_seen_at = now()


def _strip_document_contribution(
    db: Session, instance: KBInstance, doc: KBRegistryDocument, *, actor: str
) -> Dict[str, Any]:
    """Strip what this document previously put into the graph, before re-indexing.

    Re-extraction is documented as "re-running replaces the derived facts", but
    indexing only added: after re-extracting the IATI file the graph held both
    the old 2,217 transaction nodes (with their evidence-less facts) and the new
    ones, old IndicatorObservation nodes stayed beside the new graph, and each
    re-run duplicated the document's facts. This removes this document's prior
    contribution so the new indexing pass writes a clean replacement:

    * facts in an entity's property history whose source is this document are
      dropped;
    * relationships whose only source was this document are deleted, shared
      ones lose this document from their provenance;
    * this document's ``kb_facts`` rows are deleted.

    Entities themselves are NOT deleted here: a node the new extraction still
    produces must keep its id and curation. Nodes left with no source and no
    facts are returned as candidates; ``_prune_orphaned_entities`` deletes only
    those that the new indexing pass did not re-attach.

    Bulk statements throughout: a document can own tens of thousands of edges,
    nodes and facts, and one ORM delete per row is minutes of round-trips.
    """
    result: Dict[str, Any] = {
        "entities_stripped": 0,
        "relationships_deleted": 0,
        "facts_deleted": 0,
        "orphan_candidates": [],
    }
    result["orphan_candidates"] = _strip_document_rows(db, instance, doc, result)
    _audit(
        db,
        instance.id,
        "document_contribution_retired",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={
            key: value
            for key, value in result.items()
            if key != "orphan_candidates"
        },
    )
    return result


def _strip_document_rows(
    db: Session, instance: KBInstance, doc: KBRegistryDocument, result: Dict[str, Any]
) -> List[str]:
    rel_rows = (
        db.query(
            KBRelationship.id,
            KBRelationship.subject_id,
            KBRelationship.object_id,
            KBRelationship.provenance,
        )
        .filter(KBRelationship.instance_id == instance.id)
        .all()
    )
    rel_delete_ids: List[str] = []
    for rel_id, _subject_id, _object_id, provenance in rel_rows:
        prov = dict(provenance or {})
        docs = list(prov.get("documents") or [])
        if doc.id not in docs:
            continue
        remaining = [d for d in docs if d != doc.id]
        if not remaining:
            rel_delete_ids.append(rel_id)
        else:
            prov["documents"] = remaining
            db.query(KBRelationship).filter(KBRelationship.id == rel_id).update(
                {"provenance": prov}, synchronize_session=False
            )
    for chunk in _rows_chunks(rel_delete_ids, 400):
        db.query(KBRelationship).filter(KBRelationship.id.in_(chunk)).delete(
            synchronize_session=False
        )
    result["relationships_deleted"] = len(rel_delete_ids)

    entities = (
        db.query(KBEntity)
        .filter(KBEntity.instance_id == instance.id)
        .all()
    )
    candidate_ids: List[str] = []
    for entity in entities:
        prov = dict(entity.provenance or {})
        docs = list(prov.get("documents") or [])
        if doc.id not in docs:
            continue
        remaining_docs = [d for d in docs if d != doc.id]
        props = dict(entity.properties or {})
        for prop_name, raw in list(props.items()):
            entries = raw if isinstance(raw, list) else [raw]
            kept = [
                f for f in entries
                if not (isinstance(f, dict) and f.get("source_document_id") == doc.id)
            ]
            if kept:
                props[prop_name] = kept
            else:
                props.pop(prop_name, None)
        prov["documents"] = remaining_docs
        if isinstance(prov.get("sources"), list):
            prov["sources"] = [
                s for s in prov["sources"]
                if not (isinstance(s, dict) and s.get("document_id") == doc.id)
            ][-50:]
        prov["orphaned_documents"] = [
            d for d in (prov.get("orphaned_documents") or []) if d != doc.id
        ]
        entity.properties = props
        entity.provenance = prov
        result["entities_stripped"] += 1
        if not remaining_docs and not props:
            candidate_ids.append(entity.id)

    result["facts_deleted"] = (
        db.query(KBFact)
        .filter(
            KBFact.instance_id == instance.id,
            KBFact.source_document_id == doc.id,
        )
        .delete(synchronize_session=False)
    )
    db.flush()
    return candidate_ids


def _prune_orphaned_entities(
    db: Session,
    instance: KBInstance,
    candidate_ids: Sequence[str],
    *,
    actor: str,
) -> Dict[str, Any]:
    """Delete the stripped entities the new indexing pass did not re-attach.

    Only ``proposed`` nodes no card uses are deleted; a curated node is kept.
    """
    outcome: Dict[str, Any] = {
        "entities_deleted": 0,
        "suggestions_dismissed": 0,
    }
    if not candidate_ids:
        return outcome
    carded = {
        row[0]
        for row in db.query(KBWikiPage.entity_id)
        .filter(
            KBWikiPage.instance_id == instance.id,
            KBWikiPage.entity_id.isnot(None),
        )
        .all()
    }
    carded.update(
        eid
        for (linked,) in db.query(KBWikiPage.linked_entity_ids)
        .filter(KBWikiPage.instance_id == instance.id)
        .all()
        for eid in (linked or [])
    )
    edge_entities = set()
    for subject_id, object_id in (
        db.query(KBRelationship.subject_id, KBRelationship.object_id)
        .filter(KBRelationship.instance_id == instance.id)
        .all()
    ):
        edge_entities.add(subject_id)
        edge_entities.add(object_id)

    doomed_ids: List[str] = []
    for entity in (
        db.query(KBEntity)
        .filter(
            KBEntity.instance_id == instance.id,
            KBEntity.id.in_(list(candidate_ids)),
        )
        .all()
    ):
        prov = entity.provenance or {}
        if (
            (prov.get("documents") or [])
            or entity.properties
            or entity.id in edge_entities
            or (entity.status or "proposed") != "proposed"
            or entity.id in carded
        ):
            continue
        doomed_ids.append(entity.id)

    if not doomed_ids:
        return outcome
    doomed_set = set(doomed_ids)
    open_suggestions = (
        db.query(KBSuggestion)
        .filter(
            KBSuggestion.instance_id == instance.id,
            KBSuggestion.status.in_(["pending", "approved"]),
        )
        .all()
    )
    for suggestion in open_suggestions:
        payload = suggestion.payload or {}
        referenced = {
            suggestion.entity_id,
            payload.get("entity_id"),
            payload.get("target_id"),
            payload.get("source_id"),
        }
        referenced.discard(None)
        if referenced & doomed_set:
            suggestion.status = "dismissed"
            suggestion.resolved_at = now()
            suggestion.resolved_by = "maintenance"
            suggestion.resolution_reason = (
                "Withdrawn: the entity it concerned came only from a document "
                "whose re-extraction no longer produces it."
            )
            outcome["suggestions_dismissed"] += 1
    db.flush()
    for chunk in _rows_chunks(doomed_ids, 400):
        db.query(KBEntity).filter(KBEntity.id.in_(chunk)).delete(
            synchronize_session=False
        )
    outcome["entities_deleted"] = len(doomed_ids)
    _audit(
        db,
        instance.id,
        "orphan_entities_pruned",
        actor=actor,
        target_type="entity",
        target_id=None,
        detail={
            "entities": outcome["entities_deleted"],
            "suggestions_dismissed": outcome["suggestions_dismissed"],
            "reason": "document re-extraction no longer produces these nodes",
        },
    )
    return outcome


def index_document(
    db: Session,
    instance: KBInstance,
    doc: KBRegistryDocument,
    *,
    actor: str = ACTOR_DEFAULT,
    force: bool = False,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    if doc.status != "ingested":
        raise ValueError("Only ingested documents are indexed")
    if (doc.crawl_metadata or {}).get("indexed") and not force:
        return {"document_id": doc.id, "skipped": True, "entities": 0, "relationships": 0}

    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

    # Progress across the indexing pass is reported on one cumulative 0-100
    # scale: each sub-stage owns a band weighted by the rows it processes. The
    # caller maps a single (done, total) pair onto its indexing segment, so
    # without this a sub-stage ending at 100% pinned the bar there — the whole
    # graph pass after it, and a re-index's retirement step, showed no movement.
    progress_state: Dict[str, Any] = {"percent": 0, "bands": {}, "total": 1}

    def report(
        stage: str, done: int, total: int, band: Optional[str] = None
    ) -> None:
        if on_progress is None:
            return
        if band is not None and band in progress_state["bands"]:
            base, weight = progress_state["bands"][band]
            ratio = (float(done) / float(total)) if total else 0.0
            ratio = max(0.0, min(1.0, ratio))
            units = progress_state["total"] or 1
            progress_state["percent"] = int(
                round(100.0 * (base + ratio * weight) / units)
            )
        on_progress(stage, progress_state["percent"], 100)

    report("preparing graph indexing", 0, 1)

    # A re-index replaces this document's derived contribution instead of
    # stacking a second copy on top of it. Entities are stripped here and
    # pruned after the new pass, so a node still produced keeps its id.
    retirement: Optional[Dict[str, Any]] = None
    orphan_candidates: List[str] = []
    # A document has been indexed before only when a registration was actually
    # written. ``graph_indexed`` is the durable marker (extraction clears
    # ``graph_registration`` to None and sets ``indexed`` to False, but the
    # document's rows are still in the graph); ``graph_registration`` covers
    # documents indexed before the marker existed. Testing for the key's mere
    # presence made a first index retire a contribution the document never made.
    indexing_meta = doc.crawl_metadata or {}
    if force and (indexing_meta.get("graph_indexed") or indexing_meta.get("graph_registration")):
        report("retiring the document's previous graph contribution", 0, 1)
        stripped = _strip_document_contribution(db, instance, doc, actor=actor)
        orphan_candidates = list(stripped.pop("orphan_candidates", []) or [])
        retirement = stripped
        db.flush()
        report("retiring the document's previous graph contribution", 1, 1)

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

    # Unmapped signals are aggregated per (kind, label) and written once at the
    # end instead of one SELECT + flush per rejected item.
    unmapped_queue: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _queue_unmapped(
        kind: str,
        label: Any,
        *,
        entity_type: Optional[str] = None,
        examples: Optional[List[str]] = None,
    ) -> None:
        text_label = str(label or "").strip()
        if not text_label:
            return
        entry = unmapped_queue.get((kind, text_label))
        if entry is None:
            entry = {
                "kind": kind,
                "label": text_label,
                "entity_type": entity_type or None,
                "count": 0,
                "examples": [],
            }
            unmapped_queue[(kind, text_label)] = entry
        elif entity_type and not entry.get("entity_type"):
            entry["entity_type"] = entity_type
        entry["count"] += 1
        for example in examples or []:
            if example and example not in entry["examples"]:
                entry["examples"].append(example)
        entry["examples"] = entry["examples"][:20]

    def _keep_declarations(items: List[Any]) -> List[Any]:
        return [
            item
            for item in items
            if _fits((item or {}).get("name"), (item or {}).get("entity_type"))
            or _declaration_restored(item or {})
        ]

    def _keep_triples(items: List[Any]) -> List[Any]:
        kept = []
        for item in items:
            # Two shapes exist in the registry: the documented object form and a
            # legacy positional list. Reading ``.get`` here crashed on every
            # seeded document until this ran against a real database — which is
            # why the unpackers exist and are used rather than assumed.
            subject, subject_type, predicate, obj, object_type, _confidence = _unpack_triple(item)
            if not (_fits(subject, subject_type) and _fits(obj, object_type)):
                if not _triple_restored(item):
                    continue
            type_error = extraction_lib.relation_type_error(
                document, str(predicate or ""), subject_type, object_type
            )
            if not type_error:
                type_error = extraction_lib.relation_self_loop_error(
                    document, str(predicate or ""), subject, obj
                )
            if type_error and not _triple_restored(item):
                _queue_unmapped(
                    "relationship",
                    str(predicate or ""),
                    examples=[doc.title],
                    entity_type=str(subject_type or ""),
                )
                continue
            kept.append(item)
        return kept

    def _keep_properties(items: List[Any]) -> List[Any]:
        kept = []
        for item in items:
            entity_name, entity_type, prop_name, value = _unpack_property(item)[:4]
            restored = _property_restored(item)
            if not (_fits(entity_name, entity_type) or restored):
                continue
            if not restored:
                prop_doc = _type_properties(document, str(entity_type or "")).get(
                    str(prop_name or "")
                )
                if prop_doc and extraction_lib.property_value_error(prop_doc, value):
                    continue
            kept.append(item)
        return kept

    restored_signatures = _restored_signatures(doc.crawl_metadata or {})

    def _declaration_restored(item: Dict[str, Any]) -> bool:
        return _candidate_signature("entity", item) in restored_signatures

    def _triple_restored(item: Any) -> bool:
        subject, subject_type, predicate, obj, object_type, _confidence = _unpack_triple(item)
        return (
            _candidate_signature(
                "triple",
                {
                    "subject": subject,
                    "subject_type": subject_type,
                    "predicate": predicate,
                    "object": obj,
                    "object_type": object_type,
                },
            )
            in restored_signatures
        )

    def _property_restored(item: Any) -> bool:
        entity_name, entity_type, prop_name, value = _unpack_property(item)[:4]
        return (
            _candidate_signature(
                "property",
                {
                    "entity": entity_name,
                    "entity_type": entity_type,
                    "property": prop_name,
                    "value": value,
                },
            )
            in restored_signatures
        )

    declared_entities = _keep_declarations(declared_entities)
    triples = _keep_triples(triples)
    property_facts = _keep_properties(property_facts)

    total_declared = max(1, len(declared_entities))
    total_triples = max(1, len(triples))
    total_property_facts = max(1, len(property_facts))
    index_stages = (
        ("registering declared entities", total_declared),
        ("resolving relationships", total_triples),
        ("resolving property facts", total_property_facts),
        ("writing new entities to the graph", 1),
        ("recording property facts", total_property_facts),
        ("synchronising fact rows", 1),
        ("recording entity mentions", 1),
        ("finalising graph registration", 1),
    )
    stage_bands: Dict[str, Tuple[int, int]] = {}
    cursor = 0
    for stage_name, weight in index_stages:
        stage_bands[stage_name] = (cursor, weight)
        cursor += weight
    progress_state["bands"] = stage_bands
    progress_state["total"] = max(1, cursor)

    # Ontology identity keys (owl:hasKey): collect key property values from this
    # document's property facts before entities are resolved, so a node can be
    # matched on its key even though its facts are written after the entities.
    keys_by_type: Dict[str, List[str]] = {
        type_name: ontology_lib.keys_for_type(types, type_name) for type_name in types
    }
    key_values_by_entity: Dict[Tuple[str, str], Dict[str, str]] = {}
    for fact in property_facts:
        fact_entity, fact_type, fact_property, fact_value = _unpack_property(fact)[:4]
        keys = keys_by_type.get(str(fact_type)) or []
        if not keys or fact_property not in keys:
            continue
        text_value = "" if fact_value is None else str(fact_value).strip()
        if not text_value:
            continue
        key_values_by_entity.setdefault(
            (_normalise(str(fact_entity or "")), str(fact_type)), {}
        )[str(fact_property)] = text_value

    resolver = _BulkEntityResolver(db, instance, types, actor=actor)
    entities_created = 0
    relationships_seen = 0
    mentioned: Dict[str, KBEntity] = {}

    # Entities the extractor declared outright (a heading "Country: Kenya", a
    # definition sentence, a table's name column) must exist even when no
    # relationship mentions them; otherwise a table of one entity yields facts
    # for a node that was never created.
    report(
        f"registering {len(declared_entities)} declared entity/entities",
        0,
        total_declared,
        band="registering declared entities",
    )
    for position, declaration in enumerate(declared_entities):
        name = (declaration or {}).get("name")
        entity_type = (declaration or {}).get("entity_type")
        if not name or entity_type not in types:
            _queue_unmapped("entity", str(name or ""), examples=[doc.title])
            continue
        mentioned[name] = resolver.resolve(
            name,
            entity_type,
            provenance={
                **provenance_base,
                "confidence": declaration.get("confidence"),
                **_evidence_from_item(declaration),
            },
            confidence=float(declaration.get("confidence") or 0.7),
            actor=actor,
            # A name found by the vocabulary scan is recorded as mentioned: it
            # is how search finds the document, not a claim the document makes.
            status="mentioned" if declaration.get("basis") == "gazetteer" else "proposed",
            key_values=key_values_by_entity.get((_normalise(str(name or "")), entity_type)),
        )
        entities_created += 1
        if (position + 1) % 100 == 0 or position + 1 == total_declared:
            report(
                f"registering declared entities: {position + 1} of {len(declared_entities)}",
                position + 1,
                total_declared,
                band="registering declared entities",
            )

    edge_records: List[Tuple[KBEntity, str, KBEntity, float, Dict[str, Any]]] = []
    report(
        f"resolving {len(triples)} relationship triple(s)",
        0,
        total_triples,
        band="resolving relationships",
    )
    for position, triple in enumerate(triples):
        subject_name, subject_type, predicate, object_name, object_type, confidence = _unpack_triple(triple)
        if not subject_name or not object_name:
            continue
        if subject_type not in types or object_type not in types:
            _queue_unmapped(
                "entity",
                subject_name if subject_type not in types else object_name,
                examples=[doc.title],
            )
            continue
        triple_evidence = _evidence_from_item(triple)
        subject = resolver.resolve(
            subject_name,
            subject_type,
            provenance={**provenance_base, "confidence": confidence, **triple_evidence},
            confidence=float(confidence or 0.8),
            actor=actor,
            key_values=key_values_by_entity.get((_normalise(str(subject_name or "")), subject_type)),
        )
        object_entity = resolver.resolve(
            object_name,
            object_type,
            provenance={**provenance_base, "confidence": confidence, **triple_evidence},
            confidence=float(confidence or 0.8),
            actor=actor,
            key_values=key_values_by_entity.get((_normalise(str(object_name or "")), object_type)),
        )
        relationships_seen += 1
        edge_records.append(
            (subject, str(predicate), object_entity, float(confidence or 0.8), triple_evidence)
        )
        entities_created += 1
        mentioned[subject.name] = subject
        mentioned[object_name] = object_entity
        if (position + 1) % 250 == 0 or position + 1 == total_triples:
            report(
                f"resolving relationships: {position + 1} of {len(triples)}",
                position + 1,
                total_triples,
                band="resolving relationships",
            )

    # Property facts keep their declaration order per (entity, property): the
    # history algorithm (same value → keep, same date → contradiction, older
    # date → stale) depends on it.
    property_records: List[Tuple[KBEntity, str, Any, str, Optional[str], float, Dict[str, Any]]] = []
    report(
        f"resolving {len(property_facts)} property fact(s)",
        0,
        total_property_facts,
        band="resolving property facts",
    )
    for position, fact in enumerate(property_facts):
        entity_name, entity_type, prop_name, value, datatype, fact_date, confidence = _unpack_property(fact)
        if entity_type not in types:
            _queue_unmapped("entity", entity_name, examples=[doc.title])
            continue
        props = _type_properties(document, entity_type)
        if prop_name not in props:
            _queue_unmapped(
                "property",
                prop_name,
                examples=[doc.title],
                entity_type=entity_type,
            )
            continue
        fact_evidence = _evidence_from_item(fact)
        entity = resolver.resolve(
            entity_name,
            entity_type,
            provenance={**provenance_base, "confidence": confidence, **fact_evidence},
            confidence=float(confidence or 0.8),
            actor=actor,
            key_values=key_values_by_entity.get((_normalise(str(entity_name or "")), entity_type)),
        )
        property_records.append(
            (
                entity,
                prop_name,
                value,
                datatype,
                fact_date or iso(doc.publication_date),
                float(confidence or 0.8),
                fact_evidence,
            )
        )
        mentioned[entity_name] = entity
        if (position + 1) % 500 == 0 or position + 1 == total_property_facts:
            report(
                f"resolving property facts: {position + 1} of {len(property_facts)}",
                position + 1,
                total_property_facts,
                band="resolving property facts",
            )

    # --- one flush for every new entity; on concurrent collision, remap ids ---
    report("writing new entities to the graph", 0, 1, band="writing new entities to the graph")
    remap = resolver.flush()

    def _final(entity: KBEntity) -> KBEntity:
        return remap.get(entity.id, entity)

    if remap:
        for audit_row in resolver.audit_rows:
            replacement = remap.get(audit_row.get("target_id"))
            if replacement is not None:
                audit_row["target_id"] = replacement.id
        for suggestion in resolver.merge_suggestions:
            payload = suggestion.get("payload") or {}
            replacement = remap.get(payload.get("source_id"))
            if replacement is not None:
                payload["source_id"] = replacement.id
                suggestion["payload"] = payload
                suggestion["entity_id"] = replacement.id

    if resolver.merge_suggestions:
        _insert_rows(db, KBSuggestion, resolver.merge_suggestions)
    if resolver.audit_rows:
        _insert_rows(db, KBAuditEvent, resolver.audit_rows)

    # --- relationships: one fetch for existing edges, one insert for new ones ---
    relations_by_name = extraction_lib.relation_index(document)
    edge_map: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for subject, predicate, object_entity, confidence, evidence_fields in edge_records:
        subject_final = _final(subject)
        object_final = _final(object_entity)
        key = (subject_final.id, predicate, object_final.id)
        confidence_value = float(confidence or 0.8)
        record = edge_map.get(key)
        if record is None:
            edge_map[key] = {
                "subject_id": subject_final.id,
                "predicate": predicate,
                "object_id": object_final.id,
                "confidence": confidence_value,
                "evidence": dict(evidence_fields or {}),
            }
        else:
            record["confidence"] = max(record["confidence"], confidence_value)
            if evidence_fields and not record.get("evidence"):
                record["evidence"] = dict(evidence_fields)

    # Ontology semantics: a symmetric property is also true of the reverse pair,
    # and an inverse property is stated on the reverse pair. Materialising them
    # makes traversal and contradiction checks consistent without every reader
    # knowing the ontology's declarations.
    original_keys = list(edge_map.keys())
    all_keys = set(edge_map.keys())
    for key in original_keys:
        subject_id, predicate, object_id = key
        relation = relations_by_name.get(predicate) or {}
        additions: List[Tuple[str, str, str]] = []
        if relation.get("symmetric"):
            additions.append((object_id, predicate, subject_id))
        inverse_name = relation.get("inverse_of")
        if inverse_name and inverse_name in relations_by_name:
            additions.append((object_id, str(inverse_name), subject_id))
        for add_subject_id, add_predicate, add_object_id in additions:
            add_key = (add_subject_id, add_predicate, add_object_id)
            if add_key in all_keys or add_subject_id == add_object_id:
                continue
            all_keys.add(add_key)
            edge_map[add_key] = {
                "subject_id": add_subject_id,
                "predicate": add_predicate,
                "object_id": add_object_id,
                "confidence": edge_map[key]["confidence"],
                "evidence": dict(edge_map[key].get("evidence") or {}),
            }

    relationships_created = 0
    if edge_map:
        existing_rels: Dict[Tuple[str, str, str], KBRelationship] = {}
        for chunk in _rows_chunks(list(edge_map.keys()), 400):
            rows = (
                db.query(KBRelationship)
                .filter(
                    KBRelationship.instance_id == instance.id,
                    tuple_(
                        KBRelationship.subject_id,
                        KBRelationship.predicate,
                        KBRelationship.object_id,
                    ).in_(chunk),
                )
                .all()
            )
            for row in rows:
                existing_rels[(row.subject_id, row.predicate, row.object_id)] = row

        new_edges: List[Dict[str, Any]] = []
        for key, record in edge_map.items():
            existing = existing_rels.get(key)
            if existing is not None:
                prov = dict(existing.provenance or {})
                docs = list(prov.get("documents") or [])
                if doc.id not in docs:
                    docs.append(doc.id)
                prov["documents"] = docs
                if record.get("evidence"):
                    spans = list(prov.get("evidence_spans") or [])
                    span = {"document_id": doc.id, **record["evidence"]}
                    if span not in spans:
                        spans.append(span)
                    prov["evidence_spans"] = spans[-20:]
                existing.provenance = prov
                existing.confidence = max(existing.confidence or 0.0, record["confidence"])
                continue
            relationships_created += 1
            edge_provenance = {**provenance_base, "documents": [doc.id]}
            if record.get("evidence"):
                edge_provenance["evidence"] = record["evidence"]
            new_edges.append(
                {
                    "id": new_id("kbr"),
                    "instance_id": instance.id,
                    "subject_id": record["subject_id"],
                    "predicate": record["predicate"],
                    "object_id": record["object_id"],
                    "properties": {},
                    "provenance": edge_provenance,
                    "confidence": record["confidence"],
                    "status": "proposed",
                }
            )
        if new_edges:
            _insert_rows(db, KBRelationship, new_edges, ignore_conflicts=True)

    # --- property facts: in-memory history per entity, then one bulk row sync ---
    props_cache: Dict[str, Dict[str, Any]] = {}
    touched_entities: Dict[str, KBEntity] = {}
    contradiction_events: List[Tuple[KBEntity, str, Dict[str, Any], Dict[str, Any], str]] = []
    total_records = max(1, len(property_records))
    report(
        f"recording {len(property_records)} property fact(s) on entities",
        0,
        total_records,
        band="recording property facts",
    )
    for position, (entity_obj, prop_name, value, datatype, fact_date, confidence, fact_evidence) in enumerate(property_records):
        entity = _final(entity_obj)
        entity_id = entity.id
        touched_entities[entity_id] = entity
        properties = props_cache.get(entity_id)
        if properties is None:
            properties = dict(entity.properties or {})
            props_cache[entity_id] = properties
        history = list(properties.get(prop_name) or [])
        fact = {
            "value": value,
            "datatype": datatype,
            "date": fact_date,
            "source_document_id": provenance_base.get("document_id"),
            "source_title": provenance_base.get("title"),
            "source_url": provenance_base.get("url"),
            "confidence": confidence,
            "stale": False,
            "orphaned": False,
        }
        if fact_evidence:
            fact.update(fact_evidence)
        matched = False
        for previous in history:
            if str(previous.get("value")) == str(value):
                # Same value: refresh this run's metadata onto the kept record.
                # Keeping the old entry verbatim meant a re-extraction written
                # before evidence existed never gained its snippet, date or
                # validity — 41k facts stayed evidence-less after re-extraction.
                previous.update({key: item for key, item in fact.items() if key != "value"})
                previous["stale"] = False
                matched = True
                break
            if _fact_rejected(previous):
                # A value a curator arbitrated against is history, not a live
                # disagreement to raise again when a third value appears.
                continue
            outcome, basis = _fact_conflict_or_stale(previous, fact)
            if outcome == "contradiction":
                contradiction_events.append(
                    (entity, prop_name, dict(previous), dict(fact), basis or "same_date")
                )
            elif outcome == "stale":
                previous["stale"] = True
            elif outcome == "incoming_stale":
                fact["stale"] = True
        if not matched:
            history.append(fact)
        properties[prop_name] = history
        if (position + 1) % 500 == 0 or position + 1 == total_records:
            report(
                f"recording property facts: {position + 1} of {len(property_records)}",
                position + 1,
                total_records,
                band="recording property facts",
            )

    report("synchronising fact rows", 0, 1, band="synchronising fact rows")
    for entity_id, entity in touched_entities.items():
        entity.properties = props_cache[entity_id]
    if touched_entities:
        facts_lib.sync_property_facts_bulk(db, list(touched_entities.values()))
    for entity, prop_name, previous, fact, basis in contradiction_events:
        _record_contradiction(db, instance, entity, prop_name, previous, fact, basis=basis)

    # Mentions run against the final (possibly remapped) entity ids; the helper
    # dedupes by entity and inserts in bulk.
    report("recording entity mentions", 0, 1, band="recording entity mentions")
    mentioned_final = {name: _final(entity) for name, entity in mentioned.items()}
    _record_mentions(db, instance, doc, mentioned_final)
    _flush_unmapped_queue(db, instance.id, unmapped_queue)
    report("finalising graph registration", 0, 1, band="finalising graph registration")

    if orphan_candidates:
        report("pruning nodes the document no longer produces", 0, 1)
        pruned = _prune_orphaned_entities(db, instance, orphan_candidates, actor=actor)
        if retirement is not None:
            retirement.update(pruned)
        report("pruning nodes the document no longer produces", 1, 1)

    withheld = {
        "entities": declared_before[0] - len(declared_entities),
        "triples": declared_before[1] - len(triples),
        "properties": declared_before[2] - len(property_facts),
    }
    registration = {
        "at": iso(now()),
        "actor": actor,
        "extraction_version": doc.extraction_version,
        "entities": entities_created,
        "relationships": relationships_created,
        "relationships_seen": relationships_seen,
        "withheld": withheld,
        "declared": {
            "triples": len(triples),
            "properties": len(property_facts),
            "entities": len(declared_entities),
        },
    }
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "indexed": True,
        "graph_registration": registration,
        "graph_indexed": True,
    }
    if retirement is not None:
        retirement.setdefault("entities_deleted", 0)
        retirement.setdefault("suggestions_dismissed", 0)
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
            "withheld": withheld,
            "retired": retirement,
        },
    )
    progress_state["percent"] = 100
    report("graph indexing complete", 100, 100)
    db.commit()
    return {
        "document_id": doc.id,
        "skipped": False,
        "entities": entities_created,
        "relationships": relationships_created,
        "retired": retirement,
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
    # The same entity can be recorded under more than one spelling key in the
    # caller's map; a second mention row for one (entity, document) would
    # violate the unique constraint and inflate the count.
    unique_entities: List[KBEntity] = []
    seen_ids: set = set()
    for entity in entities.values():
        if entity.id in seen_ids:
            continue
        seen_ids.add(entity.id)
        unique_entities.append(entity)

    text = doc.content_text or doc.snippet or ""
    db.query(KBEntityMention).filter(
        KBEntityMention.instance_id == instance.id,
        KBEntityMention.document_id == doc.id,
    ).delete(synchronize_session=False)

    chunk_rows = (
        db.query(KBChunk.id, KBChunk.content)
        .filter(KBChunk.instance_id == instance.id, KBChunk.document_id == doc.id)
        .order_by(KBChunk.chunk_index)
        .all()
    )
    # Inverted word → chunk index. Finding the chunk that contains a name used
    # to scan every chunk with a regex for every entity (O(entities × chunks));
    # now only the chunks sharing the name's first word are tested.
    chunk_words: Dict[str, List[int]] = {}
    for position, (chunk_id_value, content) in enumerate(chunk_rows):
        if not content:
            continue
        for word in set(re.findall(r"\w+", content.lower())):
            chunk_words.setdefault(word, []).append(position)

    text_window = text[:400_000]
    text_lower = text_window.lower()
    text_collapsed = re.sub(r"\s+", " ", text_lower)
    mention_rows: List[Dict[str, Any]] = []
    for entity in unique_entities:
        name = entity.name or ""
        if not name.strip():
            continue
        normalised_name = " ".join(name.split()).lower()
        # A generated node name ("Observation <activity> 1.1 01 baseline")
        # usually does not appear in the text at all. The word-boundary pattern
        # only allows whitespace between the name's tokens, so a whitespace-
        # collapsed substring check rejects absent names in C before compiling
        # or running a regex over 400k characters.
        if normalised_name not in text_collapsed:
            continue
        first_word = name.split()[0].lower()
        if first_word not in text_lower:
            continue
        pattern = _word_boundary_pattern(name)
        matches = list(pattern.finditer(text_window))
        if not matches:
            continue
        first = matches[0]
        snippet = text_window[max(0, first.start() - 40) : first.end() + 40].strip()
        chunk_id = None
        candidate_positions = sorted(set(chunk_words.get(first_word) or []))
        for position in candidate_positions:
            content = chunk_rows[position][1]
            if content and pattern.search(content):
                chunk_id = chunk_rows[position][0]
                break
        mention_rows.append(
            {
                "id": new_id("kbm"),
                "instance_id": instance.id,
                "entity_id": entity.id,
                "document_id": doc.id,
                "chunk_id": chunk_id,
                "occurrence": len(matches),
                "snippet": snippet[:500],
            }
        )
    if mention_rows:
        _insert_rows(db, KBEntityMention, mention_rows, ignore_conflicts=True)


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


def _candidate_signature(kind: str, item: Dict[str, Any]) -> Tuple[Any, ...]:
    """Stable identity of a candidate across re-extractions and reorderings."""
    kind = str(kind or "").strip().lower()
    item = item if isinstance(item, dict) else {}
    if kind == "entity":
        return (
            "entity",
            _normalise(str(item.get("name") or "")),
            str(item.get("entity_type") or ""),
        )
    if kind == "triple":
        return (
            "triple",
            _normalise(str(item.get("subject") or "")),
            str(item.get("predicate") or ""),
            _normalise(str(item.get("object") or "")),
            str(item.get("subject_type") or ""),
            str(item.get("object_type") or ""),
        )
    if kind == "property":
        return (
            "property",
            _normalise(str(item.get("entity") or "")),
            str(item.get("entity_type") or ""),
            str(item.get("property") or ""),
            _normalise(str(item.get("value") or "")),
        )
    return ("unknown", repr(item))


def _evidence_from_item(item: Any) -> Dict[str, Any]:
    """Evidence/provenance fields carried by an extracted fact or candidate."""
    if not isinstance(item, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in (
        "evidence",
        "evidence_status",
        "evidence_method",
        "chunk_index",
        "origin",
        "valid_from",
        "valid_until",
    ):
        value = item.get(key)
        if value is None:
            continue
        if key == "chunk_index":
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        out[key] = value
    return out


def _restored_signatures(meta: Dict[str, Any]) -> set:
    signatures = set()
    for override in (meta or {}).get("restored_rejections") or []:
        if not isinstance(override, dict):
            continue
        candidate = override.get("candidate")
        if isinstance(candidate, dict):
            signatures.add(
                _candidate_signature(str(override.get("kind") or ""), candidate)
            )
    return signatures


def _apply_restored_rejections_to_result(result: Any, meta: Dict[str, Any]) -> Any:
    """Re-inject curator-restored rejection overrides into a fresh extraction.

    A restored candidate is a curator's decision that the validation heuristic
    was wrong for that candidate. Re-extraction must honour it: the candidate is
    appended to the accepted lists and removed from the rejected list before the
    payload (and its stats) are stored.
    """
    overrides = list((meta or {}).get("restored_rejections") or [])
    if not overrides:
        return result
    restored = set()
    for override in overrides:
        if not isinstance(override, dict):
            continue
        kind = str(override.get("kind") or "").strip().lower()
        candidate = override.get("candidate")
        if not isinstance(candidate, dict):
            continue
        signature = _candidate_signature(kind, candidate)
        restored.add(signature)
        if kind == "entity":
            target = result.entities
        elif kind == "triple":
            target = result.triples
        elif kind == "property":
            target = result.properties
        else:
            continue
        if not any(
            isinstance(item, dict) and _candidate_signature(kind, item) == signature
            for item in target
        ):
            target.append(dict(candidate))
    if restored:
        kept = []
        for item in result.rejected:
            if isinstance(item, dict):
                candidate = item.get("candidate")
                kind = str(item.get("kind") or "").strip().lower()
                if isinstance(candidate, dict) and _candidate_signature(kind, candidate) in restored:
                    continue
            kept.append(item)
        result.rejected = kept
    return result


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
    keys: Optional[Sequence[str]] = None,
    key_values: Optional[Dict[str, Any]] = None,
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

    # An ontology identity key (owl:hasKey) is a stronger identity than a
    # display name: two documents may call the same activity/organisation by
    # different titles. A complete key matches an existing node directly and
    # also gives a new node a deterministic id.
    complete_keys = _complete_key_values(keys or [], key_values)
    if complete_keys:
        keyed = next(
            (
                c
                for c in candidates
                if _complete_key_values(keys or [], _entity_key_values(c, keys or []))
                == complete_keys
            ),
            None,
        )
        if keyed is None:
            keyed = db.get(KBEntity, _stable_entity_id(entity_type, complete_keys))
            if keyed is not None and (
                keyed.instance_id != instance.id or keyed.entity_type != entity_type
            ):
                keyed = None
        if keyed is not None:
            _merge_provenance(db, instance, keyed, provenance, confidence, actor)
            if keyed.name != name:
                _record_alias(keyed, name)
            if status == "proposed" and keyed.status == "mentioned":
                keyed.status = "proposed"
            if keyed not in candidates:
                candidates.append(keyed)
            db.flush()
            return keyed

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

    entity_provenance: Dict[str, Any] = {
        "documents": _source_document_ids(provenance),
        "sources": [provenance] if provenance else [],
        "orphaned_documents": [],
    }
    entity_kwargs: Dict[str, Any] = {}
    if complete_keys:
        entity_kwargs["id"] = _stable_entity_id(entity_type, complete_keys)
        entity_provenance["key"] = complete_keys
    entity = KBEntity(
        instance_id=instance.id,
        entity_type=entity_type,
        name=name,
        properties={},
        provenance=entity_provenance,
        confidence=confidence,
        status=status,
        low_confidence_merge=bool(best is not None and best_ratio >= 0.75),
        **entity_kwargs,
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
            review = _review_merge_candidate(
                name,
                best.name,
                entity_type,
                instance_id=instance.id,
                actor=actor,
                db=db,
            )
            if review.get("verdict") == "merge":
                fields = _merge_proposal_fields(
                    name, best.name, entity_type, best_ratio, review
                )
                db.add(
                    KBSuggestion(
                        instance_id=instance.id,
                        suggestion_type="entity_merge",
                        entity_type=entity_type,
                        title=f"Merge “{name}” into “{best.name}”",
                        summary=fields["summary"],
                        justification=fields["justification"],
                        confidence=round(best_ratio, 3),
                        payload={
                            "source_id": entity.id,
                            "source_name": name,
                            "source_type": entity_type,
                            "target_id": best.id,
                            "target_name": best.name,
                            "review": review,
                        },
                        entity_id=entity.id,
                    )
                )
            else:
                _audit(
                    db,
                    instance.id,
                    "merge_proposal_withheld",
                    actor=actor,
                    target_type="entity",
                    target_id=entity.id,
                    detail={
                        "source_name": name,
                        "target_name": best.name,
                        "target_id": best.id,
                        "entity_type": entity_type,
                        "similarity": round(best_ratio, 3),
                        "verdict": review.get("verdict"),
                        "rationale": review.get("rationale"),
                    },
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
    related when one contains the other, or when they differ by at most one
    ordinary word and no identifier token.

    Generated names broke the earlier "share a substantive token" rule: every
    "Transaction AME-RB unreferenced 12" shared "transaction", "ame-rb" and
    "unreferenced" with its siblings, so each proposed merging into the next.
    Names that differ only by an ordinal, or by an identifier-like token (one
    with a digit or a separator: `24-GOV-US-013`, `AME-RB`, `2025`), name
    different rows, not aliases, and must not be proposed as duplicates.
    """
    a, b = _normalise(left), _normalise(right)
    if not a or not b:
        return False
    if a == b:
        return True

    # Ordinal suffixes ("… 1" vs "… 2") distinguish records of the same shape;
    # they are siblings, not aliases. Checked before the substring test, because
    # "… 1" is a substring of "… 10".
    ordinal_trim = re.compile(r"\s+\d+$")
    if ordinal_trim.sub("", a) == ordinal_trim.sub("", b):
        return False

    if a in b or b in a:
        return True

    tokens_a = set(a.split())
    tokens_b = set(b.split())
    substantive = lambda tokens: {t for t in tokens if len(t) >= 3}
    if not (substantive(tokens_a) & substantive(tokens_b)):
        return False

    only_a = tokens_a - tokens_b
    only_b = tokens_b - tokens_a
    if not only_a and not only_b:
        return True

    def looks_like_identifier(token: str) -> bool:
        return bool(re.search(r"[0-9]", token) or re.search(r"[-_/]", token))

    if any(looks_like_identifier(t) for t in only_a | only_b):
        return False
    # An ordinary paraphrase changes at most one word on each side (plural,
    # spelling). Replacing one name with another (Costa Rica → Colombia) changes
    # more and is not a merge candidate.
    return len(only_a) <= 1 and len(only_b) <= 1


def _identifier_shaped_name(name: str) -> bool:
    """Whether a normalised name carries a record identifier rather than words.

    A token with a digit or a code separator (`24-gov-us-013`, `2025-cots`,
    `wash/water`, `kbi_...`) or a trailing ordinal (`kenya 2`) keys a record.
    Two names of that shape can be near-identical strings and still name
    different rows, and comparing a whole generated record family pairwise
    with SequenceMatcher is quadratic (12.5k observations against 11.8k
    existing ones is 149M comparisons for one file). Such names therefore
    match exactly, by declared alias and by ontology key only, and skip the
    fuzzy fallback; prose names keep it.
    """
    if not name:
        return False
    return any(re.search(r"[0-9/_]", token) for token in name.split())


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
    evidence_fields: Optional[Dict[str, Any]] = None,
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
    if evidence_fields:
        fact.update(evidence_fields)

    # Contradiction: overlapping validity (same date, or overlapping validity
    # windows), different value. Supersession: a period that ended before the
    # other starts is change over time, so the older fact is stale.
    for previous in history:
        if str(previous.get("value")) == str(value):
            previous.update({key: item for key, item in fact.items() if key != "value"})
            previous["stale"] = False
            properties[prop_name] = history
            entity.properties = properties
            db.flush()
            facts_lib.sync_property_facts(db, entity, prop_name, history)
            db.flush()
            return
        if _fact_rejected(previous):
            continue
        outcome, basis = _fact_conflict_or_stale(previous, fact)
        if outcome == "contradiction":
            _record_contradiction(
                db,
                instance,
                entity,
                prop_name,
                previous,
                fact,
                basis=basis or "same_date",
            )
        elif outcome == "stale":
            previous["stale"] = True
        elif outcome == "incoming_stale":
            fact["stale"] = True

    history.append(fact)
    properties[prop_name] = history
    entity.properties = properties
    db.flush()
    facts_lib.sync_property_facts(db, entity, prop_name, history)
    db.flush()


def _fact_rejected(fact: Dict[str, Any]) -> bool:
    """Whether a curator rejected this fact when arbitrating a contradiction."""
    return facts_lib.fact_arbitration(fact) == "rejected"


def _fact_interval(fact: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The validity window of a fact: explicit valid_from/valid_until, else its date."""
    start = fact.get("valid_from") or fact.get("date")
    end = fact.get("valid_until") or fact.get("date")
    return (
        str(start).strip() if start not in (None, "") else None,
        str(end).strip() if end not in (None, "") else None,
    )


def _intervals_overlap(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Whether two facts can both hold at the same time.

    A missing bound is open-ended. Two facts that carry no date at all overlap
    (the disagreement is real but undated).
    """
    left_start, left_end = _fact_interval(left)
    right_start, right_end = _fact_interval(right)
    if not any((left_start, left_end, right_start, right_end)):
        return True
    if left_start and right_end and left_start > right_end:
        return False
    if right_start and left_end and right_start > left_end:
        return False
    return True


def _fact_conflict_or_stale(
    previous: Dict[str, Any], incoming: Dict[str, Any]
) -> Tuple[Optional[str], Optional[str]]:
    """Classify the relation between two facts of one entity/property.

    Returns ``("contradiction", basis)``, ``("stale", None)`` (the previous fact
    is superseded), ``("incoming_stale", None)`` (the incoming fact is already
    superseded), ``("same", None)``, or ``(None, None)``.
    """
    if str(previous.get("value")) == str(incoming.get("value")):
        return ("same", None)
    has_intervals = any(
        previous.get(key) for key in ("valid_from", "valid_until")
    ) or any(incoming.get(key) for key in ("valid_from", "valid_until"))
    if has_intervals:
        if _intervals_overlap(previous, incoming):
            return ("contradiction", "overlapping_intervals")
        previous_start, previous_end = _fact_interval(previous)
        incoming_start, incoming_end = _fact_interval(incoming)
        if previous_end and incoming_start and previous_end < incoming_start:
            return ("stale", None)
        if incoming_end and previous_start and incoming_end < previous_start:
            return ("incoming_stale", None)
        return (None, None)
    previous_date = previous.get("date")
    incoming_date = incoming.get("date")
    if previous_date and incoming_date:
        if str(previous_date) == str(incoming_date):
            return ("contradiction", "same_date")
        if str(previous_date) < str(incoming_date):
            return ("stale", None)
    return (None, None)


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


# Stable conflict taxonomy stored in a contradiction suggestion payload. The
# `basis` says how the conflict was detected (same date, overlapping validity,
# single-valued relation, undated); the `conflict_kind` says what sort of
# disagreement a curator is looking at. Consumers group/filter on this code
# without parsing the human summary.
CONFLICT_KINDS = (
    "numerical_discrepancy",
    "temporal_inconsistency",
    "single_valued_conflict",
    "source_contradiction",
)


def _numeric_value(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).replace(",", "").replace("\u00a0", "").strip()
    match = re.fullmatch(
        r"[+-]?\d+(?:\.\d+)?\s*(?:%|percent|people|persons|usd|eur|usd\s*million|million)?",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    try:
        return float(re.match(r"[+-]?\d+(?:\.\d+)?", text).group(0))
    except (AttributeError, ValueError):
        return None


def conflict_kind_for(basis: str, facts: Sequence[Dict[str, Any]]) -> str:
    """Classify a contradiction from its detection basis and values."""
    if basis == "single_valued_relation":
        return "single_valued_conflict"
    if basis == "overlapping_intervals":
        return "temporal_inconsistency"
    values = [fact.get("value") for fact in facts or [] if isinstance(fact, dict)]
    numbers = [_numeric_value(value) for value in values]
    if len(values) >= 2 and all(number is not None for number in numbers):
        if len(set(numbers)) > 1:
            return "numerical_discrepancy"
    return "source_contradiction"


def _contradiction_suggestion(
    instance: KBInstance,
    entity: KBEntity,
    prop_name: str,
    facts: Sequence[Dict[str, Any]],
    *,
    basis: str,
    confidence: float,
    conflict_kind: Optional[str] = None,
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
    elif basis == "overlapping_intervals":
        lead = "Sources disagree for overlapping validity periods"
    elif basis == "single_valued_relation":
        lead = "Sources disagree on the object of a single-valued relation"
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
                "Same entity, same property, overlapping validity periods, different values."
                if basis == "overlapping_intervals"
                else (
                "The ontology declares this relation single-valued; independent "
                "documents attach different objects to the same subject."
                if basis == "single_valued_relation"
                else (
                    "Same entity, same property, different values. No source states a "
                    "validity date, so this may be a change over time rather than a "
                    "disagreement."
                )
                )
            )
        ),
        confidence=confidence,
        payload={
            "entity_id": entity.id,
            "property": prop_name,
            "facts": list(facts),
            "options": options,
            "basis": basis,
            "conflict_kind": conflict_kind
            if conflict_kind in CONFLICT_KINDS
            else conflict_kind_for(basis, facts),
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
        if row.status == "reverted":
            # A reverted arbitration puts the disagreement back in the graph;
            # it must be reviewable again rather than hidden behind the undo.
            continue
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
    *,
    basis: str = "same_date",
    confidence: Optional[float] = None,
) -> None:
    """Queue a disagreement seen while indexing a new fact."""
    # Two values from the same document are the extractor disagreeing with
    # itself, not two sources disagreeing — the same policy the scan applies
    # (``doc_count < 2`` is suppressed there). IATI's *period* observations and
    # repeated aid-type elements produce exactly this shape: one document
    # carries several values for a property the ontology calls single-valued,
    # and recording each pair queued 120k questions no curator could answer.
    existing_doc = str(existing.get("source_document_id") or "")
    incoming_doc = str(incoming.get("source_document_id") or "")
    if existing_doc and existing_doc == incoming_doc:
        return
    if _contradiction_known(db, instance, entity, prop_name, [existing, incoming]):
        return
    if confidence is None:
        confidence = 0.95 if basis in {"same_date", "overlapping_intervals"} else 0.7
    suggestion = _contradiction_suggestion(
        instance,
        entity,
        prop_name,
        [existing, incoming],
        basis=basis,
        confidence=confidence,
    )
    db.add(suggestion)
    _audit(
        db,
        instance.id,
        "contradiction_detected",
        actor="system",
        target_type="entity",
        target_id=entity.id,
        detail={
            "property": prop_name,
            "basis": basis,
            "conflict_kind": (suggestion.payload or {}).get("conflict_kind"),
        },
    )


def _entity_property_facts(entity: KBEntity) -> Dict[str, List[Dict[str, Any]]]:
    """The property history, keeping only entries that are fact records."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for prop, raw in (entity.properties or {}).items():
        values = raw if isinstance(raw, list) else [raw]
        facts = [
            value
            for value in values
            if isinstance(value, dict) and not _fact_rejected(value)
        ]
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


def _find_fact_contradictions_sql(
    db: Session, instance: KBInstance
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Contradiction scan over the normalised ``kb_facts`` table.

    The aggregation (one row per entity/property with distinct value, source
    and date counts) runs in SQL; only candidate rows are expanded. The old
    path loaded every entity and parsed every JSON property history in Python.
    """
    from sqlalchemy import text as sql

    rows = db.execute(
        sql(
            """
            SELECT f.entity_id,
                   f.entity_type,
                   f.property,
                   COUNT(DISTINCT f.value_text) AS value_count,
                   COUNT(DISTINCT CASE WHEN f.source_document_id <> ''
                                       THEN f.source_document_id END) AS doc_count,
                   COUNT(*) AS fact_count,
                   SUM(CASE WHEN f.fact_date <> '' THEN 1 ELSE 0 END) AS dated_count,
                   COUNT(DISTINCT CASE WHEN f.fact_date <> ''
                                       THEN f.fact_date END) AS distinct_dates,
                   SUM(CASE WHEN COALESCE(f.valid_from, '') <> ''
                                 OR COALESCE(f.valid_until, '') <> ''
                            THEN 1 ELSE 0 END) AS interval_count
            FROM kb_facts f
            JOIN kb_entities e ON e.id = f.entity_id
            WHERE f.instance_id = :iid AND e.status NOT IN ('rejected')
              AND COALESCE(f.arbitration, '') <> 'rejected'
            GROUP BY f.entity_id, f.entity_type, f.property
            """
        ),
        {"iid": instance.id},
    ).mappings().all()

    # Shape per (entity_type, property): how many entities carry it, how many
    # have more than one value, and the largest value set on one entity.
    shape: Dict[Tuple[str, str], List[int]] = {}
    for row in rows:
        key = (row["entity_type"], row["property"])
        stats = shape.setdefault(key, [0, 0, 0])
        stats[0] += 1
        if row["value_count"] > 1:
            stats[1] += 1
        stats[2] = max(stats[2], int(row["value_count"]))

    suppressed = {"multi_valued": 0, "single_source": 0, "superseded": 0}
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        if int(row["value_count"]) < 2:
            continue
        carriers, multi, largest = shape.get((row["entity_type"], row["property"]), (0, 0, 0))
        if (
            carriers >= MULTIVALUED_MIN_CARRIERS
            and multi / carriers >= MULTIVALUED_SHARE
        ) or largest >= MULTIVALUED_MIN_VALUES:
            suppressed["multi_valued"] += 1
            continue
        if int(row["doc_count"]) < 2:
            suppressed["single_source"] += 1
            continue
        fact_count = int(row["fact_count"])
        dated_count = int(row["dated_count"])
        has_intervals = int(row.get("interval_count") or 0) > 0
        if has_intervals:
            # Decided after representatives are loaded: overlapping validity
            # windows contradict, disjoint windows are a change over time.
            basis, confidence = "", 0.0
        elif dated_count == fact_count:
            if int(row["distinct_dates"]) != 1:
                suppressed["superseded"] += 1
                continue
            basis, confidence = "same_date", 0.95
        else:
            basis, confidence = "undated", 0.7

        entity = db.get(KBEntity, row["entity_id"])
        if entity is None:
            continue
        fact_rows = db.execute(
            sql(
                """
                SELECT value_text, datatype, fact_date, source_document_id,
                       source_title, source_url, confidence, stale, orphaned,
                       valid_from, valid_until
                FROM kb_facts
                WHERE entity_id = :eid AND property = :prop
                ORDER BY fact_date, value_text
                """
            ),
            {"eid": row["entity_id"], "prop": row["property"]},
        ).mappings().all()
        representatives: List[Dict[str, Any]] = []
        seen_values: set = set()
        for fact_row in fact_rows:
            text_value = _fact_value_text(fact_row["value_text"])
            if not text_value or text_value in seen_values:
                continue
            seen_values.add(text_value)
            representatives.append(
                {
                    "value": fact_row["value_text"],
                    "datatype": fact_row["datatype"],
                    "date": fact_row["fact_date"] or None,
                    "source_document_id": fact_row["source_document_id"] or None,
                    "source_title": fact_row["source_title"],
                    "source_url": fact_row["source_url"],
                    "confidence": fact_row["confidence"],
                    "stale": fact_row["stale"],
                    "orphaned": fact_row["orphaned"],
                    "valid_from": fact_row["valid_from"] or None,
                    "valid_until": fact_row["valid_until"] or None,
                }
            )
        if has_intervals:
            overlapping = any(
                _intervals_overlap(representatives[left], representatives[right])
                for left in range(len(representatives))
                for right in range(left + 1, len(representatives))
            )
            if not overlapping:
                suppressed["superseded"] += 1
                continue
            basis, confidence = "overlapping_intervals", 0.92
        candidates.append(
            {
                "entity": entity,
                "property": row["property"],
                "facts": representatives,
                "basis": basis,
                "confidence": confidence,
                "conflict_kind": conflict_kind_for(basis, representatives),
            }
        )
    return candidates, suppressed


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

    When normalised ``kb_facts`` rows exist they are queried in SQL; a database
    whose entities still only carry the JSON history (a test fixture, or a
    database before the backfill) falls back to reading that history.
    """
    from app.models.sql.kb import KBFact

    try:
        has_rows = (
            db.query(KBFact.id)
            .filter(KBFact.instance_id == instance.id)
            .first()
            is not None
        )
    except Exception:
        has_rows = False
    if has_rows:
        return _find_fact_contradictions_sql(db, instance)
    return _find_fact_contradictions_from_json(db, instance)


# Cardinality from the subject's point of view: many-to-one and one-to-one mean
# each subject points at one object; one-to-many and many-to-many do not.
_SINGLE_VALUED_CARDINALITIES = {
    "one-to-one", "many-to-one", "functional", "one", "1", "1:1", "n:1",
}


def find_relationship_contradictions(
    db: Session, instance: KBInstance
) -> List[Dict[str, Any]]:
    """Subjects that hold more than one object for a single-valued relation.

    The ontology declares each object property with ``from``/``to`` and a
    ``cardinality``. A ``many-to-many`` relation may legitimately have several
    objects; a one-to-one/one-to-many/functional relation with two distinct
    objects on the same subject is a disagreement between sources. Only
    predicates the ontology marks single-valued are checked, and only with
    edges backed by at least two distinct source documents (the same rule as
    property facts: one document disagreeing with itself is an extraction
    defect, not a source contradiction).
    """
    document = ontology_document(db, instance.id)
    single_valued = {
        str(rel.get("name"))
        for rel in document.get("relationships") or []
        if isinstance(rel, dict)
        and rel.get("name")
        and str(rel.get("cardinality") or "").strip().lower()
        in _SINGLE_VALUED_CARDINALITIES
        and not rel.get("symmetric")
    }
    if not single_valued:
        return []
    rows = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance.id,
            KBRelationship.predicate.in_(sorted(single_valued)),
            KBRelationship.status != "rejected",
        )
        .all()
    )
    by_subject: Dict[Tuple[str, str], List[KBRelationship]] = {}
    for row in rows:
        by_subject.setdefault((row.subject_id, row.predicate), []).append(row)

    candidates: List[Dict[str, Any]] = []
    for (subject_id, predicate), edges in by_subject.items():
        objects = {edge.object_id for edge in edges}
        if len(objects) < 2:
            continue
        documents: set = set()
        for edge in edges:
            for doc_id in (edge.provenance or {}).get("documents") or []:
                documents.add(doc_id)
        if len(documents) < 2:
            continue
        subject = db.get(KBEntity, subject_id)
        if subject is None or subject.status == "rejected":
            continue
        facts: List[Dict[str, Any]] = []
        for edge in edges:
            target = db.get(KBEntity, edge.object_id)
            if target is None:
                continue
            provenance = edge.provenance or {}
            doc_ids = [doc_id for doc_id in (provenance.get("documents") or []) if doc_id]
            facts.append(
                {
                    "value": target.name,
                    "object_id": target.id,
                    "object_type": target.entity_type,
                    "datatype": "entity",
                    "date": None,
                    "source_document_id": doc_ids[0] if doc_ids else None,
                    "source_title": None,
                    "source_url": None,
                    "confidence": edge.confidence,
                    "stale": False,
                    "orphaned": False,
                }
            )
        if len({fact["value"] for fact in facts}) < 2:
            continue
        candidates.append(
            {
                "entity": subject,
                "property": predicate,
                "facts": facts,
                "basis": "single_valued_relation",
                "confidence": 0.85,
                "kind": "relationship",
                "cardinality": "single-valued",
                "conflict_kind": "single_valued_conflict",
            }
        )
    return candidates


def _find_fact_contradictions_from_json(
    db: Session, instance: KBInstance
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Fallback for entities with JSON property history and no ``kb_facts`` rows."""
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

            # One representative per value: the queue shows each statement, and
            # duplicates from repeated ingestion add nothing to the decision.
            representatives = [entries[0] for entries in grouped.values()]
            has_intervals = any(
                fact.get("valid_from") or fact.get("valid_until") for fact in facts
            )
            if has_intervals:
                overlapping = any(
                    _intervals_overlap(representatives[left], representatives[right])
                    for left in range(len(representatives))
                    for right in range(left + 1, len(representatives))
                )
                if not overlapping:
                    suppressed["superseded"] += 1
                    continue
                basis, confidence = "overlapping_intervals", 0.92
            else:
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
            candidates.append(
                {
                    "entity": entity,
                    "property": prop,
                    "facts": representatives,
                    "basis": basis,
                    "confidence": confidence,
                    "conflict_kind": conflict_kind_for(basis, representatives),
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
                    KBRelationship.status != "rejected",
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
        review = payload.get("review") if isinstance(payload.get("review"), dict) else None
        review_verdict = str((review or {}).get("verdict") or "unreviewed")
        checks = [
            {"label": "Target entity", "value": str(payload.get("target_name") or "—"), "detail": "The entity that survives the merge."},
            {"label": "Target documents", "value": str(len(evidence)), "detail": "Evidence already attached to the target."},
            {"label": "Rule", "value": "similarity band", "detail": suggestion.justification or ""},
            {
                "label": "Second-turn review",
                "value": review_verdict,
                "detail": str((review or {}).get("rationale") or "No model review recorded for this candidate."),
            },
        ]
        if review_verdict != "merge":
            caveats.append(
                "This proposal predates second-turn model review or was queued while "
                "review was off; the similarity alone does not confirm the merge."
            )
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
        conflict_kind = payload.get("conflict_kind") or conflict_kind_for(basis, facts)
        if basis == "overlapping_intervals":
            trigger = (
                f"Two sources state different values for '{payload.get('property')}' on "
                f"'{subject}' for overlapping validity periods."
            )
            confidence_basis = (
                "0.95: the conflict is observed inside an overlapping validity period. "
                "Confidence is in the detection, not in either value."
            )
            same_date_check = "overlapping validity periods"
        elif basis == "same_date":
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
        if basis not in {"same_date", "overlapping_intervals"}:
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
            {"label": "Conflict kind", "value": conflict_kind, "detail": "Stable conflict taxonomy code for filtering and grouping."},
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
    relationship_candidates = find_relationship_contradictions(db, instance)
    if relationship_candidates:
        contradiction_candidates = list(contradiction_candidates) + list(relationship_candidates)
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
            conflict_kind=candidate.get("conflict_kind"),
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
    chosen_value: Optional[Any] = None,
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
        _apply_suggestion(
            db, instance, suggestion, actor=actor, auto=False,
            chosen_value=chosen_value, reason=reason,
        )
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


_FACT_ARBITRATION_KEYS = (
    "arbitrated",
    "arbitration",
    "arbitration_suggestion_id",
    "arbitrated_at",
    "arbitrated_by",
    "arbitration_reason",
)


def _fact_arbitration_key(fact: Dict[str, Any]) -> Tuple[str, str, str]:
    return (
        str(fact.get("value")),
        str(fact.get("source_document_id") or ""),
        str(fact.get("date") or ""),
    )


def _clear_fact_arbitration(fact: Dict[str, Any]) -> None:
    for key in _FACT_ARBITRATION_KEYS:
        fact.pop(key, None)


def _snapshot_property_arbitration(history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    snapshot: List[Dict[str, Any]] = []
    for index, fact in enumerate(history):
        if not isinstance(fact, dict):
            continue
        snapshot.append(
            {
                "index": index,
                "key": list(_fact_arbitration_key(fact)),
                "fields": {
                    key: fact[key] for key in _FACT_ARBITRATION_KEYS if key in fact
                },
            }
        )
    return snapshot


def _restore_property_arbitration(
    history: List[Dict[str, Any]],
    snapshot: List[Dict[str, Any]],
    suggestion_id: str,
) -> None:
    """Undo this suggestion's arbitration on a property history.

    Restores the exact prior arbitration fields where a snapshot exists; a fact
    that did not exist when the decision was made (or an older suggestion with
    no snapshot) is cleared only if it carries this suggestion's id.
    """
    by_index = {
        int(entry.get("index")): entry
        for entry in snapshot or []
        if isinstance(entry, dict) and entry.get("index") is not None
    }
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for entry in snapshot or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), list):
            continue
        key = tuple(str(part) for part in entry["key"])
        if len(key) == 3:
            by_key[key] = entry
    for index, fact in enumerate(history):
        if not isinstance(fact, dict):
            continue
        entry = by_index.get(index)
        if entry is not None and tuple(entry.get("key") or []) != _fact_arbitration_key(fact):
            entry = None
        if entry is None:
            entry = by_key.get(_fact_arbitration_key(fact))
        if entry is not None:
            _clear_fact_arbitration(fact)
            fact.update(entry.get("fields") or {})
        elif fact.get("arbitration_suggestion_id") == suggestion_id:
            _clear_fact_arbitration(fact)


def _apply_relationship_arbitration(
    db: Session,
    instance: KBInstance,
    suggestion: KBSuggestion,
    payload: Dict[str, Any],
    *,
    chosen: Any,
    actor: str,
    reason: Optional[str],
    basis: str,
) -> None:
    """Record a curator's choice between conflicting single-valued edges.

    The winning edge is marked ``confirmed`` and the losing edge(s) ``rejected``
    in the graph itself, with the decision (suggestion id, actor, reason, time)
    in each edge's provenance. Rejected edges stay in the table as auditable
    history and are ignored by contradiction scans and evidence readers until a
    revert restores the snapshot.
    """
    entity = db.get(KBEntity, payload.get("entity_id"))
    if entity is None:
        raise ValueError("The entity for this contradiction no longer exists")
    predicate = str(payload.get("property") or "")
    if not predicate:
        raise ValueError("Contradiction payload names no relationship")

    facts = [fact for fact in (payload.get("facts") or []) if isinstance(fact, dict)]
    chosen_fact = next(
        (
            fact
            for fact in facts
            if str(fact.get("value")) == str(chosen)
            or (fact.get("object_id") and str(fact.get("object_id")) == str(chosen))
        ),
        None,
    )
    if chosen_fact is None:
        raise ValueError("Chosen value does not match any recorded relationship")
    chosen_object_id = chosen_fact.get("object_id")
    if not chosen_object_id:
        # Older payloads may carry only the target name; resolve it.
        name = str(chosen_fact.get("value") or chosen)
        query = db.query(KBEntity).filter(
            KBEntity.instance_id == instance.id, KBEntity.name == name
        )
        if chosen_fact.get("object_type"):
            query = query.filter(KBEntity.entity_type == chosen_fact["object_type"])
        target = query.first()
        if target is None:
            raise ValueError("The chosen relationship target no longer exists")
        chosen_object_id = target.id
    object_ids = {
        str(fact.get("object_id"))
        for fact in facts
        if fact.get("object_id")
    }
    object_ids.add(str(chosen_object_id))

    subject_edges = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance.id,
            KBRelationship.subject_id == entity.id,
            KBRelationship.predicate == predicate,
            KBRelationship.object_id.in_(sorted(object_ids)),
        )
        .all()
    )
    if not subject_edges:
        raise ValueError("No matching relationships exist for this contradiction")

    # Symmetric relations and declared inverse relations mirror the same fact in
    # the reverse direction; they must follow the same decision or the graph
    # would contradict itself.
    ontology = ontology_document(db, instance.id)
    relation_index = extraction_lib.relation_index(ontology)
    relation = relation_index.get(predicate) or {}
    inverse_names = set()
    if relation.get("inverse_of"):
        inverse_names.add(str(relation["inverse_of"]))
    for name, other in relation_index.items():
        if other.get("inverse_of") == predicate:
            inverse_names.add(str(name))

    decisions: List[Tuple[KBRelationship, bool]] = []
    seen_edges: set = set()
    for edge in subject_edges:
        is_chosen = edge.object_id == chosen_object_id
        if edge.id not in seen_edges:
            seen_edges.add(edge.id)
            decisions.append((edge, is_chosen))
        if relation.get("symmetric") or inverse_names:
            reciprocal_predicates = set(inverse_names)
            if relation.get("symmetric"):
                reciprocal_predicates.add(predicate)
            reciprocals = (
                db.query(KBRelationship)
                .filter(
                    KBRelationship.instance_id == instance.id,
                    KBRelationship.subject_id == edge.object_id,
                    KBRelationship.object_id == edge.subject_id,
                    KBRelationship.predicate.in_(sorted(reciprocal_predicates)),
                    KBRelationship.status != "rejected",
                )
                .all()
            )
            for reciprocal in reciprocals:
                if reciprocal.id not in seen_edges:
                    seen_edges.add(reciprocal.id)
                    decisions.append((reciprocal, is_chosen))

    now_iso = iso(now())
    snapshot = [
        {
            "id": edge.id,
            "status": edge.status,
            "arbitration": (edge.provenance or {}).get("arbitration"),
        }
        for edge, _ in decisions
    ]
    for edge, is_chosen in decisions:
        edge.status = "confirmed" if is_chosen else "rejected"
        prov = dict(edge.provenance or {})
        prov["arbitration"] = {
            "suggestion_id": suggestion.id,
            "decision": "chosen" if is_chosen else "rejected",
            "arbitrated_at": now_iso,
            "arbitrated_by": actor,
            "reason": reason,
        }
        edge.provenance = prov

    rejected_values = sorted(
        {
            str(fact.get("value"))
            for fact in facts
            if str(fact.get("value")) != str(chosen_fact.get("value"))
        }
    )
    payload["chosen_value"] = chosen_fact.get("value", chosen)
    payload["arbitration"] = {
        "kind": "relationship",
        "entity_id": entity.id,
        "property": predicate,
        "chosen_value": payload["chosen_value"],
        "chosen_object_id": chosen_object_id,
        "rejected_values": rejected_values,
        "basis": basis,
        "applied_at": now_iso,
        "applied_by": actor,
        "reason": reason,
        "previous": snapshot,
    }
    suggestion.payload = payload
    _audit(
        db,
        instance.id,
        "contradiction_resolved",
        actor=actor,
        target_type="entity",
        target_id=entity.id,
        detail={
            "suggestion_id": suggestion.id,
            "kind": "relationship",
            "property": predicate,
            "chosen_value": payload["chosen_value"],
            "rejected_values": rejected_values,
            "basis": basis,
        },
    )


def _apply_contradiction_decision(
    db: Session,
    instance: KBInstance,
    suggestion: KBSuggestion,
    *,
    chosen: Any,
    actor: str,
    reason: Optional[str],
) -> None:
    """Record a contradiction curation in the graph and in the suggestion."""
    payload = dict(suggestion.payload or {})
    basis = str(payload.get("basis") or "undated")
    if chosen is None:
        raise ValueError(
            "Choose which value to keep before accepting a contradiction"
        )
    if basis == "single_valued_relation":
        _apply_relationship_arbitration(
            db, instance, suggestion, payload,
            chosen=chosen, actor=actor, reason=reason, basis=basis,
        )
        return

    entity = db.get(KBEntity, payload.get("entity_id"))
    if entity is None:
        raise ValueError("The entity for this contradiction no longer exists")
    prop_name = str(payload.get("property") or "")
    if not prop_name:
        raise ValueError("Contradiction payload names no property")
    # Deep-copy the JSON value before mutating nested fact dicts: a shallow copy
    # shares those dicts with SQLAlchemy's loaded value, so the column can appear
    # unchanged and the UPDATE is skipped (the indexed kb_facts rows would move
    # while the entity's own history stayed stale).
    properties = copy.deepcopy(entity.properties or {})
    history = list(properties.get(prop_name) or [])
    matched_fact = next(
        (
            fact
            for fact in history
            if isinstance(fact, dict) and str(fact.get("value")) == str(chosen)
        ),
        None,
    )
    if matched_fact is None:
        raise ValueError("Chosen value does not match any recorded fact")
    chosen_value = matched_fact.get("value")

    snapshot = _snapshot_property_arbitration(history)
    now_iso = iso(now())
    rejected_values: List[str] = []
    for fact in history:
        if not isinstance(fact, dict):
            continue
        is_chosen = str(fact.get("value")) == str(chosen)
        fact["arbitrated"] = is_chosen
        fact["arbitration"] = "chosen" if is_chosen else "rejected"
        fact["arbitration_suggestion_id"] = suggestion.id
        fact["arbitrated_at"] = now_iso
        fact["arbitrated_by"] = actor
        if reason:
            fact["arbitration_reason"] = reason
        else:
            fact.pop("arbitration_reason", None)
        if not is_chosen:
            text = _fact_value_text(fact.get("value"))
            if text and text not in rejected_values:
                rejected_values.append(text)

    properties[prop_name] = history
    entity.properties = properties
    db.flush()
    facts_lib.sync_property_facts(db, entity, prop_name, history)
    db.flush()

    payload["chosen_value"] = chosen_value
    payload["arbitration"] = {
        "kind": "property",
        "entity_id": entity.id,
        "property": prop_name,
        "chosen_value": chosen_value,
        "rejected_values": sorted(rejected_values),
        "basis": basis,
        "applied_at": now_iso,
        "applied_by": actor,
        "reason": reason,
        "previous": snapshot,
    }
    suggestion.payload = payload
    _audit(
        db,
        instance.id,
        "contradiction_resolved",
        actor=actor,
        target_type="entity",
        target_id=entity.id,
        detail={
            "suggestion_id": suggestion.id,
            "kind": "property",
            "property": prop_name,
            "chosen_value": chosen_value,
            "rejected_values": sorted(rejected_values),
            "basis": basis,
            "reason": reason,
        },
    )


def _revert_contradiction(
    db: Session,
    instance: KBInstance,
    suggestion: KBSuggestion,
    *,
    actor: str,
    reason: Optional[str],
) -> None:
    """Undo an applied contradiction arbitration in the graph."""
    payload = dict(suggestion.payload or {})
    arbitration = payload.get("arbitration") or {}
    kind = arbitration.get("kind") or (
        "relationship" if payload.get("basis") == "single_valued_relation" else "property"
    )
    if kind == "relationship":
        previous = arbitration.get("previous") or []
        restored = 0
        for entry in previous:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            edge = db.get(KBRelationship, entry["id"])
            if edge is None:
                continue
            edge.status = entry.get("status") or "proposed"
            prov = dict(edge.provenance or {})
            prior = entry.get("arbitration")
            if prior is None:
                prov.pop("arbitration", None)
            else:
                prov["arbitration"] = prior
            edge.provenance = prov
            restored += 1
        _audit(
            db,
            instance.id,
            "contradiction_reverted",
            actor=actor,
            target_type="entity",
            target_id=payload.get("entity_id"),
            detail={
                "suggestion_id": suggestion.id,
                "kind": "relationship",
                "property": payload.get("property"),
                "restored": restored,
                "reason": reason,
            },
        )
        return

    entity = db.get(KBEntity, payload.get("entity_id"))
    prop_name = str(payload.get("property") or "")
    if entity is not None and prop_name:
        properties = copy.deepcopy(entity.properties or {})
        history = list(properties.get(prop_name) or [])
        _restore_property_arbitration(
            history, arbitration.get("previous") or [], suggestion.id
        )
        properties[prop_name] = history
        entity.properties = properties
        db.flush()
        facts_lib.sync_property_facts(db, entity, prop_name, history)
        db.flush()
    _audit(
        db,
        instance.id,
        "contradiction_reverted",
        actor=actor,
        target_type="entity",
        target_id=payload.get("entity_id"),
        detail={
            "suggestion_id": suggestion.id,
            "kind": "property",
            "property": prop_name,
            "reason": reason,
        },
    )


def _apply_suggestion(
    db: Session, instance: KBInstance, suggestion: KBSuggestion, *, actor: str, auto: bool,
    chosen_value: Optional[Any] = None,
    reason: Optional[str] = None,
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
        # chosen value in the graph (and its indexed fact/edge rows) without
        # destroying the rejected fact; the rejected side is marked rejected so
        # readers ignore it while the decision stays auditable and reversible.
        chosen = chosen_value if chosen_value is not None else payload.get("chosen_value")
        _apply_contradiction_decision(
            db, instance, suggestion, chosen=chosen, actor=actor, reason=reason
        )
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
    elif suggestion.suggestion_type == "contradiction":
        _revert_contradiction(db, instance, suggestion, actor=actor, reason=reason)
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
                db.flush()
                _materialize_ontology_terms(
                    db, instance.id, new_version, (previous.document or {}) if previous else {}
                )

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
        # A new card starts with no explicit section links; the render falls
        # back to the keyword/neighbourhood heuristic until a curator binds it.
        rendered = {**rendered, "links": []}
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
        # A section's explicit graph links survive a card update: the curator's
        # binding to nodes and properties is not re-derived from the template.
        stored_links = list((sections.get(key) or {}).get("links") or [])
        definition = {**section, "links": stored_links}
        # Same reasoning as card creation: an update runs inside a review action.
        rendered = _render_section(db, instance, entity, definition, narrative=False)
        rendered = {**rendered, "links": stored_links}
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


def _finish_facts_render(
    name: str,
    section: Dict[str, Any],
    lines: List[str],
    source_documents: List[str],
    stale_facts: List[str],
) -> Dict[str, Any]:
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


def _linked_fact_lines(
    db: Session, instance: KBInstance, links: List[Dict[str, Any]]
) -> Tuple[List[str], List[str], List[str]]:
    """Deterministic facts from explicit section links, in the same line style.

    A section whose links are set is rendered from exactly those nodes and
    properties — no keyword guessing, no neighbourhood walk. That is what makes
    a link a real curation decision: the section says what the curator told it
    to say. A property link reads only that property; a node link reads every
    property of the node plus its direct graph edges.
    """
    lines: List[str] = []
    source_documents: List[str] = []
    stale_facts: List[str] = []
    seen_lines: set = set()

    def add_line(line: str) -> None:
        if line in seen_lines:
            return
        seen_lines.add(line)
        lines.append(line)

    def add_source(doc_id: Optional[str]) -> None:
        if doc_id and doc_id not in source_documents:
            source_documents.append(doc_id)

    for link in links:
        entity = db.get(KBEntity, link.get("entity_id"))
        if entity is None or entity.instance_id != instance.id:
            continue
        prop = link.get("property")
        is_primary = entity.id == link.get("_primary_entity_id")
        prefix = "" if is_primary else f"{entity.name} · "

        if prop:
            history = (entity.properties or {}).get(prop) or []
            entries = history if isinstance(history, list) else [history]
            for fact in entries:
                if not isinstance(fact, dict) or _fact_rejected(fact):
                    continue
                date = fact.get("date") or "undated"
                title = fact.get("source_title") or "source document"
                stale = " **(stale — superseded by a newer dated fact)**" if fact.get("stale") else ""
                if fact.get("orphaned"):
                    stale += " **(orphaned — source left the registry)**"
                add_line(
                    f"- **{prefix}{prop}**: {fact.get('value')} ({date}; {title}){stale}"
                )
                add_source(fact.get("source_document_id"))
                if fact.get("stale"):
                    stale_facts.append(f"{entity.name}.{prop}")
            continue

        # A node link: every recorded property and every direct edge.
        for prop_name, history in (entity.properties or {}).items():
            entries = history if isinstance(history, list) else [history]
            for fact in entries:
                if not isinstance(fact, dict) or _fact_rejected(fact):
                    continue
                date = fact.get("date") or "undated"
                title = fact.get("source_title") or "source document"
                stale = " **(stale — superseded by a newer dated fact)**" if fact.get("stale") else ""
                if fact.get("orphaned"):
                    stale += " **(orphaned — source left the registry)**"
                add_line(f"- **{prefix}{prop_name}**: {fact.get('value')} ({date}; {title}){stale}")
                add_source(fact.get("source_document_id"))
                if fact.get("stale"):
                    stale_facts.append(f"{entity.name}.{prop_name}")

        relationships = (
            db.query(KBRelationship)
            .filter(
                KBRelationship.instance_id == instance.id,
                or_(
                    KBRelationship.subject_id == entity.id,
                    KBRelationship.object_id == entity.id,
                ),
                KBRelationship.status != "rejected",
            )
            .limit(40)
            .all()
        )
        for rel in relationships:
            outgoing = rel.subject_id == entity.id
            other = db.get(
                KBEntity, rel.object_id if outgoing else rel.subject_id
            )
            if other is None:
                continue
            direction = "→" if outgoing else "←"
            add_line(
                f"- **{entity.name}** {direction} **{rel.predicate}** "
                f"{other.entity_type}: **{other.name}**"
            )
            for doc_id in (rel.provenance or {}).get("documents") or []:
                add_source(doc_id)
        for doc_id in _docs_for_entity(db, instance.id, entity):
            add_source(doc_id)

    return lines, source_documents, stale_facts


def _render_section_facts(
    db: Session, instance: KBInstance, entity: KBEntity, section: Dict[str, Any]
) -> Dict[str, Any]:
    """Deterministic evidence rendering: the fallback when no model is reachable.

    This is what the card used to show for every section. It is accurate and
    unreadable: one line per graph edge and property. It stays because a card
    must still exist when the reasoning server is down, but it is now labelled
    ``mode = "evidence"`` so it is never mistaken for a summary.

    A section with explicit ``links`` is rendered from those links only — the
    keyword and neighbourhood heuristics below are the fallback for a section
    that has not been bound to graph nodes yet.
    """
    name = section.get("name") or "Section"
    keyword = _normalise(name)
    lines: List[str] = []
    source_documents: List[str] = []
    stale_facts: List[str] = []

    links = [
        link
        for link in (section.get("links") or [])
        if isinstance(link, dict) and link.get("entity_id")
    ]
    if links:
        resolved_links = [{**link, "_primary_entity_id": entity.id} for link in links]
        link_lines, link_sources, link_stale = _linked_fact_lines(
            db, instance, resolved_links
        )
        lines.extend(link_lines)
        source_documents.extend(link_sources)
        stale_facts.extend(link_stale)
        return _finish_facts_render(
            name, section, lines, source_documents, stale_facts
        )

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
            if _fact_rejected(fact):
                continue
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
                    KBRelationship.status != "rejected",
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
            history = [
                fact
                for fact in ((settlement.properties or {}).get("populationFigure") or [])
                if isinstance(fact, dict) and not _fact_rejected(fact)
            ]
            if history:
                latest = sorted(history, key=lambda f: f.get("date") or "")[-1]
                lines.append(
                    f"- **{settlement.name} population**: {latest.get('value')} "
                    f"({latest.get('date')}; {latest.get('source_title')})"
                )

    return _finish_facts_render(name, section, lines, source_documents, stale_facts)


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


def _entity_property_names(db: Session, entity: KBEntity) -> List[str]:
    """Property names a node can be linked by: declared on its type + recorded."""
    ontology = ontology_document(db, entity.instance_id)
    declared = set(_type_properties(ontology, entity.entity_type).keys())
    recorded = set((entity.properties or {}).keys())
    return sorted(declared | recorded)


def _graph_node_brief(db: Session, entity: KBEntity) -> Dict[str, Any]:
    return {
        "id": entity.id,
        "name": entity.name,
        "entity_type": entity.entity_type,
        "status": entity.status,
        "properties": _entity_property_names(db, entity),
    }


def _resolve_section_links(
    db: Session, links: Any
) -> List[Dict[str, Any]]:
    """Stored section links with display names; a vanished node stays visible."""
    out: List[Dict[str, Any]] = []
    for raw in links or []:
        if not isinstance(raw, dict) or not raw.get("entity_id"):
            continue
        entity = db.get(KBEntity, raw["entity_id"])
        out.append(
            {
                "entity_id": raw["entity_id"],
                "property": raw.get("property") or None,
                "entity_name": entity.name if entity else None,
                "entity_type": entity.entity_type if entity else None,
                "exists": entity is not None,
            }
        )
    return out


def page_graph_nodes(
    db: Session, instance_id: str, page_id: str
) -> Dict[str, Any]:
    """The graph nodes a card is built on: its primary node and linked ones."""
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance_id:
        raise KeyError("Page not found")
    primary = db.get(KBEntity, row.entity_id) if row.entity_id else None
    nodes: List[Dict[str, Any]] = []
    if primary is not None:
        nodes.append({**_graph_node_brief(db, primary), "role": "primary"})
    for entity_id in row.linked_entity_ids or []:
        if entity_id == row.entity_id:
            continue
        entity = db.get(KBEntity, entity_id)
        if entity is not None and entity.instance_id == instance_id:
            nodes.append({**_graph_node_brief(db, entity), "role": "linked"})
    return {
        "page_id": row.id,
        "primary": {
            "id": primary.id,
            "name": primary.name,
            "entity_type": primary.entity_type,
        }
        if primary is not None
        else None,
        "nodes": nodes,
    }


def set_page_graph_nodes(
    db: Session,
    instance: KBInstance,
    page_id: str,
    entity_ids: Sequence[str],
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Set the additional graph nodes a card is built on.

    The primary node (``page.entity_id``) is kept and cannot be replaced here:
    it anchors the card's identity. ``entity_ids`` are the *additional* nodes.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")

    resolved: List[KBEntity] = []
    for entity_id in entity_ids or []:
        if not entity_id or entity_id == row.entity_id:
            continue
        entity = db.get(KBEntity, entity_id)
        if entity is None or entity.instance_id != instance.id:
            raise ValueError(f"Graph node {entity_id} not found in this knowledge base")
        if entity not in resolved:
            resolved.append(entity)

    row.linked_entity_ids = [entity.id for entity in resolved]
    row.version = (row.version or 1) + 1
    _audit(
        db,
        instance.id,
        "card_graph_nodes_updated",
        actor=actor,
        target_type="page",
        target_id=row.id,
        detail={"linked": [entity.name for entity in resolved]},
    )
    _snapshot_page(
        db,
        row,
        change_type="graph_nodes_updated",
        actor=actor,
        summary="Card graph nodes: "
        + (", ".join(entity.name for entity in resolved) if resolved else "primary node only")
        + ".",
    )
    db.commit()
    db.refresh(row)
    return get_page(db, instance.id, row.id)


def set_section_links(
    db: Session,
    instance: KBInstance,
    page_id: str,
    section_key: str,
    links: Sequence[Dict[str, Any]],
    *,
    actor: str = ACTOR_DEFAULT,
) -> Dict[str, Any]:
    """Bind one section to graph nodes and properties.

    Each link is ``{"entity_id": ..., "property": optional}``. A property name
    must be declared for that node's type in the ontology or recorded on the
    node itself; an unknown name is refused rather than stored as a dead link.
    Linking a node that is not yet part of the card adds it to the card's linked
    nodes, so the card and its sections stay consistent.
    """
    row = db.get(KBWikiPage, page_id)
    if row is None or row.instance_id != instance.id:
        raise KeyError("Page not found")
    sections = dict(row.sections or {})
    if section_key not in sections:
        raise KeyError("Section not found")
    section = dict(sections[section_key])

    normalised: List[Dict[str, Any]] = []
    seen: set = set()
    added_nodes: List[str] = []
    linked_ids = list(row.linked_entity_ids or [])
    for raw in links or []:
        if not isinstance(raw, dict):
            continue
        entity_id = str(raw.get("entity_id") or "").strip()
        if not entity_id:
            continue
        entity = db.get(KBEntity, entity_id)
        if entity is None or entity.instance_id != instance.id:
            raise ValueError(
                f"Graph node {entity_id} not found in this knowledge base"
            )
        prop = str(raw.get("property") or "").strip() or None
        if prop is None and raw.get("property") is None:
            prop = None
        if prop is not None:
            available = _entity_property_names(db, entity)
            if prop not in available:
                raise ValueError(
                    f"Property {prop!r} is not declared on {entity.entity_type} "
                    f"({entity.name}). Known: {', '.join(available[:24]) or 'none'}"
                )
        key = (entity.id, prop)
        if key in seen:
            continue
        seen.add(key)
        normalised.append({"entity_id": entity.id, "property": prop})
        if entity.id != row.entity_id and entity.id not in linked_ids:
            linked_ids.append(entity.id)
            added_nodes.append(entity.name)

    section["links"] = normalised
    sections[section_key] = section
    row.sections = sections
    row.linked_entity_ids = linked_ids
    row.version = (row.version or 1) + 1
    _audit(
        db,
        instance.id,
        "card_section_links_updated",
        actor=actor,
        target_type="page",
        target_id=row.id,
        detail={"section": section_key, "links": normalised, "added_nodes": added_nodes},
    )
    _snapshot_page(
        db,
        row,
        change_type="section_links_updated",
        actor=actor,
        summary=f"Graph links for “{section.get('name') or section_key}”: "
        + (
            ", ".join(
                (db.get(KBEntity, link["entity_id"]).name + (f".{link['property']}" if link.get("property") else ""))
                for link in normalised
                if db.get(KBEntity, link["entity_id"]) is not None
            )
            or "none"
        )
        + ".",
        changed_sections=[section_key],
    )
    db.commit()
    db.refresh(row)
    return get_page(db, instance.id, row.id)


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
    # The nodes this card is built on, and each section's resolved links — the
    # editor renders and edits them without a second round-trip.
    node_info = page_graph_nodes(db, instance_id, page_id)
    data["graph_nodes"] = node_info["nodes"]
    data["primary_node"] = node_info["primary"]
    data["sections"] = {
        key: (
            {**section, "links": _resolve_section_links(db, section.get("links"))}
            if isinstance(section, dict)
            else section
        )
        for key, section in (row.sections or {}).items()
    }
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
                "links": _resolve_section_links(db, section.get("links")),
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
    # Links belong to the card's section, not to the template: carry the
    # stored links into the render definition and the sibling definitions, so
    # a section bound to graph nodes is regenerated from exactly those links.
    stored_links = list(sections[section_key].get("links") or [])
    definition = {**definition, "links": stored_links}
    siblings = list(template.sections or []) if template else [definition]
    siblings = [
        {
            **sibling,
            "links": list(
                (sections.get(sibling.get("key")) or {}).get("links") or []
            ),
        }
        for sibling in siblings
    ]

    rendered = _render_section(db, instance, entity, definition, siblings=siblings, actor=actor)
    rendered = _maybe_verify_citations(
        db, instance, rendered, page_id=row.id, verify=verify, actor=actor
    )
    rendered = {**rendered, "links": stored_links}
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
    return {
        "page": get_page(db, instance.id, row.id),
        "section": rendered,
        "version": row.version,
    }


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
                KBRelationship.status != "rejected",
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
    ids = [e.id for e in entities]
    relationships = []
    if ids:
        # Filter by the visible entities in SQL, not after a LIMIT over every
        # edge: the old order truncated to the first 3*limit edges of the
        # whole graph and could return no edge at all for the entities shown.
        relationships = [
            r.as_dict()
            for r in db.query(KBRelationship)
            .filter(
                KBRelationship.instance_id == instance_id,
                KBRelationship.subject_id.in_(ids),
                KBRelationship.object_id.in_(ids),
                KBRelationship.status != "rejected",
            )
            .order_by(KBRelationship.subject_id, KBRelationship.predicate)
            .limit(limit * 3)
            .all()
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
