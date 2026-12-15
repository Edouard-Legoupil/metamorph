"""Knowledge Base Builder API.

Each instance is backed by its own PostgreSQL database and its own MCP server.
This layer resolves the control row, then opens the instance database for the
request; the rules themselves stay in ``app.services.kb.service``.

Response shape note: the instance object always embeds its ``counts``. The
workspace renders counts directly, and a shape where counts lived only as a
sibling of ``instance`` produced an undefined access on a fresh instance.
"""

from __future__ import annotations

import logging
import os
import shutil
import time

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from app.core import authz as authz_module
from app.core.security import Principal, effective_role, get_api_key, get_principal, require_permission
from app.services.kb import design_assistant, job_tasks, jobs, observe as observe_lib
from app.services.kb import ontology as ontology_lib
from app.services.kb import (
    corrections,
    extraction as extraction_lib,
    uploads,
    discovery_jobs,
    eval_seed,
    evaluation,
    export as export_lib,
    frameworks,
    governance,
    mapper,
    provisioning,
    providers as providers_lib,
    run_diff,
    search as search_lib,
    service,
    usage as usage_lib,
)
from app.services.kb.session import get_control_instance, instance_session

router = APIRouter(prefix="/kb", tags=["knowledge-base-builder"])
log = logging.getLogger(__name__)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _document_row(db, instance_id: str, document_id: str):
    """Fetch one registry document inside its instance, or 404.

    The lookup carries the instance filter rather than trusting the path id:
    a document id from another knowledge base must look like a missing document,
    not like a cross-instance read.
    """
    row = (
        db.query(service.KBRegistryDocument)
        .filter(
            service.KBRegistryDocument.instance_id == instance_id,
            service.KBRegistryDocument.id == document_id,
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return row


def _instance_payload(instance, counts: Dict[str, Any], journey: Optional[Dict[str, Any]] = None):
    payload = {"instance": {**instance.as_dict(), "counts": counts}}
    if journey is not None:
        payload["journey"] = journey
    return payload


class InstanceCreate(BaseModel):
    name: str = Field(..., min_length=1)
    description: Optional[str] = None
    seed_demo: bool = False
    # Starting vocabulary: "core" (default), "unhcr", or "empty" (a blank
    # knowledge base with no ontology and no templates). An unknown value falls
    # back to "core" rather than failing the create.
    ontology_preset: Optional[str] = Field(
        default=None, description="core | unhcr | empty — the starting ontology"
    )
    # A curator's own Turtle ontology (.ttl text). Validated before the instance
    # is provisioned; an invalid file is refused with the errors it has.
    ontology_ttl: Optional[str] = Field(
        default=None, description="Turtle (.ttl) ontology to start the instance with"
    )
    # For an uploaded ontology: whether to generate one default card template per
    # card-worthy type. Defaults to false — a template makes the type card-able,
    # but generating up to two dozen generic templates from someone's ontology is
    # an explicit choice.
    generate_templates: Optional[bool] = Field(
        default=None,
        description="For an uploaded ontology: generate default card templates (default false)",
    )


class InstanceUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    auto_accept_threshold: Optional[float] = None


class OntologySave(BaseModel):
    document: Dict[str, Any]
    change_summary: Optional[str] = None


class OntologyTTLValidate(BaseModel):
    """Turtle text to validate. The file is read by the client and sent as text,
    so the same endpoint serves a file-picker upload and a pasted document."""

    ttl: str
    filename: Optional[str] = None


class OntologyTTLImport(BaseModel):
    ttl: str
    filename: Optional[str] = None
    change_summary: Optional[str] = None
    # Same rule as at creation: importing an ontology does not silently generate
    # card templates unless asked.
    generate_templates: bool = False


class TemplateCreate(BaseModel):
    entity_type: str
    name: str
    card_code: Optional[str] = None
    description: Optional[str] = None
    sections: List[Dict[str, Any]] = []
    eligibility: Optional[Dict[str, Any]] = None
    is_default: bool = False


class TemplateImportRequest(BaseModel):
    """A card definition file (.yaml) to validate or import.

    ``dry_run`` returns the parsed templates with their compliance report without
    writing anything; the UI shows that preview before the curator confirms.
    """

    yaml: str = Field(..., max_length=1_000_000)
    filename: Optional[str] = Field(default=None, max_length=255)
    dry_run: bool = False


class TemplateDraftRequest(BaseModel):
    """Ask the model to propose a card template for an entity type."""

    entity_type: str
    brief: Optional[str] = Field(default=None, max_length=2000)
    # A revision: the draft currently on screen plus the curator's feedback.
    previous: Optional[Dict[str, Any]] = None
    feedback: Optional[str] = Field(default=None, max_length=2000)
    model: Optional[str] = None


class TemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    sections: Optional[List[Dict[str, Any]]] = None
    entity_type: Optional[str] = None
    # Required when the edit would change cards that already exist.
    acknowledge_impact: bool = False


class TemplateValidate(BaseModel):
    entity_type: str
    name: Optional[str] = None
    sections: List[Dict[str, Any]]
    # Present when validating an edit: enables impact analysis against the cards
    # already built from this template.
    template_id: Optional[str] = None


class SiteCreate(BaseModel):
    name: Optional[str] = None
    url: str
    scope: Dict[str, Any] = {}
    discovery_mode: str = "one_shot"
    schedule: Optional[str] = None
    # Cloudflare Access, for a source behind an Access application.
    cf_access_client_id: Optional[str] = None
    cf_access_client_secret: Optional[str] = None
    cf_token_url: Optional[str] = None
    # polite | standard | aggressive — see services/kb/fetch_policy.py
    crawl_profile: Optional[str] = None


class SiteUpdate(BaseModel):
    """Partial edit of a reference site. Unset fields are left alone.

    ``cf_access_client_secret`` is write-only: send a value to set it, an empty
    string to remove it, and omit the field to keep the stored secret. It is never
    returned by any endpoint.
    """
    name: Optional[str] = None
    url: Optional[str] = None
    scope: Optional[Dict[str, Any]] = None
    discovery_mode: Optional[str] = None
    schedule: Optional[str] = None
    cf_access_client_id: Optional[str] = None
    cf_access_client_secret: Optional[str] = None
    cf_token_url: Optional[str] = None
    crawl_profile: Optional[str] = None


class SiteRegistryImport(BaseModel):
    """A website-registry file to import in bulk.

    Accepts the portable JSON/YAML export directly, or raw text from an uploaded
    file (parsed server-side so the browser needs no YAML dependency). When both
    are given, ``definition`` wins.
    """

    definition: Optional[Any] = None
    definition_text: Optional[str] = None
    update_existing: bool = False
    dry_run: bool = False


class JobCancel(BaseModel):
    """Why a queued or running job is being killed (recorded with it)."""

    reason: Optional[str] = Field(default=None, max_length=500)


class DocumentContentUpdate(BaseModel):
    content_text: str
    title: Optional[str] = None


class DiscoveryRun(BaseModel):
    candidates: Optional[List[Dict[str, Any]]] = None


class DocumentDecision(BaseModel):
    decision: str
    reason: Optional[str] = None


class BulkDecision(BaseModel):
    document_ids: List[str]
    decision: str
    reason: Optional[str] = None


class RecrawlRequest(BaseModel):
    content_text: str


class DocumentExtractionParams(BaseModel):
    params: Dict[str, Any] = Field(default_factory=dict)


class DocumentExtractionRun(BaseModel):
    # Sparse per-document overrides to save before extracting (null/empty clears).
    params: Optional[Dict[str, Any]] = None
    reindex: bool = True


class DocumentProcessRequest(BaseModel):
    """Body of the background re-ingest / re-extract job."""

    params: Optional[Dict[str, Any]] = None
    save_params: bool = False
    reindex: bool = True


class RejectedRestoreRequest(BaseModel):
    """Which stored rejection(s) to restore (positions in the rejected list)."""

    index: Optional[int] = Field(default=None, ge=0)
    indices: Optional[List[int]] = None


class SuggestionResolve(BaseModel):
    reason: Optional[str] = None
    chosen_value: Optional[Any] = None


class PageEdit(BaseModel):
    section_key: str
    content: str


class CommentCreate(BaseModel):
    body: str = Field(..., min_length=1)
    section_key: Optional[str] = None
    kind: str = "note"


class CommentResolve(BaseModel):
    resolved: bool = True


class RegenerateRequest(BaseModel):
    """``force`` replaces a hand-edited section; default is to refuse."""
    force: bool = False


# ----------------------------------------------------------------------
# Instances (control database)
# ----------------------------------------------------------------------
@router.get("/extraction/params")
def extraction_params(
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The extraction parameters a document can override, with current defaults.

    Defaults come from the deployment settings; a document's overrides are
    stored on that document and reported in its detail.
    """
    return {
        "params": extraction_lib.param_specs(),
        "defaults": extraction_lib.default_params(),
    }


@router.get("/instances")
def list_instances(
    include_archived: bool = True,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    return {"instances": provisioning.list_instances(include_archived=include_archived)}


@router.post("/instances", status_code=201)
def create_instance(
    payload: InstanceCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    instance = _call(
        provisioning.create_instance,
        payload.name,
        payload.description,
        seed_demo=payload.seed_demo,
        ontology_preset=payload.ontology_preset,
        ontology_ttl=payload.ontology_ttl,
        generate_templates=payload.generate_templates,
        actor=api_key,
    )
    with instance_session(instance.id) as (local, db):
        counts = service.instance_counts(db, local.id)
        journey = service.journey(db, local.id)
    return _instance_payload(instance, counts, journey)


@router.post("/instances/seed-demo", status_code=201)
def create_demo_instance(api_key: str = Depends(get_api_key)) -> Dict[str, Any]:
    existing = [
        row
        for row in provisioning.list_instances()
        if row["slug"].startswith("unhcr-humanitarian-knowledge-base")
        and row["status"] != "archived"
    ]
    if existing:
        instance = _call(get_control_instance, existing[0]["id"])
        with instance_session(instance.id) as (local, db):
            counts = service.instance_counts(db, local.id)
            journey = service.journey(db, local.id)
        payload = _instance_payload(instance, counts, journey)
        payload["reused"] = True
        return payload

    instance = _call(
        provisioning.create_instance,
        "UNHCR Humanitarian Knowledge Base",
        "Demonstration instance seeded from the UNHCR Knowledge Ontology (HKO) and the six authored knowledge-card templates.",
        seed_demo=True,
        actor=api_key,
    )
    with instance_session(instance.id) as (local, db):
        counts = service.instance_counts(db, local.id)
        journey = service.journey(db, local.id)
    payload = _instance_payload(instance, counts, journey)
    payload["reused"] = False
    return payload


@router.get("/instances/{instance_id}")
def get_instance(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    instance = _call(get_control_instance, instance_id)
    with instance_session(instance.id) as (local, db):
        counts = service.instance_counts(db, local.id)
        journey = service.journey(db, local.id)
    return _instance_payload(instance, counts, journey)


@router.patch("/instances/{instance_id}")
def update_instance(
    instance_id: str,
    payload: InstanceUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    instance = _call(
        provisioning.update_instance,
        instance_id,
        name=payload.name,
        description=payload.description,
        status=payload.status,
        auto_accept_threshold=payload.auto_accept_threshold,
    )
    with instance_session(instance.id) as (local, db):
        counts = service.instance_counts(db, local.id)
        journey = service.journey(db, local.id)
    return _instance_payload(instance, counts, journey)


@router.delete("/instances/{instance_id}")
def delete_instance(
    instance_id: str,
    hard: bool = Query(False),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    return _call(provisioning.delete_instance, instance_id, hard=hard)


# ----------------------------------------------------------------------
# Membership
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/members")
def list_instance_members(
    instance_id: str,
    principal=Depends(require_permission(authz_module.MEMBER_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """Who may reach this knowledge base, and with what role."""
    from app.services import auth_sessions

    return {"members": auth_sessions.list_members(instance_id)}


class MemberGrant(BaseModel):
    user_id: str
    role: str = "viewer"


@router.post("/instances/{instance_id}/members", status_code=201)
def add_instance_member(
    instance_id: str,
    payload: MemberGrant,
    principal=Depends(get_principal),
) -> Dict[str, Any]:
    from app.core.security import effective_role
    from app.services import auth_sessions

    role = effective_role(principal, instance_id)
    try:
        authz_module.require(role, authz_module.MEMBER_MANAGE)
    except authz_module.PermissionDenied as exc:
        raise HTTPException(403, f"Role {role!r} may not manage members.") from exc
    try:
        member = auth_sessions.add_member(
            instance_id, payload.user_id, payload.role, invited_by=str(principal)
        )
    except KeyError as exc:
        raise HTTPException(404, "User not found") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"member": member}


@router.delete("/instances/{instance_id}/members/{user_id}")
def remove_instance_member(
    instance_id: str,
    user_id: str,
    principal=Depends(require_permission(authz_module.MEMBER_MANAGE, "{instance_id}")),
) -> Dict[str, Any]:
    from app.services import auth_sessions

    if not auth_sessions.remove_member(instance_id, user_id):
        raise HTTPException(404, "Membership not found")
    return {"status": "removed"}


class DuplicateRequest(BaseModel):
    """Name for the copy. Omitted means "<original> (copy)"."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=200)


@router.post("/instances/{instance_id}/duplicate", status_code=201)
def duplicate_instance(
    instance_id: str,
    payload: Optional[DuplicateRequest] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Create a new knowledge base with the same ontology, templates and sources.

    Structure is copied; documents, entities, cards and embeddings are not. Those
    are the output of running the pipeline over a corpus, and copying them would
    double the disk cost of a knowledge base while looking like a fresh start —
    the duplicate re-discovers its sources instead, which also means it gets the
    current version of each document rather than a snapshot.

    Cloudflare credentials *are* copied, because they are part of how a source is
    reached and a source that cannot be crawled is not a usable duplicate.
    """
    clone = _call(
        provisioning.duplicate_instance,
        instance_id,
        name=payload.name if payload else None,
        actor=api_key,
    )
    with instance_session(clone.id) as (local, db):
        return {"instance": {**local.as_dict(), "counts": service.instance_counts(db, local.id)}}


@router.get("/instances/{instance_id}/storage")
def instance_storage(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Disk used by this knowledge base, and where it goes.

    One number is not enough to act on: a curator deciding whether to archive a
    knowledge base wants to know whether the size is documents or embeddings.
    """
    with instance_session(instance_id) as (local, db):
        total = provisioning.database_size_bytes(local.database_name)
        counts = service.instance_counts(db, local.id)
        return {
            "instance_id": local.id,
            "database_name": local.database_name,
            "disk_size_bytes": total,
            "counts": counts,
        }


@router.get("/instances/{instance_id}/pulse")
def instance_pulse(
    instance_id: str,
    window_hours: int = Query(168, ge=1, le=8760),
    limit: int = Query(100, ge=1, le=500),
    principal=Depends(require_permission(authz_module.PULSE_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """Recent activity on this knowledge base, with actors classified."""
    with instance_session(instance_id) as (local, db):
        return governance.instance_pulse(db, local.id, window_hours=window_hours, limit=limit)


@router.get("/instances/{instance_id}/journey")
def journey(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.journey(db, local.id)


@router.get("/instances/{instance_id}/metrics")
def metrics(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        data = service.metrics(db, local.id)
        data["auto_accept"]["threshold"] = local.auto_accept_threshold
        return data


@router.get("/instances/{instance_id}/observe")
def observe(
    instance_id: str,
    window_hours: int = Query(24, ge=1, le=720, description="Look-back window for activity, failures and model usage"),
    principal: Principal = Depends(get_api_key),
) -> Dict[str, Any]:
    """One read-only snapshot of what the system is doing and what is wrong.

    Health of the database, the job queue and each model endpoint; recent jobs,
    audit events and crawls; the defects worth acting on; model usage; embedding
    coverage — plus the **findings** derived from them, which is the part a person
    would otherwise have to work out from the numbers.

    Read-only by construction: nothing here retries, repairs or writes.
    """
    with instance_session(instance_id) as (local, db):
        snapshot = observe_lib.snapshot(db, local, window_hours=window_hours)
    for job in snapshot.get("activity", {}).get("jobs", []):
        job["can_cancel"] = job.get("status") in ("queued", "running") and _can_cancel_job(
            principal, instance_id, job.get("created_by")
        )
    for crawl in snapshot.get("activity", {}).get("discovery_runs", []):
        crawl["can_cancel"] = crawl.get("status") in ("queued", "running") and _can_cancel_job(
            principal, instance_id, crawl.get("actor")
        )
    for stuck in snapshot.get("defects", {}).get("stuck_jobs", []):
        stuck["can_cancel"] = _can_cancel_job(principal, instance_id, stuck.get("created_by"))
    return snapshot


@router.get("/instances/{instance_id}/audit")
def audit(
    instance_id: str,
    limit: int = Query(100, ge=1, le=500),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"events": service.audit_trail(db, local.id, limit=limit)}


# ----------------------------------------------------------------------
# Ontology
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/ontology/entities")
def list_ontology_entities(
    instance_id: str,
    entity_type: Optional[str] = Query(
        default=None, description="Restrict to one ontology type"
    ),
    q: Optional[str] = Query(default=None, description="Match the entity name"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The entities recorded in the graph, with the evidence behind each.

    Population (`/ontology`) counts entities per type. This returns the entities
    themselves — their property values with dates and source documents, their
    relationships, and their confidence — so a curator can judge what the type is
    actually capturing instead of trusting a number.
    """
    with instance_session(instance_id) as (local, db):
        return service.list_entity_records(
            db,
            local.id,
            entity_type=entity_type,
            search=q,
            limit=limit,
            offset=offset,
        )


@router.get("/instances/{instance_id}/ontology")
def get_ontology(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = service.latest_ontology(db, local.id)
        return {
            "ontology": row.as_dict() if row else None,
            "population": service.ontology_population(db, local.id),
            # Which preset this ontology came from, so the UI can offer
            # "re-apply core" rather than guessing or always offering UNHCR.
            "preset": service.instance_preset(db, local) if row else None,
            "presets": list(ontology_lib.PRESETS),
        }


@router.get("/instances/{instance_id}/ontology/export.ttl")
def export_ontology_ttl(
    instance_id: str,
    principal=Depends(require_permission(authz_module.INSTANCE_READ, "{instance_id}")),
):
    """Download this knowledge base's current ontology as a Turtle (.ttl) file."""
    from fastapi import Response

    with instance_session(instance_id) as (local, db):
        payload = _call(service.export_ontology_ttl, db, local)
    return Response(
        content=payload["content"],
        media_type="text/turtle; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{payload["filename"]}"'},
    )


@router.put("/instances/{instance_id}/ontology")
def save_ontology(
    instance_id: str,
    payload: OntologySave,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.save_ontology,
            db,
            local,
            payload.document,
            change_summary=payload.change_summary,
            actor=api_key,
        )
        return {"ontology": row, "population": service.ontology_population(db, local.id)}


class PresetRequest(BaseModel):
    """Which preset to install. Omitted means "the one this instance uses"."""

    preset: Optional[str] = Field(default=None, description="core | unhcr")


class DesignReviewRequest(BaseModel):
    """A draft ontology or card template, for review before it is saved.

    The draft is sent, not the stored version: the point of the review is to
    happen *while* someone is writing, and requiring a save first would mean the
    advice arrives after the decision.
    """

    kind: str = Field(description="ontology | template")
    document: Dict[str, Any]
    # For a template: the ontology its section fields must resolve against.
    # Defaults to the instance's current ontology when omitted.
    ontology: Optional[Dict[str, Any]] = None
    model: Optional[str] = None


@router.post("/instances/{instance_id}/assistant/review")
def design_review(
    instance_id: str,
    payload: DesignReviewRequest,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Review a draft ontology or card template, and suggest improvements.

    Two halves, deliberately distinguishable in the response:

    - **findings** are mechanical and always present: a relationship pointing at a
      type that does not exist, a section referencing a field the ontology lacks, a
      duplicated key, a type with no description. These are wrong regardless of
      opinion, and they are checked without a model so the review still works when
      none is reachable.
    - **commentary** is a model's reading — which types will stay empty, what is
      missing, where two sections overlap. It carries `is_opinion: true`, because
      it is advice and not a verdict.

    When no model answers, `commentary` is null and `model_note` says why. The
    endpoint never returns an empty review as though it had found nothing to
    criticise.
    """
    with instance_session(instance_id) as (local, db):
        ontology = payload.ontology
        if ontology is None and payload.kind == "template":
            latest = service.latest_ontology(db, local.id)
            ontology = latest.document if latest else None
        return _call(
            design_assistant.review,
            payload.kind,
            payload.document,
            ontology=ontology,
            instance_id=local.id,
            actor=api_key,
            model=payload.model,
        )


@router.post("/instances/{instance_id}/ontology/preset")
def apply_ontology_preset(
    instance_id: str,
    payload: Optional[PresetRequest] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        result = _call(
            service.apply_preset,
            db,
            local,
            preset=payload.preset if payload else None,
            actor=api_key,
        )
        return {
            **result,
            "ontology": service.latest_ontology(db, local.id).as_dict(),
            "population": service.ontology_population(db, local.id),
        }


@router.post("/ontology/validate")
def validate_ontology_ttl(
    payload: OntologyTTLValidate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Validate a Turtle (.ttl) ontology before it is uploaded or used.

    Returns a report rather than failing with a 400 for invalid content: the
    point is to tell the curator what is wrong with their file, with all the
    errors and warnings, not to reject the request silently.
    """
    report = ontology_lib.validate_ttl(payload.ttl, filename=payload.filename)
    return {key: value for key, value in report.items() if key != "document"}


@router.post("/instances/{instance_id}/ontology/import-ttl")
def import_ontology_ttl(
    instance_id: str,
    payload: OntologyTTLImport,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        result = _call(
            service.import_ontology_ttl,
            db,
            local,
            payload.ttl,
            filename=payload.filename,
            change_summary=payload.change_summary,
            generate_templates=payload.generate_templates,
            actor=api_key,
        )
        return {
            **result,
            "ontology": service.latest_ontology(db, local.id).as_dict(),
            "population": service.ontology_population(db, local.id),
        }


@router.get("/ontology/presets")
def list_ontology_presets(api_key: str = Depends(get_api_key)) -> Dict[str, Any]:
    """The starting vocabularies an instance can be created with."""
    from app.services.kb import ontology as ontology_lib

    presets = []
    for name in ontology_lib.PRESETS:
        try:
            loaded = ontology_lib.load_preset(name)
            document = loaded["ontology"]
            presets.append(
                {
                    "name": name,
                    "label": document.get("name"),
                    "description": document.get("description"),
                    "version": document.get("version_label"),
                    "entity_types": len(document.get("entity_types") or []),
                    "relationships": len(document.get("relationships") or []),
                    "is_default": name == ontology_lib.DEFAULT_PRESET,
                }
            )
        except Exception as exc:  # a missing artefact must not hide the other
            presets.append({"name": name, "error": str(exc)[:200]})
    return {"presets": presets, "default": ontology_lib.DEFAULT_PRESET}


@router.get("/instances/{instance_id}/ontology/population")
def ontology_population(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.ontology_population(db, local.id)


@router.get("/instances/{instance_id}/ontology/unmapped")
def ontology_unmapped(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        rows = (
            db.query(service.KBUnmappedSignal)
            .filter(
                service.KBUnmappedSignal.instance_id == local.id,
                service.KBUnmappedSignal.resolved.is_(False),
            )
            .order_by(service.KBUnmappedSignal.occurrences.desc())
            .all()
        )
        return {"signals": [row.as_dict() for row in rows]}


# ----------------------------------------------------------------------
# Templates
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/templates")
def list_templates(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"templates": service.list_templates(db, local.id)}


@router.post("/instances/{instance_id}/templates", status_code=201)
def create_template(
    instance_id: str,
    payload: TemplateCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(service.create_template, db, local, payload.model_dump(), actor=api_key)
        return {"template": row}


@router.patch("/instances/{instance_id}/templates/{template_id}")
def update_template(
    instance_id: str,
    template_id: str,
    payload: TemplateUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        result = _call(
            service.update_template,
            db,
            local,
            template_id,
            payload.model_dump(exclude_unset=True),
            actor=api_key,
            acknowledge_impact=payload.acknowledge_impact,
        )
        # Split explicitly: the compliance report is about the decision, the
        # template is the result. Sharing one dict and popping a key from it
        # would silently strip the report from the response.
        compliance = result.pop("compliance", None)
        changed = result.pop("changed", False)
        stale = result.pop("cards_marked_stale", 0)
        return {
            "template": result,
            "compliance": compliance,
            "changed": changed,
            "cards_marked_stale": stale,
        }


@router.post("/instances/{instance_id}/templates/draft")
def draft_template(
    instance_id: str,
    payload: TemplateDraftRequest,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Ask the model to propose a card template for one entity type.

    The draft comes back with the model's reasoning and a compliance report, so
    the curator can edit it before creating anything. Nothing is saved here.
    """
    from sqlalchemy import func

    from app.models.sql.kb import KBEntity

    with instance_session(instance_id) as (local, db):
        ontology = service.ontology_document(db, local.id)
        if not ontology.get("entity_types"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "This knowledge base has no ontology yet. Add types or import a "
                    "Turtle ontology before drafting card templates."
                ),
            )
        base_query = db.query(KBEntity).filter(
            KBEntity.instance_id == local.id,
            KBEntity.entity_type == payload.entity_type,
            KBEntity.status.notin_(("rejected", "mentioned")),
        )
        count = db.query(func.count(KBEntity.id)).filter(
            KBEntity.instance_id == local.id,
            KBEntity.entity_type == payload.entity_type,
            KBEntity.status.notin_(("rejected", "mentioned")),
        ).scalar() or 0
        samples = [
            row[0]
            for row in base_query.with_entities(KBEntity.name)
            .order_by(KBEntity.name)
            .limit(8)
            .all()
        ]
        if count:
            corpus_context = (
                f"{count} {payload.entity_type} entities are extracted in this knowledge base, "
                "e.g. "
                + ", ".join(f'"{name}"' for name in samples)
                + "."
            )
        else:
            corpus_context = (
                f"No {payload.entity_type} entities have been extracted yet "
                "(the corpus has not been ingested or this type has not appeared)."
            )
        return _call(
            design_assistant.draft_template,
            payload.entity_type,
            ontology,
            brief=payload.brief,
            corpus_context=corpus_context,
            existing_templates=service.list_templates(db, local.id),
            previous=payload.previous,
            feedback=payload.feedback,
            model=payload.model,
            instance_id=local.id,
            actor=str(api_key),
        )


@router.get("/instances/{instance_id}/templates/export.yaml")
def export_templates_yaml(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Any:
    """Download every card template of this knowledge base as one YAML file."""
    from fastapi import Response

    with instance_session(instance_id) as (local, db):
        payload = service.export_template_definition(db, local)
    return Response(
        content=payload["content"],
        media_type="application/yaml; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{payload["filename"]}"'
        },
    )


@router.get("/instances/{instance_id}/templates/{template_id}/export.yaml")
def export_template_yaml(
    instance_id: str,
    template_id: str,
    api_key: str = Depends(get_api_key),
) -> Any:
    """Download one card template definition as a YAML (.yaml) file."""
    from fastapi import Response

    with instance_session(instance_id) as (local, db):
        payload = _call(
            service.export_template_definition, db, local, template_id=template_id
        )
    return Response(
        content=payload["content"],
        media_type="application/yaml; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{payload["filename"]}"'
        },
    )


@router.post("/instances/{instance_id}/templates/import")
def import_templates_yaml(
    instance_id: str,
    payload: TemplateImportRequest,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Validate (``dry_run``) and import card template definitions from YAML.

    Dry-run reports parse errors, compliance errors/warnings and a preview of
    each template. A real import is all-or-nothing and creates the templates.
    """
    with instance_session(instance_id) as (local, db):
        return _call(
            service.import_template_definition,
            db,
            local,
            payload.yaml,
            filename=payload.filename,
            dry_run=payload.dry_run,
            actor=api_key,
        )


@router.post("/instances/{instance_id}/templates/validate")
def validate_template(
    instance_id: str,
    payload: TemplateValidate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.validate_template(
            db,
            local,
            payload.model_dump(exclude={"template_id"}),
            template_id=payload.template_id,
        )


@router.post("/instances/{instance_id}/templates/generate-defaults")
def generate_defaults(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        created = _call(service.generate_default_templates, db, local, actor=api_key)
        return {"created": created, "templates": service.list_templates(db, local.id)}


# ----------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/sites")
def list_sites(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Declared references, with their yield and the corpus totals.

    ``totals`` is deliberately separate from ``sites``: per-reference counts
    overlap (one document can belong to several references), so summing them does
    not give the corpus size. Reporting both, and the overlap itself, is what
    stops the header arithmetic from appearing to be wrong.
    """
    with instance_session(instance_id) as (local, db):
        return {
            "sites": service.list_sites(db, local.id),
            "totals": service.reference_totals(db, local.id),
        }


@router.post("/instances/{instance_id}/sites", status_code=201)
def add_site(
    instance_id: str,
    payload: SiteCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        site = _call(service.add_site, db, local, payload.model_dump(), actor=api_key)
        return {"site": site}


@router.patch("/instances/{instance_id}/sites/{site_id}")
def update_site(
    instance_id: str,
    site_id: str,
    payload: SiteUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        site = _call(
            service.update_site,
            db,
            local,
            site_id,
            payload.model_dump(exclude_unset=True),
            actor=api_key,
        )
        return {"site": site}


@router.delete("/instances/{instance_id}/sites/{site_id}")
def remove_site(
    instance_id: str,
    site_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        _call(service.remove_site, db, local, site_id, actor=api_key)
        return {"removed": True, "site_id": site_id}


@router.get("/instances/{instance_id}/sites/export")
def export_sites(
    instance_id: str,
    format: str = Query(default="json", pattern="^(json|yaml)$"),
    api_key: str = Depends(get_api_key),
):
    """Download the website registry as a portable JSON or YAML file.

    Upload references are excluded and Cloudflare client secrets are never
    written: the registry file carries the declarations, not the credentials.
    """
    from fastapi import Response
    import json as _json
    import yaml as _yaml

    with instance_session(instance_id) as (local, db):
        payload = _call(service.export_site_registry, db, local.id)
        slug = str(getattr(local, "slug", None) or instance_id)
    if format == "yaml":
        text = _yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        media = "application/x-yaml"
    else:
        text = _json.dumps(payload, indent=2, ensure_ascii=False)
        media = "application/json"
    filename = f"{slug}-site-registry.{format}"
    return Response(
        content=text,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/instances/{instance_id}/sites/import-registry")
def import_sites_registry(
    instance_id: str,
    payload: SiteRegistryImport,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Bulk-import website references from a registry file.

    Each entry is validated on its own: a bad URL or an already-declared site
    does not discard the rest of the batch. A URL already present is skipped
    unless ``update_existing`` is set.
    """
    definition: Any = payload.definition
    if definition is None and payload.definition_text is not None:
        import yaml as _yaml

        try:
            definition = _yaml.safe_load(payload.definition_text)
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Could not parse the registry file: {exc}"
            )
    if definition is None:
        raise HTTPException(
            status_code=400, detail="Provide a registry definition or definition_text"
        )
    with instance_session(instance_id) as (local, db):
        result = _call(
            service.import_site_registry,
            db,
            local,
            definition,
            update_existing=payload.update_existing,
            dry_run=payload.dry_run,
            actor=api_key,
        )
    return result


@router.post("/instances/{instance_id}/sites/{site_id}/discover", status_code=202)
def discover_site(
    instance_id: str,
    site_id: str,
    payload: Optional[DiscoveryRun] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Start discovery. Returns immediately with a run to poll.

    A real site takes minutes to crawl politely, which no HTTP request can hold.
    The run is a job: this returns ``202`` with its id, and the client watches the
    run row. ``candidates`` in the body is the deterministic path used by the demo
    and tests, which still executes inline because it is instant.
    """
    # An upload source holds files, not a website. Refusing here rather than in
    # the worker means the curator gets the reason immediately instead of a run
    # that fails a minute later.
    with instance_session(instance_id) as (local, db):
        site = db.get(service.KBReferenceSite, site_id)
        if site is None or site.instance_id != local.id:
            raise HTTPException(status_code=404, detail="Reference site not found")
        if site.url.startswith("upload:"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "This source holds uploaded files, not a website; there is "
                    "nothing to crawl. Upload more files instead."
                ),
            )

    if payload and payload.candidates:
        with instance_session(instance_id) as (local, db):
            return _call(
                service.discover_site,
                db,
                local,
                site_id,
                candidates=payload.candidates,
                actor=api_key,
            )

    run_id = _call(discovery_jobs.submit, instance_id, site_id, trigger="manual", actor=api_key)
    return {"run_id": run_id, "status": "queued", "outcome": None, "async": True}


@router.get("/instances/{instance_id}/discovery-runs/{run_id}")
def get_discovery_run(
    instance_id: str,
    run_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """One run, for polling a job that is still in progress."""
    with instance_session(instance_id) as (local, db):
        run = db.get(service.KBDiscoveryRun, run_id)
        if run is None or run.instance_id != local.id:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": run.as_dict()}


@router.post("/instances/{instance_id}/discovery-runs/{run_id}/cancel")
def cancel_discovery_run(
    instance_id: str,
    run_id: str,
    payload: Optional[JobCancel] = None,
    principal: Principal = Depends(
        require_permission(authz_module.JOB_CANCEL, "{instance_id}")
    ),
) -> Dict[str, Any]:
    """Kill a queued or running discovery run (the author or an administrator)."""
    with instance_session(instance_id) as (local, db):
        run = db.get(service.KBDiscoveryRun, run_id)
        if run is None or run.instance_id != local.id:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _can_cancel_job(principal, instance_id, run.actor):
            raise HTTPException(
                status_code=403,
                detail="Only the run's author or an administrator may kill this crawl.",
            )
        cancelled = _call(
            discovery_jobs.cancel,
            db,
            local.id,
            run_id,
            actor=str(principal),
            reason=payload.reason if payload else None,
        )
        return {"run": cancelled}


@router.get("/instances/{instance_id}/discovery-runs")
def list_discovery_runs(
    instance_id: str,
    site_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Discovery run log: every attempt, including the ones that found nothing.

    A run that surfaced nothing is the case a curator most needs to see, so these
    are recorded rather than inferred from an unchanged registry.
    """
    with instance_session(instance_id) as (local, db):
        return {
            "runs": service.list_discovery_runs(
                db, local, site_id=site_id, limit=limit
            )
        }


@router.get("/instances/{instance_id}/documents/ids")
def list_document_ids(
    instance_id: str,
    status: Optional[str] = None,
    site_id: Optional[str] = Query(
        default=None,
        description="Filter by source. Use 'none' for documents with no source.",
    ),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Every id matching the filters, with no paging.

    Exists so "select all matching" can mean every matching document rather than
    the page on screen. A curator filtering to 1494 candidates and pressing
    "reject all" is making a statement about 1494 documents; acting on the 200
    that happened to be visible would be a silent partial answer to it.

    Ids only: the same filter over 1494 rows is a few kilobytes, where the full
    records would be megabytes of text nobody asked for.
    """
    with instance_session(instance_id) as (local, db):
        return service.list_document_ids(db, local.id, status=status, site_id=site_id)


@router.get("/instances/{instance_id}/documents")
def list_documents(
    instance_id: str,
    status: Optional[str] = None,
    site_id: Optional[str] = Query(
        default=None,
        description="Filter by source. Use 'none' for documents with no source.",
    ),
    include_content: bool = False,
    limit: int = Query(
        200, ge=1, le=1000, description="Page size. The response reports the total."
    ),
    offset: int = Query(0, ge=0),
    sort: str = Query(
        "discovered_at",
        pattern="^(title|type|status|publication_date|discovered_at)$",
        description="Column to order by",
    ),
    direction: str = Query("desc", pattern="^(asc|desc)$"),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """A page of documents, with the total it was taken from.

    ``total`` and ``truncated`` are part of the response so a client cannot
    mistake a page for the whole set. Before this, the list was capped at 200 and
    said nothing: a queue of 1494 candidates rendered 200 rows and looked
    complete.

    ``sort`` and ``direction`` are server-side for the same reason — a browser
    sort would order the visible page and leave the rest behind.
    """
    with instance_session(instance_id) as (local, db):
        return service.list_documents_page(
            db,
            local.id,
            status=status,
            site_id=site_id,
            include_content=include_content,
            limit=limit,
            offset=offset,
            sort=sort,
            direction=direction,
        )


@router.post("/instances/{instance_id}/documents/bulk")
def bulk_document_decision(
    instance_id: str,
    payload: BulkDecision,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            service.bulk_set_document_status,
            db,
            local,
            payload.document_ids,
            payload.decision,
            reason=payload.reason,
            actor=api_key,
        )


@router.get("/instances/{instance_id}/documents/upload-limits")
def upload_limits(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """What this deployment accepts, so the UI can say so before an upload starts.

    Stated up front rather than discovered by failing: a 5 GB archive took twelve
    minutes to reach a server that would have refused it, and the refusal arrived
    as a 502 with no explanation.
    """
    return {"limits": uploads.limits()}


@router.post("/instances/{instance_id}/documents/upload", status_code=202)
async def upload_documents(
    instance_id: str,
    request: Request,
    files: List[UploadFile] = File(...),
    source_name: Optional[str] = Form(default=None),
    source_id: Optional[str] = Form(default=None),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Register uploaded files (or a zip of them) as candidates, as a job.

    The transfer itself happens on this request — that is the only way a browser
    makes one — but everything after it (expanding an archive, extracting text,
    hashing, inserting) runs in the background with a job row for progress. A
    5 GB archive over a slow link outlives any request timeout, and expanding one
    in the request thread is what killed the worker before.

    Files are streamed to a temp directory, never into memory: a 5 GB bytes object
    is 5 GB resident, and expanding it in place doubles that.

    The declared size is checked **before** the body is read, so an upload that
    cannot succeed is refused immediately with the limit named, rather than after
    the transfer.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > uploads.MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"This upload is {int(declared) / (1024 ** 3):.2f} GB, over the "
                f"{uploads.MAX_REQUEST_BYTES / (1024 ** 3):.2f} GB limit for one request. "
                "Split the archive and upload it in parts, or raise "
                "KB_UPLOAD_MAX_TOTAL_BYTES on the server."
            ),
        )

    with instance_session(instance_id) as (local, db):
        if source_id:
            target = db.get(service.KBReferenceSite, source_id)
            if target is None or target.instance_id != local.id:
                raise HTTPException(status_code=404, detail="Reference site not found")
            if not uploads.is_upload_site(target):
                raise HTTPException(
                    status_code=400,
                    detail="That source is a website; uploads need an upload source",
                )

        job = jobs.create(
            db,
            local.id,
            kind=jobs.KIND_UPLOAD,
            total=len(files),
            stage="receiving files",
            detail={"source_name": source_name, "file_count": len(files)},
            actor=api_key,
        )
        job_id = job.id
        actor = api_key
        local_id = local.id

    staging = jobs.staging_dir(local_id, job_id)
    receive_started = time.monotonic()
    received: List[tuple[str, str]] = []
    total_bytes = 0
    try:
        for upload in files:
            name = os.path.basename(upload.filename or "file")
            target_path = os.path.join(staging, name)

            # Starlette has already spooled the body to a temp file, so moving it
            # is a metadata operation and copying it is a second full write of
            # the same bytes. A 5 GB upload paid that twice: once receiving it,
            # once "saving" it. `shutil.move` is a rename within a filesystem.
            source_file = getattr(upload, "file", None)
            spooled_path = getattr(source_file, "name", None)
            moved = False
            if isinstance(spooled_path, str) and os.path.exists(spooled_path):
                size = os.path.getsize(spooled_path)
                try:
                    shutil.move(spooled_path, target_path)
                    moved = True
                except OSError:
                    moved = False
            if not moved:
                size = 0
                with open(target_path, "wb") as handle:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        handle.write(chunk)

            total_bytes += size
            if size > uploads.MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"{name} is {size / (1024 ** 3):.2f} GB, over the "
                        f"{uploads.MAX_UPLOAD_BYTES / (1024 ** 3):.2f} GB limit for one "
                        "uploaded file. Split the archive and upload it in parts."
                    ),
                )
            if total_bytes > uploads.MAX_REQUEST_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"Upload exceeded the "
                        f"{uploads.MAX_REQUEST_BYTES / (1024 ** 3):.2f} GB limit. "
                        "Split the archive and upload it in parts."
                    ),
                )
            received.append((name, target_path))
    except HTTPException:
        jobs.clear_staging(local_id, job_id)
        raise
    except Exception as exc:  # noqa: BLE001 - a broken socket must not 500 silently
        jobs.clear_staging(local_id, job_id)
        raise HTTPException(
            status_code=413,
            detail=f"The upload did not complete: {type(exc).__name__}: {exc}"[:300],
        ) from exc

    # Throughput of the transfer itself, measured on the server.
    #
    # Without this, "the upload is slow" is unattributable: the server cannot tell
    # a slow client link from a slow disk from its own parsing. One number in the
    # response and in the log makes the next report answerable.
    receive_seconds = max(0.0, time.monotonic() - receive_started)
    mb_per_second = (total_bytes / (1024 * 1024) / receive_seconds) if receive_seconds else None
    log.info(
        "upload received instance=%s bytes=%s seconds=%.2f mbps=%s files=%s",
        local_id,
        total_bytes,
        receive_seconds,
        f"{mb_per_second:.1f}" if mb_per_second else "n/a",
        len(received),
    )

    # The work is named and its inputs are data, so it can run in another
    # process: a closure captures this request's session and cannot be sent to a
    # worker. The staging directory is passed as a path and is mounted into the
    # worker at the same place.
    dispatch = jobs.submit(
        local_id,
        job_id,
        job_tasks.TASK_UPLOAD_IMPORT,
        {
            "files": [[name, path] for name, path in received],
            "source_name": source_name,
            "source_id": source_id,
            "actor": actor,
            "total_bytes": total_bytes,
        },
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "files": [name for name, _path in received],
        "bytes_received": total_bytes,
        "receive_seconds": round(receive_seconds, 2),
        "receive_mbps": round(mb_per_second, 1) if mb_per_second else None,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


def _can_cancel_job(principal: Principal, instance_id: str, created_by: Optional[str]) -> bool:
    role = effective_role(principal, instance_id)
    return jobs.may_cancel(
        created_by,
        role=role,
        label=str(principal),
        email=getattr(principal, "email", None),
        is_service=getattr(principal, "is_service", False),
    )


@router.get("/instances/{instance_id}/jobs/{job_id}")
def get_job(
    instance_id: str,
    job_id: str,
    principal: Principal = Depends(get_api_key),
) -> Dict[str, Any]:
    """Progress of one long operation: upload import, or a pipeline run."""
    with instance_session(instance_id) as (local, db):
        job = jobs.get(db, local.id, job_id)
        job["can_cancel"] = _can_cancel_job(principal, instance_id, job.get("created_by"))
        return {"job": job}


@router.get("/instances/{instance_id}/jobs")
def list_jobs(
    instance_id: str,
    limit: int = Query(20, ge=1, le=100),
    principal: Principal = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        rows = jobs.recent(db, local.id, limit=limit)
        for row in rows:
            row["can_cancel"] = _can_cancel_job(principal, instance_id, row.get("created_by"))
        return {"jobs": rows}


@router.post("/instances/{instance_id}/jobs/{job_id}/cancel")
def cancel_job(
    instance_id: str,
    job_id: str,
    payload: Optional[JobCancel] = None,
    principal: Principal = Depends(
        require_permission(authz_module.JOB_CANCEL, "{instance_id}")
    ),
) -> Dict[str, Any]:
    """Kill a queued or running job.

    The job's author (the person who started it) may kill it; a deployment or
    instance administrator may kill any job. The row is marked cancelled at
    once and the running work unwinds at its next checkpoint.
    """
    with instance_session(instance_id) as (local, db):
        job = jobs.get(db, local.id, job_id)
        if not _can_cancel_job(principal, instance_id, job.get("created_by")):
            raise HTTPException(
                status_code=403,
                detail="Only the job's author or an administrator may kill this job.",
            )
        cancelled = _call(
            jobs.cancel,
            db,
            local.id,
            job_id,
            actor=str(principal),
            reason=payload.reason if payload else None,
        )
        cancelled["can_cancel"] = False
        return {"job": cancelled}


@router.get("/instances/{instance_id}/documents/{document_id}/sources")
def list_document_sources(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Every source that included this document.

    A document is unique by content, so the same PDF on two sites is one document
    with one set of embeddings and two source rows. This is where the second
    source is visible.
    """
    with instance_session(instance_id) as (local, db):
        return {
            "sources": service.document_sources(db, local.id, document_id)
        }


@router.get("/instances/{instance_id}/documents/{document_id}/original")
def get_original_document(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
):
    """The file this document was created from.

    Serves the retained original — the uploaded file as it arrived, or the bytes
    of a fetched document — with ``Content-Disposition: inline`` when a browser
    can render the type and ``attachment`` otherwise, so a PDF opens in the tab and
    a DOCX downloads instead of being offered as an unreadable blob.

    A document whose original was not retained (every upload before retention
    existed) answers 404 with an explanation rather than an empty file: "the
    original is not held" and "the original is empty" are different facts.
    """
    from fastapi.responses import FileResponse

    with instance_session(instance_id) as (local, db):
        stored, filename, content_type = _call(
            service.document_original, db, local.id, document_id
        )
    if stored is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "The original file is not held for this document. Uploads "
                "imported before originals were retained cannot be served; "
                "upload the file again to keep it."
            ),
        )
    inline = (content_type or "").split(";")[0].strip().lower() in {
        "application/pdf",
        "text/plain",
        "text/html",
        "text/csv",
        "application/json",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }
    return FileResponse(
        stored,
        media_type=content_type or "application/octet-stream",
        filename=filename,
        content_disposition_type="inline" if inline else "attachment",
    )


@router.get("/instances/{instance_id}/documents/{document_id}")
def get_document(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """One document, its Markdown body, and every metadata field held for it.

    ``metadata`` carries two groups — what was received (inherited) and what the
    pipeline derived (created) — plus the reference links and the graph facts, so
    the preview can show everything a curator needs to judge the document instead
    of a snippet and three badges.
    """
    with instance_session(instance_id) as (local, db):
        return _call(service.document_detail, db, local.id, document_id)


@router.patch("/instances/{instance_id}/documents/{document_id}")
def decide_document(
    instance_id: str,
    document_id: str,
    payload: DocumentDecision,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        document = _call(
            service.set_document_status,
            db,
            local,
            document_id,
            payload.decision,
            reason=payload.reason,
            actor=api_key,
        )
        return {"document": document}


@router.delete("/instances/{instance_id}/documents/{document_id}")
def remove_document(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        document = _call(service.remove_document, db, local, document_id, actor=api_key)
        return {"document": document}


@router.patch("/instances/{instance_id}/documents/{document_id}/content")
def edit_document_content(
    instance_id: str,
    document_id: str,
    payload: DocumentContentUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Correct the text of a source document: new version, diff, re-ingest pending."""
    with instance_session(instance_id) as (local, db):
        return _call(
            service.edit_document_content,
            db,
            local,
            document_id,
            payload.content_text,
            title=payload.title,
            actor=api_key,
        )


def _start_document_process(
    instance_id: str,
    document_id: str,
    action: str,
    payload: Optional[DocumentProcessRequest],
    api_key: str,
) -> Dict[str, Any]:
    """Queue a re-ingest/re-extract job and return the job id to poll."""
    with instance_session(instance_id) as (local, db):
        _document_row(db, local.id, document_id)
        local_id = local.id
        job = jobs.create(
            db,
            local_id,
            kind=jobs.KIND_DOCUMENT,
            stage="queued",
            detail={"document_id": document_id, "action": action},
            actor=api_key,
        )
        job_id = job.id
    dispatch = jobs.submit(
        local_id,
        job_id,
        job_tasks.TASK_DOCUMENT_PROCESS,
        {
            "document_id": document_id,
            "action": action,
            "params": payload.params if payload else None,
            "save_params": bool(payload.save_params) if payload else False,
            "reindex": bool(payload.reindex) if payload else True,
            "actor": api_key,
        },
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


@router.post("/instances/{instance_id}/documents/{document_id}/reingest")
def reingest_document_job(
    instance_id: str,
    document_id: str,
    payload: Optional[DocumentProcessRequest] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Re-ingest, re-extract and re-index one document as a watched job.

    Chunking, embedding, extraction and graph indexing take long enough that a
    synchronous request looks frozen. The returned job id is polled by the
    progress modal; its final detail carries the curation advice.
    """
    return _start_document_process(instance_id, document_id, "ingest", payload, api_key)


@router.post("/instances/{instance_id}/documents/{document_id}/reextract")
def reextract_document_job(
    instance_id: str,
    document_id: str,
    payload: Optional[DocumentProcessRequest] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Re-extract one document from its stored text and re-index it, as a job."""
    return _start_document_process(instance_id, document_id, "extract", payload, api_key)


@router.get("/instances/{instance_id}/documents/{document_id}/ingestion-advice")
def document_ingestion_advice(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The current ingestion report for one document: checks, recommendations
    and what to look at after a run."""
    with instance_session(instance_id) as (local, db):
        doc = _document_row(db, local.id, document_id)
        detail = service.document_extraction_detail(doc, doc.crawl_metadata or {})
        from app.services.kb import ingestion_advice

        return {
            "document_id": doc.id,
            "advice": ingestion_advice.build_document_advice(
                doc,
                detail,
                param_specs=extraction_lib.param_specs(),
                ontology=service.ontology_document(db, local.id),
            ),
        }


@router.post("/instances/{instance_id}/documents/{document_id}/ingest")
def ingest_document(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Re-ingest and re-index a single document."""
    with instance_session(instance_id) as (local, db):
        return _call(
            service.ingest_and_index_document, db, local, document_id, actor=api_key
        )


@router.post("/instances/{instance_id}/documents/{document_id}/rejected/restore")
def restore_rejected_candidate(
    instance_id: str,
    document_id: str,
    payload: RejectedRestoreRequest,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Undo one extraction rejection: write the candidate into the graph.

    The decision is recorded as an override on the document so a later
    re-extraction or re-ingestion keeps the candidate instead of rejecting it
    again.
    """
    with instance_session(instance_id) as (local, db):
        doc = _document_row(db, local.id, document_id)
        if payload.indices is not None:
            return _call(
                service.restore_rejected_candidates,
                db,
                local,
                doc,
                payload.indices,
                actor=api_key,
            )
        if payload.index is None:
            raise HTTPException(
                status_code=400, detail="Give `index` or `indices` to choose what to restore"
            )
        return _call(
            service.restore_rejected_candidate,
            db,
            local,
            doc,
            payload.index,
            actor=api_key,
        )


@router.get("/instances/{instance_id}/documents/{document_id}/extraction")
def document_extraction(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The stored extraction record for a document.

    Includes the effective parameters and overrides, coverage (with per-chunk
    yield), the kept facts (triples, properties, entities), what was rejected
    and why, the graph registration summary and the extraction history.
    """
    with instance_session(instance_id) as (local, db):
        doc = _document_row(db, local.id, document_id)
        metadata = doc.crawl_metadata or {}
        detail = service.document_extraction_detail(doc, metadata)
        return {
            "document_id": doc.id,
            "state": doc.extraction_state,
            "version": doc.extraction_version,
            "error": doc.extraction_error,
            "extraction": metadata.get("extraction"),
            "indexed": bool(metadata.get("indexed")),
            **detail,
        }


@router.put("/instances/{instance_id}/documents/{document_id}/extraction-params")
def update_document_extraction_params(
    instance_id: str,
    document_id: str,
    payload: DocumentExtractionParams,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Save per-document extraction overrides (send an empty object to clear)."""
    with instance_session(instance_id) as (local, db):
        doc = _document_row(db, local.id, document_id)
        return _call(
            service.set_document_extraction_params,
            db,
            local,
            doc,
            payload.params,
            actor=api_key,
        )


@router.post("/instances/{instance_id}/documents/{document_id}/extract")
def extract_document(
    instance_id: str,
    document_id: str,
    force: bool = Query(False, description="Re-extract a document already marked extracted"),
    payload: Optional[DocumentExtractionRun] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """(Re)derive graph facts from a document's text and re-index it.

    An optional JSON body may carry per-document ``params`` (saved on the
    document before extracting) and ``reindex`` (default true, so the new facts
    are written to the graph). The response includes the extraction record.
    """
    with instance_session(instance_id) as (local, db):
        doc = _document_row(db, local.id, document_id)
        if payload is not None:
            result = _call(
                service.reextract_document,
                db,
                local,
                doc,
                actor=api_key,
                params=payload.params,
                save_params=payload.params is not None,
                reindex=payload.reindex,
            )
        else:
            result = service.extract_document_record(
                db, local, doc, actor=api_key, force=force
            )
            if doc.status == "ingested":
                result["indexing"] = service.index_document(db, local, doc, actor=api_key)
        result["effective_extraction"] = service.document_extraction_detail(
            doc, doc.crawl_metadata or {}
        )
        return result


@router.get("/instances/{instance_id}/documents/{document_id}/versions")
def document_versions(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"versions": service.document_versions(db, local.id, document_id)}


@router.post("/instances/{instance_id}/documents/{document_id}/recrawl")
def recrawl_document(
    instance_id: str,
    document_id: str,
    payload: RecrawlRequest,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            service.recrawl_document, db, local, document_id, payload.content_text, actor=api_key
        )






# ----------------------------------------------------------------------
# Export
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/export/brief")
def export_brief_dry_run(
    instance_id: str,
    include_unverified: bool = Query(False),
    principal=Depends(require_permission(authz_module.INSTANCE_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """What a Word export would contain: cards in, cards out, and why."""
    with instance_session(instance_id) as (local, db):
        return export_lib.build_plan(db, local, include_unverified=include_unverified)


@router.post("/instances/{instance_id}/export/brief")
def export_brief(
    instance_id: str,
    include_unverified: bool = Query(False),
    title: Optional[str] = Query(None, max_length=200),
    principal=Depends(require_permission(authz_module.INSTANCE_READ, "{instance_id}")),
):
    """Download a Word brief assembled from approved cards."""
    from fastapi import Response

    with instance_session(instance_id) as (local, db):
        payload = export_lib.write_document(
            db, local, include_unverified=include_unverified, title=title
        )
        slug = local.slug
    filename = f"{slug}-brief.docx"
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ----------------------------------------------------------------------
# Ratings
# ----------------------------------------------------------------------
class RatingIn(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    result_kind: str = "document"
    result_id: str
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=2000)


@router.post("/instances/{instance_id}/ratings", status_code=201)
def rate_result(
    instance_id: str,
    payload: RatingIn,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """Rate one search result. Feedback only; it does not change ranking."""
    with instance_session(instance_id) as (local, db):
        return _call(
            service.rate_result, db, local,
            query=payload.query, result_kind=payload.result_kind,
            result_id=payload.result_id, rating=payload.rating,
            comment=payload.comment, rater=str(principal),
        )


@router.get("/instances/{instance_id}/ratings/summary")
def rating_summary(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.rating_summary(db, local.id)


# ----------------------------------------------------------------------
# Model providers
# ----------------------------------------------------------------------
class ProviderCreate(BaseModel):
    kind: str
    name: str
    base_url: str
    model: str
    dimensions: Optional[int] = None
    api_key_ref: Optional[str] = None
    is_default: bool = True


@router.get("/instances/{instance_id}/models/providers")
def list_model_providers(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"providers": providers_lib.list_providers(db, local.id)}


@router.get("/instances/{instance_id}/models/resolved")
def resolved_model_providers(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """What each kind currently resolves to, and where the choice came from."""
    with instance_session(instance_id) as (local, db):
        return {
            kind: providers_lib.resolve(db, local.id, kind)
            for kind in providers_lib.KINDS
        }


@router.post("/instances/{instance_id}/models/providers", status_code=201)
def add_model_provider(
    instance_id: str,
    payload: ProviderCreate,
    principal=Depends(require_permission(authz_module.INSTANCE_UPDATE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            providers_lib.add_provider, db, local,
            kind=payload.kind, name=payload.name, base_url=payload.base_url,
            model=payload.model, dimensions=payload.dimensions,
            api_key_ref=payload.api_key_ref, is_default=payload.is_default,
        )


@router.delete("/instances/{instance_id}/models/providers/{provider_id}")
def delete_model_provider(
    instance_id: str,
    provider_id: str,
    principal=Depends(require_permission(authz_module.INSTANCE_UPDATE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        if not providers_lib.delete_provider(db, local, provider_id):
            raise HTTPException(404, "Provider not found")
        return {"status": "removed"}


# ----------------------------------------------------------------------
# Evaluation harness
# ----------------------------------------------------------------------
class DatasetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    capability: str
    description: Optional[str] = None
    cases: List[Dict[str, Any]] = Field(default_factory=list)


class ExperimentCreate(BaseModel):
    dataset_id: str
    name: str = ""
    config: Dict[str, Any] = Field(default_factory=dict)


@router.get("/instances/{instance_id}/evaluations/datasets")
def list_eval_datasets(
    instance_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"datasets": evaluation.list_datasets(db, local.id)}


@router.post("/instances/{instance_id}/evaluations/datasets", status_code=201)
def create_eval_dataset(
    instance_id: str,
    payload: DatasetCreate,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    from app.services.kb.evaluation import CaseIn

    cases = [CaseIn(**case) for case in payload.cases]
    with instance_session(instance_id) as (local, db):
        return _call(
            evaluation.create_dataset, db, local,
            name=payload.name, capability=payload.capability,
            description=payload.description, cases=cases, actor=str(principal),
        )


class SeedRequest(BaseModel):
    capability: str
    name: Optional[str] = None


@router.post("/instances/{instance_id}/evaluations/datasets/seed", status_code=201)
def seed_eval_dataset(
    instance_id: str,
    payload: SeedRequest,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    """Propose draft cases from this instance's own cards and documents."""
    with instance_session(instance_id) as (local, db):
        return _call(
            eval_seed.seed_dataset, db, local,
            capability=payload.capability, name=payload.name, actor=str(principal),
        )


@router.get("/instances/{instance_id}/evaluations/datasets/{dataset_id}/cases")
def list_eval_cases(
    instance_id: str,
    dataset_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"cases": _call(evaluation.list_cases, db, local.id, dataset_id)}


@router.get("/instances/{instance_id}/evaluations/experiments")
def list_eval_experiments(
    instance_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"experiments": evaluation.list_experiments(db, local.id)}


@router.post("/instances/{instance_id}/evaluations/experiments", status_code=201)
def create_eval_experiment(
    instance_id: str,
    payload: ExperimentCreate,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            evaluation.create_experiment, db, local,
            dataset_id=payload.dataset_id, name=payload.name,
            config=payload.config, actor=str(principal),
        )


@router.post("/instances/{instance_id}/evaluations/experiments/{experiment_id}/run")
def run_eval_experiment(
    instance_id: str,
    experiment_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    """Run an experiment now and return the run with its per-case results."""
    with instance_session(instance_id) as (local, db):
        return _call(evaluation.run_experiment, db, local, experiment_id, actor=str(principal))


@router.get("/instances/{instance_id}/evaluations/runs")
def list_eval_runs(
    instance_id: str,
    experiment_id: Optional[str] = None,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"runs": evaluation.list_runs(db, local.id, experiment_id=experiment_id)}


@router.get("/instances/{instance_id}/evaluations/runs/{run_id}")
def get_eval_run(
    instance_id: str,
    run_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(evaluation.get_run, db, local.id, run_id)


# ----------------------------------------------------------------------
# LLM usage and footprint
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/llm-usage")
def llm_usage(
    instance_id: str,
    window_hours: int = Query(24 * 30, ge=1, le=8760),
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return usage_lib.usage_summary(db, local.id, window_hours=window_hours)


@router.get("/instances/{instance_id}/llm-usage/basis")
def llm_usage_basis(
    instance_id: str,
    model: str = Query(..., min_length=1),
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """How a model's cost and footprint figures are derived (or why they are absent)."""
    from app.services.kb import footprint

    return footprint.describe(model)


# ----------------------------------------------------------------------
# Card governance: locks, typed relations, freshness, search settings
# ----------------------------------------------------------------------
class LockRequest(BaseModel):
    comment: str = Field(min_length=3, max_length=2000)


@router.post("/instances/{instance_id}/pages/{page_id}/lock")
def lock_page(
    instance_id: str,
    page_id: str,
    payload: LockRequest,
    principal=Depends(require_permission(authz_module.CARD_LOCK, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(governance.lock_page, db, local, page_id, comment=payload.comment, actor=str(principal))


@router.delete("/instances/{instance_id}/pages/{page_id}/lock")
def unlock_page(
    instance_id: str,
    page_id: str,
    force: bool = Query(False),
    principal=Depends(require_permission(authz_module.CARD_LOCK, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            governance.unlock_page, db, local, page_id, actor=str(principal), force=force
        )


class RelationRequest(BaseModel):
    from_type: str = "page"
    from_id: str
    relation_type: str
    to_type: str = "document"
    to_id: str
    origin: str = "human"
    status: str = "confirmed"
    note: Optional[str] = None


@router.get("/instances/{instance_id}/relations")
def list_relations(
    instance_id: str,
    from_type: Optional[str] = None,
    from_id: Optional[str] = None,
    to_type: Optional[str] = None,
    to_id: Optional[str] = None,
    status: Optional[str] = None,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {
            "relations": governance.list_relations(
                db, local.id, from_type=from_type, from_id=from_id,
                to_type=to_type, to_id=to_id, status=status,
            ),
            "relation_types": list(governance.RELATION_TYPE_MATRIX),
        }


@router.post("/instances/{instance_id}/relations", status_code=201)
def add_relation(
    instance_id: str,
    payload: RelationRequest,
    principal=Depends(require_permission(authz_module.RELATION_MANAGE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            governance.add_relation, db, local,
            from_type=payload.from_type, from_id=payload.from_id,
            relation_type=payload.relation_type,
            to_type=payload.to_type, to_id=payload.to_id,
            origin=payload.origin, status=payload.status, note=payload.note,
            actor=str(principal),
        )


@router.post("/instances/{instance_id}/relations/{relation_id}/confirm")
def confirm_relation(
    instance_id: str,
    relation_id: str,
    principal=Depends(require_permission(authz_module.RELATION_MANAGE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(governance.confirm_relation, db, local, relation_id, actor=str(principal))


@router.delete("/instances/{instance_id}/relations/{relation_id}")
def delete_relation(
    instance_id: str,
    relation_id: str,
    principal=Depends(require_permission(authz_module.RELATION_MANAGE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        removed = governance.delete_relation(db, local, relation_id, actor=str(principal))
        if not removed:
            raise HTTPException(404, "Relation not found")
        return {"status": "removed"}


class FreshnessRuleRequest(BaseModel):
    name: str = ""
    max_age_days: int = Field(gt=0, le=3650)
    entity_type: Optional[str] = None


@router.get("/instances/{instance_id}/freshness/rules")
def list_freshness_rules(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"rules": governance.list_freshness_rules(db, local.id)}


@router.post("/instances/{instance_id}/freshness/rules", status_code=201)
def add_freshness_rule(
    instance_id: str,
    payload: FreshnessRuleRequest,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(
            governance.add_freshness_rule, db, local,
            name=payload.name, max_age_days=payload.max_age_days,
            entity_type=payload.entity_type, actor=str(principal),
        )


@router.delete("/instances/{instance_id}/freshness/rules/{rule_id}")
def delete_freshness_rule(
    instance_id: str,
    rule_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        if not governance.delete_freshness_rule(db, local, rule_id):
            raise HTTPException(404, "Rule not found")
        return {"status": "removed"}


@router.post("/instances/{instance_id}/freshness/evaluate")
def evaluate_freshness(
    instance_id: str,
    principal=Depends(require_permission(authz_module.CARD_APPROVE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return governance.evaluate_freshness(db, local, actor=str(principal))


@router.post("/instances/{instance_id}/pages/{page_id}/sections/{section_key}/verify")
def verify_section_citations(
    instance_id: str,
    page_id: str,
    section_key: str,
    principal=Depends(require_permission(authz_module.CARD_EDIT, "{instance_id}")),
) -> Dict[str, Any]:
    """Check that each cited passage supports the sentence citing it."""
    with instance_session(instance_id) as (local, db):
        return _call(
            service.verify_section, db, local, page_id, section_key, actor=str(principal)
        )


@router.get("/instances/{instance_id}/settings/governance")
def get_governance_settings(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"governance": governance.get_governance_settings(db, local.id)}


@router.put("/instances/{instance_id}/settings/governance")
def update_governance_settings(
    instance_id: str,
    payload: Dict[str, Any],
    principal=Depends(require_permission(authz_module.INSTANCE_UPDATE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {
            "governance": _call(
                governance.update_governance_settings, db, local, payload, actor=str(principal)
            )
        }


@router.get("/instances/{instance_id}/settings/search")
def get_search_settings(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"search": governance.get_search_settings(db, local.id)}


@router.put("/instances/{instance_id}/settings/search")
def update_search_settings(
    instance_id: str,
    payload: Dict[str, Any],
    principal=Depends(require_permission(authz_module.INSTANCE_UPDATE, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"search": _call(governance.update_search_settings, db, local, payload, actor=str(principal))}

# ----------------------------------------------------------------------
# Pipeline
# ----------------------------------------------------------------------
@router.post("/instances/{instance_id}/ingest")
def ingest(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.ingest_validated(db, local, actor=api_key)


@router.post("/instances/{instance_id}/index")
def index(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.index_ingested(db, local, actor=api_key)


@router.post("/instances/{instance_id}/pipeline")
def run_pipeline(
    instance_id: str,
    background: bool = Query(
        False, description="Return a job id immediately instead of waiting"
    ),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Ingest → index → suggest → auto-accept.

    On a real corpus this is minutes, which is longer than the web server will hold
    a request — so `?background=true` returns a job id to poll instead. The
    synchronous form is kept for scripts and tests that want the result inline.
    """
    if not background:
        with instance_session(instance_id) as (local, db):
            result = service.run_pipeline(db, local, actor=api_key)
            result["journey"] = service.journey(db, local.id)
            return result

    with instance_session(instance_id) as (local, db):
        job = jobs.create(
            db, local.id, kind=jobs.KIND_PIPELINE, stage="queued", actor=api_key
        )
        job_id = job.id
        local_id = local.id

    dispatch = jobs.submit(
        local_id, job_id, job_tasks.TASK_RUN_PIPELINE, {"actor": api_key}
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


@router.get("/instances/{instance_id}/graph")
def graph(
    instance_id: str,
    limit: int = Query(200, ge=1, le=1000),
    include_rejected: bool = Query(
        False, description="Include nodes a type check has rejected"
    ),
    status: Optional[str] = Query(
        None, description="Only nodes with this status (e.g. rejected)"
    ),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.graph_view(
            db, local.id, limit=limit, include_rejected=include_rejected, status=status
        )


@router.post("/instances/{instance_id}/entities/{entity_id}/restore")
def restore_entity(
    instance_id: str,
    entity_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Put back a graph node that a type check rejected, if a person disagrees."""
    with instance_session(instance_id) as (local, db):
        return {"entity": _call(service.restore_entity, db, local, entity_id, actor=api_key)}


@router.get("/instances/{instance_id}/search")
def search(
    instance_id: str,
    q: str = Query(..., min_length=1),
    limit: int = Query(10, ge=1, le=50),
    mode: Optional[str] = Query(None, pattern="^(hybrid|lexical|semantic)$"),
    section_types: Optional[str] = Query(
        None, description="Comma-separated document section types (findings, methodology, …)"
    ),
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    """Hybrid search over this instance's cards and documents.

    Weights come from the instance's own search settings, so an instance can lean
    lexical or semantic without a code change. ``degraded`` reports when the
    semantic arm could not run, rather than making the lexical half look
    complete.
    """
    with instance_session(instance_id) as (local, db):
        outcome = search_lib.hybrid_search(
            db,
            local.id,
            q,
            limit=limit,
            mode=mode,
            settings=governance.get_search_settings(db, local.id),
            section_types=[t.strip() for t in (section_types or "").split(",") if t.strip()],
        )
        # The pre-existing UI reads `results[].document_id/title/url/snippet`,
        # which the fused payload keeps; it also gains `kind`, `score` and
        # `sources`. Return the document-shaped view under `results` for
        # compatibility and the fused view under `hits`.
        outcome["hits"] = outcome["results"]
        return outcome


# ----------------------------------------------------------------------
# Suggestions
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/embeddings/coverage")
def embedding_coverage(
    instance_id: str,
    principal=Depends(require_permission(authz_module.SEARCH_READ, "{instance_id}")),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.embedding_coverage(db, local)


class ReindexRequest(BaseModel):
    confirm: str = Field(description="The instance slug, as a deliberate confirmation")


@router.post("/instances/{instance_id}/embeddings/reindex")
def reindex_embeddings(
    instance_id: str,
    payload: ReindexRequest,
    principal=Depends(require_permission(authz_module.INSTANCE_UPDATE, "{instance_id}")),
) -> Dict[str, Any]:
    """Drop and rebuild this instance's vectors (destructive; slug-confirmed)."""
    with instance_session(instance_id) as (local, db):
        return _call(service.reindex_embeddings, db, local, confirm=payload.confirm, actor=str(principal))


@router.get("/instances/{instance_id}/suggestions")
def list_suggestions(
    instance_id: str,
    status: Optional[str] = None,
    suggestion_type: Optional[str] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        suggestions = service.list_suggestions(
            db, local.id, status=status, suggestion_type=suggestion_type
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for suggestion in suggestions:
            grouped.setdefault(
                suggestion["entity_type"] or "Ontology & cross-cutting", []
            ).append(suggestion)
        return {"suggestions": suggestions, "grouped": grouped}


@router.post("/instances/{instance_id}/suggestions/generate")
def generate_suggestions(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        created = service.generate_suggestions(db, local, actor=api_key)
        return {"created": created, "suggestions": service.list_suggestions(db, local.id)}


@router.post("/instances/{instance_id}/mentions/promote")
def promote_mentions(
    instance_id: str,
    min_documents: int = Query(5, ge=1, le=1000),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Promote names attested in many documents from `mentioned` to `proposed`.

    A name seen once is a reference; a name hundreds of documents use is a fact
    about the corpus. Promotion is what lets a well-attested entity carry a card
    without an extractor having invented a property for it.
    """
    with instance_session(instance_id) as (local, db):
        return service.promote_corroborated_mentions(
            db, local, actor=api_key, min_documents=min_documents
        )


@router.post("/instances/{instance_id}/suggestions/auto-accept")
def auto_accept(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return service.auto_accept(db, local, actor=api_key)


@router.post("/instances/{instance_id}/suggestions/{suggestion_id}/accept")
def accept_suggestion(
    instance_id: str,
    suggestion_id: str,
    payload: SuggestionResolve,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.resolve_suggestion,
            db,
            local,
            suggestion_id,
            decision="accept",
            reason=payload.reason,
            actor=api_key,
            chosen_value=payload.chosen_value,
        )
        return {"suggestion": row}


@router.post("/instances/{instance_id}/suggestions/{suggestion_id}/dismiss")
def dismiss_suggestion(
    instance_id: str,
    suggestion_id: str,
    payload: SuggestionResolve,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.resolve_suggestion,
            db,
            local,
            suggestion_id,
            decision="dismiss",
            reason=payload.reason,
            actor=api_key,
        )
        return {"suggestion": row}


@router.post("/instances/{instance_id}/suggestions/{suggestion_id}/revert")
def revert_suggestion(
    instance_id: str,
    suggestion_id: str,
    payload: Optional[SuggestionResolve] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.revert_suggestion,
            db,
            local,
            suggestion_id,
            reason=(payload.reason if payload else None),
            actor=api_key,
        )
        return {"suggestion": row}


# ----------------------------------------------------------------------
# Wiki pages
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/pages")
def list_pages(
    instance_id: str,
    search: Optional[str] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"pages": service.list_pages(db, local.id, search=search)}


@router.get("/instances/{instance_id}/pages/{page_id}")
def get_page(
    instance_id: str,
    page_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return _call(service.get_page, db, local.id, page_id)


@router.patch("/instances/{instance_id}/pages/{page_id}")
def edit_page(
    instance_id: str,
    page_id: str,
    payload: PageEdit,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.edit_page_section,
            db,
            local,
            page_id,
            payload.section_key,
            payload.content,
            actor=api_key,
        )
        return {"page": row}


@router.get("/instances/{instance_id}/pages/{page_id}/sections")
def list_page_sections(
    instance_id: str,
    page_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The sections of one knowledge card, in template order.

    A card is composed of named sections — overview, findings, recommendations —
    and each is the unit a reader reads, a curator edits and an agent cites. This
    returns them all with the state a screen needs: content, guidance from the
    template, whether a human edited it, whether it is narrative prose or a
    facts-only fallback, and its citations.

    `mode` is deliberately explicit. A section that could not be summarised is
    reported as `facts` or `empty` rather than as blank prose, because an empty
    string reads as "there is nothing on this subject" when the truth may be that
    a model was unreachable.
    """
    with instance_session(instance_id) as (local, db):
        return _call(service.list_page_sections, db, local.id, page_id)


@router.get("/instances/{instance_id}/pages/{page_id}/sections/{section_key}")
def get_page_section(
    instance_id: str,
    page_id: str,
    section_key: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """One section of one card, with its card for context."""
    with instance_session(instance_id) as (local, db):
        return _call(service.get_page_section, db, local.id, page_id, section_key)


class SectionReplace(BaseModel):
    """Replace one section's prose.

    Only the text is writable here: citations, mode and provenance are produced by
    the generator, and letting a caller set them would let an edited section claim
    a source it does not have. A human edit is recorded — `edited_by` and
    `generated: false` — so a later regeneration can tell what it must not
    overwrite.
    """

    content: str = Field(min_length=0, max_length=200_000)


class SectionLink(BaseModel):
    """One graph link for a section: a node, optionally narrowed to one property."""

    entity_id: str = Field(min_length=1, max_length=64)
    property: Optional[str] = Field(default=None, max_length=120)


class SectionLinksUpdate(BaseModel):
    links: List[SectionLink] = []


class PageGraphNodesUpdate(BaseModel):
    """Additional graph nodes a card is built on (primary node is kept separately)."""

    entity_ids: List[str] = []


@router.get("/instances/{instance_id}/pages/{page_id}/graph-nodes")
def get_page_graph_nodes(
    instance_id: str,
    page_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """The graph nodes a card is built on: primary node plus linked nodes."""
    with instance_session(instance_id) as (local, db):
        return _call(service.page_graph_nodes, db, local.id, page_id)


@router.put("/instances/{instance_id}/pages/{page_id}/graph-nodes")
def set_page_graph_nodes(
    instance_id: str,
    page_id: str,
    payload: PageGraphNodesUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Set the additional graph nodes a card is built on."""
    with instance_session(instance_id) as (local, db):
        page = _call(
            service.set_page_graph_nodes,
            db,
            local,
            page_id,
            [link for link in payload.entity_ids],
            actor=api_key,
        )
        return {"page": page}


@router.put("/instances/{instance_id}/pages/{page_id}/sections/{section_key}/links")
def set_section_links(
    instance_id: str,
    page_id: str,
    section_key: str,
    payload: SectionLinksUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Bind a section to graph nodes and properties."""
    with instance_session(instance_id) as (local, db):
        page = _call(
            service.set_section_links,
            db,
            local,
            page_id,
            section_key,
            [link.model_dump() for link in payload.links],
            actor=api_key,
        )
        return {"page": page}


@router.put("/instances/{instance_id}/pages/{page_id}/sections/{section_key}")
def replace_page_section(
    instance_id: str,
    page_id: str,
    section_key: str,
    payload: SectionReplace,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Replace one section. Idempotent: the same text twice leaves one version."""
    with instance_session(instance_id) as (local, db):
        row = _call(
            service.edit_page_section,
            db,
            local,
            page_id,
            section_key,
            payload.content,
            actor=api_key,
        )
        return {"page": row}


@router.post("/instances/{instance_id}/pages/{page_id}/sections/{section_key}/regenerate")
def regenerate_section(
    instance_id: str,
    page_id: str,
    section_key: str,
    payload: Optional[RegenerateRequest] = None,
    verify: bool = Query(False, description="Run the citation check on the new section"),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Rewrite one section as sourced narrative.

    Returns the new section with its ``mode``: ``narrative`` (generated prose),
    ``evidence`` (deterministic fallback, no model), or ``gap`` (no evidence).
    """
    with instance_session(instance_id) as (local, db):
        return _call(
            service.regenerate_section,
            db,
            local,
            page_id,
            section_key,
            force=bool(payload.force) if payload else False,
            verify=verify,
            actor=api_key,
        )


@router.get("/instances/{instance_id}/pages/{page_id}/revisions")
def list_revisions(
    instance_id: str,
    page_id: str,
    limit: int = Query(50, ge=1, le=200),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Version history for one card, newest first (without section bodies)."""
    with instance_session(instance_id) as (local, db):
        return {"revisions": service.list_revisions(db, local, page_id, limit=limit)}


@router.get("/instances/{instance_id}/pages/{page_id}/revisions/{version}")
def get_revision(
    instance_id: str,
    page_id: str,
    version: int,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """One revision, with its section bodies, for diffing."""
    with instance_session(instance_id) as (local, db):
        return {"revision": _call(service.get_revision, db, local, page_id, version)}


@router.post("/instances/{instance_id}/pages/{page_id}/revisions/{version}/restore")
def restore_revision(
    instance_id: str,
    page_id: str,
    version: int,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Restore an older revision's content as a new version."""
    with instance_session(instance_id) as (local, db):
        return {"page": _call(service.restore_revision, db, local, page_id, version, actor=api_key)}


@router.get("/instances/{instance_id}/pages/{page_id}/comments")
def list_comments(
    instance_id: str,
    page_id: str,
    include_resolved: bool = True,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {
            "comments": _call(
                service.list_comments, db, local, page_id, include_resolved=include_resolved
            )
        }


@router.post("/instances/{instance_id}/pages/{page_id}/comments", status_code=201)
def add_comment(
    instance_id: str,
    page_id: str,
    payload: CommentCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Attach a note, question or issue to a card or one of its sections."""
    with instance_session(instance_id) as (local, db):
        comment = _call(
            service.add_comment,
            db,
            local,
            page_id,
            payload.body,
            section_key=payload.section_key,
            kind=payload.kind,
            actor=api_key,
        )
        return {"comment": comment}


@router.patch("/instances/{instance_id}/pages/{page_id}/comments/{comment_id}")
def resolve_comment(
    instance_id: str,
    page_id: str,
    comment_id: str,
    payload: CommentResolve,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        comment = _call(
            service.set_comment_resolved,
            db,
            local,
            page_id,
            comment_id,
            payload.resolved,
            actor=api_key,
        )
        return {"comment": comment}


@router.post("/instances/{instance_id}/pages/{page_id}/regenerate")
def regenerate_page(
    instance_id: str,
    page_id: str,
    payload: Optional[RegenerateRequest] = None,
    background: bool = Query(
        False, description="Return a job id immediately instead of waiting"
    ),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Rewrite every section of a card, as one operation.

    Section by section internally, so one failure does not cost the whole card,
    and with a per-section report. With ``background=true`` it returns a job id to
    poll: a card takes minutes on a real model, and a request that long is held
    open by the browser — navigate away and, before this, the work stopped.
    """
    force = bool(payload.force) if payload else False

    if not background:
        with instance_session(instance_id) as (local, db):
            return _call(
                service.regenerate_page, db, local, page_id, force=force, actor=api_key
            )

    with instance_session(instance_id) as (local, db):
        local_id = local.id
        job = jobs.create(
            db, local_id, kind=jobs.KIND_PIPELINE, stage="regenerating card", actor=api_key
        )
        job_id = job.id

    dispatch = jobs.submit(
        local_id,
        job_id,
        job_tasks.TASK_REGENERATE_PAGE,
        {"page_id": page_id, "force": force, "actor": api_key},
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


@router.get("/instances/{instance_id}/cards/staleness")
def card_staleness(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Which cards predate the evidence they are built on.

    A card is out of date when the documents informing its entity are a superset
    of the ones it cites. Drafts can be regenerated automatically; approved cards
    are reported as needing review, because rewriting a signed-off card would
    destroy the thing the signature means.
    """
    with instance_session(instance_id) as (local, db):
        return service.cards_needing_refresh_endpoint_payload(db, local.id)


@router.post("/instances/{instance_id}/cards/refresh")
def refresh_cards(
    instance_id: str,
    background: bool = Query(False),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Regenerate every draft card whose evidence has changed.

    Runs automatically at the end of the pipeline too; this is the on-demand form
    for a curator who has just validated documents and does not want to wait for
    the next run.
    """
    if not background:
        with instance_session(instance_id) as (local, db):
            return service.refresh_stale_cards(db, local, actor=api_key)

    with instance_session(instance_id) as (local, db):
        local_id = local.id
        job = jobs.create(
            db, local_id, kind=jobs.KIND_PIPELINE, stage="refreshing cards", actor=api_key
        )
        job_id = job.id

    dispatch = jobs.submit(
        local_id, job_id, job_tasks.TASK_REFRESH_STALE_CARDS, {"actor": api_key}
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


class BulkDeletePages(BaseModel):
    """Delete a chosen set of cards.

    ``remember`` keeps the deleted cards from being proposed again on the next
    suggestion run. It is on by default because deleting a card is a decision;
    turn it off for a deliberate clean-out, where the point is to start over.
    """

    page_ids: List[str] = Field(min_length=1, max_length=5000)
    remember: bool = True
    reason: Optional[str] = Field(default=None, max_length=500)


@router.post("/instances/{instance_id}/pages/bulk-delete")
def bulk_delete_pages(
    instance_id: str,
    payload: BulkDeletePages,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Delete several cards in one transaction.

    Declared before the single-card routes so ``bulk-delete`` is never read as
    a page id. Unknown ids are reported in ``missing`` rather than failing the
    whole request: the caller sent a set, and the rest of it should still go.
    """
    with instance_session(instance_id) as (local, db):
        return service.delete_pages(
            db,
            local,
            payload.page_ids,
            actor=api_key,
            remember=payload.remember,
            reason=payload.reason,
        )


@router.delete("/instances/{instance_id}/pages/{page_id}")
def delete_page(
    instance_id: str,
    page_id: str,
    remember: bool = Query(True, description="Do not propose this card again"),
    reason: Optional[str] = Query(None, max_length=500),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Delete one card. The graph entity and its facts are kept."""
    with instance_session(instance_id) as (local, db):
        return _call(
            service.delete_page,
            db,
            local,
            page_id,
            actor=api_key,
            remember=remember,
            reason=reason,
        )


@router.post("/instances/{instance_id}/cards/regenerate-all")
def regenerate_all_cards(
    instance_id: str,
    payload: Optional[RegenerateRequest] = None,
    include_approved: bool = Query(
        False, description="Also rewrite approved cards (voids the approval)"
    ),
    background: bool = Query(
        True, description="Return a job id immediately instead of waiting"
    ),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Rewrite every section of every card, as one job.

    The on-demand counterpart of the stale-card refresh: after a corpus change
    or an ontology edit, every card is out of date at once, and fixing them one
    at a time is not a workflow.
    """
    force = bool(payload.force) if payload else False

    if not background:
        with instance_session(instance_id) as (local, db):
            return _call(
                service.regenerate_all_cards,
                db,
                local,
                force=force,
                include_approved=include_approved,
                actor=api_key,
            )

    with instance_session(instance_id) as (local, db):
        local_id = local.id
        job = jobs.create(
            db, local_id, kind=jobs.KIND_PIPELINE, stage="regenerating every card", actor=api_key
        )
        job_id = job.id

    dispatch = jobs.submit(
        local_id,
        job_id,
        job_tasks.TASK_REGENERATE_ALL_CARDS,
        {"force": force, "include_approved": include_approved, "actor": api_key},
    )
    return {
        "job_id": job_id,
        "status": "queued",
        "dispatch": dispatch,
        "poll": f"/instances/{instance_id}/jobs/{job_id}",
    }


@router.post("/instances/{instance_id}/pages/{page_id}/approve")
def approve_page(
    instance_id: str,
    page_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        row = _call(service.approve_page, db, local, page_id, actor=api_key)
        return {"page": row}


# ----------------------------------------------------------------------
# Strategic frameworks and document mapping
#
# A framework is a versioned vocabulary a document is scored against. It is not
# an ontology: a component is a dimension to classify documents along ("GCM
# objective 7"), while an entity is something the corpus talks about. Kept in its
# own tables for that reason — see services/kb/frameworks.py.
# ----------------------------------------------------------------------
class FrameworkCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = None
    source_url: Optional[str] = None


class ComponentIn(BaseModel):
    code: str = Field(min_length=1, max_length=60)
    title: str = Field(min_length=1, max_length=500)
    description: Optional[str] = None
    level: int = Field(default=1, ge=1, le=10)
    parent_code: Optional[str] = Field(default=None, max_length=60)
    sort_order: int = 0
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ComponentsIn(BaseModel):
    components: List[ComponentIn] = Field(default_factory=list)
    # (from_code, to_code, link_type) — the crosswalk coarse-to-fine runs follow.
    links: List[tuple[str, str, str]] = Field(default_factory=list)


class FrameworkImport(BaseModel):
    directory: str = Field(min_length=1, description="Server-side vocabulary directory")
    name: str = Field(min_length=1, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=120)


class FrameworkUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    source_url: Optional[str] = None
    settings: Optional[Dict[str, Any]] = None


class ComponentUpdate(BaseModel):
    code: Optional[str] = Field(default=None, min_length=1, max_length=60)
    title: Optional[str] = Field(default=None, min_length=1, max_length=500)
    description: Optional[str] = None
    level: Optional[int] = Field(default=None, ge=1, le=10)
    parent_code: Optional[str] = Field(default=None, max_length=60)
    clear_parent: bool = False
    sort_order: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None


class FrameworkDefinitionImport(BaseModel):
    definition: Optional[Dict[str, Any]] = None
    # Raw JSON or YAML text from an uploaded file; parsed server-side so the
    # browser needs no YAML dependency. When both are given, `definition` wins.
    definition_text: Optional[str] = None
    name: Optional[str] = Field(default=None, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=120)
    publish: bool = False


class MappingRunCreate(BaseModel):
    framework_id: str
    document_ids: List[str] = Field(default_factory=list)
    config: Dict[str, Any] = Field(default_factory=dict)
    scope: Dict[str, Any] = Field(default_factory=dict)


class MappingRunExecute(BaseModel):
    level: Optional[int] = Field(default=None, ge=1, le=10)
    component_ids: Optional[List[str]] = None
    budget_tokens: Optional[int] = Field(default=None, ge=200)
    narrow: Optional[Dict[str, Any]] = None
    model: Optional[str] = None


class SectionCorrection(BaseModel):
    section_type: str = Field(min_length=1, max_length=40)


def _framework_components_markdown(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "id": row["id"],
            "code": row["code"],
            "title": row["title"],
            "description": row.get("description"),
            "parent_id": row.get("parent_id"),
            "level": row.get("level", 1),
        }
        for row in rows
    ]


@router.get("/instances/{instance_id}/frameworks")
def list_frameworks(
    instance_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"frameworks": frameworks.list_frameworks(db, local.id)}


@router.post("/instances/{instance_id}/frameworks", status_code=201)
def create_framework(
    instance_id: str,
    payload: FrameworkCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        created = _call(
            frameworks.create_framework,
            db,
            local,
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            source_url=payload.source_url,
            actor=api_key,
        )
        return {"framework": created}


@router.post("/instances/{instance_id}/frameworks/import", status_code=201)
def import_framework(
    instance_id: str,
    payload: FrameworkImport,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Import and publish a framework from a vocabulary directory on the server.

    An operator action, not a runtime dependency: the directory is read once and
    the result is a published framework version that later runs refer to by id.
    """
    with instance_session(instance_id) as (local, db):
        imported = _call(
            frameworks.import_iomeval_framework,
            db,
            local,
            payload.directory,
            name=payload.name,
            slug=payload.slug,
            actor=api_key,
        )
        return {"framework": imported}


@router.post("/instances/{instance_id}/frameworks/import-definition", status_code=201)
def import_framework_definition(
    instance_id: str,
    payload: FrameworkDefinitionImport,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Import a framework definition (the export format) as a new draft version.

    Unlike the server-directory import, this accepts the portable JSON export
    directly: components and links are keyed by component code, so a framework
    exported from one knowledge base can be imported into another.
    """
    definition: Optional[Dict[str, Any]] = payload.definition
    if definition is None and payload.definition_text is not None:
        import yaml as _yaml

        try:
            parsed = _yaml.safe_load(payload.definition_text)
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Could not parse the framework file: {exc}"
            )
        if not isinstance(parsed, dict):
            raise HTTPException(
                status_code=400,
                detail="The framework file must contain one JSON/YAML object",
            )
        definition = parsed
    if definition is None:
        raise HTTPException(
            status_code=400, detail="Supply a framework definition or its JSON/YAML text"
        )
    with instance_session(instance_id) as (local, db):
        imported = _call(
            frameworks.import_framework_definition,
            db,
            local,
            definition,
            name=payload.name,
            slug=payload.slug,
            publish_now=payload.publish,
            actor=api_key,
        )
        return {"framework": imported}


@router.get("/instances/{instance_id}/frameworks/{framework_id}")
def get_framework(
    instance_id: str,
    framework_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"framework": _call(frameworks.get_framework, db, local.id, framework_id)}


@router.patch("/instances/{instance_id}/frameworks/{framework_id}")
def update_framework(
    instance_id: str,
    framework_id: str,
    payload: FrameworkUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Edit a draft framework's metadata (name, description, source URL, settings)."""
    with instance_session(instance_id) as (local, db):
        updated = _call(
            frameworks.update_framework,
            db,
            local,
            framework_id,
            name=payload.name,
            description=payload.description,
            source_url=payload.source_url,
            settings=payload.settings,
        )
        return {"framework": updated}


@router.post("/instances/{instance_id}/frameworks/{framework_id}/new-version", status_code=201)
def clone_framework_version(
    instance_id: str,
    framework_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Clone a published framework into the next draft version for editing."""
    with instance_session(instance_id) as (local, db):
        cloned = _call(
            frameworks.clone_as_new_version,
            db,
            local,
            framework_id,
            actor=api_key,
        )
        return {"framework": cloned}


@router.get("/instances/{instance_id}/frameworks/{framework_id}/export")
def export_framework(
    instance_id: str,
    framework_id: str,
    format: str = Query(default="json", pattern="^(json|yaml)$"),
    api_key: str = Depends(get_api_key),
):
    """Download one framework version as a portable definition (JSON or YAML)."""
    from fastapi import Response
    import yaml as _yaml

    with instance_session(instance_id) as (local, db):
        payload = _call(frameworks.export_framework, db, local.id, framework_id)
    slug = str(payload.get("slug") or "framework")
    filename = f"{slug}-v{payload.get('version', 1)}.{format}"
    if format == "yaml":
        text = _yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        media = "application/x-yaml"
    else:
        import json as _json

        text = _json.dumps(payload, indent=2, ensure_ascii=False)
        media = "application/json"
    return Response(
        content=text,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/instances/{instance_id}/frameworks/{framework_id}/components/{component_id}")
def update_framework_component(
    instance_id: str,
    framework_id: str,
    component_id: str,
    payload: ComponentUpdate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Edit one component of a draft framework (code, title, description, level, parent)."""
    with instance_session(instance_id) as (local, db):
        updated = _call(
            frameworks.update_component,
            db,
            local,
            framework_id,
            component_id,
            code=payload.code,
            title=payload.title,
            description=payload.description,
            level=payload.level,
            parent_code=payload.parent_code,
            clear_parent=payload.clear_parent,
            sort_order=payload.sort_order,
            metadata=payload.metadata,
        )
        return {"component": updated}


@router.delete("/instances/{instance_id}/frameworks/{framework_id}/components/{component_id}")
def delete_framework_component(
    instance_id: str,
    framework_id: str,
    component_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Delete a component and its descendants from a draft framework."""
    with instance_session(instance_id) as (local, db):
        result = _call(
            frameworks.delete_component,
            db,
            local,
            framework_id,
            component_id,
        )
        return result


@router.post("/instances/{instance_id}/frameworks/{framework_id}/components", status_code=201)
def add_framework_components(
    instance_id: str,
    framework_id: str,
    payload: ComponentsIn,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        specs = [
            frameworks.ComponentSpec(
                code=item.code,
                title=item.title,
                description=item.description,
                level=item.level,
                parent_code=item.parent_code,
                sort_order=item.sort_order,
                metadata=item.metadata,
            )
            for item in payload.components
        ]
        counts = _call(
            frameworks.add_components,
            db,
            local,
            framework_id,
            specs,
            links=payload.links,
        )
        return {"added": counts}


@router.post("/instances/{instance_id}/frameworks/{framework_id}/publish")
def publish_framework(
    instance_id: str,
    framework_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {"framework": _call(frameworks.publish, db, local, framework_id)}


# ----------------------------------------------------------------------
# Mapping runs
# ----------------------------------------------------------------------
@router.post("/instances/{instance_id}/mapping-runs", status_code=201)
def create_mapping_run(
    instance_id: str,
    payload: MappingRunCreate,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        run = _call(
            mapper.create_run,
            db,
            local,
            framework_id=payload.framework_id,
            document_ids=payload.document_ids,
            config=payload.config,
            scope=payload.scope,
        )
        return {"run": run}


@router.get("/instances/{instance_id}/mapping-runs")
def list_mapping_runs(
    instance_id: str,
    framework_id: Optional[str] = None,
    limit: int = Query(default=50, ge=1, le=200),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        query = db.query(mapper.KBMappingRun).filter(
            mapper.KBMappingRun.instance_id == local.id
        )
        if framework_id:
            query = query.filter(mapper.KBMappingRun.framework_id == framework_id)
        rows = (
            query.order_by(mapper.KBMappingRun.started_at.desc()).limit(limit).all()
        )
        return {"runs": [row.as_dict() for row in rows]}


@router.get("/instances/{instance_id}/mapping-runs/diff")
def diff_mapping_runs(
    instance_id: str,
    from_run: str = Query(alias="from"),
    to_run: str = Query(alias="to"),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """What changed between two runs, transitions first.

    Declared before ``/mapping-runs/{run_id}`` so "diff" is not read as an id.
    """
    with instance_session(instance_id) as (local, db):
        runs = []
        for run_id in (from_run, to_run):
            run = _call(db.get, mapper.KBMappingRun, run_id)
            if run is None or run.instance_id != local.id:
                raise HTTPException(status_code=404, detail=f"run {run_id} not found")
            runs.append(run)
        if runs[0].framework_id != runs[1].framework_id:
            raise HTTPException(
                status_code=400,
                detail="runs score different frameworks; a diff would compare unrelated scores",
            )

        def rows_for(run_id: str) -> List[Dict[str, Any]]:
            rows = (
                db.query(mapper.KBDocumentMapping)
                .filter(
                    mapper.KBDocumentMapping.instance_id == local.id,
                    mapper.KBDocumentMapping.run_id == run_id,
                )
                .all()
            )
            return [
                {
                    "document_id": row.document_id,
                    "component_id": row.component_id,
                    "score": row.score,
                    "band": row.band,
                }
                for row in rows
            ]

        codes = {
            row.id: row.code
            for row in db.query(mapper.KBFrameworkComponent)
            .filter(mapper.KBFrameworkComponent.framework_id == runs[0].framework_id)
            .all()
        }
        report = run_diff.compare(rows_for(from_run), rows_for(to_run), component_codes=codes)
        return {
            "from": from_run,
            "to": to_run,
            "framework_id": runs[0].framework_id,
            "report": report,
        }


@router.get("/instances/{instance_id}/mapping-runs/{run_id}")
def get_mapping_run(
    instance_id: str,
    run_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        run = db.get(mapper.KBMappingRun, run_id)
        if run is None or run.instance_id != local.id:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": run.as_dict()}


@router.post("/instances/{instance_id}/mapping-runs/{run_id}/execute")
def execute_mapping_run(
    instance_id: str,
    run_id: str,
    payload: MappingRunExecute,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Execute a run synchronously.

    A mapping run makes one model call per document (plus the coarse pass when
    narrowing), so it is a request that can take minutes on a large corpus. The
    caller sees the finished run or the failure; the run row records which.
    """
    with instance_session(instance_id) as (local, db):
        result = _call(
            mapper.run_mapping,
            db,
            local,
            run_id,
            level=payload.level,
            component_ids=payload.component_ids,
            budget_tokens=payload.budget_tokens,
            narrow=payload.narrow,
            model=payload.model,
            actor=api_key,
        )
        return {"run": result}


# ----------------------------------------------------------------------
# Reading scores
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/documents/{document_id}/mappings")
def document_mappings(
    instance_id: str,
    document_id: str,
    run_id: Optional[str] = None,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        return {
            "mappings": mapper.document_mappings(
                db, local.id, document_id, run_id=run_id
            )
        }


@router.get("/instances/{instance_id}/framework-components/{component_id}/documents")
def component_documents(
    instance_id: str,
    component_id: str,
    min_band: Optional[str] = None,
    limit: int = Query(default=50, ge=1, le=200),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Which documents are evidence for this component — the whole point."""
    with instance_session(instance_id) as (local, db):
        return {
            "documents": mapper.component_documents(
                db, local.id, component_id, min_band=min_band, limit=limit
            )
        }


# ----------------------------------------------------------------------
# Section correction (F4.4)
# ----------------------------------------------------------------------
@router.get("/instances/{instance_id}/documents/{document_id}/chunks")
def list_chunks(
    instance_id: str,
    document_id: str,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    with instance_session(instance_id) as (local, db):
        rows = (
            db.query(service.KBChunk)
            .filter(
                service.KBChunk.instance_id == local.id,
                service.KBChunk.document_id == document_id,
            )
            .order_by(service.KBChunk.chunk_index)
            .all()
        )
        return {
            "chunks": [
                {
                    "id": row.id,
                    "chunk_index": row.chunk_index,
                    "section_type": row.section_type,
                    "section_type_source": row.section_type_source,
                    "content": row.content,
                }
                for row in rows
            ]
        }


@router.patch("/instances/{instance_id}/documents/{document_id}/chunks/{chunk_id}/section")
def correct_chunk_section(
    instance_id: str,
    document_id: str,
    chunk_id: str,
    payload: SectionCorrection,
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """A human label that survives re-ingestion, with the previous one audited."""
    with instance_session(instance_id) as (local, db):
        return _call(
            corrections.set_section_type,
            db,
            local.id,
            document_id,
            chunk_id,
            payload.section_type,
            actor=api_key,
        )
