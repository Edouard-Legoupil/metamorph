"""Strategic frameworks: the vocabulary a document is scored against.

A framework is imported from a vocabulary file (the iomeval JSON/markdown shapes
are supported, because that is the reference implementation), versioned, and then
used to classify documents.

Why a framework is *not* an ontology entity type
------------------------------------------------
An entity is a thing the corpus talks about — Kakuma, WFP, a settlement. A
framework component is a **dimension to classify a document along** — "GCM
objective 7". Putting it in the graph would make every extraction query ambiguous
(does "Funds" point at an entity or a dimension?) and would let an extractor
invent framework components, which is exactly what the ontology-bound extractor
exists to prevent. So components live in their own tables, versioned separately.

Publishing is immutable
-----------------------
Scores are recorded against a framework *version*. A reworded objective must
therefore be a new version, never an edit, or an old score silently refers to
wording it was never computed against. `publish` freezes a version and refuses
further edits.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBEntity,
    KBFramework,
    KBFrameworkComponent,
    KBFrameworkLink,
    KBInstance,
)

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-") or "framework"


# ----------------------------------------------------------------------
# Creation and lookup
# ----------------------------------------------------------------------
def create_framework(
    db: Session,
    instance: KBInstance,
    *,
    name: str,
    slug: Optional[str] = None,
    description: Optional[str] = None,
    source_url: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Create a draft framework at the next version number for its slug."""
    resolved = slugify(slug or name)
    latest = (
        db.query(KBFramework)
        .filter(KBFramework.instance_id == instance.id, KBFramework.slug == resolved)
        .order_by(KBFramework.version.desc())
        .first()
    )
    version = (latest.version + 1) if latest else 1
    row = KBFramework(
        instance_id=instance.id,
        name=name.strip(),
        slug=resolved,
        version=version,
        status="draft",
        description=description,
        source_url=source_url,
        created_by=actor,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.as_dict()


def _framework(db: Session, instance_id: str, framework_id: str) -> KBFramework:
    row = db.get(KBFramework, framework_id)
    if row is None or row.instance_id != instance_id:
        raise KeyError("framework not found")
    return row


def list_frameworks(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBFramework)
        .filter(KBFramework.instance_id == instance_id)
        .order_by(KBFramework.slug, KBFramework.version.desc())
        .all()
    )
    out = []
    for row in rows:
        data = row.as_dict()
        data["component_count"] = (
            db.query(KBFrameworkComponent)
            .filter(KBFrameworkComponent.framework_id == row.id)
            .count()
        )
        out.append(data)
    return out


def get_framework(db: Session, instance_id: str, framework_id: str) -> Dict[str, Any]:
    row = _framework(db, instance_id, framework_id)
    data = row.as_dict()
    data["components"] = components(db, instance_id, framework_id)
    return data


def components(
    db: Session,
    instance_id: str,
    framework_id: str,
    *,
    level: Optional[int] = None,
    parent_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    query = db.query(KBFrameworkComponent).filter(
        KBFrameworkComponent.instance_id == instance_id,
        KBFrameworkComponent.framework_id == framework_id,
    )
    if level is not None:
        query = query.filter(KBFrameworkComponent.level == level)
    if parent_id is not None:
        query = query.filter(KBFrameworkComponent.parent_id == parent_id)
    rows = query.order_by(
        KBFrameworkComponent.level, KBFrameworkComponent.sort_order, KBFrameworkComponent.code
    ).all()
    return [row.as_dict() for row in rows]


def levels(db: Session, framework_id: str) -> List[int]:
    rows = (
        db.query(KBFrameworkComponent.level)
        .filter(KBFrameworkComponent.framework_id == framework_id)
        .distinct()
        .all()
    )
    return sorted({r[0] for r in rows})


# ----------------------------------------------------------------------
# Authoring
# ----------------------------------------------------------------------
@dataclass
class ComponentSpec:
    code: str
    title: str
    description: Optional[str] = None
    level: int = 1
    parent_code: Optional[str] = None
    sort_order: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)


def add_components(
    db: Session,
    instance: KBInstance,
    framework_id: str,
    specs: Iterable[ComponentSpec],
    *,
    links: Optional[Iterable[Tuple[str, str, str]]] = None,
) -> Dict[str, int]:
    """Add components (and optional crosswalk links) to a DRAFT framework.

    Refused once published: see the module docstring.
    """
    framework = _framework(db, instance.id, framework_id)
    if framework.status != "draft":
        raise ValueError(
            f"framework {framework.slug} v{framework.version} is {framework.status}; "
            "create a new version to change it"
        )

    by_code: Dict[str, KBFrameworkComponent] = {
        row.code: row
        for row in db.query(KBFrameworkComponent)
        .filter(KBFrameworkComponent.framework_id == framework.id)
        .all()
    }
    added = 0
    # Repeat until no further progress: a child may be declared before its parent,
    # and a grandchild before its own parent has been reached. A single pass left
    # such components silently absent, which made a partial vocabulary look like
    # a complete one.
    pending = list(specs)
    while pending:
        remaining: List[ComponentSpec] = []
        progress = False
        for spec in pending:
            if spec.code in by_code:
                continue
            parent = by_code.get(spec.parent_code) if spec.parent_code else None
            if spec.parent_code and parent is None:
                remaining.append(spec)
                continue
            row = KBFrameworkComponent(
                instance_id=instance.id,
                framework_id=framework.id,
                parent_id=parent.id if parent else None,
                code=spec.code,
                title=spec.title,
                description=spec.description,
                level=spec.level,
                sort_order=spec.sort_order,
                metadata_json=spec.metadata or {},
            )
            db.add(row)
            db.flush()
            by_code[spec.code] = row
            added += 1
            progress = True
        if not progress:
            break
        pending = remaining

    if pending:
        # A parent that never appears is a broken vocabulary. Dropping the
        # orphan would publish a framework that silently lacks part of itself.
        missing = sorted({spec.parent_code for spec in pending if spec.parent_code})
        db.rollback()
        raise ValueError(
            "components reference parents that are not in this framework: "
            + ", ".join(missing)
        )

    linked = 0
    for from_code, to_code, link_type in links or []:
        source, target = by_code.get(from_code), by_code.get(to_code)
        if source is None or target is None:
            continue
        exists = (
            db.query(KBFrameworkLink)
            .filter(
                KBFrameworkLink.instance_id == instance.id,
                KBFrameworkLink.from_component_id == source.id,
                KBFrameworkLink.to_component_id == target.id,
                KBFrameworkLink.link_type == link_type,
            )
            .first()
        )
        if exists is not None:
            continue
        db.add(
            KBFrameworkLink(
                instance_id=instance.id,
                from_component_id=source.id,
                to_component_id=target.id,
                link_type=link_type,
            )
        )
        linked += 1

    db.commit()
    return {"components_added": added, "links_added": linked, "total": len(by_code)}


def publish(
    db: Session, instance: KBInstance, framework_id: str, *, settings: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Freeze a draft. Refused when it has no components — an empty vocabulary
    would score every document against nothing and look like a clean run."""
    framework = _framework(db, instance.id, framework_id)
    if framework.status != "draft":
        raise ValueError(f"framework is {framework.status}; only a draft can be published")
    count = (
        db.query(KBFrameworkComponent)
        .filter(KBFrameworkComponent.framework_id == framework.id)
        .count()
    )
    if count == 0:
        raise ValueError("cannot publish a framework with no components")
    framework.status = "published"
    framework.published_at = _now()
    if settings:
        framework.settings = {**(framework.settings or {}), **settings}
    db.commit()
    db.refresh(framework)
    return framework.as_dict()


# ----------------------------------------------------------------------
# Crosswalk traversal (used by coarse-to-fine narrowing)
# ----------------------------------------------------------------------
def successors(db: Session, instance_id: str, component_ids: List[str]) -> List[str]:
    """Components linked *from* the given ones, in insertion order, de-duplicated."""
    if not component_ids:
        return []
    rows = (
        db.query(KBFrameworkLink)
        .filter(
            KBFrameworkLink.instance_id == instance_id,
            KBFrameworkLink.from_component_id.in_(component_ids),
        )
        .order_by(KBFrameworkLink.created_at)
        .all()
    )
    seen: List[str] = []
    for row in rows:
        if row.to_component_id not in seen:
            seen.append(row.to_component_id)
    return seen


# ----------------------------------------------------------------------
# Importing an external vocabulary (iomeval shapes)
# ----------------------------------------------------------------------
def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def components_from_iomeval(directory: str | Path) -> Tuple[List[ComponentSpec], List[Tuple[str, str, str]]]:
    """Read the iomeval vocabulary files into component specs and links.

    Supports the shapes shipped with iomeval:

    * ``srf_enablers.json`` / ``crosscutting_priorities.json`` — a flat list of
      ``{id, title, description}`` at level 1;
    * ``srf_objectives.json`` — objectives → long-term outcomes → short-term
      outcomes → outputs, four nested levels;
    * ``gcms_long.md`` — markdown with ``## `` headings per objective, parsed to
      level 1 (the GCM objectives);
    * ``gcm_to_srf_outputs.json`` — ``{gcm_id: [output_ids]}`` as ``addresses``
      links.

    Files that are absent are skipped, so a partial vocabulary imports cleanly.
    """
    base = Path(directory)
    specs: List[ComponentSpec] = []
    links: List[Tuple[str, str, str]] = []

    def add_flat(filename: str, level: int, prefix: str) -> None:
        path = base / filename
        if not path.is_file():
            return
        data = _read_json(path)
        if not isinstance(data, list):
            return
        for index, item in enumerate(data):
            code = str(item.get("id") or f"{prefix}{index}").upper()
            specs.append(
                ComponentSpec(
                    code=code,
                    title=str(item.get("title") or item.get("name") or code),
                    description=item.get("description"),
                    level=level,
                    sort_order=index,
                    metadata={"source": filename},
                )
            )

    add_flat("srf_enablers.json", 1, "ENB")
    add_flat("crosscutting_priorities.json", 1, "CCP")

    objectives_path = base / "srf_objectives.json"
    if objectives_path.is_file():
        data = _read_json(objectives_path)
        if isinstance(data, list):
            for o_index, objective in enumerate(data):
                obj_code = str(objective.get("id") or f"OBJ{o_index}").upper()
                specs.append(
                    ComponentSpec(
                        code=obj_code,
                        title=str(objective.get("title") or obj_code),
                        level=1,
                        sort_order=o_index,
                        metadata={"source": "srf_objectives.json", "kind": "objective"},
                    )
                )
                for lt_index, lt in enumerate(objective.get("long_term_outcomes") or []):
                    lt_code = str(lt.get("id") or f"{obj_code}-LT{lt_index}").upper()
                    specs.append(
                        ComponentSpec(
                            code=lt_code,
                            title=str(lt.get("title") or lt_code),
                            level=2,
                            parent_code=obj_code,
                            sort_order=lt_index,
                            metadata={"kind": "long_term_outcome"},
                        )
                    )
                    for st_index, st in enumerate(lt.get("short_term_outcomes") or []):
                        st_code = str(st.get("id") or f"{lt_code}-ST{st_index}").upper()
                        specs.append(
                            ComponentSpec(
                                code=st_code,
                                title=str(st.get("title") or st_code),
                                level=3,
                                parent_code=lt_code,
                                sort_order=st_index,
                                metadata={"kind": "short_term_outcome"},
                            )
                        )
                        for out_index, out in enumerate(st.get("outputs") or []):
                            out_code = str(out.get("id") or f"{st_code}-O{out_index}").upper()
                            specs.append(
                                ComponentSpec(
                                    code=out_code,
                                    title=str(out.get("title") or out_code),
                                    level=4,
                                    parent_code=st_code,
                                    sort_order=out_index,
                                    metadata={"kind": "output"},
                                )
                            )

    gcms_path = base / "gcms_long.md"
    if gcms_path.is_file():
        text = gcms_path.read_text(encoding="utf-8")
        index = 0
        for match in re.finditer(r"^##\s+(.+)$", text, flags=re.MULTILINE):
            heading = match.group(1).strip()
            code_match = re.match(r"(\d{1,2})[.\s]\s*(.*)$", heading)
            if code_match:
                code, title = f"GCM{code_match.group(1)}", code_match.group(2).strip()
            else:
                index += 1
                code, title = f"GCM{index}", heading
            specs.append(
                ComponentSpec(
                    code=code.upper(),
                    title=title,
                    level=1,
                    sort_order=index,
                    metadata={"source": "gcms_long.md", "kind": "gcm_objective"},
                )
            )
            index += 1

    crosswalk = base / "gcm_to_srf_outputs.json"
    if crosswalk.is_file():
        data = _read_json(crosswalk)
        if isinstance(data, dict):
            for gcm_id, output_ids in data.items():
                gcm_code = str(gcm_id).upper()
                if not gcm_code.startswith("GCM"):
                    gcm_code = f"GCM{gcm_code}"
                for output_id in output_ids or []:
                    links.append((gcm_code, str(output_id).upper(), "addresses"))

    return specs, links


def import_iomeval_framework(
    db: Session,
    instance: KBInstance,
    directory: str | Path,
    *,
    name: str,
    slug: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Create, populate and publish a framework from an iomeval vocabulary directory."""
    specs, links = components_from_iomeval(directory)
    if not specs:
        raise ValueError(
            f"no components found in {directory}: expected srf_enablers.json, "
            "crosscutting_priorities.json, srf_objectives.json or gcms_long.md"
        )
    framework = create_framework(
        db, instance, name=name, slug=slug, source_url=str(directory), actor=actor
    )
    counts = add_components(db, instance, framework["id"], specs, links=links)
    published = publish(db, instance, framework["id"])
    return {**published, **counts}
