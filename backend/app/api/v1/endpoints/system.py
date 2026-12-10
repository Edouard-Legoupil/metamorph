"""Platform status for the administration screen.

Read-only, no secrets: it reports which storage and which model endpoints the
deployment is configured to use, and whether they answer. Credentials, keys and
DSNs are never included — an administration page that leaks a password into a
browser is worse than one that cannot show it.

Scope note: this describes the *platform*. Per-knowledge-base facts (documents,
graph, suggestions, metrics) belong to the instance endpoints under ``/kb``.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import text

from app.core.security import get_api_key
from app.database import engine

router = APIRouter(prefix="/system", tags=["system"])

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
    legacy: Dict[str, int] = {}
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
            for table in ("websites", "discovered_files", "ingestion_jobs", "knowledge_cards"):
                try:
                    legacy[table] = conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() or 0
                except Exception:
                    legacy[table] = 0
    except Exception as exc:
        database = {"error": str(exc)[:200]}

    return {
        "platform": {
            "name": "Metamorph",
            "api_prefix": "/api/v1",
            "vector_dimensions": int(os.getenv("VECTOR_DIMENSIONS", "1024")),
            "storage_provider": os.getenv("STORAGE_PROVIDER", "local"),
        },
        "database": database,
        "models": {
            "reasoning": {**_probe(f"{llm.rstrip('/')}/models" if llm else ""), "configured": bool(llm)},
            "embeddings": {**_probe(f"{embed.rstrip('/')}/models" if embed else ""), "configured": bool(embed)},
        },
        "instances": instances,
        "legacy_counts": legacy,
    }
