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

import logging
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
extract facts from a humanitarian document corpus. You are not rewriting it; you
are giving a colleague a short, specific critique they can act on.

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
