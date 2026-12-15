"""A second opinion while building an ontology or a card template.

Authoring a vocabulary is the point where a knowledge base is easiest to ruin and
hardest to correct later: a type nobody will ever mention becomes a permanent
empty branch, a property named differently from the column it is extracted from
silently never populates, and a section with no instruction produces prose about
nothing. Someone reviewing their own ontology does not see those, because they
know what they meant.

So this module does two distinct things, and keeps them apart:

* **checks** — deterministic, always available, no model involved. They cover the
  failures that are objectively wrong: a relationship pointing at a type that does
  not exist, a template section naming a field the ontology lacks, a duplicate
  key, a section with no guidance. These run even when no model is reachable,
  because a review that only works with a model would be a review that is absent
  exactly when something is misconfigured.
* **commentary** — a model's reading of the design: is this the right vocabulary
  for this corpus, which types are likely to stay empty, what is missing. This is
  a suggestion, never a verdict, and it is labelled as one. When the model is
  unreachable the response says so instead of inventing a critique.

Nothing here edits anything. The output is advice a person accepts or ignores.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Sequence

from app.services.kb import llm

log = logging.getLogger(__name__)

KIND_ONTOLOGY = "ontology"
KIND_TEMPLATE = "template"
KINDS = (KIND_ONTOLOGY, KIND_TEMPLATE)

# An ontology with hundreds of types is unreadable in a prompt and unmanageable
# for a curator; the check flags the shape rather than silently truncating.
SOFT_TYPE_LIMIT = 40
SOFT_DEPTH_LIMIT = 4


def _finding(
    severity: str, code: str, message: str, *, where: Optional[str] = None, fix: Optional[str] = None
) -> Dict[str, Any]:
    return {
        "severity": severity,  # error | warning | suggestion
        "code": code,
        "where": where,
        "message": message,
        "fix": fix,
    }


# ----------------------------------------------------------------------
# Deterministic checks
# ----------------------------------------------------------------------
def check_ontology(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Everything wrong with an ontology that can be decided without a model."""
    findings: List[Dict[str, Any]] = []
    types = document.get("entity_types") or []
    by_name = {t.get("name"): t for t in types if t.get("name")}
    names = set(by_name)

    if not names:
        findings.append(
            _finding(
                "error",
                "no-types",
                "The ontology declares no entity types, so extraction cannot produce a single fact.",
                fix="Add at least the things your corpus talks about: a place, an organisation, an activity.",
            )
        )
        return findings

    for entity_type in types:
        name = entity_type.get("name")
        if not entity_type.get("description"):
            findings.append(
                _finding(
                    "warning",
                    "undescribed-type",
                    f"{name} has no description. The extraction prompt shows it, so a type without one is interpreted differently every time.",
                    where=name,
                )
            )
        parent = entity_type.get("parent")
        if parent and parent not in names:
            findings.append(
                _finding(
                    "error",
                    "dangling-parent",
                    f"{name} extends {parent}, which is not in this ontology.",
                    where=name,
                    fix=f"Add {parent}, or remove the parent from {name}.",
                )
            )
        if not entity_type.get("properties") and not entity_type.get("relationships"):
            findings.append(
                _finding(
                    "suggestion",
                    "bare-type",
                    f"{name} has neither properties nor relationships, so a card about it would have nothing to say.",
                    where=name,
                    fix="Give it at least one property, or fold it into a type that has some.",
                )
            )

    # Cycles make the depth sort and any tree view hang.
    for entity_type in types:
        seen = {entity_type.get("name")}
        parent = entity_type.get("parent")
        steps = 0
        while parent:
            if parent in seen:
                findings.append(
                    _finding(
                        "error",
                        "inheritance-cycle",
                        f"{entity_type.get('name')} is its own ancestor through {parent}.",
                        where=entity_type.get("name"),
                    )
                )
                break
            seen.add(parent)
            parent = (by_name.get(parent) or {}).get("parent")
            steps += 1
            if steps > SOFT_DEPTH_LIMIT:
                findings.append(
                    _finding(
                        "warning",
                        "deep-hierarchy",
                        f"{entity_type.get('name')} is more than {SOFT_DEPTH_LIMIT} levels deep.",
                        where=entity_type.get("name"),
                    )
                )
                break

    for relationship in document.get("relationships") or []:
        rname = relationship.get("name")
        target = relationship.get("to")
        source = relationship.get("from")
        if target and target not in names:
            findings.append(
                _finding(
                    "error",
                    "dangling-range",
                    f"Relationship {rname} points at {target}, which is not in this ontology.",
                    where=rname,
                )
            )
        if source and source not in names:
            findings.append(
                _finding(
                    "error",
                    "dangling-domain",
                    f"Relationship {rname} starts at {source}, which is not in this ontology.",
                    where=rname,
                )
            )
        if str(relationship.get("name") or "").lower() in {
            "relatedtto", "relatedto", "related", "associatedwith", "mentionof",
        }:
            findings.append(
                _finding(
                    "warning",
                    "generic-relation",
                    f"{rname} can relate anything to anything, so it filters nothing and weakens every query that uses it.",
                    where=rname,
                    fix="Replace it with the relation the document actually states.",
                )
            )

    if len(names) > SOFT_TYPE_LIMIT:
        findings.append(
            _finding(
                "suggestion",
                "large-vocabulary",
                f"{len(names)} types is a lot to maintain. Extraction is unlikely to populate more than a fraction of them.",
                fix="Consider whether a smaller set would serve the same questions.",
            )
        )

    # A vocabulary with no relations cannot express a fact about the corpus.
    if not (document.get("relationships") or []):
        findings.append(
            _finding(
                "warning",
                "no-relationships",
                "No object properties are declared, so the graph can hold entities but no links between them.",
            )
        )

    return findings


def check_template(document: Dict[str, Any], ontology: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Everything wrong with a card template that can be decided without a model."""
    findings: List[Dict[str, Any]] = []
    sections = document.get("sections") or []

    if not sections:
        findings.append(
            _finding("error", "no-sections", "A template with no sections produces an empty card.")
        )
        return findings

    seen: Dict[str, int] = {}
    for index, section in enumerate(sections):
        key = section.get("key")
        name = section.get("name") or key or f"section {index + 1}"
        if not key:
            findings.append(
                _finding("error", "missing-key", f"{name} has no key, so it cannot be addressed or edited.", where=name)
            )
        elif key in seen:
            findings.append(
                _finding("error", "duplicate-key", f"{name} reuses the key {key!r}.", where=name)
            )
        else:
            seen[key] = index

        if not (section.get("instructions") or "").strip():
            findings.append(
                _finding(
                    "warning",
                    "no-instructions",
                    f"{name} has no instructions, so the writer has no brief and will pad or drift.",
                    where=name,
                )
            )
        limit = section.get("word_limit")
        if isinstance(limit, int) and limit > 1200:
            findings.append(
                _finding(
                    "suggestion",
                    "long-section",
                    f"{name} asks for up to {limit} words. Long sections are where unsupported prose accumulates.",
                    where=name,
                )
            )
        fields = section.get("fields") or []
        if not fields and not section.get("graph_sources"):
            findings.append(
                _finding(
                    "suggestion",
                    "ungrounded-section",
                    f"{name} names no fields or graph sources, so nothing grounds it in the corpus.",
                    where=name,
                )
            )
        if ontology is not None and fields:
            known = {
                p.get("name")
                for t in ontology.get("entity_types") or []
                for p in t.get("properties") or []
            }
            unknown = [f for f in fields if f not in known]
            if unknown:
                findings.append(
                    _finding(
                        "error",
                        "unknown-field",
                        f"{name} references fields the ontology does not declare: {', '.join(unknown[:5])}.",
                        where=name,
                        fix="Add them to the ontology, or remove them from the section.",
                    )
                )

    return findings


# ----------------------------------------------------------------------
# Model commentary
# ----------------------------------------------------------------------
_ONTOLOGY_PROMPT = """You are reviewing a knowledge-graph ontology before it is used to
extract facts from a document corpus. You are not rewriting it; you are giving a
colleague a short, specific critique they can act on.

Answer in at most 300 words, as JSON:
{"verdict": "solid" | "workable" | "needs-work",
 "strengths": [up to 3 short strings],
 "risks": [up to 4 short strings, each naming the type or property it concerns],
 "suggestions": [up to 4 short strings, each a concrete change]}

Be specific about names from the ontology. Say what is likely to stay empty and
why. If a type duplicates another, say which. Do not invent types that are not in
the document. Do not restate the input back."""

_TEMPLATE_PROMPT = """You are reviewing a knowledge-card template: an ordered set of
sections, each with a brief, a length limit and the ontology fields it may use.

Answer in at most 300 words, as JSON:
{"verdict": "solid" | "workable" | "needs-work",
 "strengths": [up to 3 short strings],
 "risks": [up to 4 short strings, each naming the section it concerns],
 "suggestions": [up to 4 short strings, each a concrete change]}

Judge it on whether each section answers a question a reader actually asks, whether
sections overlap, and whether the briefs are specific enough to prevent padding.
Name sections. Do not restate the input."""


def _summarise_ontology(document: Dict[str, Any]) -> str:
    lines = ["ENTITY TYPES:"]
    for entity_type in document.get("entity_types") or []:
        parent = f" (extends {entity_type['parent']})" if entity_type.get("parent") else ""
        props = ", ".join(p.get("name") for p in entity_type.get("properties") or []) or "none"
        lines.append(
            f"- {entity_type.get('name')}{parent}: {entity_type.get('description') or 'no description'}"
            f" | properties: {props}"
        )
    lines.append("\nRELATIONSHIPS:")
    for relationship in document.get("relationships") or []:
        lines.append(
            f"- {relationship.get('name')}: {relationship.get('from')} -> {relationship.get('to')}"
        )
    return "\n".join(lines)[:12000]


def _summarise_template(document: Dict[str, Any]) -> str:
    lines = [f"TEMPLATE: {document.get('name') or 'untitled'} for {document.get('entity_type') or 'unknown type'}"]
    for index, section in enumerate(document.get("sections") or [], 1):
        lines.append(
            f"{index}. {section.get('name') or section.get('key')} "
            f"(limit {section.get('word_limit') or 'unset'} words)\n"
            f"   brief: {section.get('instructions') or 'NONE'}\n"
            f"   fields: {', '.join(section.get('fields') or []) or 'none'}"
        )
    return "\n".join(lines)[:12000]


def review(
    kind: str,
    document: Dict[str, Any],
    *,
    ontology: Optional[Dict[str, Any]] = None,
    instance_id: Optional[str] = None,
    actor: str = "system",
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Checks always; model commentary when a model is reachable.

    ``commentary`` is None when the model could not be reached, and the response
    says so. Returning a fabricated critique — or worse, an empty one that reads
    as "no concerns" — would be the one failure this endpoint must not have.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if not isinstance(document, dict):
        raise ValueError("document must be an object")

    if kind == KIND_ONTOLOGY:
        findings = check_ontology(document)
        prompt = _ONTOLOGY_PROMPT
        material = _summarise_ontology(document)
    else:
        findings = check_template(document, ontology)
        prompt = _TEMPLATE_PROMPT
        material = _summarise_template(document)

    commentary: Optional[Dict[str, Any]] = None
    model_note: Optional[str] = None

    completion = llm.chat(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": material},
        ],
        model=model,
        temperature=0.2,
        json_mode=True,
        operation="design_review",
        instance_id=instance_id,
        actor=actor,
        max_tokens=1200,
    )
    if completion is None:
        model_note = "No model was reachable, so only the structural checks ran."
    else:
        parsed = llm.parse_json(completion.text)
        if parsed is None:
            model_note = "The model's reply could not be read as JSON; only the structural checks ran."
        else:
            commentary = {
                "verdict": str(parsed.get("verdict") or "workable"),
                "strengths": [str(x) for x in (parsed.get("strengths") or [])][:3],
                "risks": [str(x) for x in (parsed.get("risks") or [])][:4],
                "suggestions": [str(x) for x in (parsed.get("suggestions") or [])][:4],
                "model": completion.model,
                # Labelled so a reader knows which half is mechanical.
                "is_opinion": True,
            }

    errors = [f for f in findings if f["severity"] == "error"]
    return {
        "kind": kind,
        # One field a caller can branch on without reading the lists.
        "status": "blocking" if errors else ("advice" if findings or commentary else "clean"),
        "findings": findings,
        "commentary": commentary,
        "model_note": model_note,
        "counts": {
            severity: len([f for f in findings if f["severity"] == severity])
            for severity in ("error", "warning", "suggestion")
        },
    }


# ----------------------------------------------------------------------
# Guided template drafting
# ----------------------------------------------------------------------
# Creating a card template from scratch asks a curator to invent section names,
# word limits, instructions and field mappings all at once. A model is good at
# that first pass — and bad at being trusted with it. So the draft comes back
# complete with its own reasoning for the curator to read, and is checked by the
# same compliance rules that gate a saved template before it is shown.

_KIND_TEMPLATE_DRAFT = "template_draft"

_DRAFT_PROMPT = """You are designing a knowledge-card template for ONE entity type in a knowledge base.

A card is a curated wiki page about one instance of that type (a specific country,
organisation, project...). Each section is one question a reader actually asks,
backed by fields the ontology extracts. You are proposing the template; a curator
will review, edit and save it.

Return JSON only, exactly in this shape:
{"thinking": "plain-language reasoning, 3-6 sentences",
 "name": "e.g. Donor Intelligence Card",
 "description": "one or two sentences: what this card answers and who reads it",
 "sections": [
   {"key": "lowercase-with-dashes", "name": "Section name",
    "word_limit": 350,
    "instructions": "specific guidance for writing this section",
    "fields": ["ontologyFieldName"],
    "graph_sources": ["entity properties"],
    "curation_note": "what a human must verify",
    "live": false}
 ],
 "eligibility": {"min_documents": 2, "required_any_properties": [],
                 "required_any_relationships": []}}

Rules:
- 2 to 6 sections. Each section must answer a different question; do not overlap.
- instructions: 30 to 120 words of SPECIFIC guidance — what to include, what to
  exclude, what to cite. "Summarise the entity" is too vague; say what a good
  section contains and what would be padding.
- fields: use ONLY names from the PROPERTIES and RELATIONSHIPS listed for the
  type below. Prefer exact field names over prose. Use an empty list when no
  listed field fits that section. Never invent a field name.
- word_limit: a number between 150 and 600.
- key: lowercase letters, digits and dashes; unique across sections.
- curation_note: one sentence about what a human must check before approving.
- live: true only for a factual, low-judgement field shown without re-approval.
- eligibility: optional gate; required_any_properties/relationships must be real
  names from the lists below. Leave lists empty unless the contract is clear.
- thinking: explain in plain language the structure you chose — the questions
  the card answers, why these sections and not others, which fields drive each
  section, and what you deliberately left out. This is shown to the curator as
  your reasoning, so be honest about uncertainty.

Follow the curator's brief above everything except the field-name rule.
Do not restate the input."""

_DRAFT_REVISION = """REVISE the previous draft according to the curator's feedback.
Return the full template JSON (not a diff), and update `thinking` to say what
changed and why.

PREVIOUS DRAFT:
{previous}

CURATOR FEEDBACK:
{feedback}"""

_DRAFT_WORD_MIN = 80
_DRAFT_WORD_MAX = 800
_DRAFT_MAX_SECTIONS = 10
_ELIGIBILITY_KEYS = {
    "required_any_properties",
    "required_any_relationships",
    "required_concepts",
    "min_documents",
}


def _slug_key(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "section"


def _type_definition(ontology: Dict[str, Any], entity_type: str) -> Dict[str, Any]:
    for entity in ontology.get("entity_types") or []:
        if entity.get("name") == entity_type:
            return entity
    raise ValueError(f"Entity type {entity_type!r} is not in this ontology")


def _allowed_fields(ontology: Dict[str, Any], entity_type: str) -> Dict[str, set]:
    """Names a section may put in ``fields`` for this type, split by kind.

    Compliance accepts the type's own properties plus any declared relationship;
    a draft that names anything else is filtered out before the compliance check
    so the model cannot smuggle an invented field into a template.
    """
    definition = _type_definition(ontology, entity_type)
    properties = {p.get("name") for p in definition.get("properties") or [] if p.get("name")}
    relationships = {
        r.get("name")
        for r in ontology.get("relationships") or []
        if r.get("name") and (r.get("from") == entity_type or r.get("to") == entity_type)
    }
    return {"properties": properties, "relationships": relationships}


def _type_dossier(ontology: Dict[str, Any], entity_type: str) -> str:
    definition = _type_definition(ontology, entity_type)
    lines = [f"ENTITY TYPE: {entity_type} — {definition.get('label') or entity_type}"]
    if definition.get("description"):
        lines.append(f"DESCRIPTION: {definition['description']}")

    parents: List[str] = []
    by_name = {t.get("name"): t for t in ontology.get("entity_types") or []}
    current = definition.get("parent")
    guard = 0
    while current and current in by_name and guard < 10:
        parents.append(current)
        current = by_name[current].get("parent")
        guard += 1
    if parents:
        lines.append("INHERITS FROM: " + " -> ".join(parents))

    lines.append("\nPROPERTIES (exact names usable in fields):")
    for prop in definition.get("properties") or []:
        desc = (prop.get("description") or "").strip()
        lines.append(
            f"- {prop.get('name')} ({prop.get('datatype') or 'string'}, "
            f"label {prop.get('label') or prop.get('name')})"
            + (f": {desc}" if desc else "")
        )
    if not definition.get("properties"):
        lines.append("- none declared")

    lines.append("\nRELATIONSHIPS:")
    for rel in definition.get("relationships") or []:
        if rel.get("inherited"):
            continue
        desc = (rel.get("description") or "").strip()
        lines.append(
            f"- {rel.get('name')} -> {rel.get('target') or 'unknown'}"
            + (f": {desc}" if desc else "")
        )
    incoming = [
        r
        for r in ontology.get("relationships") or []
        if r.get("to") == entity_type and r.get("from") != entity_type
    ]
    for rel in incoming:
        lines.append(f"- (incoming) {rel.get('name')} <- {rel.get('from')}")
    if not definition.get("relationships") and not incoming:
        lines.append("- none declared")

    globals_ = [p.get("name") for p in ontology.get("global_properties") or [] if p.get("name")]
    if globals_:
        lines.append("\nGLOBAL PROPERTIES (available on every type): " + ", ".join(globals_))

    schemes = ontology.get("concept_schemes") or []
    if schemes:
        lines.append("\nCONCEPT SCHEMES:")
        for scheme in schemes:
            concepts = [c.get("label") or c.get("name") for c in scheme.get("concepts") or []]
            lines.append(
                f"- {scheme.get('name')}: " + ", ".join(str(c) for c in concepts[:24])
            )

    other_types = sorted(
        t.get("name") for t in ontology.get("entity_types") or [] if t.get("name") != entity_type
    )
    if other_types:
        lines.append("\nOTHER DECLARED TYPES: " + ", ".join(other_types[:60]))
    return "\n".join(lines)[:12000]


def _normalise_draft(
    parsed: Dict[str, Any], ontology: Dict[str, Any], entity_type: str
) -> tuple[Optional[Dict[str, Any]], List[str]]:
    """Turn a model reply into a compliant-shaped template, noting what changed."""
    notes: List[str] = []
    allowed = _allowed_fields(ontology, entity_type)
    allowed_all = allowed["properties"] | allowed["relationships"]

    definition = _type_definition(ontology, entity_type)
    raw_sections = parsed.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        return None, ["The model returned no sections."]

    sections: List[Dict[str, Any]] = []
    seen_keys: set = set()
    dropped_fields: set = set()
    for index, raw in enumerate(raw_sections[:_DRAFT_MAX_SECTIONS]):
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            key_hint = str(raw.get("key") or "").strip()
            name = key_hint.replace("-", " ").title() if key_hint else f"Section {index + 1}"
        key = _slug_key(str(raw.get("key") or "") or name)
        base_key = key
        suffix = 2
        while key in seen_keys:
            key = f"{base_key}-{suffix}"
            suffix += 1
        seen_keys.add(key)

        try:
            limit = int(raw.get("word_limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            limit = 400
        clamped = max(_DRAFT_WORD_MIN, min(_DRAFT_WORD_MAX, limit))
        if clamped != limit:
            notes.append(f"Section “{name}”: word limit {limit} adjusted to {clamped}.")
        limit = clamped

        fields_in = raw.get("fields") or []
        fields: List[str] = []
        if isinstance(fields_in, list):
            for field in fields_in:
                name_field = field.get("name") if isinstance(field, dict) else field
                name_field = str(name_field or "").strip()
                if not name_field:
                    continue
                if name_field in allowed_all:
                    if name_field not in fields:
                        fields.append(name_field)
                else:
                    dropped_fields.add(name_field)

        sources_in = raw.get("graph_sources") or []
        if isinstance(sources_in, str):
            sources_in = [sources_in]
        graph_sources = [str(s).strip() for s in sources_in if str(s).strip()][:6]

        sections.append(
            {
                "key": key,
                "name": name[:120],
                "word_limit": limit,
                "instructions": str(raw.get("instructions") or "").strip()[:1500],
                "fields": fields,
                "graph_sources": graph_sources,
                "curation_note": str(raw.get("curation_note") or "").strip()[:400],
                "live": bool(raw.get("live")),
            }
        )

    if len(raw_sections) > _DRAFT_MAX_SECTIONS:
        notes.append(
            f"Kept the first {_DRAFT_MAX_SECTIONS} of {len(raw_sections)} sections."
        )
    if dropped_fields:
        notes.append(
            "Removed field(s) the ontology does not declare on this type: "
            + ", ".join(sorted(dropped_fields)[:8])
            + ("…" if len(dropped_fields) > 8 else "")
        )
    if not sections:
        return None, notes + ["No usable sections in the model reply."]

    eligibility_in = parsed.get("eligibility") if isinstance(parsed.get("eligibility"), dict) else {}
    eligibility: Dict[str, Any] = {}
    dropped_eligibility: List[str] = []
    for key in ("required_any_properties", "required_any_relationships"):
        raw_values = eligibility_in.get(key) or []
        if isinstance(raw_values, str):
            raw_values = [raw_values]
        valid_pool = allowed["properties"] if key == "required_any_properties" else allowed["relationships"]
        kept = []
        for value in raw_values:
            text = str(value or "").strip()
            if not text:
                continue
            if text in valid_pool and text not in kept:
                kept.append(text)
            else:
                dropped_eligibility.append(text)
        if kept:
            eligibility[key] = kept
    concepts = eligibility_in.get("required_concepts")
    if isinstance(concepts, list) and concepts:
        eligibility["required_concepts"] = [str(c) for c in concepts if str(c).strip()]
    min_documents = eligibility_in.get("min_documents")
    if min_documents is not None:
        try:
            eligibility["min_documents"] = max(0, int(min_documents))
        except (TypeError, ValueError):
            pass
    if dropped_eligibility:
        notes.append(
            "Removed eligibility name(s) the ontology does not declare: "
            + ", ".join(sorted(set(dropped_eligibility))[:6])
        )

    name = str(parsed.get("name") or "").strip()[:160]
    if not name:
        name = f"{definition.get('label') or entity_type} Card"
    draft = {
        "entity_type": entity_type,
        "name": name,
        "description": str(parsed.get("description") or "").strip()[:1000],
        "sections": sections,
        "eligibility": eligibility,
    }
    return draft, notes


def draft_template(
    entity_type: str,
    ontology: Dict[str, Any],
    *,
    brief: Optional[str] = None,
    corpus_context: Optional[str] = None,
    existing_templates: Optional[Sequence[Dict[str, Any]]] = None,
    previous: Optional[Dict[str, Any]] = None,
    feedback: Optional[str] = None,
    model: Optional[str] = None,
    instance_id: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Propose a card template for one entity type, with its reasoning.

    The model is asked to explain *why* the draft has this shape; that reasoning
    is returned alongside it and labelled as opinion. The draft is then
    normalised (unique keys, field names checked against the ontology, word
    limits clamped) and run through the same compliance rules that gate a saved
    template, so the curator sees real errors before deciding anything.
    """
    from app.services.kb import compliance

    if not isinstance(ontology, dict):
        raise ValueError("ontology must be an object")
    _type_definition(ontology, entity_type)  # raises ValueError for an unknown type

    material_lines = [_type_dossier(ontology, entity_type)]
    seed = (brief or "").strip()
    material_lines.insert(
        0,
        "CURATOR BRIEF:\n"
        + (seed[:2000] if seed else "(none given — propose the card a reader of this knowledge base would expect)"),
    )
    if existing_templates:
        lines = ["\nEXISTING TEMPLATES (avoid duplicating their section names):"]
        for template in existing_templates[:12]:
            names = ", ".join(
                str(s.get("name") or s.get("key") or "") for s in template.get("sections") or []
            )
            lines.append(
                f"- {template.get('name')} ({template.get('entity_type')}): {names[:300]}"
            )
        material_lines.append("\n".join(lines))
    if corpus_context:
        material_lines.append("\nCORPUS CONTEXT:\n" + str(corpus_context)[:2000])
    if previous and feedback:
        material_lines.append(
            _DRAFT_REVISION.format(
                previous=json.dumps(previous, ensure_ascii=False)[:6000],
                feedback=str(feedback)[:2000],
            )
        )

    completion = llm.chat(
        [
            {"role": "system", "content": _DRAFT_PROMPT},
            {"role": "user", "content": "\n\n".join(material_lines)},
        ],
        model=model,
        temperature=0.35,
        json_mode=True,
        operation=_KIND_TEMPLATE_DRAFT,
        instance_id=instance_id,
        actor=actor,
        max_tokens=2200,
    )

    result: Dict[str, Any] = {
        "entity_type": entity_type,
        "draft": None,
        "thinking": "",
        "compliance": None,
        "notes": [],
        "model": None,
        "model_note": None,
        "status": "model_unavailable",
    }
    if completion is None:
        result["model_note"] = (
            "No model was reachable, so no template was drafted. Nothing was created."
        )
        return result

    parsed = llm.parse_json(completion.text)
    if parsed is None:
        result["model"] = completion.model
        result["model_note"] = (
            "The model's reply could not be read as JSON, so no template was drafted."
        )
        result["status"] = "unreadable_reply"
        return result

    draft, notes = _normalise_draft(parsed, ontology, entity_type)
    result["model"] = completion.model
    result["notes"] = notes
    result["thinking"] = str(parsed.get("thinking") or "").strip()[:3000]
    if draft is None:
        result["model_note"] = "The model's reply held no usable template sections."
        result["status"] = "unusable_draft"
        return result

    report = compliance.check_template(
        {
            "entity_type": draft["entity_type"],
            "name": draft["name"],
            "sections": draft["sections"],
        },
        ontology,
    )
    result["draft"] = draft
    result["compliance"] = report
    result["status"] = "ready" if report.get("valid") else "needs_editing"
    return result
