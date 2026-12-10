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

# Two layouts have to work, and a single hardcoded parent only ever got one of
# them right:
#
#   image   -> /app/wiki/registry.py       -> parents[1] = /app
#   checkout-> <repo>/mcp/wiki/registry.py -> parents[1] = <repo>/mcp  (wrong)
#
# The second case is what CI runs, so the shipped registry was reported as
# missing and the contract tests failed on the first push that added a workflow.
# Re-checked per call, like the backend's ``source_registry.registry_path``: a
# test that points ``METAMORPH_SOURCE_REGISTRY`` at a temporary file, or an
# operator who mounts a registry after start-up, must not be pinned to whatever
# existed at import time.
def _candidates_for(module_file: str) -> tuple:
    """Registry paths to try, nearest parent first.

    The parent index must be guarded: in the image the module is
    ``/app/wiki/registry.py``, which has only two parents, so indexing
    ``parents[3]`` raises ``IndexError`` at import time — a crash on start-up,
    not a missing file. Taking this over a fixed tuple is what a test can pin.
    """
    base = Path(module_file).resolve()
    found = []
    for level in (1, 2, 3):
        try:
            found.append(base.parents[level] / "registry" / "sources.yaml")
        except IndexError:
            continue
    found.append(Path("/app/registry/sources.yaml"))
    return tuple(found)


_CANDIDATES = _candidates_for(__file__)
DEFAULT_PATH = _CANDIDATES[0]


def path() -> Path:
    override = os.getenv("METAMORPH_SOURCE_REGISTRY")
    if override:
        return Path(override)
    for candidate in _CANDIDATES:
        if candidate.is_file():
            return candidate
    return DEFAULT_PATH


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
