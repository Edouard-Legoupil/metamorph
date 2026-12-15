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
# Optional XML-outline binding (annotation): a path or element list that tells
# the generic XML outline reader where this term lives in an XML-derived
# document. One string per term; alternatives are separated by " || " and
# selector values by ",". Example: "activity-date[type=1,2]/@iso-date".
_XML_BINDING = re.compile(r':xmlBinding\s+"([^"]*)"')
# Identity keys: standard OWL `owl:hasKey ( :prop1 :prop2 )` or the editor's
# string form `:keys "prop1, prop2"`. A class with keys declares what makes two
# records the same thing across documents.
_HAS_KEY_LIST = re.compile(r"owl:hasKey\s+\(\s*([^)]*)\)", re.DOTALL)
_HAS_KEY_SINGLE = re.compile(r"owl:hasKey\s+:([A-Za-z0-9_]+)")
_KEYS_ANNOTATION = re.compile(r':keys\s+"([^"]*)"')
_DISJOINT = re.compile(r"owl:disjointWith\s+:([A-Za-z0-9_]+)")
_IRREFLEXIVE_ANN = re.compile(r':irreflexive\s+"?(true|1|yes)"?', re.IGNORECASE)
_ASYMMETRIC_ANN = re.compile(r':asymmetric\s+"?(true|1|yes)"?', re.IGNORECASE)
_REQUIRED_ANN = re.compile(r':required\s+"?(true|1|yes)"?', re.IGNORECASE)
_ALLOWED_VALUES = re.compile(r':(?:allowedValues|enum)\s+"([^"]*)"')
_PATTERN_ANN = re.compile(r':pattern\s+"([^"]*)"')

# Prefix declarations: `@prefix ex: <...> .` (Turtle) and `PREFIX ex: <...>` (SPARQL).
_PREFIX_DECL = re.compile(
    r"(?im)^\s*(?:@prefix|prefix)\s+([A-Za-z][A-Za-z0-9_.-]*)?:\s*<([^>]+)>"
)
_PREFIXES_TO_LEAVE = {
    "rdf", "rdfs", "owl", "xsd", "skos", "dc", "dcterms", "foaf", "schema", "void", "prov",
}

# A Turtle string literal, including the long-quoted form. Used to keep the
# prefix rewrite out of labels and comments.
_TURTLE_STRING = re.compile(
    r'"""(?:\\.|(?!""").)*"""'
    r"|'''(?:\\.|(?!''').)*'''"
    r'|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'",
    re.DOTALL,
)


def _turtle_prefixes(ttl_text: str) -> Dict[str, str]:
    """Prefix name → namespace, including the empty default prefix `:`."""
    prefixes: Dict[str, str] = {}
    for match in _PREFIX_DECL.finditer(ttl_text or ""):
        prefixes[match.group(1) or ""] = match.group(2)
    return prefixes


def _map_turtle_text(text: str, transform):
    """Apply ``transform`` to text outside string literals, leaving literals alone."""
    out = []
    position = 0
    for match in _TURTLE_STRING.finditer(text or ""):
        out.append(transform(text[position:match.start()]))
        out.append(match.group(0))
        position = match.end()
    out.append(transform(text[position:]))
    return "".join(out)


def _primary_turtle_prefix(ttl_text: str) -> Optional[str]:
    """Which declared prefix the ontology's own declarations use.

    The shipped ontologies use the default `:` prefix. An ontology exported from
    Protégé or another tool commonly uses a named prefix instead
    (`ex:Country a owl:Class`). The parser compares local names, so declarations
    are normalised to the `:` form; this picks the one prefix that stands for the
    ontology itself rather than rewriting whatever prefix happens to share a
    short local name.
    """
    prefixes = _turtle_prefixes(ttl_text)
    if "" in prefixes:
        return None  # already uses the default prefix
    header = ontology_header(ttl_text)
    iri = header.get("iri")
    if iri:
        for prefix, namespace in prefixes.items():
            if namespace.rstrip("#/") == iri.rstrip("#/"):
                return prefix
    # No usable header: the prefix that opens a class declaration is the one.
    candidates = {
        match.group(1)
        for match in re.finditer(
            r"(?m)^\s*([A-Za-z][A-Za-z0-9_.-]*):[A-Za-z0-9_]+\s+"
            r"(?:a|rdf:type)\s+[^\n;]*owl:Class\b",
            ttl_text or "",
        )
        if match.group(1) not in _PREFIXES_TO_LEAVE
    }
    if len(candidates) == 1:
        return candidates.pop()
    return None


def _normalise_turtle_text(ttl_text: str) -> str:
    """Turtle the narrow reader can parse: one default prefix, `rdf:type` as `a`."""
    text = ttl_text or ""
    prefix = _primary_turtle_prefix(text)
    if prefix:
        pattern = re.compile(
            r"(?<![\w-])" + re.escape(prefix) + r":([A-Za-z_][A-Za-z0-9_-]*)"
        )
        text = _map_turtle_text(text, lambda chunk: pattern.sub(r":\1", chunk))
    text = _map_turtle_text(text, lambda chunk: re.sub(r"\brdf:type\b", "a", chunk))
    return text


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


def _parse_keys(block: str) -> List[str]:
    """Identity-key property names declared on a class block, in order."""
    names: List[str] = []
    match = _HAS_KEY_LIST.search(block or "")
    if match:
        names = re.findall(r":([A-Za-z0-9_]+)", match.group(1))
    else:
        match = _HAS_KEY_SINGLE.search(block or "")
        if match:
            names = [match.group(1)]
    annotation = _KEYS_ANNOTATION.search(block or "")
    if annotation:
        names.extend(
            part.strip().lstrip(":")
            for part in annotation.group(1).split(",")
            if part.strip()
        )
    seen = set()
    ordered: List[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def keys_for_type(
    entity_types: Dict[str, Dict[str, Any]],
    entity_type: Optional[str],
) -> List[str]:
    """Identity keys of a class, including keys inherited from its ancestors."""
    keys: List[str] = []
    seen: set = set()
    current = entity_types.get(entity_type or "")
    guard = 0
    while isinstance(current, dict) and current.get("name") not in seen and guard < 20:
        seen.add(current.get("name"))
        for key in current.get("keys") or []:
            key_name = str(key or "").strip()
            if key_name and key_name not in keys:
                keys.append(key_name)
        current = entity_types.get(current.get("parent") or "")
        guard += 1
    return keys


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

    ttl_text = _normalise_turtle_text(ttl_text)

    for match in _DECL.finditer(ttl_text):
        decl_name = match.group(1)
        block = match.group(0)
        body = match.group(2)
        type_match = re.match(r"(?:a|rdf:type)\s+([^;]+)", body)
        if not type_match:
            continue
        types = type_match.group(1)

        label_match = _LABEL.search(block)
        comment_match = _COMMENT.search(block)
        binding_match = _XML_BINDING.search(block)
        key_names = _parse_keys(block)
        disjoint_names = _DISJOINT.findall(block)
        allowed_match = _ALLOWED_VALUES.search(block)
        pattern_match = _PATTERN_ANN.search(block)
        required = bool(_REQUIRED_ANN.search(block))
        irreflexive = "owl:IrreflexiveProperty" in types or bool(_IRREFLEXIVE_ANN.search(block))
        asymmetric = "owl:AsymmetricProperty" in types or bool(_ASYMMETRIC_ANN.search(block))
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
            if binding_match:
                classes[decl_name]["xml_binding"] = binding_match.group(1)
            if key_names:
                classes[decl_name]["keys"] = key_names
            # Symmetric: declaring A disjoint with B also asserts B disjoint with A.
            unique_disjoint: List[str] = []
            for name in disjoint_names:
                if name and name != decl_name and name not in unique_disjoint:
                    unique_disjoint.append(name)
            if unique_disjoint:
                classes[decl_name]["disjoint_with"] = unique_disjoint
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
                    "irreflexive": bool(irreflexive),
                    "asymmetric": bool(asymmetric),
                    **({"xml_binding": binding_match.group(1)} if binding_match else {}),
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
                    "required": required,
                    **(
                        {
                            "allowed_values": [
                                part.strip()
                                for part in allowed_match.group(1).split(",")
                                if part.strip()
                            ]
                        }
                        if allowed_match
                        else {}
                    ),
                    **({"pattern": pattern_match.group(1)} if pattern_match else {}),
                    **({"xml_binding": binding_match.group(1)} if binding_match else {}),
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
            prop_doc = {
                "name": prop["name"],
                "label": prop["label"],
                "type": "literal",
                "datatype": prop["datatype"],
                "required": prop["required"],
                "description": prop["description"],
            }
            if prop.get("xml_binding"):
                prop_doc["xml_binding"] = prop["xml_binding"]
            if prop.get("required"):
                prop_doc["required"] = True
            if prop.get("allowed_values"):
                prop_doc["allowed_values"] = prop["allowed_values"]
            if prop.get("pattern"):
                prop_doc["pattern"] = prop["pattern"]
            target["properties"].append(prop_doc)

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


# ----------------------------------------------------------------------
# Validating an uploaded ontology
# ----------------------------------------------------------------------
# Ontologies are small text files; a megabyte is already a large one. The limit
# keeps a mistaken upload (a PDF, a log) from being parsed as Turtle.
MAX_ONTOLOGY_TTL_CHARS = 2_000_000
_KNOWN_XSD_DATATYPES = {
    "string", "normalizedString", "token", "integer", "int", "long", "short",
    "byte", "nonNegativeInteger", "positiveInteger", "decimal", "float",
    "double", "boolean", "date", "dateTime", "time", "anyURI", "gYear",
    "gYearMonth",
}


def _class_declaration_names(normalised_text: str) -> List[str]:
    """Every owl:Class declaration's local name, including duplicates."""
    names: List[str] = []
    for match in _DECL.finditer(normalised_text):
        body = match.group(2)
        type_match = re.match(r"(?:a|rdf:type)\s+([^;]+)", body)
        if type_match and "owl:Class" in type_match.group(1):
            names.append(match.group(1))
    return names


def validate_ttl(ttl_text: str, *, filename: Optional[str] = None) -> Dict[str, Any]:
    """Parse and validate a Turtle ontology uploaded by a curator.

    Never raises for bad user content: returns a report with ``valid``,
    ``errors``, ``warnings``, ``stats``, ``summary`` and (when it parsed) the
    ``document`` itself. Errors are things the builder itself would refuse or
    that make the file unusable; warnings are things a curator should look at
    but that do not prevent the ontology being imported.
    """
    errors: List[str] = []
    warnings: List[str] = []
    report: Dict[str, Any] = {
        "valid": False,
        "errors": errors,
        "warnings": warnings,
        "stats": {},
        "summary": {},
        "document": None,
        "filename": filename,
        # The concrete types a default card template would be generated for —
        # the UI offers template generation as an explicit choice at creation,
        # so it needs to know what that choice would cover.
        "template_types": [],
    }
    text = ttl_text if isinstance(ttl_text, str) else ""
    stripped = text.strip()

    if not stripped:
        errors.append("The file is empty.")
        return report
    if len(stripped) > MAX_ONTOLOGY_TTL_CHARS:
        errors.append(
            f"The file is too large ({len(stripped):,} characters; "
            f"the limit is {MAX_ONTOLOGY_TTL_CHARS:,})."
        )
        return report

    head = stripped[:2000].lower()
    if head.startswith("<?xml") or "<rdf:rdf" in head:
        errors.append(
            "This looks like RDF/XML, not Turtle. Export the ontology as Turtle (.ttl) "
            "and upload that file."
        )
        return report
    if stripped[:1] in ("{", "["):
        errors.append("This looks like JSON, not Turtle. Upload a .ttl (Turtle) ontology file.")
        return report

    # A quote balance check catches the most common hand-edit break; the parser
    # below uses regexes that would otherwise silently ignore the broken block.
    if len(re.findall(r'(?<!\\)"', text)) % 2:
        errors.append('Unbalanced double quotes: a string literal is not closed.')

    if not _PREFIX_DECL.search(text):
        warnings.append(
            "No @prefix declarations were found; a Turtle file normally starts with them."
        )

    document = parse_turtle(text)
    stats = dict(document.get("stats") or {})
    report["stats"] = stats
    entity_types = document.get("entity_types") or []

    if not entity_types:
        hint = ""
        prefixes = _turtle_prefixes(text)
        if prefixes and "" not in prefixes:
            hint = (
                " Declarations must use the default prefix ':' or a prefix declared "
                "for the ontology namespace."
            )
        errors.append(
            "No owl:Class declarations were found. Expected declarations such as "
            "':Country a owl:Class ; rdfs:label \"Country\" .'." + hint
        )
        report["valid"] = False
        return report

    normalised = _normalise_turtle_text(text)
    declared_names = _class_declaration_names(normalised)
    duplicates = sorted({n for n in declared_names if declared_names.count(n) > 1})
    if duplicates:
        errors.append("Duplicate owl:Class declaration(s): " + ", ".join(duplicates) + ".")

    known_types = {t.get("name") for t in entity_types if t.get("name")}

    relationships = document.get("relationships") or []
    seen_relationships: set = set()
    for relationship in relationships:
        rel_name = relationship.get("name")
        if rel_name in seen_relationships:
            warnings.append(f"Relationship '{rel_name}' is declared more than once.")
        seen_relationships.add(rel_name)
        target = relationship.get("to")
        origin = relationship.get("from")
        if target and target not in known_types:
            errors.append(
                f"Relationship '{rel_name}' has rdfs:range '{target}', which is not a "
                "declared owl:Class."
            )
        if origin and origin not in known_types:
            warnings.append(
                f"Relationship '{rel_name}' has rdfs:domain '{origin}', which is not a "
                "declared owl:Class; it will not be attached to any type."
            )
        if not origin:
            warnings.append(f"Relationship '{rel_name}' declares no rdfs:domain.")
        if not target:
            warnings.append(f"Relationship '{rel_name}' declares no rdfs:range; its target type is unknown.")

    for entity_type in entity_types:
        parent = entity_type.get("parent")
        if parent and parent not in known_types:
            warnings.append(
                f"Class '{entity_type.get('name')}' subclasses '{parent}', which is not "
                "declared in this file."
            )
        for disjoint in entity_type.get("disjoint_with") or []:
            if disjoint not in known_types:
                warnings.append(
                    f"Class '{entity_type.get('name')}' declares owl:disjointWith '{disjoint}', "
                    "which is not declared in this file."
                )

    # Identity keys must name declared properties of the class (or an ancestor).
    type_by_name = {t.get("name"): t for t in entity_types if t.get("name")}
    for entity_type in entity_types:
        keys = entity_type.get("keys") or []
        if not keys:
            continue
        available: set = set()
        current = entity_type
        seen_types: set = set()
        guard = 0
        while isinstance(current, dict) and current.get("name") not in seen_types and guard < 20:
            seen_types.add(current.get("name"))
            for prop in current.get("properties") or []:
                available.add(prop.get("name"))
            current = type_by_name.get(current.get("parent"))
            guard += 1
        for key_name in keys:
            if key_name not in available:
                warnings.append(
                    f"Class '{entity_type.get('name')}' declares identity key '{key_name}', "
                    "which is not one of its properties; it will be ignored for matching."
                )

    missing_description = [
        t.get("name") for t in entity_types if not (t.get("description") or "").strip()
    ]
    if missing_description:
        shown = ", ".join(str(n) for n in missing_description[:6])
        suffix = "…" if len(missing_description) > 6 else ""
        warnings.append(
            f"{len(missing_description)} of {len(entity_types)} entity type(s) have no "
            f"rdfs:comment: {shown}{suffix}"
        )

    for entity_type in entity_types:
        for prop in entity_type.get("properties") or []:
            datatype = str(prop.get("datatype") or "string")
            if datatype not in _KNOWN_XSD_DATATYPES:
                warnings.append(
                    f"Property '{prop.get('name')}' on '{entity_type.get('name')}' has "
                    f"unknown datatype 'xsd:{datatype}'; it will be treated as text."
                )
            pattern = prop.get("pattern")
            if pattern:
                try:
                    re.compile(str(pattern))
                except re.error:
                    warnings.append(
                        f"Property '{prop.get('name')}' on '{entity_type.get('name')}' "
                        f"declares an invalid :pattern {pattern!r}; it will be ignored."
                    )
    for prop in document.get("global_properties") or []:
        domain = prop.get("domain")
        if domain and domain not in known_types:
            warnings.append(
                f"Property '{prop.get('name')}' has rdfs:domain '{domain}', which is not a "
                "declared owl:Class; it is available on every type."
            )

    total_properties = sum(len(t.get("properties") or []) for t in entity_types)
    if not total_properties and not relationships:
        warnings.append(
            "The ontology declares no properties or relationships, so extraction will "
            "produce very little."
        )

    header = ontology_header(_normalise_turtle_text(text))
    if not header.get("iri"):
        warnings.append(
            "No owl:Ontology header was found; the ontology name and namespace fall back "
            "to defaults."
        )

    report["document"] = document
    report["summary"] = {
        "name": document.get("name"),
        "version": document.get("version_label"),
        "source": document.get("source"),
        "namespace": document.get("namespace"),
        "description": document.get("description"),
        "entity_types": [
            {
                "name": t.get("name"),
                "label": t.get("label") or t.get("name"),
                "parent": t.get("parent"),
                "properties": len(t.get("properties") or []),
            }
            for t in entity_types
        ],
        "relationships": [
            {"name": r.get("name"), "from": r.get("from"), "to": r.get("to")}
            for r in relationships
        ],
    }
    report["valid"] = not errors
    if report["valid"]:
        report["template_types"] = card_types_for_document(document)
    return report


def card_types_for_document(document: Dict[str, Any], *, limit: int = 24) -> List[str]:
    """Entity types worth a default card template in an uploaded ontology.

    A type that other classes subclass is a grouping class and carries no facts
    of its own, so a card about it would be empty. Concrete types with at least
    one declared property or relationship are card-worthy; when none has one,
    fall back to concrete types, then to the document order. Capped because an
    ontology with two hundred leaf classes does not need two hundred templates
    generated at once — one can be created on demand from the Templates panel.
    """
    types = [t for t in (document.get("entity_types") or []) if t.get("name")]
    parents = {t.get("parent") for t in types if t.get("parent")}
    concrete = [t for t in types if t.get("name") not in parents]
    with_facts = [
        t for t in concrete if (t.get("properties") or t.get("relationships"))
    ]
    chosen = with_facts or concrete or types
    return [str(t["name"]) for t in chosen][: max(1, limit)]


# ----------------------------------------------------------------------
# Exporting an ontology as Turtle
# ----------------------------------------------------------------------
# The unit the builder stores is a JSON document; the interchange format is
# Turtle. Export writes the subset of OWL the parser reads back, so an exported
# .ttl can be re-imported (or edited in Protégé and uploaded) without losing
# classes, properties, relationships or controlled vocabularies.
_EXPORT_XSD_TYPES = {
    "string", "integer", "int", "long", "decimal", "float", "double",
    "boolean", "date", "dateTime", "time", "anyURI", "nonNegativeInteger",
    "positiveInteger",
}
_DEFAULT_EXPORT_NAMESPACE = "https://metamorph.example.org/ontology/export#"
_DEFAULT_EXPORT_IRI = "https://metamorph.example.org/ontology/export"


def _turtle_literal(value: Any) -> str:
    """A double-quoted Turtle string the narrow parser can read back.

    The reader's regexes stop at the first `"`, so an embedded quote is
    replaced rather than escaped — an escaped quote would still terminate the
    parser's match. Whitespace is collapsed because a line starting with `:`
    inside a multi-line literal would look like a new declaration.
    """
    text = "" if value is None else str(value)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("\\", "/").replace('"', "'")
    return text


def _export_iri(document: Dict[str, Any]) -> str:
    source = str(document.get("source") or "").strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$", source):
        return source.rstrip("#/")
    namespace = str(document.get("namespace") or "").strip()
    if namespace:
        return namespace.rstrip("#/")
    return _DEFAULT_EXPORT_IRI


def _export_namespace(document: Dict[str, Any]) -> str:
    namespace = str(document.get("namespace") or "").strip()
    if namespace:
        return namespace
    source = str(document.get("source") or "").strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$", source):
        return source if source.endswith(("#", "/")) else source + "#"
    return _DEFAULT_EXPORT_NAMESPACE


def _export_relationships(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The object-property list, falling back to the per-class declarations.

    A parsed document carries the authoritative list in ``relationships`` and
    each class repeats its outgoing edges (including inherited ones, marked
    ``inherited``). A document saved only through the editor could in principle
    have per-class edges without the top-level list; reconstructing them there
    keeps the export complete rather than silently dropping them.
    """
    top = [r for r in (document.get("relationships") or []) if isinstance(r, dict)]
    if top:
        return top
    rebuilt: List[Dict[str, Any]] = []
    seen: set = set()
    for entity_type in document.get("entity_types") or []:
        for rel in entity_type.get("relationships") or []:
            name = rel.get("name")
            if not name or rel.get("inherited") or name in seen:
                continue
            seen.add(name)
            rebuilt.append(
                {
                    "name": name,
                    "label": rel.get("label") or name,
                    "description": rel.get("description") or "",
                    "from": entity_type.get("name"),
                    "to": rel.get("target"),
                    "cardinality": rel.get("cardinality") or "many-to-many",
                    "inverse_of": None,
                    "symmetric": False,
                }
            )
    return rebuilt


def to_turtle(document: Dict[str, Any], *, header_comment: Optional[str] = None) -> str:
    """Serialise an ontology document as Turtle (.ttl).

    Emits an ``owl:Ontology`` header, ``owl:Class`` / ``owl:DatatypeProperty`` /
    ``owl:ObjectProperty`` / SKOS declarations, and the prefixes the document's
    declarations use. Properties declared on more than one class are emitted
    once per (name, domain) pair — the same shape the source artefacts use and
    the only one the reader can turn back into both class property lists.
    """
    document = document or {}
    name = document.get("name") or "Knowledge Ontology"
    version_label = str(document.get("version_label") or "1.0")
    description = document.get("description") or ""
    namespace = _export_namespace(document)
    iri = _export_iri(document)

    lines: List[str] = []
    if header_comment:
        for line in str(header_comment).splitlines():
            lines.append(f"# {line}" if line else "#")
    if lines:
        lines.append("")
    lines.extend(
        [
            f"@prefix :        <{namespace}> .",
            "@prefix owl:     <http://www.w3.org/2002/07/owl#> .",
            "@prefix rdf:     <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .",
            "@prefix rdfs:    <http://www.w3.org/2000/01/rdf-schema#> .",
            "@prefix xsd:     <http://www.w3.org/2001/XMLSchema#> .",
            "@prefix skos:    <http://www.w3.org/2004/02/skos/core#> .",
            "",
            f"<{iri}> a owl:Ontology ;",
            f'  rdfs:label "{_turtle_literal(name)}" ;',
        ]
    )
    if description:
        lines.append(f'  rdfs:comment "{_turtle_literal(description)}" ;')
    lines.append(f'  owl:versionInfo "{_turtle_literal(version_label)}" .')
    lines.append("")

    entity_types = [t for t in (document.get("entity_types") or []) if isinstance(t, dict)]
    class_names = {t.get("name") for t in entity_types if t.get("name")}

    # Classes.
    for entity_type in entity_types:
        type_name = str(entity_type.get("name") or "").strip()
        if not type_name:
            continue
        body = [f":{type_name} a owl:Class ;"]
        parent = entity_type.get("parent")
        if parent:
            body.append(f"  rdfs:subClassOf :{parent} ;")
        label = entity_type.get("label") or type_name
        body.append(f'  rdfs:label "{_turtle_literal(label)}" ;')
        if entity_type.get("description"):
            body.append(f'  rdfs:comment "{_turtle_literal(entity_type.get("description"))}" ;')
        if entity_type.get("xml_binding"):
            body.append(f'  :xmlBinding "{_turtle_literal(entity_type.get("xml_binding"))}" ;')
        for disjoint in entity_type.get("disjoint_with") or []:
            if str(disjoint).strip():
                body.append(f"  owl:disjointWith :{str(disjoint).strip()} ;")
        keys = [str(k).strip() for k in (entity_type.get("keys") or []) if str(k).strip()]
        if keys:
            body.append("  owl:hasKey ( " + " ".join(f":{key}" for key in keys) + " ) ;")
        body[-1] = body[-1].rstrip(" ;") + " ."
        lines.extend(body)
        lines.append("")

    # Datatype properties on classes. One declaration per (name, domain): a
    # property shared by two classes is two Turtle blocks, which is how the
    # reader attaches it to both.
    emitted_props: set = set()
    for entity_type in entity_types:
        type_name = str(entity_type.get("name") or "").strip()
        if not type_name:
            continue
        for prop in entity_type.get("properties") or []:
            prop_name = str(prop.get("name") or "").strip()
            if not prop_name:
                continue
            key = (prop_name, type_name)
            if key in emitted_props:
                continue
            emitted_props.add(key)
            datatype = str(prop.get("datatype") or "string")
            if datatype not in _EXPORT_XSD_TYPES:
                datatype = "string"
            lines.extend(
                [
                    f":{prop_name} a owl:DatatypeProperty ;",
                    f"  rdfs:domain :{type_name} ;",
                    f"  rdfs:range xsd:{datatype} ;",
                    f'  rdfs:label "{_turtle_literal(prop.get("label") or prop_name)}" ;',
                ]
            )
            if prop.get("description"):
                lines.append(f'  rdfs:comment "{_turtle_literal(prop.get("description"))}" ;')
            if prop.get("xml_binding"):
                lines.append(f'  :xmlBinding "{_turtle_literal(prop.get("xml_binding"))}" ;')
            if prop.get("required"):
                lines.append('  :required "true" ;')
            allowed_values = [str(v).strip() for v in (prop.get("allowed_values") or []) if str(v).strip()]
            if allowed_values:
                lines.append(
                    f'  :allowedValues "{_turtle_literal(", ".join(allowed_values))}" ;'
                )
            if prop.get("pattern"):
                lines.append(f'  :pattern "{_turtle_literal(prop.get("pattern"))}" ;')
            lines[-1] = lines[-1].rstrip(" ;") + " ."
            lines.append("")

    # Global properties: domain omitted (or kept if the document has one).
    for prop in document.get("global_properties") or []:
        if not isinstance(prop, dict):
            continue
        prop_name = str(prop.get("name") or "").strip()
        if not prop_name:
            continue
        domain = prop.get("domain")
        key = (prop_name, domain if domain in class_names else None)
        if (prop_name, domain) in emitted_props or key in emitted_props:
            continue
        emitted_props.add(key)
        datatype = str(prop.get("datatype") or "string")
        if datatype not in _EXPORT_XSD_TYPES:
            datatype = "string"
        lines.append(f":{prop_name} a owl:DatatypeProperty ;")
        if domain:
            lines.append(f"  rdfs:domain :{domain} ;")
        lines.append(f"  rdfs:range xsd:{datatype} ;")
        lines.append(f'  rdfs:label "{_turtle_literal(prop.get("label") or prop_name)}" ;')
        if prop.get("description"):
            lines.append(f'  rdfs:comment "{_turtle_literal(prop.get("description"))}" ;')
        if prop.get("xml_binding"):
            lines.append(f'  :xmlBinding "{_turtle_literal(prop.get("xml_binding"))}" ;')
        if prop.get("required"):
            lines.append('  :required "true" ;')
        allowed_values = [str(v).strip() for v in (prop.get("allowed_values") or []) if str(v).strip()]
        if allowed_values:
            lines.append(f'  :allowedValues "{_turtle_literal(", ".join(allowed_values))}" ;')
        if prop.get("pattern"):
            lines.append(f'  :pattern "{_turtle_literal(prop.get("pattern"))}" ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append("")

    # Object properties (relationships).
    emitted_rels: set = set()
    for rel in _export_relationships(document):
        rel_name = str(rel.get("name") or "").strip()
        if not rel_name or rel_name in emitted_rels:
            continue
        emitted_rels.add(rel_name)
        rel_types = ["owl:ObjectProperty"]
        if rel.get("symmetric"):
            rel_types.append("owl:SymmetricProperty")
        if rel.get("irreflexive"):
            rel_types.append("owl:IrreflexiveProperty")
        if rel.get("asymmetric"):
            rel_types.append("owl:AsymmetricProperty")
        lines.append(f":{rel_name} a {', '.join(rel_types)} ;")
        if rel.get("from"):
            lines.append(f"  rdfs:domain :{rel['from']} ;")
        if rel.get("to"):
            lines.append(f"  rdfs:range :{rel['to']} ;")
        lines.append(f'  rdfs:label "{_turtle_literal(rel.get("label") or rel_name)}" ;')
        if rel.get("description"):
            lines.append(f'  rdfs:comment "{_turtle_literal(rel.get("description"))}" ;')
        if rel.get("inverse_of"):
            lines.append(f"  owl:inverseOf :{rel['inverse_of']} ;")
        if rel.get("xml_binding"):
            lines.append(f'  :xmlBinding "{_turtle_literal(rel.get("xml_binding"))}" ;')
        cardinality = str(rel.get("cardinality") or "")
        if cardinality.isdigit():
            lines.append(f'  owl:cardinality "{cardinality}" ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append("")

    # SKOS concept schemes and concepts.
    emitted_concepts: set = set()
    for scheme in document.get("concept_schemes") or []:
        if not isinstance(scheme, dict):
            continue
        scheme_name = str(scheme.get("name") or "").strip()
        if not scheme_name:
            continue
        lines.append(f":{scheme_name} a skos:ConceptScheme ;")
        lines.append(f'  rdfs:label "{_turtle_literal(scheme.get("label") or scheme_name)}" ;')
        if scheme.get("description"):
            lines.append(f'  rdfs:comment "{_turtle_literal(scheme.get("description"))}" ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append("")
        for concept in scheme.get("concepts") or []:
            if not isinstance(concept, dict):
                continue
            concept_name = str(concept.get("name") or "").strip()
            if not concept_name or concept_name in emitted_concepts or concept_name in class_names:
                continue
            emitted_concepts.add(concept_name)
            lines.extend(
                [
                    f":{concept_name} a skos:Concept ;",
                    f"  skos:inScheme :{scheme_name} ;",
                    f'  skos:prefLabel "{_turtle_literal(concept.get("label") or concept_name)}" .',
                    "",
                ]
            )

    if not entity_types:
        lines.append("# This ontology declares no entity types yet.")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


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
# A preset is a named starting vocabulary. The general starter and the
# organisational one the demo is built on. "Empty" is a deliberate third
# choice: a curator who wants to start from nothing (and upload their own
# Turtle ontology, or build a vocabulary by hand) gets a clean knowledge base
# rather than a vocabulary they did not choose. It extracts nothing until an
# ontology is supplied, and the UI says so before creating it.
PRESET_CORE = "core"
PRESET_UNHCR = "unhcr"
PRESET_EMPTY = "empty"
PRESET_CUSTOM = "custom"
PRESETS = (PRESET_CORE, PRESET_UNHCR, PRESET_EMPTY)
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
    if preset == PRESET_EMPTY:
        return {
            "name": preset,
            "ontology": blank_ontology_document(),
            "templates": [],
            "card_types": [],
        }
    return {
        "name": preset,
        "ontology": load_core_ontology(),
        "templates": [],
        "card_types": list(CORE_CARD_TYPES),
    }


def blank_ontology_document() -> Dict[str, Any]:
    """Version 1 of a deliberately blank knowledge base.

    An empty document is a valid starting state only when it is chosen on
    purpose. It declares no types, so extraction maps nothing until an ontology
    is uploaded or built in the editor; the instance is honest about that rather
    than seeded with a vocabulary nobody picked.
    """
    return {
        "name": "Blank ontology",
        "version_label": "0",
        "source": "none",
        "namespace": "",
        "description": "No ontology yet: add entity types in the editor or upload a Turtle (.ttl) file.",
        "entity_types": [],
        "relationships": [],
        "global_properties": [],
        "concept_schemes": [],
        "stats": {
            "entity_types": 0,
            "relationships": 0,
            "datatype_properties": 0,
            "concept_schemes": 0,
        },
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
