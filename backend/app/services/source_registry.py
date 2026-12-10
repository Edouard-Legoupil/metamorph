"""
Master input-source registry.

Loads ``registry/sources.yaml`` (see that file for the schema and the reasoning
behind having a reviewed list at all), validates it, and seeds the ``websites``
table from ``kind: website`` entries.

Kept deliberately small and dependency-free: the YAML is read with PyYAML, the
validation is plain Python, and the database side is one idempotent upsert. That
makes it usable from the API, from the wiki MCP server, and from a test without
needing a running app.

The registry is *not* the only record of sources. ``websites`` and
``discovered_files`` record what has actually been seen. This file records what
the deployment is sanctioned to read, which is a smaller and reviewed set. Where
they disagree, ``diff_against_db`` reports it instead of silently reconciling.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

log = logging.getLogger(__name__)

VALID_KINDS = {"website", "document", "feed", "api"}
VALID_TRUST = {"authoritative", "institutional", "secondary", "community"}
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")

# The registry lives at metamorph/registry/sources.yaml in the repository, but the
# image flattens backend/ to /app, which changes the depth. Rather than compute one
# offset that is wrong in one of the two layouts, the candidates are listed and the
# first that exists wins:
#   repo  -> metamorph/backend/app/services/x.py -> parents[3] = metamorph/
#   image -> /app/app/services/x.py             -> parents[2] = /app
_REGISTRY_CANDIDATES = (
    Path(__file__).resolve().parents[3] / "registry" / "sources.yaml",
    Path(__file__).resolve().parents[2] / "registry" / "sources.yaml",
    Path("/app/registry/sources.yaml"),
)
DEFAULT_REGISTRY_PATH = next(
    (c for c in _REGISTRY_CANDIDATES if c.is_file()), _REGISTRY_CANDIDATES[0]
)


class RegistryError(ValueError):
    """The registry is malformed. Raised by ``load(validate=True)``."""


def registry_path() -> Path:
    """Path to the registry, overridable for tests and deployments.

    Re-checks the candidates on each call: a test that writes a registry into a
    temporary directory, or an operator who mounts one after the process started,
    must not be pinned to whatever existed at import time.
    """
    override = os.getenv("METAMORPH_SOURCE_REGISTRY")
    if override:
        return Path(override)
    for candidate in _REGISTRY_CANDIDATES:
        if candidate.is_file():
            return candidate
    return DEFAULT_REGISTRY_PATH


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    """Read and parse the registry. Raises RegistryError on malformed YAML."""
    target = Path(path) if path else registry_path()
    if not target.is_file():
        raise RegistryError(f"source registry not found: {target}")
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise RegistryError(f"source registry is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RegistryError("source registry must be a mapping at the top level")
    data.setdefault("sources", [])
    data["_path"] = str(target)
    return data


def validate(data: Dict[str, Any]) -> List[str]:
    """Return a list of problems. Empty means valid.

    Returns rather than raises so a caller can report every problem at once; the
    deploy path treats a non-empty list as fatal (see ``load_validated``).
    """
    problems: List[str] = []
    sources = data.get("sources")

    if not isinstance(sources, list):
        return ["'sources' must be a list"]
    if not sources:
        problems.append("'sources' is empty: a registry with no sources cannot answer what is ingested")

    seen: set[str] = set()
    for index, entry in enumerate(sources):
        where = f"sources[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be a mapping")
            continue

        source_id = entry.get("id")
        if not source_id:
            problems.append(f"{where}: missing 'id'")
        elif not isinstance(source_id, str) or not ID_PATTERN.match(source_id):
            problems.append(
                f"{where}: id {source_id!r} must match {ID_PATTERN.pattern}"
            )
        elif source_id in seen:
            problems.append(f"{where}: duplicate id {source_id!r}")
        else:
            seen.add(source_id)

        kind = entry.get("kind")
        if kind not in VALID_KINDS:
            problems.append(
                f"{where} ({source_id}): kind {kind!r} must be one of {sorted(VALID_KINDS)}"
            )

        # A website is addressed by url; everything else by locator. Accepting
        # either everywhere would let a typo pass validation and only surface when
        # the crawler tried to open a None.
        if kind == "website":
            if not entry.get("url"):
                problems.append(f"{where} ({source_id}): website entries require 'url'")
        elif kind in {"document", "feed", "api"}:
            if not entry.get("locator"):
                problems.append(f"{where} ({source_id}): {kind} entries require 'locator'")

        if not isinstance(entry.get("enabled", False), bool):
            problems.append(f"{where} ({source_id}): 'enabled' must be true or false")

        trust = entry.get("trust")
        if trust is not None and trust not in VALID_TRUST:
            problems.append(
                f"{where} ({source_id}): trust {trust!r} must be one of {sorted(VALID_TRUST)}"
            )

        # An enabled website that cannot be scheduled is a source that silently
        # never runs. The scheduler needs a frequency, so require it here.
        if kind == "website" and entry.get("enabled") is True:
            frequency = entry.get("scrape_frequency") or (data.get("defaults") or {}).get(
                "scrape_frequency"
            )
            if not frequency:
                problems.append(
                    f"{where} ({source_id}): enabled website needs scrape_frequency "
                    "(set it on the entry or under defaults)"
                )

    return problems


def load_validated(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate, raising RegistryError if anything is wrong."""
    data = load(path)
    problems = validate(data)
    if problems:
        raise RegistryError(
            "source registry is invalid:\n  - " + "\n  - ".join(problems)
        )
    return data


def entries(data: Dict[str, Any], kind: Optional[str] = None, enabled_only: bool = False):
    """Iterate sources, optionally filtered by kind and enabled state."""
    for entry in data.get("sources", []):
        if kind and entry.get("kind") != kind:
            continue
        if enabled_only and not entry.get("enabled"):
            continue
        yield entry


def with_defaults(data: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``defaults`` under an entry, entry values winning."""
    merged = dict(data.get("defaults") or {})
    merged.update({k: v for k, v in entry.items() if v is not None})
    return merged


def summary(data: Dict[str, Any]) -> Dict[str, Any]:
    """Counts by kind and by enabled state — what the MCP server reports."""
    by_kind: Dict[str, int] = {}
    enabled = 0
    for entry in data.get("sources", []):
        by_kind[entry.get("kind", "unknown")] = by_kind.get(entry.get("kind", "unknown"), 0) + 1
        if entry.get("enabled"):
            enabled += 1
    return {
        "version": data.get("version"),
        "path": data.get("_path"),
        "owner": data.get("owner"),
        "total": len(data.get("sources", [])),
        "enabled": enabled,
        "by_kind": by_kind,
    }


# ----------------------------------------------------------------------
# Database side
# ----------------------------------------------------------------------
def sync_websites(data: Dict[str, Any], db) -> Dict[str, Any]:
    """Create or update a ``websites`` row for every enabled website entry.

    Idempotent and additive: it never deletes. Removing a source from the
    registry stops future scheduling but keeps the history (discovered files,
    scrape sessions) that references the row — deleting it would cascade that
    away, which is a destructive side effect a registry edit should not have.

    A disabled entry is skipped, not deleted, for the same reason.
    """
    from app.models.sql.website import Website, WebsiteStatus

    created, updated = 0, 0
    for entry in entries(data, kind="website", enabled_only=True):
        cfg = with_defaults(data, entry)
        url = entry["url"]
        row = db.query(Website).filter(Website.url == url).first()
        if row is None:
            row = Website(url=url, domain=entry.get("domain") or _domain(url))
            db.add(row)
            created += 1
        else:
            updated += 1
        row.title = entry.get("title") or row.title
        row.description = entry.get("notes") or row.description
        row.scrape_frequency = cfg.get("scrape_frequency") or row.scrape_frequency
        row.max_pages = int(cfg.get("max_pages") or 50)
        row.max_depth = int(cfg.get("max_depth") or 3)
        row.respect_robots = bool(cfg.get("respect_robots", True))
        row.crawl_delay = float(cfg.get("crawl_delay") or 1.0)
        row.same_domain_only = bool(cfg.get("same_domain_only", True))
        if row.status in (None, WebsiteStatus.PENDING):
            row.status = WebsiteStatus.PENDING

    db.commit()
    return {"created": created, "updated": updated}


def diff_against_db(data: Dict[str, Any], db) -> Dict[str, Any]:
    """Compare the registry with the ``websites`` table.

    Reported, not reconciled: a row in the database that the registry does not
    list may be an operator's ad-hoc addition, and a registry entry with no row
    may simply be disabled. Both are worth seeing, neither is an error.
    """
    from app.models.sql.website import Website

    registered = {e["url"] for e in entries(data, kind="website") if e.get("url")}
    in_db = {row.url for row in db.query(Website.url).all()}
    return {
        "registered_websites": sorted(registered),
        "in_database": sorted(in_db),
        "in_db_not_registered": sorted(in_db - registered),
        "registered_not_in_db": sorted(registered - in_db),
    }


def _domain(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).netloc or url
