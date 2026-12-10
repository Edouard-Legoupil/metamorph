"""
Registry reader for the MCP server.

Reads ``registry/sources.yaml`` and reports it. It does **not** validate: the
validation rules live in ``app/services/source_registry.py`` and are enforced
there, on the deploy path and on POST /api/v1/sources/sync. Duplicating them here
would give two implementations that drift, and the MCP server is the wrong place
to reject a file — an agent asking "what do we ingest?" should get the contents
plus any summary, not a second opinion about whether they are legal.

This module is intentionally dependency-light (PyYAML only) so the MCP image does
not have to carry the application.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

import yaml

# In this image the layout is /app/wiki/registry.py with the registry mounted at
# /app/registry/sources.yaml, so parents[1] is /app. (The backend copy of this
# logic lives one level deeper, under app/services/.)
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "registry" / "sources.yaml"


def path() -> Path:
    return Path(os.getenv("METAMORPH_SOURCE_REGISTRY") or DEFAULT_PATH)


def load() -> Dict[str, Any]:
    target = path()
    if not target.is_file():
        return {"version": None, "sources": [], "_error": f"registry not found: {target}"}
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return {"version": None, "sources": [], "_error": f"invalid YAML: {exc}"}
    if not isinstance(data, dict):
        return {"version": None, "sources": [], "_error": "top level is not a mapping"}
    data.setdefault("sources", [])
    data["_path"] = str(target)
    return data


def summary(data: Dict[str, Any]) -> Dict[str, Any]:
    sources: List[Dict[str, Any]] = data.get("sources") or []
    by_kind: Dict[str, int] = {}
    for entry in sources:
        kind = entry.get("kind", "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "version": data.get("version"),
        "owner": data.get("owner"),
        "path": data.get("_path"),
        "total": len(sources),
        "enabled": sum(1 for e in sources if e.get("enabled")),
        "by_kind": by_kind,
        **({"_error": data["_error"]} if data.get("_error") else {}),
    }
