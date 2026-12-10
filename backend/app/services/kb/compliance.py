"""Compliance rules for knowledge-card templates.

A template decides what a wiki page contains, which ontology fields back each
section, and how long each section should be. A broken template does not fail
loudly: it produces cards with empty sections, sections the generator cannot
ground, or fields that map to nothing. So editing one needs a contract, not just
a form.

Three severities, each with a different consequence:

* **error** — the template is structurally or ontologically wrong. Saving is
  refused. There is no "save anyway": a template that references a field the
  ontology does not have will silently generate empty sections forever.
* **warning** — valid but weak. Saving is allowed; the report says what to fix
  and why. These are the rules that catch a template that renders but produces
  poor cards.
* **impact** — what an edit does to cards already instantiated from this
  template. Saving is blocked until the caller acknowledges it, and
  acknowledging marks those cards stale so the change is visible rather than
  silent.

The rules deliberately cover both ways a section can be mapped to the ontology:
structured ``fields`` (checked strictly against properties and relationships) and
free-text ``graph_sources`` (checked softly, because the authored templates use
prose like "LegalFramework nodes" rather than field names).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set

ERROR = "error"
WARNING = "warning"

# A section longer than this is not a wiki page, it is a document.
MAX_WORD_LIMIT = 4000
MIN_WORD_LIMIT = 40
# Below this many characters the generator has too little brief to work from.
MIN_INSTRUCTION_CHARS = 80
MAX_SECTIONS = 30
MIN_SECTIONS = 1
# Two sections this similar are probably an editing slip.
NEAR_DUPLICATE_RATIO = 0.86


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _similarity(a: str, b: str) -> float:
    """Ratio of common characters, cheap enough for a handful of section names."""
    import difflib

    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _known_type_names(document: Dict[str, Any]) -> Set[str]:
    return {t.get("name") for t in document.get("entity_types") or [] if t.get("name")}


def _type_properties(document: Dict[str, Any], entity_type: str) -> Set[str]:
    for t in document.get("entity_types") or []:
        if t.get("name") == entity_type:
            return {p.get("name") for p in t.get("properties") or [] if p.get("name")}
    return set()


def _relationship_names(document: Dict[str, Any]) -> Set[str]:
    return {r.get("name") for r in document.get("relationships") or [] if r.get("name")}


def _mentions_known_type(text: str, known: Set[str]) -> bool:
    """Whether a prose graph source names a real ontology type.

    "LegalFramework nodes" names a type; "the legal stuff" names nothing. This is
    a soft check — a curator may legitimately phrase a source freely — so it is a
    warning, not an error.
    """
    lowered = _norm(text)
    for name in known:
        if name and name.lower() in lowered:
            return True
    return False


def check_template(
    template: Dict[str, Any],
    ontology: Dict[str, Any],
    *,
    existing_cards: Optional[List[Dict[str, Any]]] = None,
    known_section_keys: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Validate a proposed template.

    ``existing_cards`` is a list of ``{"id", "title", "sections": [keys]}`` for
    pages already built from this template; it is used to compute impact.
    ``known_section_keys`` are the keys of the *current* stored version, so a
    rename can be told apart from a new section.
    """
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    impact: List[Dict[str, Any]] = []

    def error(code: str, message: str, section: Optional[str] = None) -> None:
        errors.append({"code": code, "message": message, "section": section or ""})

    def warn(code: str, message: str, section: Optional[str] = None) -> None:
        warnings.append({"code": code, "message": message, "section": section or ""})

    entity_type = template.get("entity_type")
    sections = template.get("sections") or []
    known_types = _known_type_names(ontology)
    properties = _type_properties(ontology, entity_type or "")
    relationships = _relationship_names(ontology)

    # --- card-level -----------------------------------------------------
    if entity_type not in known_types:
        error(
            "unknown-entity-type",
            f"Entity type “{entity_type}” is not in the ontology. A template must attach to a declared type.",
        )
    if not template.get("name"):
        error("missing-name", "The template needs a name.")
    if not isinstance(sections, list):
        error("bad-sections", "Sections must be a list.")
        sections = []

    if len(sections) < MIN_SECTIONS:
        error("no-sections", "A template needs at least one section.")
    if len(sections) > MAX_SECTIONS:
        error("too-many-sections", f"{len(sections)} sections exceeds the limit of {MAX_SECTIONS}.")

    # --- per section ----------------------------------------------------
    seen_keys: Dict[str, str] = {}
    seen_names: Dict[str, str] = []

    for index, raw in enumerate(sections):
        if not isinstance(raw, dict):
            error("bad-section", f"Section {index + 1} is not an object.")
            continue

        section = raw
        key = section.get("key")
        name = (section.get("name") or "").strip()
        label = name or key or f"section {index + 1}"

        if not name:
            error("missing-name", f"Section {index + 1} has no name.", label)
        if not key:
            error("missing-key", f"Section “{label}” has no key.", label)
        else:
            if key in seen_keys:
                error(
                    "duplicate-key",
                    f"Section key “{key}” is used twice. Keys identify sections in cards and in history.",
                    label,
                )
            seen_keys[key] = label
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", key or ""):
                warn(
                    "key-format",
                    f"Key “{key}” is not lowercase-with-dashes; it is used in URLs and diffs.",
                    label,
                )

        if name:
            for other_name, other_label in seen_names:
                if _norm(name) == _norm(other_name):
                    error(
                        "duplicate-name",
                        f"“{label}” has the same name as “{other_label}”.",
                        label,
                    )
                    break
                if _similarity(name, other_name) >= NEAR_DUPLICATE_RATIO:
                    warn(
                        "near-duplicate-name",
                        f"“{label}” is very similar to “{other_label}”. Confirm they are distinct sections.",
                        label,
                    )
                    break
            seen_names.append((name, label))

        word_limit = section.get("word_limit")
        try:
            limit = int(word_limit)
        except (TypeError, ValueError):
            error("bad-word-limit", f"Section “{label}” needs a numeric word limit.", label)
            limit = 0
        if limit <= 0:
            error("bad-word-limit", f"Section “{label}” needs a word limit above zero.", label)
        elif limit < MIN_WORD_LIMIT:
            warn(
                "low-word-limit",
                f"“{label}” allows only {limit} words; that is a sentence, not a section.",
                label,
            )
        elif limit > MAX_WORD_LIMIT:
            warn(
                "high-word-limit",
                f"“{label}” allows {limit} words; long sections are hard to review and to diff.",
                label,
            )

        instructions = (section.get("instructions") or "").strip()
        if not instructions:
            warn(
                "no-instructions",
                f"“{label}” has no instructions. The generator will improvise, which is how cards end up generic.",
                label,
            )
        elif len(instructions) < MIN_INSTRUCTION_CHARS:
            warn(
                "thin-instructions",
                f"“{label}” has {len(instructions)} characters of guidance; under {MIN_INSTRUCTION_CHARS} tends to produce vague text.",
                label,
            )

        # Structured field mapping: strict.
        fields = section.get("fields") or []
        if fields:
            for field in fields:
                field_name = field.get("name") if isinstance(field, dict) else field
                if not field_name:
                    error("empty-field", f"“{label}” has a field with no name.", label)
                elif field_name not in properties and field_name not in relationships:
                    error(
                        "unknown-field",
                        f"“{label}” maps to “{field_name}”, which is neither a property of {entity_type} "
                        f"nor a declared relationship.",
                        label,
                    )

        # Prose graph sources: soft.
        sources = section.get("graph_sources") or []
        if not fields and not sources:
            warn(
                "no-sources",
                f"“{label}” declares no graph sources or fields, so nothing can ground it at generation time.",
                label,
            )
        elif sources and not fields:
            recognised = [s for s in sources if _mentions_known_type(str(s), known_types)]
            if not recognised:
                warn(
                    "unrecognised-sources",
                    f"None of “{label}”’s graph sources names an ontology type. Check the type names are current.",
                    label,
                )

        if section.get("live") and not fields:
            warn(
                "live-without-fields",
                f"“{label}” is marked live but maps no fields, so there is no value to display directly.",
                label,
            )

    # --- impact on cards already built from this template ---------------
    if existing_cards:
        current_keys = set(known_section_keys or set())
        proposed_keys = set(seen_keys)
        removed = current_keys - proposed_keys

        if removed:
            affected = [
                {"id": card.get("id"), "title": card.get("title")}
                for card in existing_cards
                if any(key in (card.get("sections") or []) for key in removed)
            ]
            check = {
                "code": "sections-removed",
                "message": (
                    f"{len(removed)} section key(s) were removed: {', '.join(sorted(removed))}. "
                    f"{len(affected)} existing card(s) still contain them."
                ),
                "removed_keys": sorted(removed),
                "affected_cards": affected[:50],
                "affected_count": len(affected),
            }
            if affected:
                impact.append(check)
            else:
                # Removing a section no card has used is harmless.
                warnings.append({**check, "message": check["message"] + " No card is affected."})

        if seen_keys and known_section_keys:
            added = proposed_keys - current_keys
            if added:
                impact.append(
                    {
                        "code": "sections-added",
                        "message": (
                            f"{len(added)} new section(s) will be missing from "
                            f"{len(existing_cards)} existing card(s) until they are regenerated."
                        ),
                        "added_keys": sorted(added),
                        "affected_count": len(existing_cards),
                    }
                )

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "impact": impact,
        "summary": {
            "sections": len(sections),
            "errors": len(errors),
            "warnings": len(warnings),
            "impact": len(impact),
        },
    }
