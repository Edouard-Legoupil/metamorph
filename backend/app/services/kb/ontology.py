"""Ontology and card-template parsing for the Knowledge Base Builder.

The demo instance is seeded from the two artifacts already in this repository:

* ``docs/ontology/unhcr-knowledge-ontology.ttl`` — an OWL/Turtle ontology.
* ``docs/guide/knowledge-card.yaml`` — six knowledge-card templates.

Neither ``rdflib`` nor a YAML schema validator is required at runtime. The
Turtle reader is deliberately narrow: it understands the declaration patterns
this ontology uses (``:X a owl:Class|ObjectProperty|DatatypeProperty ;
rdfs:label "..." ; rdfs:subClassOf :Y ; rdfs:domain :Y ; rdfs:range :Z .``), and
it refuses to guess at anything else. That is enough to turn the authored
ontology into an editable document, and it keeps the seed deterministic and
dependency-free. A full OWL reasoner is not what the builder needs at this
stage; a faithful, inspectable schema is.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


_PROBED_DOCS_DIRS: List[str] = []


def _docs_file(*parts: str) -> Path:
    """Locate a file under the project's ``docs`` directory.

    The backend runs both from the repository (``backend/app/...`` next to
    ``docs/``) and from the container image (``/app/app/...`` next to
    ``/app/docs``). Walking up from this module and probing each ancestor keeps
    one code path for both, and ``KB_DOCS_DIR`` overrides when the deployment
    stores the authored artefacts elsewhere.

    When nothing is found the returned path is the *first* candidate, and the
    probed list is recorded so the caller's error names every location it
    tried — a bare path that looks plausible but was never checked is how this
    failed silently before.
    """
    override = os.getenv("KB_DOCS_DIR")
    candidates: List[Path] = []
    if override:
        candidates.append(Path(override))
    candidates.extend(parent / "docs" for parent in Path(__file__).resolve().parents)
    _PROBED_DOCS_DIRS.clear()
    _PROBED_DOCS_DIRS.extend(str(c.joinpath(*parts)) for c in candidates)
    for candidate in candidates:
        path = candidate.joinpath(*parts)
        if path.exists():
            return path
    return candidates[0].joinpath(*parts) if candidates else Path(*parts)


def probed_docs_paths() -> List[str]:
    """Every location ``_docs_file`` tried, for diagnostics in an error message."""
    return list(_PROBED_DOCS_DIRS)


ONTOLOGY_PATH = _docs_file("ontology", "unhcr-knowledge-ontology.ttl")
CORE_ONTOLOGY_PATH = _docs_file("ontology", "core-knowledge-ontology.ttl")
CARD_TEMPLATE_PATH = _docs_file("guide", "knowledge-card.yaml")

# One block per subject: from a line that starts with ":Name" up to the next such
# line. Statements are newline-separated in this ontology, so this is reliable and
# keeps the parser independent of a full Turtle grammar.
_DECL = re.compile(
    r"^:([A-Za-z0-9_]+)\s+(.*?)(?=^:[A-Za-z0-9_]+\s|\Z)",
    re.MULTILINE | re.DOTALL,
)
_LABEL = re.compile(r'rdfs:label\s+"([^"]*)"')
_COMMENT = re.compile(r'rdfs:comment\s+"([^"]*)"', re.DOTALL)
_PARENT = re.compile(r"rdfs:subClassOf\s+:([A-Za-z0-9_]+)")
_DOMAIN = re.compile(r"rdfs:domain\s+:([A-Za-z0-9_]+)")
_RANGE = re.compile(r"rdfs:range\s+:([A-Za-z0-9_]+)")
_RANGE_XSD = re.compile(r"rdfs:range\s+xsd:([A-Za-z0-9_]+)")
_INVERSE = re.compile(r"owl:inverseOf\s+:([A-Za-z0-9_]+)")
_CARDINALITY = re.compile(r"owl:cardinality\s+\"?([0-9]+)\"?")


def _clean(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _section_key(name: str) -> str:
    # "1. Outcome Definition & Rationale" -> "outcome-definition-rationale"
    return _slug(re.sub(r"^\s*\d+(\.\d+)*[.)]?\s*", "", name)) or _slug(name)


_ONTOLOGY_HEADER = re.compile(
    r"<([^>\s]+)>\s+a\s+owl:Ontology\s*;(?P<body>.*?)(?=^:|\Z)",
    re.MULTILINE | re.DOTALL,
)
_DEFAULT_PREFIX = re.compile(r"@prefix\s+:\s*<([^>]+)>")


def ontology_header(ttl_text: str) -> Dict[str, Optional[str]]:
    """The owl:Ontology declaration: its IRI, label, version and namespace.

    Read separately from the class declarations because the ``_DECL`` pattern
    deliberately matches only ``:Name`` subjects — the header is written with a
    full IRI, so it was previously invisible and every parsed file inherited the
    UNHCR name and namespace no matter what it contained.
    """
    header: Dict[str, Optional[str]] = {
        "iri": None,
        "name": None,
        "version_label": None,
        "namespace": None,
        "description": None,
    }
    match = _ONTOLOGY_HEADER.search(ttl_text)
    if match:
        header["iri"] = match.group(1)
        body = match.group("body")
        label = _LABEL.search(body)
        version = re.search(r"owl:versionInfo\s+\"([^\"]*)\"", body)
        comment = _COMMENT.search(body)
        header["name"] = _clean(label.group(1)) if label else None
        header["version_label"] = _clean(version.group(1)) if version else None
        header["description"] = _clean(comment.group(1)) if comment else None
        if header["iri"]:
            header["namespace"] = header["iri"] if header["iri"].endswith(("#", "/")) else header["iri"] + "#"
    prefix = _DEFAULT_PREFIX.search(ttl_text)
    if prefix:
        header["namespace"] = prefix.group(1)
    return header


def _inherit_relationships(entity_types: List[Dict[str, Any]]) -> None:
    """Give every class the relationships declared on its ancestors.

    ``locatedIn`` is declared once on ``Place``; a ``Country`` is a ``Place``, so
    a Country card must be able to render it. The parser attaches an outgoing
    relationship only to the class named in ``rdfs:domain``, which meant a
    subclass showed no neighbourhood at all — and the ontology editor and card
    templates read exactly that list.

    Inherited entries are marked so a UI can distinguish what a type declares
    from what it inherits, and an existing entry with the same name wins (a
    subclass that restates a relationship narrows it deliberately).
    """
    by_name = {item["name"]: item for item in entity_types}
    for item in entity_types:
        inherited: List[Dict[str, Any]] = []
        seen = {rel.get("name") for rel in item.get("relationships") or []}
        parent = item.get("parent")
        guard = 0
        while parent and parent in by_name and guard < 10:
            ancestor = by_name[parent]
            for rel in ancestor.get("relationships") or []:
                name = rel.get("name")
                if name and name not in seen:
                    seen.add(name)
                    inherited.append({**rel, "inherited": True})
            parent = ancestor.get("parent")
            guard += 1
        if inherited:
            item["relationships"] = (item.get("relationships") or []) + inherited


def parse_turtle(
    ttl_text: str,
    *,
    name: Optional[str] = None,
    version_label: Optional[str] = None,
    source: Optional[str] = None,
    namespace: Optional[str] = None,
) -> Dict[str, Any]:
    """Turn an authored Turtle ontology into the document the builder edits.

    Returns a dict with ``entity_types`` (classes with properties and outgoing
    relationships), ``relationships`` (the typed object properties), and
    ``concept_schemes``. Unknown constructs are ignored rather than crashing the
    seed: a partial ontology is still usable, and the parser reports what it saw.

    Identity fields come from the file's own ``owl:Ontology`` header when it has
    one; the keyword arguments override, and exist so a caller that knows better
    (a test, or a legacy artefact with no header) does not get a hardcoded name.
    """

    classes: Dict[str, Dict[str, Any]] = {}
    object_properties: List[Dict[str, Any]] = []
    datatype_properties: List[Dict[str, Any]] = []
    concept_schemes: Dict[str, Dict[str, Any]] = {}
    concepts: List[Dict[str, Any]] = []

    for match in _DECL.finditer(ttl_text):
        decl_name = match.group(1)
        block = match.group(0)
        body = match.group(2)
        type_match = re.match(r"a\s+([^;]+)", body)
        if not type_match:
            continue
        types = type_match.group(1)

        label_match = _LABEL.search(block)
        comment_match = _COMMENT.search(block)
        label = _clean(label_match.group(1)) if label_match else decl_name
        comment = _clean(comment_match.group(1)) if comment_match else ""
        parent_match = _PARENT.search(block)
        domain_match = _DOMAIN.search(block)
        range_match = _RANGE.search(block)
        xsd_match = _RANGE_XSD.search(block)
        inverse_match = _INVERSE.search(block)
        cardinality_match = _CARDINALITY.search(block)

        if "owl:Class" in types:
            classes[decl_name] = {
                "name": decl_name,
                "label": label,
                "description": comment,
                "parent": parent_match.group(1) if parent_match else None,
                "properties": [],
                "relationships": [],
            }
        elif "owl:ObjectProperty" in types:
            object_properties.append(
                {
                    "name": decl_name,
                    "label": label,
                    "description": comment,
                    "from": domain_match.group(1) if domain_match else None,
                    "to": range_match.group(1) if range_match else None,
                    "inverse_of": inverse_match.group(1) if inverse_match else None,
                    "cardinality": cardinality_match.group(1)
                    if cardinality_match
                    else "many-to-many",
                    "symmetric": "owl:SymmetricProperty" in types,
                }
            )
        elif "owl:DatatypeProperty" in types:
            datatype_properties.append(
                {
                    "name": decl_name,
                    "label": label,
                    "description": comment,
                    "domain": domain_match.group(1) if domain_match else None,
                    "datatype": xsd_match.group(1) if xsd_match else "string",
                    "required": False,
                }
            )
        elif "owl:Ontology" in types:
            # The ontology header carries the human-readable version.
            continue
        elif "skos:ConceptScheme" in types:
            concept_schemes[decl_name] = {
                "name": decl_name,
                "label": label,
                "description": comment,
                "concepts": [],
            }
        elif "skos:Concept" in types:
            scheme = re.search(r"skos:inScheme\s+:([A-Za-z0-9_]+)", block)
            pref = re.search(r'skos:prefLabel\s+"([^"]*)"', block)
            concepts.append(
                {
                    "name": decl_name,
                    "label": _clean(pref.group(1)) if pref else label,
                    "scheme": scheme.group(1) if scheme else None,
                }
            )

    # Attach datatype properties to their domain class.
    for prop in datatype_properties:
        domain = prop.get("domain")
        target = classes.get(domain)
        if target is not None:
            target["properties"].append(
                {
                    "name": prop["name"],
                    "label": prop["label"],
                    "type": "literal",
                    "datatype": prop["datatype"],
                    "required": prop["required"],
                    "description": prop["description"],
                }
            )

    # Represent outgoing relationships on the class as well, so the ontology
    # editor can show a type's neighbourhood without scanning every edge.
    for rel in object_properties:
        # Named `owner`, not `source`: `source` is a keyword argument of this
        # function, and reusing it as a loop variable silently replaced the
        # document's provenance with the last relation's domain class.
        owner = classes.get(rel.get("from") or "")
        if owner is not None:
            owner["relationships"].append(
                {
                    "name": rel["name"],
                    "label": rel["label"],
                    "target": rel.get("to"),
                    "cardinality": rel["cardinality"],
                }
            )

    for concept in concepts:
        scheme = concept_schemes.get(concept.get("scheme") or "")
        if scheme is not None:
            scheme["concepts"].append({"name": concept["name"], "label": concept["label"]})

    # Keep a stable, readable order: parent classes before children.
    def depth(item: Dict[str, Any], seen: Optional[set] = None) -> int:
        seen = seen or set()
        parent = item.get("parent")
        if not parent or parent in seen or parent not in classes:
            return 0
        seen.add(parent)
        return 1 + depth(classes[parent], seen)

    ordered = sorted(classes.values(), key=lambda c: (depth(c), c["label"].lower()))
    _inherit_relationships(ordered)

    header = ontology_header(ttl_text)
    return {
        "name": name or header["name"] or "Knowledge Ontology",
        "version_label": version_label or header["version_label"] or "1.0",
        "source": source or header["iri"] or "inline",
        "namespace": namespace or header["namespace"] or "",
        "description": header["description"],
        "entity_types": ordered,
        "relationships": object_properties,
        "global_properties": [
            p for p in datatype_properties if not p.get("domain") or p.get("domain") not in classes
        ],
        "concept_schemes": list(concept_schemes.values()),
        "stats": {
            "entity_types": len(classes),
            "relationships": len(object_properties),
            "datatype_properties": len(datatype_properties),
            "concept_schemes": len(concept_schemes),
        },
    }


# Where each authored card belongs in the ontology. The YAML names the card but
# not the entity type; this mapping is the explicit decision the spec asks for
# ("a template is attached to an entity type").
CARD_ENTITY_TYPE = {
    "KC-1": "Donor",
    "KC-2": "Country",
    "KC-3": "InterventionType",
    "KC-4": "ImplementingPartner",
    "KC-5": "Operation",
    "KC-6": "Situation",
}

# What a card of each code must rest on, beyond the type-wide evidence gate.
#
# A card is a claim about a *concept*, and the concept it names must be the one
# the card is written for. KC-3 is the case that exposed this: it is authored as
# "a synthesis of evidence for a strategic outcome", anchored to the intervention
# categories, but the code attached it to any node typed InterventionType — so a
# nuclear company and a sanctions list each got an "Outcome Evidence Card".
#
# The keys are the contract the eligibility check understands:
#   required_any_properties / required_any_relationships — evidence the card needs
#   min_documents — independent sources
#   required_concepts — the node must be one of the declared category labels
#
# A YAML card may override its entry with an `eligibility:` mapping.
CARD_ELIGIBILITY = {
    "KC-1": {
        "min_documents": 3,
        "required_any_relationships": ["funds", "fundedBy", "allocatedTo"],
    },
    "KC-2": {
        "min_documents": 2,
        "required_any_properties": ["iso3", "populationFigure", "countryCode"],
    },
    "KC-3": {
        "min_documents": 2,
        "required_concepts": [
            "Protection",
            "Shelter and Settlement",
            "Water, Sanitation and Hygiene",
            "Health and Nutrition",
            "Education",
            "Livelihoods and Economic Inclusion",
            "Cash-Based Intervention",
            "Durable Solutions",
            "Registration and Documentation",
            "GBV Prevention and Response",
        ],
    },
    "KC-4": {
        "min_documents": 2,
        "required_any_relationships": ["implementsProject", "implementedBy"],
    },
    "KC-5": {
        "min_documents": 2,
        "required_any_relationships": ["respondsTo", "committedTo", "representsOperation"],
    },
    "KC-6": {
        "min_documents": 2,
        "required_any_relationships": ["compounds", "escalatedTo", "updates", "respondsTo"],
    },
}


def parse_card_templates(yaml_text: str) -> List[Dict[str, Any]]:
    """Normalise the authored knowledge-card YAML into template documents."""

    data = yaml.safe_load(yaml_text) or {}
    templates: List[Dict[str, Any]] = []

    for card in data.get("cards") or []:
        code = str(card.get("card_id") or "").strip()
        if not code:
            continue
        sections = []
        for index, section in enumerate(card.get("sections") or []):
            raw_name = str(section.get("section_name") or f"Section {index + 1}").strip()
            sections.append(
                {
                    "key": _section_key(raw_name),
                    "name": raw_name,
                    "word_limit": int(section.get("word_limit") or 0),
                    "graph_sources": section.get("graph_sources") or [],
                    "instructions": _clean(section.get("instructions")),
                    "curation_note": _clean(section.get("curation_note")),
                    "live": bool(section.get("live")),
                    "fields": section.get("fields") or [],
                }
            )
        templates.append(
            {
                "card_code": code,
                "name": card.get("template_name") or code,
                "entity_type": CARD_ENTITY_TYPE.get(code, "Entity"),
                "eligibility": card.get("eligibility")
                if isinstance(card.get("eligibility"), dict)
                else dict(CARD_ELIGIBILITY.get(code) or {}),
                "description": _clean(card.get("description")),
                "valid_until_default": str(card.get("valid_until_default") or ""),
                "graph_query_anchors": card.get("graph_query_anchors") or [],
                "proposal_sections_fed": card.get("proposal_sections_fed") or [],
                "sections": sections,
            }
        )

    return templates


def load_authored_ontology() -> Dict[str, Any]:
    if not ONTOLOGY_PATH.exists():
        raise FileNotFoundError(
            f"Ontology not found. Probed: {', '.join(probed_docs_paths())}. "
            "Set KB_DOCS_DIR to the directory holding ontology/ and guide/."
        )
    return parse_turtle(ONTOLOGY_PATH.read_text(encoding="utf-8"))


def load_core_ontology() -> Dict[str, Any]:
    """The starter ontology every new knowledge base is seeded with.

    Small on purpose: twenty-three classes, five abstract, twelve relationships.
    A knowledge base needs *some* declared types before extraction can produce a
    fact, but seeding 80 domain types a corpus will never mention is not a
    neutral default either — it is a vocabulary the curator did not choose.
    """
    if not CORE_ONTOLOGY_PATH.exists():
        raise FileNotFoundError(
            f"Core ontology not found. Probed: {', '.join(probed_docs_paths())}. "
            "Set KB_DOCS_DIR to the directory holding ontology/."
        )
    return parse_turtle(CORE_ONTOLOGY_PATH.read_text(encoding="utf-8"))


# ----------------------------------------------------------------------
# Presets
# ----------------------------------------------------------------------
# A preset is a named starting vocabulary. Two exist: the general starter and the
# organisational one the demo is built on. "Empty" is deliberately not offered —
# an empty ontology extracts nothing and every card comes out blank, which reads
# as a broken system rather than a neutral one.
PRESET_CORE = "core"
PRESET_UNHCR = "unhcr"
PRESETS = (PRESET_CORE, PRESET_UNHCR)
DEFAULT_PRESET = PRESET_CORE

# Types a card is worth generating for, in the core preset. Every other type is
# still extractable; a card template is created on demand when someone asks for
# one. Eight is the number of questions a reader actually asks about a corpus,
# not the number of types the ontology has.
CORE_CARD_TYPES = (
    "Country",
    "Organisation",
    "Donor",
    "Project",
    "Programme",
    "Policy",
    "Situation",
    "Evaluation",
)


def normalise_preset(value: Optional[str]) -> str:
    """A known preset name, falling back to the default.

    An unknown value is not an error: a client written against an older API, or a
    typo, must not leave an instance with no vocabulary at all.
    """
    candidate = (value or "").strip().lower()
    return candidate if candidate in PRESETS else DEFAULT_PRESET


def load_preset(name: Optional[str]) -> Dict[str, Any]:
    """The ontology document and its card templates for a preset name."""
    preset = normalise_preset(name)
    if preset == PRESET_UNHCR:
        return {
            "name": preset,
            "ontology": load_authored_ontology(),
            "templates": load_authored_templates(),
            "card_types": None,  # the authored YAML is the list
        }
    return {
        "name": preset,
        "ontology": load_core_ontology(),
        "templates": [],
        "card_types": list(CORE_CARD_TYPES),
    }


def load_authored_templates() -> List[Dict[str, Any]]:
    if not CARD_TEMPLATE_PATH.exists():
        raise FileNotFoundError(
            f"Card template not found. Probed: {', '.join(probed_docs_paths())}."
        )
    return parse_card_templates(CARD_TEMPLATE_PATH.read_text(encoding="utf-8"))


def ontology_index(document: Dict[str, Any]) -> Dict[str, Any]:
    """Lookups used by validation and population statistics."""
    entity_types = {c["name"]: c for c in document.get("entity_types", [])}
    relationships = {r["name"]: r for r in document.get("relationships", [])}
    return {"entity_types": entity_types, "relationships": relationships}
