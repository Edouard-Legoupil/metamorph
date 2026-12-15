"""Export and import a knowledge-card definition (a card template) as YAML.

Why YAML rather than JSON
-------------------------
A card definition is mostly prose: section instructions and curation notes are
paragraphs, and the card template the system already ships
(``docs/guide/knowledge-card.yaml``) is YAML. JSON would escape every newline
in those paragraphs and make a definition unreadable in a diff or a review;
YAML keeps block scalars readable, preserves key order, and is a superset of
JSON so a pasted JSON object still parses. PyYAML is already a dependency.

The format
----------
A single definition::

    kind: metamorph.card-template
    apiVersion: metamorph/v1
    template:
      entity_type: Country
      card_code: KC-1
      name: Country Profile
      description: ...
      sections:
        - key: overview
          name: Overview
          word_limit: 400
          instructions: |
            ...
          graph_sources: [entity properties]
          fields: [iso3, population]
          curation_note: ...
          live: false
      eligibility:
        min_documents: 1
        required_any_properties: [iso3]

Several definitions in one file::

    kind: metamorph.card-template-list
    apiVersion: metamorph/v1
    templates:
      - entity_type: ...
        ...

Import also accepts a bare template mapping (``entity_type`` + ``sections``),
a ``template:`` wrapper without ``kind``, or a YAML stream of several documents.
``is_default``, row ids and timestamps are deliberately not part of the
definition: an imported template is a new, custom template on the target
knowledge base.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import yaml

KIND_TEMPLATE = "metamorph.card-template"
KIND_TEMPLATE_LIST = "metamorph.card-template-list"
API_VERSION = "metamorph/v1"
MAX_YAML_CHARS = 1_000_000

_ELIGIBILITY_KEYS = {
    "required_any_properties",
    "required_any_relationships",
    "required_concepts",
    "min_documents",
}


class TemplateDefinitionError(ValueError):
    """The YAML is not a readable knowledge-card definition."""

    def __init__(self, errors: List[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class _BlockDumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings as readable block scalars."""


def _str_representer(dumper: yaml.SafeDumper, value: str):
    if "\n" in value:
        style = "|"
    else:
        style = None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_BlockDumper.add_representer(str, _str_representer)


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "section"


def _clean_section(section: Dict[str, Any]) -> Dict[str, Any]:
    fields: List[str] = []
    for field in section.get("fields") or []:
        name = field.get("name") if isinstance(field, dict) else field
        name = str(name or "").strip()
        if name and name not in fields:
            fields.append(name)
    sources = section.get("graph_sources") or []
    if isinstance(sources, str):
        sources = [sources]
    return {
        "key": str(section.get("key") or _slug(str(section.get("name") or ""))).strip(),
        "name": str(section.get("name") or section.get("key") or "Section").strip(),
        "word_limit": int(section.get("word_limit") or 0),
        "instructions": str(section.get("instructions") or ""),
        "graph_sources": [str(source) for source in sources if str(source).strip()],
        "fields": fields,
        "curation_note": str(section.get("curation_note") or ""),
        "live": bool(section.get("live")),
    }


def template_to_definition(template: Dict[str, Any]) -> Dict[str, Any]:
    """The portable part of a card template: no ids, no timestamps, no is_default."""
    return {
        "entity_type": str(template.get("entity_type") or "").strip(),
        "card_code": str(template.get("card_code") or "").strip() or None,
        "name": str(template.get("name") or "").strip(),
        "description": str(template.get("description") or ""),
        "sections": [
            _clean_section(section)
            for section in (template.get("sections") or [])
            if isinstance(section, dict)
        ],
        "eligibility": dict(template.get("eligibility") or {}),
    }


def _dump(data: Dict[str, Any], header: Optional[str] = None) -> str:
    body = yaml.dump(
        data,
        Dumper=_BlockDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=100,
    )
    comments = ""
    if header:
        lines = [f"# {line}" if line else "#" for line in header.splitlines()]
        comments = "\n".join(lines) + "\n"
    return comments + body


def export_template(template: Dict[str, Any], *, header: Optional[str] = None) -> str:
    definition = template_to_definition(template)
    return _dump(
        {
            "kind": KIND_TEMPLATE,
            "apiVersion": API_VERSION,
            "template": definition,
        },
        header=header,
    )


def export_templates_bundle(
    templates: List[Dict[str, Any]], *, header: Optional[str] = None
) -> str:
    return _dump(
        {
            "kind": KIND_TEMPLATE_LIST,
            "apiVersion": API_VERSION,
            "templates": [template_to_definition(item) for item in templates],
        },
        header=header,
    )


def _normalise_raw_template(
    raw: Any, where: str, errors: List[str]
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        errors.append(f"{where}: a template must be a mapping.")
        return None

    sections_raw = raw.get("sections")
    if sections_raw is None:
        sections_raw = []
    if not isinstance(sections_raw, list):
        errors.append(f"{where}: 'sections' must be a list.")
        return None

    sections: List[Dict[str, Any]] = []
    for index, section in enumerate(sections_raw):
        if not isinstance(section, dict):
            errors.append(f"{where}: section {index + 1} must be a mapping.")
            continue
        name = str(section.get("name") or "").strip()
        key = str(section.get("key") or "").strip() or (_slug(name) if name else "")
        fields: List[str] = []
        raw_fields = section.get("fields") or []
        if isinstance(raw_fields, str):
            raw_fields = [raw_fields]
        if not isinstance(raw_fields, list):
            errors.append(f"{where}: section “{name or key or index + 1}” fields must be a list.")
            raw_fields = []
        for field in raw_fields:
            field_name = field.get("name") if isinstance(field, dict) else field
            field_name = str(field_name or "").strip()
            if field_name and field_name not in fields:
                fields.append(field_name)
        raw_sources = section.get("graph_sources") or []
        if isinstance(raw_sources, str):
            raw_sources = [raw_sources]
        if not isinstance(raw_sources, list):
            errors.append(
                f"{where}: section “{name or key or index + 1}” graph_sources must be a list."
            )
            raw_sources = []
        word_limit_raw = section.get("word_limit", 0)
        try:
            word_limit = int(word_limit_raw or 0)
        except (TypeError, ValueError):
            errors.append(
                f"{where}: section “{name or key or index + 1}” word_limit must be a number."
            )
            word_limit = 0
        sections.append(
            {
                "key": key,
                "name": name or key,
                "word_limit": word_limit,
                "instructions": str(section.get("instructions") or ""),
                "graph_sources": [
                    str(source) for source in raw_sources if str(source).strip()
                ],
                "fields": fields,
                "curation_note": str(section.get("curation_note") or ""),
                "live": bool(section.get("live")),
            }
        )

    eligibility = raw.get("eligibility")
    if eligibility is None:
        eligibility = {}
    if not isinstance(eligibility, dict):
        errors.append(f"{where}: 'eligibility' must be a mapping.")
        eligibility = {}
    else:
        normalised_eligibility: Dict[str, Any] = {}
        for key, value in eligibility.items():
            if key in ("required_any_properties", "required_any_relationships", "required_concepts"):
                if isinstance(value, str):
                    value = [value]
                if isinstance(value, list):
                    normalised_eligibility[key] = [
                        str(item).strip() for item in value if str(item).strip()
                    ]
                else:
                    errors.append(f"{where}: eligibility “{key}” must be a list of names.")
            elif key == "min_documents":
                try:
                    normalised_eligibility[key] = max(0, int(value or 0))
                except (TypeError, ValueError):
                    errors.append(f"{where}: eligibility “min_documents” must be a number.")
            else:
                # Keep unknown keys so the eligibility validator can report them
                # by name rather than silently dropping a typo here.
                normalised_eligibility[key] = value
        eligibility = normalised_eligibility

    return {
        "entity_type": str(raw.get("entity_type") or "").strip(),
        "card_code": str(raw.get("card_code") or "").strip() or None,
        "name": str(raw.get("name") or "").strip(),
        "description": str(raw.get("description") or ""),
        "sections": sections,
        "eligibility": eligibility,
    }


def parse_template_definition(yaml_text: str) -> List[Dict[str, Any]]:
    """Parse one or more card definitions from YAML.

    Raises ``TemplateDefinitionError`` with every structural problem it can find;
    schema/compliance checks (entity type in the ontology, unknown fields) are
    the caller's job because they depend on the target knowledge base.
    """
    text = yaml_text if isinstance(yaml_text, str) else ""
    if not text.strip():
        raise TemplateDefinitionError(["The file is empty."])
    if len(text) > MAX_YAML_CHARS:
        raise TemplateDefinitionError(
            [f"The file is too large ({len(text):,} characters; limit {MAX_YAML_CHARS:,})."]
        )

    try:
        documents = [doc for doc in yaml.safe_load_all(text) if doc is not None]
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or str(exc)
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise TemplateDefinitionError([f"Not valid YAML{where}: {problem}."]) from exc

    if not documents:
        raise TemplateDefinitionError(["The file contains no YAML document."])

    errors: List[str] = []
    templates: List[Dict[str, Any]] = []
    for doc_index, document in enumerate(documents):
        where = f"document {doc_index + 1}" if len(documents) > 1 else "file"
        if not isinstance(document, dict):
            errors.append(f"{where}: the top level must be a mapping.")
            continue

        kind = document.get("kind")
        api_version = document.get("apiVersion")
        if api_version is not None and str(api_version) != API_VERSION:
            errors.append(
                f"{where}: unsupported apiVersion “{api_version}” (expected {API_VERSION})."
            )

        if kind == KIND_TEMPLATE:
            raw = document.get("template")
            if raw is None:
                errors.append(f"{where}: kind {KIND_TEMPLATE} needs a 'template' mapping.")
                continue
            normalised = _normalise_raw_template(raw, where, errors)
            if normalised is not None:
                templates.append(normalised)
        elif kind == KIND_TEMPLATE_LIST:
            raw_list = document.get("templates")
            if not isinstance(raw_list, list):
                errors.append(f"{where}: kind {KIND_TEMPLATE_LIST} needs a 'templates' list.")
                continue
            for index, raw in enumerate(raw_list):
                normalised = _normalise_raw_template(
                    raw, f"{where}, template {index + 1}", errors
                )
                if normalised is not None:
                    templates.append(normalised)
        elif kind is not None:
            errors.append(
                f"{where}: unknown kind “{kind}”. Expected {KIND_TEMPLATE} or {KIND_TEMPLATE_LIST}."
            )
        elif "templates" in document:
            raw_list = document.get("templates")
            if not isinstance(raw_list, list):
                errors.append(f"{where}: 'templates' must be a list.")
                continue
            for index, raw in enumerate(raw_list):
                normalised = _normalise_raw_template(
                    raw, f"{where}, template {index + 1}", errors
                )
                if normalised is not None:
                    templates.append(normalised)
        elif "template" in document:
            normalised = _normalise_raw_template(document.get("template"), where, errors)
            if normalised is not None:
                templates.append(normalised)
        elif any(key in document for key in ("entity_type", "sections", "name")):
            normalised = _normalise_raw_template(document, where, errors)
            if normalised is not None:
                templates.append(normalised)
        else:
            errors.append(
                f"{where}: not a knowledge-card definition (no kind, template or sections)."
            )

    if not errors and not templates:
        errors.append("No card definition was found in the file.")
    if errors:
        raise TemplateDefinitionError(errors)
    return templates


def validate_eligibility(
    template: Dict[str, Any], ontology: Dict[str, Any]
) -> tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Check the eligibility contract against the target ontology.

    ``compliance.check_template`` does not look at eligibility; an imported
    definition could otherwise carry a gate naming a property the target
    ontology does not have, which would silently block every card. Unknown keys
    are errors (a typo like ``required_property`` would never run) and unknown
    property/relationship names are errors too.
    """
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    eligibility = template.get("eligibility") or {}
    if not isinstance(eligibility, dict):
        return errors, warnings

    entity_type = template.get("entity_type") or ""
    types = {t.get("name"): t for t in ontology.get("entity_types") or []}
    definition = types.get(entity_type) or {}
    properties = {p.get("name") for p in definition.get("properties") or [] if p.get("name")}
    for prop in ontology.get("global_properties") or []:
        if prop.get("name"):
            properties.add(prop.get("name"))
    relationships = {
        r.get("name") for r in ontology.get("relationships") or [] if r.get("name")
    }
    # Per-class inherited/declared relationships are also legal names.
    for rel in definition.get("relationships") or []:
        if rel.get("name"):
            relationships.add(rel.get("name"))

    for key in eligibility:
        if key not in _ELIGIBILITY_KEYS:
            errors.append(
                {
                    "code": "unknown-eligibility-key",
                    "message": f"Unknown eligibility key “{key}”. Allowed: "
                    + ", ".join(sorted(_ELIGIBILITY_KEYS))
                    + ".",
                    "section": "",
                }
            )

    for key, label in (
        ("required_any_properties", "property"),
        ("required_any_relationships", "relationship"),
    ):
        raw_values = eligibility.get(key) or []
        if isinstance(raw_values, str):
            raw_values = [raw_values]
        if not isinstance(raw_values, list):
            errors.append(
                {
                    "code": "bad-eligibility-value",
                    "message": f"Eligibility “{key}” must be a list of names.",
                    "section": "",
                }
            )
            continue
        pool = properties if key == "required_any_properties" else relationships
        for value in raw_values:
            name = str(value or "").strip()
            if not name:
                continue
            if name not in pool:
                errors.append(
                    {
                        "code": "unknown-eligibility-name",
                        "message": (
                            f"Eligibility {key} names {label} “{name}”, which the ontology "
                            f"does not declare for {entity_type}."
                        ),
                        "section": "",
                    }
                )

    min_documents = eligibility.get("min_documents")
    if min_documents is not None:
        try:
            if int(min_documents) < 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(
                {
                    "code": "bad-min-documents",
                    "message": "Eligibility min_documents must be a non-negative integer.",
                    "section": "",
                }
            )

    return errors, warnings
