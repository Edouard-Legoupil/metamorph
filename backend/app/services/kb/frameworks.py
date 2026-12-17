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
        row.code.upper(): row
        for row in db.query(KBFrameworkComponent)
        .filter(KBFrameworkComponent.framework_id == framework.id)
        .all()
    }
    # Pasted vocabularies use None/null/– for "no parent"; keep that meaning on
    # the server too so a direct API caller gets the same result as the panel.
    blank_parents = {"", "none", "null", "nil", "n/a", "na", "-", "–", "—"}

    def _parent_code(spec: ComponentSpec) -> Optional[str]:
        raw = (spec.parent_code or "").strip()
        return None if raw.lower() in blank_parents else raw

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
            code_key = spec.code.upper()
            if code_key in by_code:
                continue
            parent_code = _parent_code(spec)
            parent = by_code.get(parent_code.upper()) if parent_code else None
            if parent_code and parent is None:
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
            by_code[code_key] = row
            added += 1
            progress = True
        if not progress:
            break
        pending = remaining

    if pending:
        # A parent that never appears is a broken vocabulary. Dropping the
        # orphan would publish a framework that silently lacks part of itself.
        missing = sorted(
            {
                f"{spec.code} → {_parent_code(spec)}"
                for spec in pending
                if _parent_code(spec)
            }
        )
        db.rollback()
        raise ValueError(
            "components reference parents that are not in this framework: "
            + ", ".join(missing)
        )

    linked = 0
    for from_code, to_code, link_type in links or []:
        source, target = by_code.get(from_code.upper()), by_code.get(to_code.upper())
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
# Editing, versioning, export and import
# ----------------------------------------------------------------------
def update_framework(
    db: Session,
    instance: KBInstance,
    framework_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    source_url: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Edit a draft framework's metadata. Published versions are immutable."""
    framework = _framework(db, instance.id, framework_id)
    if framework.status != "draft":
        raise ValueError(
            f"framework {framework.slug} v{framework.version} is {framework.status}; "
            "create a new version to change it"
        )
    if name is not None:
        cleaned = str(name).strip()
        if not cleaned:
            raise ValueError("framework name cannot be empty")
        framework.name = cleaned[:200]
    if description is not None:
        framework.description = description
    if source_url is not None:
        framework.source_url = source_url
    if settings is not None:
        framework.settings = {**(framework.settings or {}), **settings}
    db.commit()
    db.refresh(framework)
    return framework.as_dict()


def clone_as_new_version(
    db: Session,
    instance: KBInstance,
    framework_id: str,
    *,
    actor: str = "system",
) -> Dict[str, Any]:
    """Create the next draft version of a framework with all components and links.

    A published version never changes; editing it means cloning it into a new
    draft version, editing that, and publishing it.
    """
    source = _framework(db, instance.id, framework_id)
    if source.status == "draft":
        # Nothing to clone from a draft: it is already editable.
        return {**get_framework(db, instance.id, source.id), "cloned": False}
    latest = (
        db.query(KBFramework)
        .filter(KBFramework.instance_id == instance.id, KBFramework.slug == source.slug)
        .order_by(KBFramework.version.desc())
        .first()
    )
    draft = (
        db.query(KBFramework)
        .filter(
            KBFramework.instance_id == instance.id,
            KBFramework.slug == source.slug,
            KBFramework.status == "draft",
        )
        .order_by(KBFramework.version.desc())
        .first()
    )
    if draft is not None:
        return {**get_framework(db, instance.id, draft.id), "cloned": False}
    version = (latest.version + 1) if latest else (source.version + 1)
    new_row = KBFramework(
        instance_id=instance.id,
        name=source.name,
        slug=source.slug,
        version=version,
        status="draft",
        description=source.description,
        source_url=source.source_url,
        settings=dict(source.settings or {}),
        created_by=actor,
    )
    db.add(new_row)
    db.flush()

    by_id: Dict[str, str] = {}
    rows = (
        db.query(KBFrameworkComponent)
        .filter(KBFrameworkComponent.framework_id == source.id)
        .order_by(KBFrameworkComponent.level, KBFrameworkComponent.sort_order, KBFrameworkComponent.code)
        .all()
    )
    # Insert in level order so a parent exists before its child.
    for row in rows:
        parent_new_id = by_id.get(row.parent_id) if row.parent_id else None
        copy = KBFrameworkComponent(
            instance_id=instance.id,
            framework_id=new_row.id,
            parent_id=parent_new_id,
            code=row.code,
            title=row.title,
            description=row.description,
            level=row.level,
            sort_order=row.sort_order,
            metadata_json=dict(row.metadata_json or {}),
        )
        db.add(copy)
        db.flush()
        by_id[row.id] = copy.id

    links = (
        db.query(KBFrameworkLink)
        .filter(KBFrameworkLink.instance_id == instance.id)
        .all()
    )
    for link in links:
        from_new = by_id.get(link.from_component_id)
        to_new = by_id.get(link.to_component_id)
        if not from_new or not to_new:
            continue
        db.add(
            KBFrameworkLink(
                instance_id=instance.id,
                from_component_id=from_new,
                to_component_id=to_new,
                link_type=link.link_type,
            )
        )
    db.commit()
    db.refresh(new_row)
    return {**get_framework(db, instance.id, new_row.id), "cloned": True}


def update_component(
    db: Session,
    instance: KBInstance,
    framework_id: str,
    component_id: str,
    *,
    code: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    level: Optional[int] = None,
    parent_code: Optional[str] = None,
    clear_parent: bool = False,
    sort_order: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Edit one component of a DRAFT framework."""
    framework = _framework(db, instance.id, framework_id)
    if framework.status != "draft":
        raise ValueError(
            f"framework {framework.slug} v{framework.version} is {framework.status}; "
            "create a new version to change it"
        )
    row = db.get(KBFrameworkComponent, component_id)
    if row is None or row.framework_id != framework.id:
        raise KeyError("component not found")
    siblings = (
        db.query(KBFrameworkComponent)
        .filter(
            KBFrameworkComponent.framework_id == framework.id,
            KBFrameworkComponent.id != row.id,
        )
        .all()
    )
    by_code = {sibling.code.upper(): sibling for sibling in siblings}
    if code is not None:
        cleaned = str(code).strip()
        if not cleaned:
            raise ValueError("component code cannot be empty")
        if cleaned.upper() in by_code:
            raise ValueError(f"component code {cleaned!r} already exists in this framework")
        row.code = cleaned[:60]
    if title is not None:
        cleaned_title = str(title).strip()
        if not cleaned_title:
            raise ValueError("component title cannot be empty")
        row.title = cleaned_title[:500]
    if description is not None:
        row.description = description
    if level is not None:
        row.level = max(1, min(10, int(level)))
    if clear_parent:
        row.parent_id = None
    elif parent_code is not None:
        if parent_code == "":
            row.parent_id = None
        else:
            wanted = str(parent_code).strip()
            if wanted.upper() == row.code.upper():
                raise ValueError("a component cannot be its own parent")
            parent = by_code.get(wanted.upper())
            if parent is None:
                raise ValueError(f"parent component {parent_code!r} not found in this framework")
            if parent.id == row.id:
                raise ValueError("a component cannot be its own parent")
            # Refuse a cycle: the parent must not be a descendant of this row.
            cursor = parent
            guard = 0
            while cursor is not None and guard < 50:
                if cursor.id == row.id:
                    raise ValueError("component parent would create a cycle")
                cursor = db.get(KBFrameworkComponent, cursor.parent_id) if cursor.parent_id else None
                guard += 1
            row.parent_id = parent.id
    if sort_order is not None:
        row.sort_order = int(sort_order)
    if metadata is not None:
        row.metadata_json = dict(metadata)
    db.commit()
    db.refresh(row)
    return row.as_dict()


def delete_component(
    db: Session, instance: KBInstance, framework_id: str, component_id: str
) -> Dict[str, Any]:
    """Delete a component and its descendants from a DRAFT framework, plus links."""
    framework = _framework(db, instance.id, framework_id)
    if framework.status != "draft":
        raise ValueError(
            f"framework {framework.slug} v{framework.version} is {framework.status}; "
            "create a new version to change it"
        )
    row = db.get(KBFrameworkComponent, component_id)
    if row is None or row.framework_id != framework.id:
        raise KeyError("component not found")
    removed: List[str] = []
    queue = [row]
    while queue:
        current = queue.pop(0)
        if current.id in removed:
            continue
        children = (
            db.query(KBFrameworkComponent)
            .filter(
                KBFrameworkComponent.framework_id == framework.id,
                KBFrameworkComponent.parent_id == current.id,
            )
            .all()
        )
        queue.extend(children)
        removed.append(current.id)
    db.query(KBFrameworkLink).filter(
        KBFrameworkLink.instance_id == instance.id,
        (KBFrameworkLink.from_component_id.in_(removed))
        | (KBFrameworkLink.to_component_id.in_(removed)),
    ).delete(synchronize_session=False)
    db.query(KBFrameworkComponent).filter(
        KBFrameworkComponent.id.in_(removed)
    ).delete(synchronize_session=False)
    db.commit()
    return {"deleted": len(removed), "deleted_ids": removed}


def export_framework(
    db: Session, instance_id: str, framework_id: str
) -> Dict[str, Any]:
    """A portable JSON definition of one framework version, with its components
    and crosswalk links keyed by component code (not database ids)."""
    row = _framework(db, instance_id, framework_id)
    components = (
        db.query(KBFrameworkComponent)
        .filter(KBFrameworkComponent.framework_id == row.id)
        .order_by(KBFrameworkComponent.level, KBFrameworkComponent.sort_order, KBFrameworkComponent.code)
        .all()
    )
    by_id = {component.id: component for component in components}
    exported_components = [
        {
            "code": component.code,
            "title": component.title,
            "description": component.description,
            "level": component.level,
            "parent_code": by_id[component.parent_id].code if component.parent_id in by_id else None,
            "sort_order": component.sort_order,
            "metadata": dict(component.metadata_json or {}),
        }
        for component in components
    ]
    links = []
    if components:
        ids = [component.id for component in components]
        rows = (
            db.query(KBFrameworkLink)
            .filter(
                KBFrameworkLink.instance_id == instance_id,
                KBFrameworkLink.from_component_id.in_(ids),
                KBFrameworkLink.to_component_id.in_(ids),
            )
            .order_by(KBFrameworkLink.created_at)
            .all()
        )
        for link in rows:
            source = by_id.get(link.from_component_id)
            target = by_id.get(link.to_component_id)
            if source and target:
                links.append(
                    {"from_code": source.code, "to_code": target.code, "link_type": link.link_type}
                )
    return {
        "format": "metamorph.framework/v1",
        "name": row.name,
        "slug": row.slug,
        "version": row.version,
        "status": row.status,
        "description": row.description,
        "source_url": row.source_url,
        "settings": dict(row.settings or {}),
        "components": exported_components,
        "links": links,
    }


def import_framework_definition(
    db: Session,
    instance: KBInstance,
    definition: Dict[str, Any],
    *,
    name: Optional[str] = None,
    slug: Optional[str] = None,
    publish_now: bool = False,
    actor: str = "system",
) -> Dict[str, Any]:
    """Import a framework definition (the export format, or a plain mapping).

    Creates a new framework or the next version of the slug's framework; adds
    components and links by component code. With ``publish_now`` the imported
    version is immediately published; otherwise it lands as an editable draft.
    """
    if not isinstance(definition, dict):
        raise ValueError("framework definition must be a JSON object")
    raw_components = definition.get("components")
    if not isinstance(raw_components, list) or not raw_components:
        raise ValueError("framework definition has no components list")
    resolved_name = str(name or definition.get("name") or "").strip()
    if not resolved_name:
        raise ValueError("framework definition has no name")
    resolved_slug = str(slug or definition.get("slug") or resolved_name)
    created = create_framework(
        db,
        instance,
        name=resolved_name,
        slug=resolved_slug,
        description=definition.get("description"),
        source_url=definition.get("source_url"),
        actor=actor,
    )
    specs: List[ComponentSpec] = []
    for item in raw_components:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        specs.append(
            ComponentSpec(
                code=code,
                title=str(item.get("title") or code)[:500],
                description=item.get("description"),
                level=int(item.get("level") or 1),
                parent_code=item.get("parent_code") or item.get("parent"),
                sort_order=int(item.get("sort_order") or 0),
                metadata=dict(item.get("metadata") or {}),
            )
        )
    if not specs:
        db.delete(db.get(KBFramework, created["id"]))
        db.commit()
        raise ValueError("framework definition components have no codes")
    raw_links: List[Tuple[str, str, str]] = []
    for link in definition.get("links") or []:
        if isinstance(link, dict):
            from_code = str(link.get("from_code") or link.get("from") or "").strip()
            to_code = str(link.get("to_code") or link.get("to") or "").strip()
            link_type = str(link.get("link_type") or "addresses")
            if from_code and to_code:
                raw_links.append((from_code, to_code, link_type))
        elif isinstance(link, (list, tuple)) and len(link) >= 2:
            raw_links.append((str(link[0]), str(link[1]), str(link[2]) if len(link) > 2 else "addresses"))
    counts = add_components(db, instance, created["id"], specs, links=raw_links)
    if definition.get("settings"):
        draft = db.get(KBFramework, created["id"])
        draft.settings = {**(draft.settings or {}), **(definition.get("settings") or {})}
        db.commit()
    if publish_now:
        published = publish(db, instance, created["id"])
        return {**published, **counts, "imported": True}
    detail = get_framework(db, instance.id, created["id"])
    return {**detail, **counts, "imported": True, "draft": True}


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
