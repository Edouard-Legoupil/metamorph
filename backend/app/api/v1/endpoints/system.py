"""Platform status for the administration screen.

Read-only, no secrets: it reports which storage and which model endpoints the
deployment is configured to use, and whether they answer. Credentials, keys and
DSNs are never included — an administration page that leaks a password into a
browser is worse than one that cannot show it.

Scope note: this describes the *platform*. Per-knowledge-base facts (documents,
graph, suggestions, metrics) belong to the instance endpoints under ``/kb``.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from app.core import authz, runtime_settings
from app.core.security import Principal, get_api_key, get_principal
from app.core.settings_catalog import (
    BY_KEY,
    CATALOG,
    SettingValueError,
    normalise_value,
)
from app.database import engine

router = APIRouter(prefix="/system", tags=["system"])
log = logging.getLogger(__name__)

PROBE_TIMEOUT = 2.5


def _probe(url: str) -> Dict[str, Any]:
    """GET a service root cheaply. Never raises; reports the failure instead."""
    started = time.perf_counter()
    try:
        with httpx.Client(timeout=PROBE_TIMEOUT) as client:
            response = client.get(url)
        return {
            "url": url,
            "reachable": response.status_code < 500,
            "status": response.status_code,
            "latency_ms": round((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:
        return {
            "url": url,
            "reachable": False,
            "status": None,
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "error": type(exc).__name__,
        }


def _redacted_host(url: str) -> str:
    """Keep scheme/host/port/path; drop credentials and query.

    ``copy_with(username=None)`` means "leave unchanged" in httpx, so it would
    not strip an embedded credential. Rebuilding the URL from named parts is the
    only form that actually guarantees the userinfo is gone.
    """
    if not url:
        return ""
    try:
        parsed = httpx.URL(url)
        return str(httpx.URL(scheme=parsed.scheme, host=parsed.host, port=parsed.port, path=parsed.path))
    except Exception:
        return ""


@router.get("/info")
def system_info(api_key: str = Depends(get_api_key)) -> Dict[str, Any]:
    llm = _redacted_host(os.getenv("OPENAI_API_BASE") or os.getenv("LLM_BASE_URL") or "")
    embed = _redacted_host(os.getenv("EMBED_BASE_URL") or os.getenv("EMBEDDING_VLLM_URL") or "")

    database: Dict[str, Any] = {}
    instances: List[Dict[str, Any]] = []
    try:
        with engine.connect() as conn:
            database = {
                "name": conn.execute(text("SELECT current_database()")).scalar(),
                "version": conn.execute(text("SHOW server_version")).scalar(),
            }
            rows = conn.execute(
                text(
                    """
                    SELECT id, slug, status, database_name, mcp_port
                    FROM kb_instances
                    ORDER BY created_at DESC
                    """
                )
            ).fetchall()
            instances = [
                {
                    "id": row[0],
                    "slug": row[1],
                    "status": row[2],
                    "database_name": row[3],
                    "mcp_port": row[4],
                }
                for row in rows
            ]
    except Exception as exc:
        database = {"error": str(exc)[:200]}

    return {
        "platform": {
            "name": "Metamorph",
            "api_prefix": "/api/v1",
            "vector_dimensions": int(os.getenv("VECTOR_DIMENSIONS", "1024")),
        },
        "database": database,
        "models": {
            "reasoning": {**_probe(f"{llm.rstrip('/')}/models" if llm else ""), "configured": bool(llm)},
            "embeddings": {**_probe(f"{embed.rstrip('/')}/models" if embed else ""), "configured": bool(embed)},
        },
        "instances": instances,
    }


@router.get("/jobs")
def system_jobs(principal: Principal = Depends(get_principal)) -> Dict[str, Any]:
    """Active long-running work across every knowledge base (administrators).

    Each knowledge base owns its own database, so this opens each instance and
    reads its ``kb_jobs`` and running ``kb_discovery_runs``. The system
    administrator sees every queued or running job and may kill any of them
    from the platform screen.
    """
    _require_admin(principal)
    from app.models.sql.kb import KBDiscoveryRun, KBInstance, KBJob
    from app.services.kb.session import control_session, instance_session

    control = control_session()
    try:
        rows = (
            control.query(KBInstance)
            .filter(KBInstance.status != "archived")
            .order_by(KBInstance.created_at.desc())
            .all()
        )
        instances = [(row.id, row.name, row.slug) for row in rows]
    finally:
        control.close()

    active: List[Dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for instance_id, name, slug in instances:
        try:
            with instance_session(instance_id) as (_local, db):
                job_rows = (
                    db.query(KBJob)
                    .filter(KBJob.status.in_(("queued", "running")))
                    .order_by(KBJob.created_at.desc())
                    .limit(50)
                    .all()
                )
                for job in job_rows:
                    data = job.as_dict()
                    data.update(
                        {
                            "source": "job",
                            "instance_id": instance_id,
                            "instance_name": name,
                            "instance_slug": slug,
                            "can_cancel": True,
                        }
                    )
                    active.append(data)

                run_rows = (
                    db.query(KBDiscoveryRun)
                    .filter(KBDiscoveryRun.status.in_(("queued", "running")))
                    .order_by(KBDiscoveryRun.started_at.desc())
                    .limit(50)
                    .all()
                )
                for run in run_rows:
                    data = run.as_dict()
                    elapsed = None
                    if run.started_at is not None:
                        started = run.started_at
                        if started.tzinfo is None:
                            started = started.replace(tzinfo=timezone.utc)
                        elapsed = round((now - started).total_seconds())
                    active.append(
                        {
                            "id": run.id,
                            "kind": "discovery",
                            "status": run.status,
                            "stage": f"crawl chunk {run.chunks} · {run.remaining} URL(s) left",
                            "done": run.chunks,
                            "total": 0,
                            "percent": None,
                            "detail": run.report or {},
                            "error": (run.report or {}).get("job_error"),
                            "created_by": run.actor,
                            "created_at": data.get("started_at"),
                            "started_at": data.get("started_at"),
                            "finished_at": None,
                            "elapsed_seconds": elapsed,
                            "source": "discovery",
                            "instance_id": instance_id,
                            "instance_name": name,
                            "instance_slug": slug,
                            "can_cancel": True,
                        }
                    )
        except Exception as exc:  # one unavailable instance must not hide the rest
            log.warning("system jobs: could not read %s: %s", slug, exc)
            continue

    active.sort(key=lambda item: item.get("started_at") or item.get("created_at") or "", reverse=True)
    return {"jobs": active}


def _metadata(raw: Any) -> Dict[str, Any]:
    """Decode the json_value column whether the driver returned a dict or text."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        import json

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _require_admin(principal) -> None:
    if not getattr(principal, "is_service", False) and authz.rank(
        getattr(principal, "role", None)
    ) < authz.rank("admin"):
        raise HTTPException(
            status_code=403, detail="Only an administrator may change platform settings."
        )


def _catalog_rows() -> tuple[List[Dict[str, Any]], str, Any]:
    """Read the catalogue from the control database, falling back to code."""
    rows: List[Dict[str, Any]] = []
    source = "database"
    error: Any = None
    try:
        with engine.connect() as conn:
            result = conn.execute(
                text(
                    """
                    SELECT key, value, json_value, description, category,
                           is_editable, override_value, updated_by
                    FROM app_settings
                    ORDER BY category, key
                    """
                )
            ).fetchall()
        rows = [
            {
                "key": row[0],
                "value": row[1],
                "json_value": row[2],
                "description": row[3],
                "category": row[4],
                "is_editable": bool(row[5]),
                "override_value": row[6],
                "updated_by": row[7],
            }
            for row in result
        ]
    except Exception as exc:
        error = str(exc)[:200]

    if not rows:
        # The table exists from the control baseline; the catalogue migration
        # seeds it and init_db re-syncs it. Falling back to the in-code catalogue
        # keeps the endpoint truthful on a database that has not been seeded yet,
        # and `source` says which one answered.
        source = "catalog"
        rows = [
            {
                "key": spec.key,
                "value": None if spec.secret else spec.default,
                "json_value": spec.metadata(),
                "description": spec.description,
                "category": spec.category,
                "is_editable": spec.editable,
                "override_value": None,
                "updated_by": None,
            }
            for spec in CATALOG
        ]
    return rows, source, error


def _settings_payload() -> Dict[str, Any]:
    # Ensure the reading worker's view of overrides is current before reporting
    # effective values; the admin endpoint is infrequent, so a forced read is cheap.
    try:
        runtime_settings.refresh(force=True)
    except Exception:  # noqa: BLE001 - reporting must still work without the DB
        pass
    rows, source, error = _catalog_rows()
    settings_out: List[Dict[str, Any]] = []
    for row in rows:
        key = row["key"]
        spec = BY_KEY.get(key)
        meta = _metadata(row["json_value"])
        if spec is not None:
            spec_meta = spec.metadata()
            meta = {
                **meta,
                "type": spec.type,
                "secret": spec.secret,
                "scope": spec.scope,
                "source": spec_meta["source"],
                "restart_required": spec_meta["restart_required"],
                "choices": spec_meta["choices"],
                "min": spec_meta["min"],
                "max": spec_meta["max"],
                "default": spec_meta["default"],
            }
            description = row["description"] or spec.description
            category = row["category"] or spec.category
        else:
            description = row["description"] or ""
            category = row["category"] or "general"
        secret = bool(meta.get("secret"))
        scope = meta.get("scope", "deployment")
        default = meta.get("default", row["value"])
        restart_required = bool(meta.get("restart_required"))
        override = row.get("override_value")
        has_override = override is not None

        env_present = bool(os.getenv(key))
        current: Any = None
        configured: Any = None
        effective_source = "instance"
        pending_restart = False
        override_value = None
        if scope == "deployment":
            override_value = None if secret else override
            if secret:
                configured = bool(has_override or env_present)
                current = None
                effective_source = "override" if has_override else ("env" if env_present else "default")
            else:
                current = runtime_settings.raw(key, default)
                configured = bool(has_override or env_present)
                if has_override and (not restart_required or str(current) == str(override)):
                    effective_source = "override"
                elif env_present:
                    effective_source = "env"
                else:
                    effective_source = "default"
                pending_restart = bool(
                    restart_required and has_override and str(current) != str(override)
                )

        item: Dict[str, Any] = {
            "key": key,
            "value": row["value"],
            "current": current,
            "default": default,
            "description": description,
            "category": category,
            "type": meta.get("type", "string"),
            "scope": scope,
            "secret": secret,
            "is_editable": bool(row.get("is_editable", True)),
            "restart_required": restart_required,
            "choices": meta.get("choices"),
            "min": meta.get("min"),
            "max": meta.get("max"),
            "has_override": has_override,
            "override_value": override_value,
            "source": effective_source,
            "pending_restart": pending_restart,
            "updated_by": row.get("updated_by") if has_override else None,
        }
        if scope == "deployment":
            item["configured"] = configured
        settings_out.append(item)

    settings_out.sort(key=lambda item: (item["category"], item["key"]))
    return {
        "source": source,
        "error": error,
        "count": len(settings_out),
        "categories": sorted({item["category"] for item in settings_out}),
        "settings": settings_out,
    }


@router.get("/settings")
def system_settings(api_key=Depends(get_api_key)) -> Dict[str, Any]:
    """The documented settings catalogue and each setting's effective state.

    Every setting is editable from the administration screen. Deployment
    settings carry an override stored in control.app_settings.override_value;
    the effective precedence is override > environment > catalog default.
    Secrets never return a value — only ``has_override`` / ``configured``.
    Instance-scoped settings are edited per knowledge base through the
    instance settings endpoints.
    """
    return _settings_payload()


class SettingsPatch(BaseModel):
    values: Dict[str, Any]


class SettingPut(BaseModel):
    value: Any = None


def _save(payload: Dict[str, Any], principal) -> Dict[str, Any]:
    _require_admin(principal)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="values must be an object of key -> value")
    normalised: Dict[str, Any] = {}
    for key, raw in payload.items():
        spec = BY_KEY.get(key)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"Unknown setting: {key}")
        if spec.scope != "deployment":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{key} is a per-knowledge-base setting; edit it through the "
                    "knowledge base's settings, not the platform settings."
                ),
            )
        try:
            normalised[key] = normalise_value(key, raw)
        except SettingValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        updated = runtime_settings.save_overrides(
            normalised, actor=str(principal)[:120]
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # database write failed
        raise HTTPException(
            status_code=503, detail=f"Could not store settings: {exc}"
        ) from exc
    result = _settings_payload()
    result["updated"] = updated
    return result


@router.patch("/settings")
def update_system_settings(
    payload: SettingsPatch,
    principal=Depends(get_principal),
) -> Dict[str, Any]:
    """Set or clear (``null``) one or more deployment settings atomically.

    Live settings take effect in every worker within a couple of seconds; a
    setting marked ``restart_required`` is persisted and applied on the next
    process start (``pending_restart`` is true until then).
    """
    return _save(payload.values, principal)


@router.put("/settings/{key}")
def update_system_setting(
    key: str,
    payload: SettingPut,
    principal=Depends(get_principal),
) -> Dict[str, Any]:
    return _save({key: payload.value}, principal)
