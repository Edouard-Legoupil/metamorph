"""Deterministic (and optionally LLM-assisted) extraction for the KB pipeline.

Why this module exists
----------------------
The Knowledge Base Builder's graph is populated from
``kb_registry_documents.crawl_metadata["triples"]`` (see
``service.index_document``). Discovery never produced that key, so a crawled,
validated and ingested document indexed to zero entities: the graph only ever
filled from the demo seed. This module is the missing step between "we have the
text" and "we have facts".

Design constraints
------------------
* **Rules first.** Extraction must work with no model server. A deployment with
  no GPU still has to produce a usable graph, so the deterministic passes below
  are the default (``KB_EXTRACTION_MODE=rules``).
* **Ontology-bound.** Only entity types, properties and relationships declared
  by the instance's ontology may become facts. Anything else is reported as an
  *unmapped signal* so the existing refinement loop can propose an ontology
  change — never silently invented into the graph.
* **One output contract**, consumed by ``index_document``::

      {"method", "triples", "properties", "entities", "unmapped",
       "degraded", "ontology_version", "stats"}

* **LLM is an enhancement, not a dependency.** ``auto``/``llm`` modes call the
  same OpenAI-compatible endpoint the narrative generator uses, validate the
  response against the ontology, and degrade to the rules result on any failure.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.services.kb.prompts import MULTILINGUAL_RULE, language_supported

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = int(os.getenv("KB_EXTRACTION_MAX_CHARS", "400000"))
MAX_TABLE_ROWS = 200
MAX_RELATION_MATCHES = 400
MAX_PROPERTY_VALUE = 500

# Words that can never start/end a captured entity name; they are how prose
# bleeds into a naive pattern.
_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "it", "they", "we",
    "he", "she", "his", "her", "their", "our", "its", "there", "here",
    "and", "or", "but", "if", "when", "while", "because", "which", "who",
    "in", "on", "at", "by", "for", "from", "to", "of", "with", "as", "is",
    "are", "was", "were", "be", "been", "being", "has", "have", "had",
}


# ----------------------------------------------------------------------
# Normalisation helpers
# ----------------------------------------------------------------------
def _norm_key(value: str) -> str:
    """Lowercase alphanumerics only: 'Population Figure' → 'populationfigure'."""
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _words(value: str) -> str:
    """Readable lowercase words: 'camelCase' → 'camel case', '_' → space."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value or "")
    return re.sub(r"[^a-z0-9]+", " ", spaced.lower()).strip()


def _clean_value(value: str) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    text = text.strip("`*_ ")
    return text[:MAX_PROPERTY_VALUE]


def _datatype_for(value: str, declared: Optional[str]) -> str:
    """Prefer the ontology's declared datatype; infer only for literals."""
    if declared and declared.lower() not in {"string", "literal"}:
        return declared.lower()
    text = (value or "").strip()
    if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", text):
        return "integer"
    if re.fullmatch(r"-?\d+", text):
        return "integer"
    if re.fullmatch(r"-?\d+\.\d+", text):
        return "decimal"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return "date"
    if text.lower() in {"true", "false"}:
        return "boolean"
    return "string"


def _plausible_name(value: str) -> bool:
    text = (value or "").strip(" \t\"'`*_.,;:()[]")
    if len(text) < 2 or len(text) > 120:
        return False
    if text.lower() in _STOPWORDS:
        return False
    if text.lower().startswith(("http://", "https://", "www.")):
        return False
    # A name must contain a letter, and must not be a bare number.
    if not re.search(r"[A-Za-z\u00C0-\u024F]", text):
        return False
    # A noun phrase, not a clause that happens to be short enough to pass above.
    if _clause_like(text):
        return False
    # A quantity is a value, not a node.
    if _is_quantity(text):
        return False
    return True


_MAX_NAME_WORDS = 6

# --- what a name may not be ---------------------------------------------
#
# `_trim_name` shortens an operand, but it cannot tell a noun phrase from a
# clause: "Pre-eclampsia is a hypertensive disorder that" trims to itself. The
# regex bounds the operand to 60 characters, which a clause still fits inside,
# so the last line of defence is here.
#
# Observed in a real corpus, all typed as the ontology root and all unusable as
# graph nodes: "Each such special operation directly", "In Asia",
# "Pre-eclampsia is a hypertensive disorder that", "Russians' ability",
# "UNHCR workforce management and how it". Each became a node, then a merge
# proposal, then a question for a curator.
#
# The guards below are chosen for precision over recall: they must not reject a
# real name ("Cash for Work", "Ministry of Health", "Doctors Without Borders",
# "Title Vision 2030"), so they only fire on shapes a name never has.
_CLAUSE_TAIL = {
    # conjunctions, relatives, prepositions, auxiliaries and pronouns cannot end
    # a noun phrase, so a phrase ending with one was cut mid-sentence.
    "and", "or", "but", "that", "which", "who", "whom", "whose", "where",
    "when", "while", "because", "although", "though", "if", "than", "then",
    "of", "in", "on", "at", "to", "for", "with", "by", "from", "as",
    "is", "are", "was", "were", "be", "been", "being", "has", "have",
    "had", "will", "would", "can", "could", "should", "may", "might",
    "must", "do", "does", "did", "it", "its", "they", "them", "their",
    "he", "she", "his", "her", "we", "our", "you", "your", "there",
    "here", "how", "why", "what", "not", "also",
}
# A finite verb inside a phrase means the phrase runs on into a clause
# ("Addis Ababa is only 2 percent", "World Bank funding will help cover").
# Nouns do not appear inside noun phrases, so this is high precision — the only
# real names it would reject are slogans of the form "Water is Life".
_FINITE_VERBS = {
    "is", "are", "was", "were", "has", "have", "had", "will", "would",
    "can", "could", "should", "may", "might", "must", "shall",
}
# A relative or subordinating marker anywhere inside a phrase means the phrase
# runs on into a clause. No proper name contains one.
_CLAUSE_MARKERS = {
    "that", "which", "who", "whom", "whose", "where", "when", "while",
    "because", "although", "though",
}
# A name starts with a noun, not with a function word. "In Asia" is a
# prepositional phrase; "Cash for Work" starts with its head noun and is kept.
_LEADING_NON_NOUN = {
    "in", "on", "at", "by", "for", "from", "to", "of", "with", "as",
    "and", "or", "but", "if", "each", "every", "some", "many", "most",
    "all", "both", "other", "another", "such", "this", "these", "those",
    "there", "here",
}


# Words that carry no noun of their own: a phrase made only of these and digits
# is a quantity, not an entity. "99 million" and "84 million" were both nodes in
# a real corpus, and the merge queue proposed merging one into the other.
_QUANTITY_WORDS = {
    "million", "billion", "thousand", "hundred", "trillion", "bn", "mn", "k",
    "percent", "per", "cent", "percent",
}


def _is_quantity(text: str) -> bool:
    """Whether a name is a bare measurement rather than a thing.

    Deliberately narrow: it rejects "99 million" and "100.ODA", where every
    token is a digit run or a scale word, and leaves "109 States" and "2024
    Global Report" alone. Those are wrong in a different way — a quantity phrase
    and a dated title — and a heuristic that guesses at them would start
    rejecting real names, which is the failure mode this guard exists to avoid.
    """
    tokens = [token for token in re.split(r"\s+", text.strip()) if token]
    if not tokens:
        return True
    for token in tokens:
        stripped = token.strip(".,;:%()[]")
        if any(char.isdigit() for char in stripped):
            continue
        if stripped.lower() in _QUANTITY_WORDS:
            continue
        return False
    return True


def _clause_like(text: str) -> bool:
    """Whether a candidate name is a sentence fragment rather than a name."""
    tokens = [token for token in re.split(r"\s+", text.strip()) if token]
    if not tokens:
        return True
    if tokens[0].strip(".,;:").lower() in _LEADING_NON_NOUN:
        return True
    if len(tokens) > 1:
        if tokens[-1].strip(".,;:").lower() in _CLAUSE_TAIL:
            return True
        if any(token.strip(".,;:").lower() in _CLAUSE_MARKERS for token in tokens[1:]):
            return True
        if any(token.strip(".,;:").lower() in _FINITE_VERBS for token in tokens[1:]):
            return True
        # A bare possessive ("Russians'") opens a clause about what they have;
        # a possessive is never the end of a name.
        if any(token.endswith(("'", "’")) for token in tokens):
            return True
    last = tokens[-1].strip(".,;:")
    # A lowercase -ly adverb ends a manner clause, not a name ("…directly").
    # Capitalised words are exempt: Italy and Sicily are real places.
    if last.islower() and len(last) > 4 and last.endswith("ly"):
        return True
    return False


def _trim_name(value: str) -> str:
    """Reduce a captured phrase to something usable as a node name.

    Prose supplies operands with trailing clauses ("Kakuma, which hosts 285,000
    refugees"), leading articles, and stray punctuation. A node name is an
    identifier a curator will search for and read, so it is cut to a short noun
    phrase rather than kept verbatim.
    """
    text = (value or "").strip(" \t\"'`*_.,;:()[]")
    # Drop a trailing subordinate clause: "Kenya, which hosts…" → "Kenya"
    text = re.split(r"\s*[;,]\s*(?:which|where|who|that|and|but)\s", text, maxsplit=1)[0]
    # Drop a trailing prepositional phrase: "… in 2024", "… at scale".
    text = re.split(
        r"\s+(?:in|on|at|during|since|from|for|with|by)\s+",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    text = re.sub(r"^(?:the|a|an)\s+", "", text.strip(), flags=re.I)
    words = text.split()
    if len(words) > _MAX_NAME_WORDS:
        text = " ".join(words[:_MAX_NAME_WORDS])
    return text.strip(" \t\"'`*_.,;:()[]")


def _dedupe_by_name(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


# ----------------------------------------------------------------------
# Ontology index
# ----------------------------------------------------------------------
@dataclass
class OntologyIndex:
    types: Dict[str, Dict[str, Any]]                 # canonical name → type doc
    type_by_key: Dict[str, str]                       # normalised label/name → canonical
    props_by_type: Dict[str, Dict[str, Dict[str, Any]]]  # type → prop name → prop
    props_by_key: Dict[str, List[Tuple[str, str]]]    # normalised prop label/name → [(type, prop)]
    relations: List[Dict[str, Any]]                   # relation docs + compiled pattern
    ancestors: Dict[str, List[str]] = field(default_factory=dict)  # subclass → superclasses

    @classmethod
    def build(cls, document: Dict[str, Any]) -> "OntologyIndex":
        types: Dict[str, Dict[str, Any]] = {}
        type_by_key: Dict[str, str] = {}
        props_by_type: Dict[str, Dict[str, Dict[str, Any]]] = {}
        props_by_key: Dict[str, List[Tuple[str, str]]] = {}

        for entity_type in document.get("entity_types") or []:
            name = entity_type.get("name")
            if not name:
                continue
            types[name] = entity_type
            type_by_key[_norm_key(name)] = name
            if entity_type.get("label"):
                type_by_key[_norm_key(entity_type["label"])] = name

            per_type: Dict[str, Dict[str, Any]] = {}
            for prop in entity_type.get("properties") or []:
                prop_name = prop.get("name")
                if not prop_name:
                    continue
                per_type[prop_name] = prop
                for alias in (prop_name, prop.get("label") or ""):
                    key = _norm_key(alias)
                    if key:
                        props_by_key.setdefault(key, []).append((name, prop_name))
            props_by_type[name] = per_type

        # Global properties belong to every type; index them for lookup but do
        # not attach them to each type (that would explode the document).
        for prop in document.get("global_properties") or []:
            prop_name = prop.get("name")
            if not prop_name:
                continue
            for alias in (prop_name, prop.get("label") or ""):
                key = _norm_key(alias)
                if key:
                    props_by_key.setdefault(key, []).append(("", prop_name))

        relations: List[Dict[str, Any]] = []
        for relation in document.get("relationships") or []:
            rel = dict(relation)
            rel["_patterns"] = _relation_patterns(rel)
            if rel["_patterns"]:
                relations.append(rel)

        # Subclass → ordered superclasses. The authored ontology declares a
        # property once on the abstract parent (``populationFigure`` on
        # :GeographicEntity) and intends every subclass to use it; without this
        # chain, a Country table column would be reported unmapped forever.
        ancestors: Dict[str, List[str]] = {}
        for name, doc in types.items():
            chain: List[str] = []
            parent = doc.get("parent")
            guard = 0
            while parent and parent in types and parent not in chain and guard < 20:
                chain.append(parent)
                parent = types[parent].get("parent")
                guard += 1
            ancestors[name] = chain

        return cls(
            types=types,
            type_by_key=type_by_key,
            props_by_type=props_by_type,
            props_by_key=props_by_key,
            relations=relations,
            ancestors=ancestors,
        )

    def type_name(self, value: str) -> Optional[str]:
        return self.type_by_key.get(_norm_key(value))

    def property_for(self, key: str, entity_type: Optional[str]) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Resolve a column/key to (property_name, prop_doc) for a type."""
        candidates = self.props_by_key.get(_norm_key(key)) or []
        if not candidates:
            return None
        if entity_type:
            for candidate_type, prop_name in candidates:
                if candidate_type == entity_type:
                    return prop_name, self.props_by_type.get(entity_type, {}).get(prop_name, {})
            # Inherited: a property declared on a superclass is valid on the
            # subclass (rdfs:subClassOf semantics). Report it under the child so
            # the fact lands on the entity the document actually describes.
            for ancestor in self.ancestors.get(entity_type, []):
                for candidate_type, prop_name in candidates:
                    if candidate_type == ancestor:
                        return prop_name, self.props_by_type.get(ancestor, {}).get(prop_name, {})
            # A property that belongs to an unrelated type must not be attached
            # just because it is the only declaration in the ontology.
            globals_only = [p for t, p in candidates if t == ""]
            if len(globals_only) == 1:
                return globals_only[0], {}
            return None
        # Untyped section: resolve only when exactly one type declares it.
        unique = {(t, p) for t, p in candidates if p}
        if len(unique) == 1:
            candidate_type, prop_name = next(iter(unique))
            return prop_name, self.props_by_type.get(candidate_type, {}).get(prop_name, {})
        return None


def _relation_patterns(relation: Dict[str, Any]) -> List[re.Pattern]:
    """Compile the verb forms a relationship is written as in prose.

    Both the label ("displaced from") and the identifier ("displacedFrom" →
    "displaced from") are accepted. A label containing " by " also yields the
    active-voice form with the operands swapped is *not* generated: guessing
    direction is worse than missing a fact.
    """
    phrases = set()
    for raw in (relation.get("label"), relation.get("name")):
        if not raw:
            continue
        phrase = _words(raw)
        if phrase:
            phrases.add(phrase)
    patterns = []
    for phrase in sorted(phrases, key=len, reverse=True):
        if len(phrase) < 3:
            continue
        # Subject … verb … Object, on one sentence, both operands capitalised.
        # Both operands are bounded to a short noun phrase (at most six words).
        # An unbounded capture turns "the EU funds the Kakuma WASH project,
        # implemented by a Kenyan NGO partner" into an entity whose name is the
        # whole clause, which is unusable as a graph node.
        pattern = re.compile(
            r"(?P<subject>(?:The\s+)?[A-Z0-9][\w'’&.\- ]{0,60}?)\s+"
            + re.escape(phrase)
            + r"\s+(?P<object>(?:the\s+|a\s+|an\s+)?[A-Z0-9][\w'’&.\- ]{0,60}?)"
            r"(?=\s*(?:[,.;:]|\s+(?:and|but|which|that|while|to|for|in|on|at|by|with|from)\s|$))",
            re.UNICODE,
        )
        patterns.append(pattern)
    return patterns


# ----------------------------------------------------------------------
# Result
# ----------------------------------------------------------------------
@dataclass
class ExtractionResult:
    triples: List[Dict[str, Any]] = field(default_factory=list)
    properties: List[Dict[str, Any]] = field(default_factory=list)
    entities: List[Dict[str, Any]] = field(default_factory=list)
    unmapped: List[Dict[str, Any]] = field(default_factory=list)
    method: str = "rules"
    degraded: Optional[str] = None
    ontology_version: int = 0
    # The language the text appears to be in, and whether that is one the
    # deployment expects to ingest. ``unknown`` is treated as supported.
    language: str = "unknown"
    language_supported: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {
            "method": self.method,
            "triples": self.triples,
            "properties": self.properties,
            "entities": self.entities,
            "unmapped": self.unmapped,
            "degraded": self.degraded,
            "ontology_version": self.ontology_version,
            "language": self.language,
            "language_supported": self.language_supported,
            "stats": {
                "triples": len(self.triples),
                "properties": len(self.properties),
                "entities": len(self.entities),
                "unmapped": len(self.unmapped),
            },
        }

    def is_empty(self) -> bool:
        return not (self.triples or self.properties or self.entities)


# ----------------------------------------------------------------------
# Deterministic passes
# ----------------------------------------------------------------------
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")
_KEY_VALUE = re.compile(r"^\s*(?:[-*+]\s+)?\*{0,2}([A-Z][\w /&()'’.-]{1,60})\*{0,2}\s*:\s*(.+?)\s*$")
_DEFINITION = re.compile(
    r"^\s*(?:[-*+]\s+)?(?P<subject>[A-Z][^.:;\n]{1,80}?)\s+"
    r"(?:is|are)\s+(?:an?|the)\s+(?P<type>[A-Za-z][A-Za-z /-]{1,50}?)(?:\s|,|\.|;|$)",
    re.UNICODE,
)
# The same definition form in the two languages the corpora actually use, so a
# French or Spanish sentence types its subject rather than falling through every
# deterministic pass. The type noun is still resolved through the ontology: the
# syntax is translated, the vocabulary is not (see prompts.py).
_DEFINITION_FR = re.compile(
    r"^\s*(?:[-*+]\s+)?(?P<subject>[A-Z\u00c0-\u00d6\u00d8-\u00de][^.:;\n]{1,80}?)\s+"
    r"(?:est|sont)\s+(?:un|une|des)\s+"
    r"(?P<type>[A-Za-z\u00c0-\u00ff][A-Za-z\u00c0-\u00ff /-]{1,50}?)(?:\s|,|\.|;|$)",
    re.UNICODE,
)
_DEFINITION_ES = re.compile(
    r"^\s*(?:[-*+]\s+)?(?P<subject>[A-Z\u00c0-\u00d6\u00d8-\u00de][^.:;\n]{1,80}?)\s+"
    r"(?:es|son)\s+(?:un|una|unos|unas)\s+"
    r"(?P<type>[A-Za-z\u00c0-\u00ff][A-Za-z\u00c0-\u00ff /-]{1,50}?)(?:\s|,|\.|;|$)",
    re.UNICODE,
)

# Function words, chosen to be frequent and unambiguous enough for a hint. A
# wrong hint only affects a metadata flag; it never changes the facts extracted.
_STOPWORDS = {
    "en": ("the", "and", "of", "to", "in", "is", "are", "was", "with", "for"),
    "fr": ("le", "la", "les", "des", "est", "sont", "pour", "dans", "une", "du", "et"),
    "es": ("el", "los", "las", "es", "son", "para", "en", "una", "del", "y", "por"),
}
_WORD_RE = re.compile(r"[A-Za-z\u00c0-\u00ff']+")


def detect_language(text: str) -> str:
    """A cheap language hint from function-word frequency: ``en``/``fr``/``es``.

    Not a classifier and not used to decide extraction behaviour — only to tell an
    operator that a document is outside ``KB_EXTRACTION_LANGUAGES``, a condition
    that would otherwise look like a document with no facts in it.
    """
    words = [w.lower() for w in _WORD_RE.findall(text or "")[:8000]]
    if not words:
        return "unknown"
    counts = {
        code: sum(1 for word in words if word in set(stopwords))
        for code, stopwords in _STOPWORDS.items()
    }
    best = max(counts, key=lambda code: counts[code])
    return best if counts[best] >= 3 else "unknown"
_TYPED_HEADING = [
    # "## Country: Kenya" / "## Country — Kenya"
    re.compile(r"^(?P<type>[A-Za-z][A-Za-z /-]{1,50}?)\s*[:—–-]\s*(?P<name>.+)$"),
    # "## Kenya (Country)"
    re.compile(r"^(?P<name>[^()]{2,80}?)\s*\((?P<type>[A-Za-z][A-Za-z /-]{1,50})\)\s*$"),
]


def _split_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _heading_context(
    text: str, index: OntologyIndex
) -> Tuple[Optional[str], Optional[str]]:
    """Return (entity_type, entity_name) for a heading, when it declares one."""
    for pattern in _TYPED_HEADING:
        match = pattern.match(text)
        if not match:
            continue
        type_name = index.type_name(match.group("type").strip())
        if type_name:
            name = _trim_name(match.group("name"))
            return type_name, name if _plausible_name(name) else None
    # A bare heading that names a type sets the section type ("## Donors").
    type_name = index.type_name(text)
    if type_name:
        return type_name, None
    return None, None


def _dedupe(items: Iterable[Dict[str, Any]], key_fields: Sequence[str]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        key = tuple(str(item.get(f, "")).strip().lower() for f in key_fields)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _extract_table_block(
    lines: Sequence[str],
    start: int,
    index: OntologyIndex,
    result: ExtractionResult,
    section_type: Optional[str],
    section_entity: Optional[str],
    document_title: str,
) -> int:
    """Parse one markdown table starting at ``start``; return the next index."""
    header = _split_row(lines[start])
    next_index = start + 2
    if not header:
        return next_index

    entity_type = section_type
    name_column = None
    for position, cell in enumerate(header):
        if _norm_key(cell) in {"name", "entity", "title", "label"}:
            name_column = position
            break
    # A header cell may itself name the entity type ("Country | Population").
    if entity_type is None:
        for cell in header:
            candidate = index.type_name(cell)
            if candidate:
                entity_type = candidate
                break

    column_props: Dict[int, Tuple[str, Dict[str, Any]]] = {}
    unknown_columns: List[str] = []
    for position, cell in enumerate(header):
        if position == name_column or not cell:
            continue
        resolved = index.property_for(cell, entity_type)
        if resolved:
            column_props[position] = resolved
        else:
            unknown_columns.append(cell)

    for column in unknown_columns:
        result.unmapped.append(
            {"kind": "property", "label": column, "examples": [document_title]}
        )

    # A table with no resolvable property is skipped rather than guessed at.
    if not column_props:
        return next_index

    row_index = 0
    i = next_index
    while i < len(lines) and "|" in lines[i] and not _TABLE_SEPARATOR.match(lines[i]):
        cells = _split_row(lines[i])
        row_index += 1
        if row_index > MAX_TABLE_ROWS:
            break
        i += 1
        if not cells:
            continue

        entity_name = section_entity
        if name_column is not None and name_column < len(cells):
            candidate = _trim_name(cells[name_column])
            if _plausible_name(candidate):
                entity_name = candidate
        if entity_name is None or entity_type is None:
            continue

        result.entities.append(
            {"name": entity_name, "entity_type": entity_type, "confidence": 0.7}
        )
        for position, (prop_name, prop_doc) in column_props.items():
            if position >= len(cells):
                continue
            value = _clean_value(cells[position])
            if not value:
                continue
            result.properties.append(
                {
                    "entity": entity_name,
                    "entity_type": entity_type,
                    "property": prop_name,
                    "value": value,
                    "datatype": _datatype_for(value, (prop_doc or {}).get("datatype")),
                    "fact_date": None,
                    "confidence": 0.75,
                }
            )
    return i


def _extract_lines(
    text: str, index: OntologyIndex, document_title: str, ontology_version: int
) -> ExtractionResult:
    result = ExtractionResult(ontology_version=ontology_version)
    lines = (text or "")[:MAX_TEXT_CHARS].splitlines()

    current_type: Optional[str] = None
    current_entity: Optional[str] = None
    paragraph: List[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if not paragraph:
            return
        blob = " ".join(paragraph)
        paragraph = []
        for relation in index.relations:
            for pattern in relation.get("_patterns") or []:
                for match in pattern.finditer(blob):
                    subject = _trim_name(match.group("subject"))
                    obj = _trim_name(match.group("object"))
                    if not (_plausible_name(subject) and _plausible_name(obj)):
                        continue
                    # Drop leading article/filler that survived trimming.
                    subject = re.sub(r"^(?:the|a|an)\s+", "", subject, flags=re.I)
                    obj = re.sub(r"^(?:the|a|an)\s+", "", obj, flags=re.I)
                    if not (_plausible_name(subject) and _plausible_name(obj)):
                        continue
                    from_type = relation.get("from") or current_type
                    to_type = relation.get("to")
                    if not from_type or not to_type:
                        continue
                    if from_type not in index.types or to_type not in index.types:
                        continue
                    result.triples.append(
                        {
                            "subject": subject,
                            "subject_type": from_type,
                            "predicate": relation.get("name"),
                            "object": obj,
                            "object_type": to_type,
                            "confidence": 0.55,
                        }
                    )
                    if len(result.triples) >= MAX_RELATION_MATCHES:
                        return

    i = 0
    while i < len(lines):
        raw = lines[i]
        match = _HEADING.match(raw)
        if match:
            flush_paragraph()
            heading_type, heading_entity = _heading_context(match.group(2), index)
            if heading_type:
                current_type = heading_type
                current_entity = heading_entity
                if heading_entity:
                    result.entities.append(
                        {"name": heading_entity, "entity_type": heading_type, "confidence": 0.8}
                    )
            else:
                # A heading that names no ontology type does not erase the
                # section type: sub-sections of "## Country" stay typed.
                current_entity = None
            i += 1
            continue

        stripped = raw.strip()
        if not stripped:
            flush_paragraph()
            i += 1
            continue

        # Tables are a block, and are parsed with the current section context.
        if "|" in raw and i + 1 < len(lines) and _TABLE_SEPARATOR.match(lines[i + 1]):
            flush_paragraph()
            i = _extract_table_block(
                lines, i, index, result, current_type, current_entity,
                document_title or "document",
            )
            continue

        key_value = _KEY_VALUE.match(raw)
        if key_value and current_type:
            key, value = key_value.group(1).strip(), _clean_value(key_value.group(2))
            resolved = index.property_for(key, current_type)
            if resolved and value:
                prop_name, prop_doc = resolved
                entity_name = current_entity or document_title
                result.entities.append(
                    {"name": entity_name, "entity_type": current_type, "confidence": 0.7}
                )
                result.properties.append(
                    {
                        "entity": entity_name,
                        "entity_type": current_type,
                        "property": prop_name,
                        "value": value,
                        "datatype": _datatype_for(value, (prop_doc or {}).get("datatype")),
                        "fact_date": None,
                        "confidence": 0.7,
                    }
                )
            elif value:
                result.unmapped.append(
                    {"kind": "property", "label": key, "examples": [document_title]}
                )
            i += 1
            continue

        # "Kenya is a country." — typing only; the graph node is the value.
        # The definition form is language-dependent: French uses « est un/une »
        # and Spanish « es un/una ». The type noun is still resolved through the
        # ontology, so a language whose type words are absent from it simply
        # matches nothing — a documented limitation, not a silent failure.
        definition = None
        for pattern in (_DEFINITION, _DEFINITION_FR, _DEFINITION_ES):
            definition = pattern.match(stripped)
            if definition:
                break
        if definition:
            type_name = index.type_name(definition.group("type"))
            subject = _trim_name(definition.group("subject"))
            if type_name and _plausible_name(subject):
                result.entities.append(
                    {"name": subject, "entity_type": type_name, "confidence": 0.65}
                )
                if current_type is None:
                    current_type = type_name

        paragraph.append(stripped)
        i += 1

    flush_paragraph()

    result.entities = _dedupe(result.entities, ("name", "entity_type"))
    result.properties = _dedupe(result.properties, ("entity", "property", "value"))
    result.triples = _dedupe(result.triples, ("subject", "predicate", "object"))
    result.unmapped = _dedupe(result.unmapped, ("kind", "label"))
    return result


# ----------------------------------------------------------------------
# Optional LLM pass
# ----------------------------------------------------------------------
def _llm_available() -> bool:
    return bool(os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_API_BASE"))


def _llm_extract(
    text: str,
    index: OntologyIndex,
    document_title: str,
    ontology_version: int,
) -> Optional[ExtractionResult]:
    """Ask the reasoning server for ontology-bound facts.

    The prompt is a closed vocabulary: the model may only use the types and
    properties listed, and may only emit entities it can point at in the text.
    Any transport or schema failure returns ``None`` so the caller keeps the
    rules result.
    """
    if not _llm_available():
        return None
    import httpx

    base = (os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_API_BASE") or "").rstrip("/")
    model = os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL_NAME") or "qwen3-30b"
    types = {
        name: sorted(index.props_by_type.get(name, {}).keys())
        for name in list(index.types)[:80]
    }
    relations = [
        {"name": r.get("name"), "from": r.get("from"), "to": r.get("to")}
        for r in index.relations
    ][:120]
    prompt = (
        # "a document", not "a humanitarian document": the domain is defined by
        # the ontology supplied below, and a prompt that names one domain quietly
        # biases extraction in a system meant to serve any organisation.
        "You extract facts from a document into a fixed ontology.\n"
        "Return JSON only, with this shape:\n"
        '{"entities":[{"name":str,"entity_type":str}],'
        '"triples":[{"subject":str,"subject_type":str,"predicate":str,'
        '"object":str,"object_type":str,"confidence":0-1}],'
        '"properties":[{"entity":str,"entity_type":str,"property":str,'
        '"value":str,"confidence":0-1}]}\n'
        "Rules: use ONLY these entity types and their listed properties. Use ONLY "
        "these relationship names, and respect from/to types. Copy entity names "
        "verbatim from the text. Omit anything you cannot ground in the text. "
        "Never invent numbers.\n"
        f"ENTITY_TYPES={json.dumps(types, ensure_ascii=False)}\n"
        f"RELATIONSHIPS={json.dumps(relations, ensure_ascii=False)}\n"
        f"TITLE={document_title!r}\n"
        f"TEXT:\n{text[:24000]}"
    )
    try:
        with httpx.Client(timeout=float(os.getenv("KB_EXTRACTION_TIMEOUT", "120"))) as client:
            response = client.post(
                f"{base}/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {os.getenv('LLM_API_KEY', 'local')}",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "You output strict JSON. " + MULTILINGUAL_RULE},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
        if response.status_code != 200:
            log.warning("LLM extraction HTTP %s", response.status_code)
            return None
        body = response.json()
        content = (body.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.M).strip()
        payload = json.loads(content)
    except Exception as exc:  # network, timeout, malformed JSON
        log.warning("LLM extraction failed: %s: %s", type(exc).__name__, exc)
        return None

    result = ExtractionResult(method="llm", ontology_version=ontology_version)
    for entity in payload.get("entities") or []:
        type_name = index.type_name(str(entity.get("entity_type") or ""))
        name = _trim_name(str(entity.get("name") or ""))
        if type_name and _plausible_name(name):
            result.entities.append({"name": name, "entity_type": type_name, "confidence": 0.8})
    for triple in payload.get("triples") or []:
        subject_type = index.type_name(str(triple.get("subject_type") or ""))
        object_type = index.type_name(str(triple.get("object_type") or ""))
        predicate = str(triple.get("predicate") or "")
        if predicate not in {r.get("name") for r in index.relations}:
            result.unmapped.append(
                {"kind": "relationship", "label": predicate, "examples": [document_title]}
            )
            continue
        subject = _trim_name(str(triple.get("subject") or ""))
        obj = _trim_name(str(triple.get("object") or ""))
        if not (subject_type and object_type and _plausible_name(subject) and _plausible_name(obj)):
            continue
        result.triples.append(
            {
                "subject": subject,
                "subject_type": subject_type,
                "predicate": predicate,
                "object": obj,
                "object_type": object_type,
                "confidence": min(0.95, max(0.3, float(triple.get("confidence") or 0.7))),
            }
        )
    for fact in payload.get("properties") or []:
        entity_type = index.type_name(str(fact.get("entity_type") or ""))
        prop_name = str(fact.get("property") or "")
        if not entity_type or prop_name not in index.props_by_type.get(entity_type, {}):
            result.unmapped.append(
                {"kind": "property", "label": prop_name, "examples": [document_title]}
            )
            continue
        entity_name = _trim_name(str(fact.get("entity") or ""))
        value = _clean_value(str(fact.get("value") or ""))
        if not (_plausible_name(entity_name) and value):
            continue
        prop_doc = index.props_by_type[entity_type][prop_name]
        result.properties.append(
            {
                "entity": entity_name,
                "entity_type": entity_type,
                "property": prop_name,
                "value": value,
                "datatype": _datatype_for(value, prop_doc.get("datatype")),
                "fact_date": None,
                "confidence": min(0.95, max(0.3, float(fact.get("confidence") or 0.7))),
            }
        )

    result.entities = _dedupe(result.entities, ("name", "entity_type"))
    result.properties = _dedupe(result.properties, ("entity", "property", "value"))
    result.triples = _dedupe(result.triples, ("subject", "predicate", "object"))
    result.unmapped = _dedupe(result.unmapped, ("kind", "label"))
    return result


# ----------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------
def extraction_mode() -> str:
    return (os.getenv("KB_EXTRACTION_MODE") or "rules").strip().lower()


def extract_document(
    text: str,
    ontology_document: Dict[str, Any],
    *,
    document_title: str = "",
    ontology_version: int = 0,
    mode: Optional[str] = None,
) -> ExtractionResult:
    """Extract ontology-bound facts from one document's text.

    ``mode``: ``rules`` (default), ``llm``, or ``auto`` (rules; if they produced
    nothing, try the LLM). The returned result always carries the rules facts,
    with ``method`` saying what actually produced them.
    """
    mode = (mode or extraction_mode()).lower()
    language = detect_language(text)
    supported = language_supported(language)

    def finish(result: ExtractionResult) -> ExtractionResult:
        result.language = language
        result.language_supported = supported
        return result

    index = OntologyIndex.build(ontology_document or {})
    if not index.types:
        return finish(
            ExtractionResult(
                method="rules",
                degraded="ontology has no entity types",
                ontology_version=ontology_version,
            )
        )

    rules = _extract_lines(text, index, document_title, ontology_version)

    if mode == "rules":
        return finish(_merge_with_entities(rules, index, ontology_version))

    if mode == "llm":
        llm = _llm_extract(text, index, document_title, ontology_version)
        if llm is None:
            rules.degraded = "llm unavailable; rules used"
            rules.method = "rules"
            return finish(_merge_with_entities(rules, index, ontology_version))
        return finish(_merge_with_entities(_combine(rules, llm), index, ontology_version))

    # auto
    if not rules.is_empty():
        return finish(_merge_with_entities(rules, index, ontology_version))
    llm = _llm_extract(text, index, document_title, ontology_version)
    if llm is None:
        return finish(_merge_with_entities(rules, index, ontology_version))
    return finish(_merge_with_entities(_combine(rules, llm), index, ontology_version))


def _combine(rules: ExtractionResult, llm: ExtractionResult) -> ExtractionResult:
    combined = ExtractionResult(
        triples=rules.triples + llm.triples,
        properties=rules.properties + llm.properties,
        entities=rules.entities + llm.entities,
        unmapped=rules.unmapped + llm.unmapped,
        method="rules+llm",
        degraded=None,
        ontology_version=max(rules.ontology_version, llm.ontology_version),
    )
    combined.triples = _dedupe(combined.triples, ("subject", "predicate", "object"))
    combined.properties = _dedupe(combined.properties, ("entity", "property", "value"))
    combined.entities = _dedupe(combined.entities, ("name", "entity_type"))
    combined.unmapped = _dedupe(combined.unmapped, ("kind", "label"))
    return combined


def _merge_with_entities(
    result: ExtractionResult, index: OntologyIndex, ontology_version: int
) -> ExtractionResult:
    """Ensure every subject/object/entity has a node declaration.

    ``index_document`` creates relationships between entities it resolves, but a
    fact whose subject appears only in a triple still needs an explicit node so
    the entity is created even when the relationship is a duplicate.
    """
    result.ontology_version = result.ontology_version or ontology_version
    for triple in result.triples:
        result.entities.append(
            {
                "name": triple["subject"],
                "entity_type": triple["subject_type"],
                "confidence": triple.get("confidence", 0.6),
            }
        )
        result.entities.append(
            {
                "name": triple["object"],
                "entity_type": triple["object_type"],
                "confidence": triple.get("confidence", 0.6),
            }
        )
    for fact in result.properties:
        if fact.get("entity_type") in index.types:
            result.entities.append(
                {
                    "name": fact["entity"],
                    "entity_type": fact["entity_type"],
                    "confidence": fact.get("confidence", 0.6),
                }
            )
    # Only keep declarations whose type the ontology knows.
    result.entities = [
        e for e in result.entities if e.get("entity_type") in index.types and e.get("name")
    ]
    result.entities = _dedupe(result.entities, ("name", "entity_type"))
    return result
