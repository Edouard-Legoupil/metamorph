"""
Input-source registry API.

Exposes the master registry (``registry/sources.yaml``) over HTTP so it can be
inspected and reconciled without shell access. Read-only by design: the registry
is a reviewed file, and an HTTP endpoint that rewrites it would make the review
step meaningless. Editing is a file change; this API reports what is in the file,
whether it is valid, and how it compares with the database.
"""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.security import get_api_key
from app.database import get_db
from app.services import source_registry

router = APIRouter(prefix="/sources", tags=["sources"])


@router.get("/", response_model=Dict[str, Any])
async def list_sources(
    api_key: str = Depends(get_api_key),
    enabled_only: bool = False,
) -> Dict[str, Any]:
    """The registry contents, with a summary.

    A malformed registry answers 500 with the validation problems rather than an
    empty list: "no sources" and "the registry is broken" are different answers
    and must not look the same to a caller.
    """
    try:
        data = source_registry.load()
    except source_registry.RegistryError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    problems = source_registry.validate(data)
    return {
        "success": True,
        "summary": source_registry.summary(data),
        "sources": list(
            source_registry.entries(data, enabled_only=enabled_only)
        ),
        "valid": not problems,
        "problems": problems,
    }


@router.get("/validate", response_model=Dict[str, Any])
async def validate_sources(api_key: str = Depends(get_api_key)) -> Dict[str, Any]:
    """Validation report for the registry."""
    try:
        data = source_registry.load()
    except source_registry.RegistryError as exc:
        return {"valid": False, "problems": [str(exc)]}
    problems = source_registry.validate(data)
    return {"valid": not problems, "problems": problems}


@router.get("/diff", response_model=Dict[str, Any])
async def diff_sources(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """What the registry lists versus what the database holds."""
    try:
        data = source_registry.load_validated()
    except source_registry.RegistryError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"success": True, **source_registry.diff_against_db(data, db)}


@router.post("/sync", response_model=Dict[str, Any])
async def sync_sources(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Create/update website rows for every enabled website entry.

    Additive and idempotent: no row is ever deleted by this call.
    """
    try:
        data = source_registry.load_validated()
    except source_registry.RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    result = source_registry.sync_websites(data, db)
    return {"success": True, **result}
