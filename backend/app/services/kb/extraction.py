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

import hashlib
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app.core import runtime_settings
from app.services.kb import chunking, evidence_verifier as evidence_lib, gazetteer_discovery
from app.services.kb.entity_validation import (
    concepts_by_type as _concepts_by_type,
    validate_name,
)
from app.services.kb.prompts import MULTILINGUAL_RULE, language_supported

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = int(os.getenv("KB_EXTRACTION_MAX_CHARS", "400000"))

# Prose relation extraction is off by default, and the reason is a measurement.
#
# A regex that looks for "X <verb> Y" cannot tell a statement about two things
# from a sentence fragment. On a real corpus of 1,851 documents it produced 139
# edges — "Due to the increase comparedTo Class I systems", "Faso targeting
# mainly nomad refugees partOf Mali", "450 Case Study 5 partOf DG ECHO's
# humanitarian" — of which about four were true. Requiring both operands to be
# established entities cut it to 6, and requiring a sound noun phrase left 41 of
# which a third were still fragments.
#
# A graph with four true edges and none false is worth more than one with 139 and
# twenty. The machinery stays, because a structured or model-assisted pass can
# meet the same contract, and an operator who wants the old behaviour can turn it
# on and read the result.
PROSE_RELATIONS_ENABLED = (os.getenv("KB_EXTRACTION_PROSE_RELATIONS") or "off").strip().lower() in {
    "1", "on", "true", "yes",
}
# The LLM pass reads a bounded excerpt. A document is chunked for a reason: the
# request has to finish, and an unbounded prompt is what turned every LLM
# extraction on a real corpus into a timeout.
LLM_EXTRACTION_CHARS = int(os.getenv("KB_EXTRACTION_LLM_CHARS", "8000"))
LLM_EXTRACTION_MAX_TOKENS = int(os.getenv("KB_EXTRACTION_MAX_TOKENS", "2400"))
# A document is read chunk by chunk, not as its first 8,000 characters. The
# excerpt limit was a request-timeout workaround, and on a real corpus it capped
# recall at the opening pages: a 794,000-character evaluation was read for 1% of
# itself and yielded no facts, while a 3,400-character situation report yielded
# five. Chunks are the unit the chunker already produces, so each request stays
# small and — unlike an excerpt — the whole document is eventually covered.
LLM_CHUNK_TOKENS = int(os.getenv("KB_EXTRACTION_LLM_CHUNK_TOKENS", "450"))
# Coverage per document, ordered by how likely a chunk is to carry facts.
# 0 means *auto*: the model pass reads every chunk the time budget affords, so
# a fixed document-wide ceiling cannot silently cut a long report in half while
# leaving a short one under-read. An explicit positive value is an operator
# override and still binds.
LLM_MAX_CHUNKS = int(os.getenv("KB_EXTRACTION_LLM_MAX_CHUNKS", "0"))
# A wall-clock ceiling per document. 0 means *auto*: derived per document from
# its chunk count and the measured median latency of recent extraction calls
# (see usage.extraction_seconds_per_chunk), with a safety margin, bounded by
# LLM_AUTO_BUDGET_CAP_SECONDS. An explicit positive value still binds.
LLM_DOC_BUDGET_SECONDS = float(os.getenv("KB_EXTRACTION_LLM_BUDGET_SECONDS", "0"))
# Hard ceiling on the auto-derived budget so one pathological document cannot
# occupy the model queue for hours. Two hours covers the measured ~45 s/chunk
# on this deployment for a ~120-chunk handbook with margin.
LLM_AUTO_BUDGET_CAP_SECONDS = float(
    os.getenv("KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS", "7200")
)
# Used only when the usage table has no successful extraction call to measure.
DEFAULT_SECONDS_PER_CHUNK = 45.0
# Per-chunk budgets. Smaller than the whole-document ones because a chunk is a
# few hundred tokens: asking for twenty entities from 450 tokens is how a reply
# becomes invented rather than extracted.
LLM_CHUNK_ENTITY_BUDGET = int(os.getenv("KB_EXTRACTION_CHUNK_ENTITIES", "6"))
LLM_CHUNK_TRIPLE_BUDGET = int(os.getenv("KB_EXTRACTION_CHUNK_TRIPLES", "4"))
LLM_CHUNK_PROPERTY_BUDGET = int(os.getenv("KB_EXTRACTION_CHUNK_PROPERTIES", "5"))
# In ``auto`` mode the rules pass is accepted when it produced facts. Names alone
# are not facts: a document whose rules pass found 40 organisations and no
# property is exactly the case the model pass exists for, and treating those
# names as success meant the model was never consulted on the prose corpus.
RULES_MIN_TRIPLES = int(os.getenv("KB_EXTRACTION_RULES_MIN_TRIPLES", "5"))
# The reply has to *fit*. Measured on this deployment: an unbounded request came
# back truncated mid-string on 7 of 12 documents, so the JSON did not parse and
# the whole document silently degraded to rules. A stated budget keeps the reply
# inside the token cap; the numbers are the most a single document can usefully
# contribute to the graph, not an arbitrary limit.
LLM_ENTITY_BUDGET = int(os.getenv("KB_EXTRACTION_ENTITY_BUDGET", "20"))
LLM_TRIPLE_BUDGET = int(os.getenv("KB_EXTRACTION_TRIPLE_BUDGET", "12"))
LLM_PROPERTY_BUDGET = int(os.getenv("KB_EXTRACTION_PROPERTY_BUDGET", "8"))
# Quote verification policy for model-extracted facts: off (no check), verify
# (check quotes when supplied; a missing quote is kept and flagged), require
# (a missing quote or a quote not found in the chunk holds the fact).
EVIDENCE_POLICY = (os.getenv("KB_EXTRACTION_EVIDENCE_POLICY") or "verify").strip().lower()
if EVIDENCE_POLICY not in {"off", "verify", "require"}:
    EVIDENCE_POLICY = "verify"


def _refresh_settings() -> None:
    """Re-read extraction budgets from the runtime settings store.

    These were import-time constants, so a value changed in the administration
    screen only took effect after a restart. Recomputing them here is what makes
    the extraction knobs hot.
    """
    global MAX_TEXT_CHARS, PROSE_RELATIONS_ENABLED
    global LLM_EXTRACTION_CHARS, LLM_EXTRACTION_MAX_TOKENS, LLM_CHUNK_TOKENS
    global LLM_MAX_CHUNKS, LLM_DOC_BUDGET_SECONDS, LLM_AUTO_BUDGET_CAP_SECONDS
    global LLM_CHUNK_ENTITY_BUDGET, LLM_CHUNK_TRIPLE_BUDGET, LLM_CHUNK_PROPERTY_BUDGET
    global RULES_MIN_TRIPLES, LLM_ENTITY_BUDGET, LLM_TRIPLE_BUDGET, LLM_PROPERTY_BUDGET
    global EVIDENCE_POLICY
    MAX_TEXT_CHARS = runtime_settings.get_int("KB_EXTRACTION_MAX_CHARS", 400000)
    PROSE_RELATIONS_ENABLED = runtime_settings.get_bool("KB_EXTRACTION_PROSE_RELATIONS", False)
    LLM_EXTRACTION_CHARS = runtime_settings.get_int("KB_EXTRACTION_LLM_CHARS", 8000)
    LLM_EXTRACTION_MAX_TOKENS = runtime_settings.get_int("KB_EXTRACTION_MAX_TOKENS", 2400)
    LLM_CHUNK_TOKENS = runtime_settings.get_int("KB_EXTRACTION_LLM_CHUNK_TOKENS", 450)
    LLM_MAX_CHUNKS = runtime_settings.get_int("KB_EXTRACTION_LLM_MAX_CHUNKS", 0)
    LLM_DOC_BUDGET_SECONDS = runtime_settings.get_float("KB_EXTRACTION_LLM_BUDGET_SECONDS", 0.0)
    LLM_AUTO_BUDGET_CAP_SECONDS = runtime_settings.get_float(
        "KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS", 7200.0
    )
    LLM_CHUNK_ENTITY_BUDGET = runtime_settings.get_int("KB_EXTRACTION_CHUNK_ENTITIES", 6)
    LLM_CHUNK_TRIPLE_BUDGET = runtime_settings.get_int("KB_EXTRACTION_CHUNK_TRIPLES", 4)
    LLM_CHUNK_PROPERTY_BUDGET = runtime_settings.get_int("KB_EXTRACTION_CHUNK_PROPERTIES", 5)
    RULES_MIN_TRIPLES = runtime_settings.get_int("KB_EXTRACTION_RULES_MIN_TRIPLES", 5)
    LLM_ENTITY_BUDGET = runtime_settings.get_int("KB_EXTRACTION_ENTITY_BUDGET", 20)
    LLM_TRIPLE_BUDGET = runtime_settings.get_int("KB_EXTRACTION_TRIPLE_BUDGET", 12)
    LLM_PROPERTY_BUDGET = runtime_settings.get_int("KB_EXTRACTION_PROPERTY_BUDGET", 8)
    policy = str(runtime_settings.get_str("KB_EXTRACTION_EVIDENCE_POLICY", "verify") or "verify").strip().lower()
    EVIDENCE_POLICY = policy if policy in {"off", "verify", "require"} else "verify"


runtime_settings.register(_refresh_settings)


# ----------------------------------------------------------------------
# Per-document extraction parameters
# ----------------------------------------------------------------------
# The module constants above are deployment defaults (editable in the admin
# settings screen, hot-reloaded). A curator can run with those defaults, inspect
# what a single document produced, and override any of them for that document
# only. Only overridden keys are stored on the document; every other parameter
# follows the deployment default.
DOCUMENT_PARAM_SPECS: Dict[str, Dict[str, Any]] = {
    "mode": {
        "type": "enum",
        "choices": ["auto", "rules", "llm"],
        "description": "Extraction mode for this document: auto (rules, then the model when rules found no fact), llm (model pass), or rules (deterministic only).",
    },
    "evidence_policy": {
        "type": "enum",
        "choices": ["off", "verify", "require"],
        "description": "How model-extracted evidence quotes are checked: verify (check quotes when provided; keep missing ones flagged), require (hold a fact without a verified quote), off (no check).",
    },
    "max_chars": {
        "type": "int",
        "min": 1000,
        "description": "Maximum characters of the document text the deterministic pass reads.",
    },
    "llm_max_chunks": {
        "type": "int",
        "min": 0,
        "auto": True,
        "description": "Maximum chunks the model pass reads for this document (chunks are prioritised by fact density). 0 = auto: read every chunk the time budget affords.",
    },
    "llm_budget_seconds": {
        "type": "float",
        "min": 0,
        "auto": True,
        "description": "Wall-clock ceiling in seconds for the model pass over this document. 0 = auto: derived from the document's chunk count and measured per-chunk model latency, bounded by KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS.",
    },
    "llm_chunk_tokens": {
        "type": "int",
        "min": 50,
        "description": "Token budget per chunk sent to the model.",
    },
    "llm_chars": {
        "type": "int",
        "min": 200,
        "description": "Excerpt length used when the document is a single chunk (fallback path).",
    },
    "max_tokens": {
        "type": "int",
        "min": 128,
        "description": "Reply token cap for one model extraction call.",
    },
    "chunk_entities": {
        "type": "int",
        "min": 1,
        "description": "Maximum entities requested per chunk from the model.",
    },
    "chunk_triples": {
        "type": "int",
        "min": 1,
        "description": "Maximum triples requested per chunk from the model.",
    },
    "chunk_properties": {
        "type": "int",
        "min": 1,
        "description": "Maximum property facts requested per chunk from the model.",
    },
    "entity_budget": {
        "type": "int",
        "min": 1,
        "description": "Whole-document entity budget used when the document is read as one excerpt.",
    },
    "triple_budget": {
        "type": "int",
        "min": 1,
        "description": "Whole-document triple budget used when the document is read as one excerpt.",
    },
    "property_budget": {
        "type": "int",
        "min": 1,
        "description": "Whole-document property budget used when the document is read as one excerpt.",
    },
    "rules_min_triples": {
        "type": "int",
        "min": 0,
        "description": "In auto mode, how many triples the rules pass must find before the model pass is skipped.",
    },
    "gazetteer": {
        "type": "bool",
        "description": "Discover known names (countries, agencies, donors) in this document as mentioned entities.",
    },
    "prose_relations": {
        "type": "bool",
        "description": "Enable regex prose-relation extraction for this document (off by default: mostly false edges).",
    },
}


def default_params() -> Dict[str, Any]:
    """Effective extraction parameters a document would use with no override."""
    return {
        "mode": extraction_mode(),
        "evidence_policy": EVIDENCE_POLICY,
        "max_chars": MAX_TEXT_CHARS,
        "llm_max_chunks": LLM_MAX_CHUNKS,
        "llm_budget_seconds": LLM_DOC_BUDGET_SECONDS,
        "llm_chunk_tokens": LLM_CHUNK_TOKENS,
        "llm_chars": LLM_EXTRACTION_CHARS,
        "max_tokens": LLM_EXTRACTION_MAX_TOKENS,
        "chunk_entities": LLM_CHUNK_ENTITY_BUDGET,
        "chunk_triples": LLM_CHUNK_TRIPLE_BUDGET,
        "chunk_properties": LLM_CHUNK_PROPERTY_BUDGET,
        "entity_budget": LLM_ENTITY_BUDGET,
        "triple_budget": LLM_TRIPLE_BUDGET,
        "property_budget": LLM_PROPERTY_BUDGET,
        "rules_min_triples": RULES_MIN_TRIPLES,
        "gazetteer": _gazetteer_enabled(),
        "prose_relations": bool(PROSE_RELATIONS_ENABLED),
    }


def param_specs() -> List[Dict[str, Any]]:
    """The tunable parameters with their current default and validation rules."""
    defaults = default_params()
    out: List[Dict[str, Any]] = []
    for key, spec in DOCUMENT_PARAM_SPECS.items():
        item: Dict[str, Any] = {
            "key": key,
            "type": spec["type"],
            "default": defaults.get(key),
            "description": spec["description"],
        }
        for extra in ("min", "max", "choices", "auto"):
            if extra in spec:
                item[extra] = spec[extra]
        out.append(item)
    return out


def _bool_value(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{key}: must be true or false")


def normalise_document_params(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate per-document overrides. Returns only the keys that are set.

    A ``None`` or empty-string value removes the override for that key. Unknown
    keys and out-of-range values are refused with an operator-readable reason:
    a silently ignored typo would look like the parameter had no effect.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("extraction parameters must be an object of key -> value")
    cleaned: Dict[str, Any] = {}
    for key, value in raw.items():
        spec = DOCUMENT_PARAM_SPECS.get(key)
        if spec is None:
            raise ValueError(f"unknown extraction parameter: {key}")
        if value is None or value == "":
            continue
        kind = spec["type"]
        if kind == "bool":
            cleaned[key] = _bool_value(key, value)
            continue
        if kind == "enum":
            text = str(value).strip().lower()
            if text not in spec["choices"]:
                raise ValueError(f"{key}: must be one of {', '.join(spec['choices'])}")
            cleaned[key] = text
            continue
        if kind in {"int", "float"}:
            if isinstance(value, bool):
                raise ValueError(f"{key}: must be a number")
            if spec.get("auto") and str(value).strip().lower() in {"auto", "default"}:
                cleaned[key] = 0 if kind == "int" else 0.0
                continue
            try:
                number = int(str(value).strip()) if kind == "int" else float(str(value).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key}: must be a {'integer' if kind == 'int' else 'number'}") from exc
            low = spec.get("min")
            high = spec.get("max")
            if low is not None and number < low:
                raise ValueError(f"{key}: must be at least {low}")
            if high is not None and number > high:
                raise ValueError(f"{key}: must be at most {high}")
            cleaned[key] = number
            continue
        cleaned[key] = value
    return cleaned


def resolve_params(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Defaults from the current deployment settings, with document overrides."""
    params = default_params()
    if overrides:
        try:
            params.update(normalise_document_params(overrides))
        except ValueError as exc:
            log.warning("Ignoring invalid extraction parameters: %s", exc)
    return params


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


def _plausible_label(label: str) -> bool:
    """Whether an unresolved label is a field name worth reporting upstream.

    The refinement loop turns a recurring unmapped label into an ontology
    suggestion. A real column or key ("Age", "Custodians", "Disaggregation
    level") is exactly what it wants. Prose that happened to precede a colon is
    not: "This indicator is primarily associated with Outcome Area 11" was
    recorded as an unmapped property and queued as an ontology change, which
    asks a curator to add a sentence to a vocabulary.
    """
    text = re.sub(r"\s+", " ", (label or "").strip()).strip(" \t:;,-")
    if not text or len(text) > 60:
        return False
    words = text.split()
    if len(words) > 4:
        return False
    if re.search(r"[.;!?]\s", text) or text.endswith((".", "?", "!")):
        return False
    if re.fullmatch(r"[\d.,%\- ]+", text):
        return False
    if text.lower().strip() in {"yes", "no", "note", "source", "subject", "comments"}:
        # A bare form answer is a value, not a field name.
        return False
    if words[0].lower() in {"this", "that", "these", "those", "it", "they"}:
        return False
    if words[-1].lower().strip(":") in {
        "by", "of", "the", "a", "an", "and", "or", "in", "on", "at", "to",
        "for", "with", "from", "as", "per", "via",
    }:
        # "Prepared by", "Issued to": a caption for a blank field, not a
        # property a schema should declare.
        return False
    return True


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _sentences(blob: str) -> List[str]:
    """Split a paragraph into sentences before relation matching.

    A relation verb in one sentence was matching operands in the next: the
    paragraph "The deal enables Rosatom to support…" yielded the subject
    "Moscow. The deal", because the capture ran across a full stop. Sentences
    are the unit a relation holds inside.
    """
    return [part.strip() for part in _SENTENCE_SPLIT.split(blob or "") if part.strip()]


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
    # Entity type → the normalised labels of the ontology concept scheme bound
    # to it (InterventionType → its declared categories). Empty when the
    # ontology declares no such typology.
    concepts: Dict[str, set] = field(default_factory=dict)
    # Object property name → the declaration (from/to, inverse_of, symmetric,
    # cardinality). Used to validate the *type pair* of a triple and to
    # materialise inverse/symmetric edges.
    relation_by_name: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Class → classes declared disjoint with it (symmetrised). Used to explain a
    # type mismatch that disjointness makes impossible rather than merely
    # unexpected.
    disjoint: Dict[str, List[str]] = field(default_factory=dict)

    def type_is_a(self, actual: Optional[str], expected: Optional[str]) -> bool:
        if not expected:
            return True
        if not actual:
            return False
        if actual == expected:
            return True
        return expected in self.ancestors.get(actual, [])

    def types_disjoint(self, left: Optional[str], right: Optional[str]) -> bool:
        """Whether two classes (or their ancestors) are declared disjoint."""
        if not left or not right:
            return False
        left_chain = [left] + list(self.ancestors.get(left, []))
        right_chain = [right] + list(self.ancestors.get(right, []))
        for a in left_chain:
            for b in right_chain:
                if b in (self.disjoint.get(a) or []):
                    return True
        return False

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

        all_relations: List[Dict[str, Any]] = []
        relations: List[Dict[str, Any]] = []
        for relation in document.get("relationships") or []:
            rel = dict(relation)
            rel["_patterns"] = _relation_patterns(rel)
            if rel.get("name"):
                all_relations.append(rel)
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

        relation_by_name = {
            str(rel.get("name")): rel for rel in all_relations if rel.get("name")
        }
        disjoint: Dict[str, List[str]] = {}
        for name, doc in types.items():
            for other in doc.get("disjoint_with") or []:
                other = str(other or "").strip()
                if not other or other == name or other not in types:
                    continue
                if other not in disjoint.setdefault(name, []):
                    disjoint[name].append(other)
                if name not in disjoint.setdefault(other, []):
                    disjoint[other].append(name)
        return cls(
            types=types,
            type_by_key=type_by_key,
            props_by_type=props_by_type,
            props_by_key=props_by_key,
            relations=relations,
            ancestors=ancestors,
            concepts=_concepts_by_type(document),
            relation_by_name=relation_by_name,
            disjoint=disjoint,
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


def relation_index(document: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Object-property declarations by name, for validation and edge semantics."""
    return {
        str(rel.get("name")): rel
        for rel in (document or {}).get("relationships") or []
        if isinstance(rel, dict) and rel.get("name")
    }


def _ancestor_chain(entity_type: str, types: Dict[str, Dict[str, Any]]) -> List[str]:
    chain: List[str] = []
    parent = (types.get(entity_type) or {}).get("parent")
    guard = 0
    while parent and parent in types and parent not in chain and guard < 20:
        chain.append(parent)
        parent = (types.get(parent) or {}).get("parent")
        guard += 1
    return chain


def relation_type_error(
    document: Dict[str, Any],
    predicate: str,
    subject_type: Optional[str],
    object_type: Optional[str],
) -> Optional[str]:
    """Why a (subject_type, predicate, object_type) triple violates domain/range.

    Returns None when the relation is unknown (callers decide how to treat an
    undeclared predicate) or when both types satisfy the declaration, including
    subclasses of the declared domain/range.
    """
    relation = relation_index(document).get(predicate) or {}
    if not relation:
        return None
    types = {
        t.get("name"): t
        for t in (document or {}).get("entity_types") or []
        if isinstance(t, dict) and t.get("name")
    }

    def fits(actual: Optional[str], expected: Optional[str]) -> bool:
        if not expected:
            return True
        if not actual:
            return False
        return actual == expected or expected in _ancestor_chain(actual, types)

    # Symmetric disjoint map for explaining a mismatch.
    disjoint: Dict[str, set] = {}

    def add_disjoint(left: Optional[str], right: Optional[str]) -> None:
        if left and right and left != right:
            disjoint.setdefault(left, set()).add(right)
            disjoint.setdefault(right, set()).add(left)

    for type_name, type_doc in types.items():
        for other in type_doc.get("disjoint_with") or []:
            if other in types:
                add_disjoint(type_name, str(other))

    def is_disjoint(left: Optional[str], right: Optional[str]) -> bool:
        if not left or not right:
            return False
        left_chain = [left] + _ancestor_chain(left, types)
        right_chain = [right] + _ancestor_chain(right, types)
        for a in left_chain:
            for b in right_chain:
                if b in disjoint.get(a, set()):
                    return True
        return False

    expected_subject = relation.get("from")
    expected_object = relation.get("to")
    if not fits(subject_type, expected_subject):
        extra = " (which is disjoint with it)" if is_disjoint(subject_type, expected_subject) else ""
        return (
            f"{predicate}: subject type {subject_type!r} is not a {expected_subject!r} "
            f"(or a subclass){extra}"
        )
    if not fits(object_type, expected_object):
        extra = " (which is disjoint with it)" if is_disjoint(object_type, expected_object) else ""
        return (
            f"{predicate}: object type {object_type!r} is not a {expected_object!r} "
            f"(or a subclass){extra}"
        )
    if (relation.get("irreflexive") or relation.get("asymmetric")) and subject_type and object_type:
        return None  # self-loop is checked separately by relation_self_loop_error
    return None


def relation_self_loop_error(
    document: Dict[str, Any], predicate: str, subject: Any, obj: Any
) -> Optional[str]:
    """Why a triple violates an irreflexive/asymmetric relation declaration."""
    relation = relation_index(document).get(predicate) or {}
    if not (relation.get("irreflexive") or relation.get("asymmetric")):
        return None
    if _norm_key(str(subject or "")) and _norm_key(str(subject or "")) == _norm_key(str(obj or "")):
        return (
            f"{predicate}: this relation is irreflexive/asymmetric and cannot relate "
            "an entity to itself"
        )
    return None


def property_value_error(prop_doc: Optional[Dict[str, Any]], value: Any) -> Optional[str]:
    """Why a property value violates its declared allowed values or pattern."""
    if not isinstance(prop_doc, dict):
        return None
    text = "" if value is None else str(value)
    allowed = [
        str(entry).strip()
        for entry in (prop_doc.get("allowed_values") or [])
        if str(entry).strip()
    ]
    if allowed:
        allowed_keys = {_norm_key(entry) for entry in allowed}
        if _norm_key(text) not in allowed_keys:
            return (
                f"value {text!r} is not one of the allowed values: "
                + ", ".join(allowed)
            )
    pattern = prop_doc.get("pattern")
    if pattern:
        try:
            if re.fullmatch(str(pattern), text) is None:
                return f"value {text!r} does not match the declared pattern {pattern!r}"
        except re.error:
            pass
    return None


def _property_doc(
    index: OntologyIndex, entity_type: Optional[str], prop_name: Optional[str]
) -> Optional[Dict[str, Any]]:
    if not entity_type or not prop_name:
        return None
    found = (index.props_by_type.get(str(entity_type)) or {}).get(str(prop_name))
    if found is not None:
        return found
    for ancestor in index.ancestors.get(str(entity_type), []):
        found = (index.props_by_type.get(ancestor) or {}).get(str(prop_name))
        if found is not None:
            return found
    return None


# ----------------------------------------------------------------------
# Result
# ----------------------------------------------------------------------
@dataclass
class ExtractionResult:
    triples: List[Dict[str, Any]] = field(default_factory=list)
    properties: List[Dict[str, Any]] = field(default_factory=list)
    entities: List[Dict[str, Any]] = field(default_factory=list)
    unmapped: List[Dict[str, Any]] = field(default_factory=list)
    # Candidates rejected because the name cannot be a thing of its assigned
    # type. Kept (bounded) so an operator can see what the precision layer
    # removed, without a rejected fragment becoming an ontology-refinement
    # signal.
    rejected: List[Dict[str, Any]] = field(default_factory=list)
    method: str = "rules"
    degraded: Optional[str] = None
    ontology_version: int = 0
    # The language the text appears to be in, and whether that is one the
    # deployment expects to ingest. ``unknown`` is treated as supported.
    language: str = "unknown"
    language_supported: bool = True
    # How much of the document was actually read. Empty for the rules pass, which
    # reads all of it; populated by the model pass, where coverage is bounded by
    # the chunk and time budgets and a partial read must be visible rather than
    # implied.
    coverage: Dict[str, Any] = field(default_factory=dict)
    # The effective parameters this run used (defaults merged with any
    # per-document overrides), recorded so a curator can compare runs.
    params: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        evidence_counts = evidence_lib.summarise_facts(
            list(self.entities) + list(self.triples) + list(self.properties)
        )
        evidence_held = sum(
            1
            for item in self.rejected
            if isinstance(item, dict) and str(item.get("code") or "").startswith("evidence_")
        )
        return {
            "method": self.method,
            "params": self.params,
            "triples": self.triples,
            "properties": self.properties,
            "entities": self.entities,
            "unmapped": self.unmapped,
            "rejected": self.rejected[:50],
            "degraded": self.degraded,
            "ontology_version": self.ontology_version,
            "language": self.language,
            "language_supported": self.language_supported,
            "coverage": self.coverage,
            "stats": {
                "triples": len(self.triples),
                "properties": len(self.properties),
                "entities": len(self.entities),
                "unmapped": len(self.unmapped),
                "rejected": len(self.rejected),
                "evidence_verified": evidence_counts.get("verified", 0)
                + evidence_counts.get("verified_fuzzy", 0),
                "evidence_missing": evidence_counts.get("missing", 0),
                "evidence_held": evidence_held,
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
    # "## Country: Kenya" — a colon separates, spaces optional.
    re.compile(r"^(?P<type>[A-Za-z][A-Za-z /-]{1,50}?)\s*:\s*(?P<name>.+)$"),
    # "## Country — Kenya" / "## Country - Kenya" — a dash separates only when
    # it stands free. A hyphen inside a word does not: "## budget-line (5) —
    # The UN Refugee Agency" split into type "budget" and name "line (5) — The
    # UN Refugee Agency", and because "Budget" is a real ontology type the
    # bogus declaration was accepted, then rejected downstream as a lower-case
    # name. Structured XML headings made this constant noise (seven rejected
    # entities per file); the rule is that a separator is a separator, a
    # compound word is a word.
    re.compile(r"^(?P<type>[A-Za-z][A-Za-z /-]{1,50}?)\s+[—–-]\s+(?P<name>.+)$"),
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


def _merge_declarations(
    entities: List[Dict[str, Any]], index: Optional["OntologyIndex"] = None
) -> List[Dict[str, Any]]:
    """One declaration per (name, type), keeping the strongest basis.

    A name can arrive twice: as a placeholder because it filled a relation slot
    (``basis: operand``), and as a real declaration from a heading, a table or
    the vocabulary scan. Plain de-duplication kept whichever came first, so the
    placeholder won — and every gazetteer hit that also appeared in a relation
    sentence was stored as an assertion. That is how a list of country names
    became claims about the corpus.
    """
    order: List[tuple] = []
    best: Dict[tuple, Dict[str, Any]] = {}
    for entity in entities:
        key = (_norm_key(str(entity.get("name") or "")), entity.get("entity_type"))
        current = best.get(key)
        if current is None:
            order.append(key)
            best[key] = dict(entity)
            continue
        if current.get("basis") == "operand" and entity.get("basis") != "operand":
            merged = dict(entity)
            merged["confidence"] = max(
                float(current.get("confidence") or 0), float(entity.get("confidence") or 0)
            )
            best[key] = merged
        else:
            current["confidence"] = max(
                float(current.get("confidence") or 0), float(entity.get("confidence") or 0)
            )

    # One thing, one type. The vocabulary scan knows Kakuma is a place; a typed
    # heading knows it is a Settlement. Keeping both put the same place in the
    # graph twice under different types, which is the fragmentation the unique
    # constraint cannot catch because the types differ. When one declared type is
    # a subclass of another, the more specific one wins.
    if index is not None:
        by_name: Dict[str, List[Dict[str, Any]]] = {}
        for entity in [best[key] for key in order]:
            by_name.setdefault(_norm_key(str(entity.get("name") or "")), []).append(entity)
        drop: set = set()
        for group in by_name.values():
            if len(group) < 2:
                continue
            for candidate in group:
                candidate_type = str(candidate.get("entity_type") or "")
                for other in group:
                    if other is candidate:
                        continue
                    other_type = str(other.get("entity_type") or "")
                    if other_type in index.ancestors.get(candidate_type, []):
                        # candidate is the more specific type: drop the other.
                        drop.add(id(other))
        return [
            entity for key in order for entity in [best[key]] if id(entity) not in drop
        ]

    return [best[key] for key in order]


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
        if _plausible_label(column):
            result.unmapped.append(
                {
                    "kind": "property",
                    "label": column,
                    "entity_type": entity_type,
                    "examples": [document_title],
                }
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
    text: str,
    index: OntologyIndex,
    document_title: str,
    ontology_version: int,
    *,
    prose_relations: Optional[bool] = None,
    max_chars: Optional[int] = None,
) -> ExtractionResult:
    result = ExtractionResult(ontology_version=ontology_version)
    text_limit = MAX_TEXT_CHARS if max_chars is None else int(max_chars)
    lines = (text or "")[:text_limit].splitlines()
    prose_on = PROSE_RELATIONS_ENABLED if prose_relations is None else bool(prose_relations)

    current_type: Optional[str] = None
    current_entity: Optional[str] = None
    paragraph: List[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if not paragraph:
            return
        blob = " ".join(paragraph)
        paragraph = []
        if not prose_on:
            # See PROSE_RELATIONS_ENABLED: the pattern cannot separate a
            # statement from a fragment, and the graph is better without the
            # edges it guesses.
            return
        # A relation holds inside one sentence. Matching over the whole
        # paragraph let the verb in one sentence bind operands from the next,
        # and produced nodes like "Moscow. The deal".
        for sentence in _sentences(blob):
            for relation in index.relations:
                for pattern in relation.get("_patterns") or []:
                    for match in pattern.finditer(sentence):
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
            elif value and _plausible_label(key):
                result.unmapped.append(
                    {
                        "kind": "property",
                        "label": key,
                        "entity_type": current_type,
                        "examples": [document_title],
                    }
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
# Type validation
# ----------------------------------------------------------------------
def rejection_code(reason: Any) -> str:
    """Stable machine code for a human rejection reason.

    The human sentence stays in ``reason`` (the modal shows it). The code is
    what advice, grouping and the API can count without parsing prose.
    """
    text = str(reason or "").strip().lower()
    if not text:
        return "validation_failed"
    if text.startswith("empty"):
        return "empty_name"
    if "longer than" in text or "too many words" in text:
        return "name_too_long"
    if "unbalanced brackets" in text:
        return "unbalanced_brackets"
    if "sentence punctuation" in text:
        return "sentence_punctuation"
    if "date" in text and ("not an entity name" in text or "not a name" in text):
        return "date_as_name"
    if "measurement" in text and ("not an entity name" in text or "not a name" in text):
        return "measurement_as_name"
    if "clause" in text:
        return "clause_as_name"
    if "generic word" in text:
        return "generic_name"
    if "lower case" in text:
        return "lowercase_name"
    if "start with a number" in text:
        return "leading_digit"
    if "all-capitals" in text:
        return "all_caps"
    if "an operand is not an entity" in text:
        return "operand_not_established"
    if "expects subject type" in text or "expects object type" in text:
        if "disjoint" in text:
            return "disjoint_types"
        return "relation_type_mismatch"
    if "irreflexive" in text or "cannot relate an entity to itself" in text:
        return "irreflexive_relation"
    if "allowed values" in text:
        return "value_not_allowed"
    if "declared pattern" in text:
        return "value_pattern_mismatch"
    if "not a person" in text:
        return "not_person"
    if "not an organisation" in text or "not an organization" in text:
        return "not_organisation"
    if "is not a country" in text:
        return "not_country"
    if "not a donor" in text:
        return "not_donor"
    if "not an intervention" in text:
        return "not_intervention"
    if "not a named situation" in text:
        return "not_situation"
    if "not an operation" in text:
        return "not_operation"
    if "not a place" in text:
        return "not_place"
    if "a generic word is not a document title" in text:
        return "generic_name"
    return "validation_failed"


def _validate_facts(result: ExtractionResult, index: OntologyIndex) -> ExtractionResult:
    """Drop facts whose name cannot be a thing of the type the fact assigns.

    This is the layer that turns "a string filled this relation slot" into
    "a string that plausibly is this kind of thing". It runs after every pass so
    a rules fact and an LLM fact are held to the same standard. The rejected
    candidates are reported on the result, never as unmapped signals: a sentence
    fragment is not evidence that the ontology needs a new type.
    """
    concepts = index.concepts

    def check(name: Any, entity_type: Any) -> Optional[str]:
        verdict = validate_name(str(name or ""), entity_type, concepts_by_type=concepts)
        return None if verdict.ok else verdict.reason

    entities: List[Dict[str, Any]] = []
    for entity in result.entities:
        reason = check(entity.get("name"), entity.get("entity_type"))
        if reason is None:
            entities.append(entity)
        else:
            result.rejected.append(
                {
                    "kind": "entity",
                    "name": entity.get("name"),
                    "entity_type": entity.get("entity_type"),
                    "reason": reason,
                    "code": rejection_code(reason),
                    # The candidate itself is kept so a curator can restore a
                    # wrong rejection into the graph without re-deriving it.
                    "candidate": dict(entity),
                }
            )

    # A relationship must connect two entities the document establishes: a
    # typed heading, a table row, a definition sentence, or a name in the
    # vocabulary. A triple whose operands exist only because a regex captured
    # them is a sentence fragment dressed as a graph edge — measured on a real
    # corpus, 139 such edges of which 4 were true.
    declared = {
        _norm_key(str(entity.get("name") or ""))
        for entity in result.entities
        if entity.get("basis") != "operand"
    }

    triples: List[Dict[str, Any]] = []
    for triple in result.triples:
        reason = check(triple.get("subject"), triple.get("subject_type")) or check(
            triple.get("object"), triple.get("object_type")
        )
        if reason is None:
            subject_key = _norm_key(str(triple.get("subject") or ""))
            object_key = _norm_key(str(triple.get("object") or ""))
            if subject_key not in declared or object_key not in declared:
                reason = "an operand is not an entity this document establishes"
        if reason is None:
            relation = index.relation_by_name.get(str(triple.get("predicate") or ""))
            if relation is not None:
                if (
                    (relation.get("irreflexive") or relation.get("asymmetric"))
                    and _norm_key(str(triple.get("subject") or ""))
                    and _norm_key(str(triple.get("subject") or ""))
                    == _norm_key(str(triple.get("object") or ""))
                ):
                    reason = (
                        f"predicate {triple.get('predicate')!r} is irreflexive/asymmetric: "
                        "an entity cannot relate to itself"
                    )
                expected_subject = relation.get("from")
                expected_object = relation.get("to")
                if reason is None and expected_subject and not index.type_is_a(
                    triple.get("subject_type"), expected_subject
                ):
                    reason = (
                        f"predicate {triple.get('predicate')!r} expects subject type "
                        f"{expected_subject!r}, got {triple.get('subject_type')!r}"
                    )
                    if index.types_disjoint(triple.get("subject_type"), expected_subject):
                        reason += " which is disjoint with it"
                elif reason is None and expected_object and not index.type_is_a(
                    triple.get("object_type"), expected_object
                ):
                    reason = (
                        f"predicate {triple.get('predicate')!r} expects object type "
                        f"{expected_object!r}, got {triple.get('object_type')!r}"
                    )
                    if index.types_disjoint(triple.get("object_type"), expected_object):
                        reason += " which is disjoint with it"
        if reason is None:
            triples.append(triple)
        else:
            result.rejected.append(
                {
                    "kind": "triple",
                    "name": f"{triple.get('subject')} → {triple.get('object')}",
                    "reason": reason,
                    "code": rejection_code(reason),
                    "candidate": dict(triple),
                }
            )

    properties: List[Dict[str, Any]] = []
    for fact in result.properties:
        reason = check(fact.get("entity"), fact.get("entity_type"))
        if reason is None:
            prop_doc = _property_doc(
                index, fact.get("entity_type"), fact.get("property")
            )
            reason = property_value_error(prop_doc, fact.get("value"))
        if reason is None:
            properties.append(fact)
        else:
            result.rejected.append(
                {
                    "kind": "property",
                    "name": f"{fact.get('entity')}.{fact.get('property')}",
                    "reason": reason,
                    "code": rejection_code(reason),
                    "candidate": dict(fact),
                }
            )

    result.entities = _dedupe(entities, ("name", "entity_type"))
    result.triples = _dedupe(triples, ("subject", "predicate", "object"))
    result.properties = _dedupe(properties, ("entity", "property", "value"))
    return result


# ----------------------------------------------------------------------
# Optional LLM pass
# ----------------------------------------------------------------------
def _llm_available() -> bool:
    return bool(os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_API_BASE"))


def _normalise_fact_date(value: Any) -> Optional[str]:
    """A validity date the graph can compare, or nothing.

    Contradiction detection needs the date a value *holds*, not the date the
    document was published. A model that gives "August-October 2026" is naming a
    period, which cannot be compared with another period without inventing a
    boundary, so it is dropped rather than coerced. Accepted, in order:
    ISO date, ISO month, year, and a month name followed by a year.
    """
    text = str(value or "").strip()
    if not text or text.lower() in {"null", "none", "unknown", "n/a", "-"}:
        return None
    iso_date = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if iso_date:
        year, month, day = iso_date.groups()
        if 1 <= int(month) <= 12 and 1 <= int(day) <= 31:
            return f"{year}-{month}-{day}"
        return None
    iso_month = re.match(r"^(\d{4})-(\d{2})$", text)
    if iso_month:
        year, month = iso_month.groups()
        return f"{year}-{month}" if 1 <= int(month) <= 12 else None
    month_name = re.match(
        r"^(?:[0-9]{1,2}\s+)?([A-Za-z]{3,9})\.?\s+(\d{4})$", text
    )
    if month_name:
        month, year = month_name.groups()
        prefix = month[:3].lower()
        months = [
            "jan", "feb", "mar", "apr", "may", "jun",
            "jul", "aug", "sep", "oct", "nov", "dec",
        ]
        if prefix in months:
            return f"{year}-{months.index(prefix) + 1:02d}"
        return None
    year_only = re.match(r"^(\d{4})$", text)
    if year_only:
        return year_only.group(1)
    return None


def _llm_extract(
    text: str,
    index: OntologyIndex,
    document_title: str,
    ontology_version: int,
    *,
    entity_budget: Optional[int] = None,
    triple_budget: Optional[int] = None,
    property_budget: Optional[int] = None,
    chars_limit: Optional[int] = None,
    reply_tokens: Optional[int] = None,
    chunk_index: int = 0,
    evidence_policy: Optional[str] = None,
    cache: Optional[Any] = None,
    instance_id: Optional[str] = None,
    actor: Optional[str] = None,
) -> Optional[ExtractionResult]:
    """Ask the reasoning server for ontology-bound facts.

    The prompt is a closed vocabulary: the model may only use the types and
    properties listed, and may only emit entities it can point at in the text.
    Any transport or schema failure returns ``None`` so the caller keeps the
    rules result.

    The call goes through ``llm.chat`` rather than posting to
    ``/chat/completions`` directly: that seam is the one place usage is
    recorded, and a direct httpx call made the most expensive operation in the
    system invisible to the cost and latency report (``kb_llm_usage`` stayed
    at zero while thousands of tokens were spent).
    """
    if not _llm_available():
        return None
    from app.services.kb import llm as llm_lib

    model = os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL_NAME") or "qwen3-30b"
    entity_budget = entity_budget if entity_budget is not None else LLM_ENTITY_BUDGET
    triple_budget = triple_budget if triple_budget is not None else LLM_TRIPLE_BUDGET
    property_budget = property_budget if property_budget is not None else LLM_PROPERTY_BUDGET
    excerpt_chars = int(chars_limit) if chars_limit is not None else LLM_EXTRACTION_CHARS
    max_reply_tokens = int(reply_tokens) if reply_tokens is not None else LLM_EXTRACTION_MAX_TOKENS
    types = {
        name: sorted(index.props_by_type.get(name, {}).keys())
        for name in list(index.types)[:80]
    }
    relations = [
        {"name": r.get("name"), "from": r.get("from"), "to": r.get("to")}
        for r in index.relations
    ][:120]
    def _payload(e_budget: int, t_budget: int, p_budget: int) -> Optional[dict]:
        prompt = (
            # "a document", not "a humanitarian document": the domain is defined
            # by the ontology supplied below, and a prompt that names one domain
            # quietly biases extraction in a system meant to serve any
            # organisation.
            "You extract facts from a document into a fixed ontology.\n"
            "Return JSON only, with this shape:\n"
            '{"entities":[{"name":str,"entity_type":str,"evidence":str}],'
            '"triples":[{"subject":str,"subject_type":str,"predicate":str,'
            '"object":str,"object_type":str,"confidence":0-1,"evidence":str}],'
            '"properties":[{"entity":str,"entity_type":str,"property":str,'
            '"value":str,"fact_date":"YYYY-MM-DD or YYYY-MM or YYYY or null",'
            '"valid_from":"YYYY-MM-DD or null","valid_until":"YYYY-MM-DD or null",'
            '"confidence":0-1,"evidence":str}]}\n'
            "Rules: use ONLY these entity types and their listed properties. Use ONLY "
            "these relationship names, and respect from/to types. Copy entity names "
            "verbatim from the text. Omit anything you cannot ground in the text. "
            "Never invent numbers.\n"
            # The quote is what makes a fact checkable after the model returns:
            # the caller verifies it appears verbatim in the chunk and holds the
            # fact when it does not. A relation's quote must name both ends.
            "For EVERY entity, triple and property, set evidence to a short quote "
            "copied verbatim from the TEXT below that supports it (one sentence or "
            "phrase). For a triple the quote must mention both subject and object. "
            "A fact whose evidence is not found in the text is discarded.\n"
            # The date is the point of the field, not decoration. Without it a
            # value cannot be compared across documents: two sources stating
            # different figures could be a change over time and must not be
            # reported as a disagreement, and two stating different figures for
            # the same period are exactly what a curator needs to see.
            "For each property, set fact_date to the date the value HOLDS when the "
            "text states one — an 'as of' date, a reporting period end, a dated "
            "table column, a budget year. A date mentioned near the value is not "
            "the same as the date the value holds: use null rather than the "
            "publication date or an event date. A range or a quarter is not a "
            "date; use null. When the value is stated to hold over a period "
            "(a reporting year, a validity window), also set valid_from and "
            "valid_until to the ISO dates bounding that period; use null when "
            "the text states no period."
            # A budget, because a truncated reply is an unparseable reply. The
            # extractor then throws the whole document away and falls back to
            # rules, which is the worst of both: the cost was paid and nothing
            # was learned. Measured: 7 of 12 documents came back truncated.
            f"Return at most {e_budget} entities, {t_budget} triples and "
            f"{p_budget} properties — the most important ones. A shorter, "
            "complete answer is required; an answer cut off by the length limit "
            "is discarded entirely.\n"
            f"ENTITY_TYPES={json.dumps(types, ensure_ascii=False)}\n"
            f"RELATIONSHIPS={json.dumps(relations, ensure_ascii=False)}\n"
            f"TITLE={document_title!r}\n"
            # Bounded, not the whole document: a request has to finish.
            # Measured on this deployment, a 2.5k-character excerpt took 108s to
            # answer, so a 24k one could not complete inside a short timeout and
            # every real document degraded to rules.
            f"TEXT:\n{text[:excerpt_chars]}"
        )
        cache_key: Optional[str] = None
        if cache is not None:
            try:
                cache_key = hashlib.sha256(
                    (model + "\n" + prompt).encode("utf-8")
                ).hexdigest()[:48]
                cached = cache.get(cache_key)
                if isinstance(cached, dict):
                    return cached
            except Exception:
                cache_key = None
        try:
            messages = [
                {
                    "role": "system",
                    "content": "You output strict JSON. " + MULTILINGUAL_RULE,
                },
                {"role": "user", "content": prompt},
            ]
            completion = llm_lib.chat(
                messages,
                model=model,
                temperature=0.0,
                timeout=float(os.getenv("KB_EXTRACTION_TIMEOUT", "600")),
                max_tokens=max_reply_tokens,
                operation="extraction",
                instance_id=instance_id,
                actor=actor,
            )
            if completion is None:
                log.warning("LLM extraction call failed (no completion)")
                return None
            choice = (completion.raw.get("choices") or [{}])[0]
            # ``finish_reason == "length"`` means the reply was cut, so the JSON
            # is untrustworthy even when it happens to parse.
            if choice.get("finish_reason") == "length":
                raise ValueError("reply truncated at the token limit")
            parsed = json.loads(completion.text)
            if cache is not None and cache_key:
                try:
                    cache.set(cache_key, parsed, model=model)
                except Exception:
                    log.debug("LLM cache write skipped", exc_info=True)
            return parsed
        except Exception as exc:  # network, timeout, malformed JSON
            log.warning("LLM extraction failed: %s: %s", type(exc).__name__, exc)
            return None

    payload = _payload(entity_budget, triple_budget, property_budget)
    if payload is None:
        # One retry, half the budget. The first attempt's failure is usually
        # length, and a model told to say less will fit; without this a dense
        # document is permanently unextractable and the cost is paid twice.
        payload = _payload(
            max(5, entity_budget // 2),
            max(3, triple_budget // 2),
            max(2, property_budget // 2),
        )
    if payload is None:
        return None

    result = ExtractionResult(method="llm", ontology_version=ontology_version)
    policy = (evidence_policy or EVIDENCE_POLICY or "verify").strip().lower()
    if policy not in {"off", "verify", "require"}:
        policy = "verify"
    source_text = text[:excerpt_chars]

    def hold(kind: str, name: str, entity_type: Optional[str], verdict: Dict[str, Any], candidate: Dict[str, Any]) -> None:
        result.rejected.append(
            {
                "kind": kind,
                "name": name,
                "entity_type": entity_type,
                "reason": verdict.get("reason") or "rejected by evidence verification",
                "code": verdict.get("code") or "validation_failed",
                "candidate": dict(candidate),
            }
        )

    for entity in payload.get("entities") or []:
        type_name = index.type_name(str(entity.get("entity_type") or ""))
        name = _trim_name(str(entity.get("name") or ""))
        if not (type_name and _plausible_name(name)):
            continue
        quote = entity.get("evidence") or entity.get("quote")
        verdict = evidence_lib.verify_evidence(
            quote, source_text, kind="entity", names=(name,), policy=policy
        )
        candidate = {"name": name, "entity_type": type_name, "confidence": 0.8}
        candidate.update(evidence_lib.fact_evidence_fields(verdict, quote, chunk_index=chunk_index))
        candidate["origin"] = "llm"
        if verdict.get("code"):
            hold("entity", name, type_name, verdict, candidate)
            continue
        result.entities.append(candidate)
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
        quote = triple.get("evidence") or triple.get("quote")
        verdict = evidence_lib.verify_evidence(
            quote,
            source_text,
            kind="relation",
            source_name=subject,
            target_name=obj,
            policy=policy,
        )
        candidate = {
            "subject": subject,
            "subject_type": subject_type,
            "predicate": predicate,
            "object": obj,
            "object_type": object_type,
            "confidence": min(0.95, max(0.3, float(triple.get("confidence") or 0.7))),
        }
        candidate.update(evidence_lib.fact_evidence_fields(verdict, quote, chunk_index=chunk_index))
        candidate["origin"] = "llm"
        if verdict.get("code"):
            hold("triple", f"{subject} → {obj}", subject_type, verdict, candidate)
            continue
        result.triples.append(candidate)
    for fact in payload.get("properties") or []:
        entity_type = index.type_name(str(fact.get("entity_type") or ""))
        prop_name = str(fact.get("property") or "")
        if not entity_type or prop_name not in index.props_by_type.get(entity_type, {}):
            if _plausible_label(prop_name):
                result.unmapped.append(
                    {
                        "kind": "property",
                        "label": prop_name,
                        "entity_type": entity_type,
                        "examples": [document_title],
                    }
                )
            continue
        entity_name = _trim_name(str(fact.get("entity") or ""))
        value = _clean_value(str(fact.get("value") or ""))
        if not (_plausible_name(entity_name) and value):
            continue
        prop_doc = index.props_by_type[entity_type][prop_name]
        quote = fact.get("evidence") or fact.get("quote")
        verdict = evidence_lib.verify_evidence(
            quote, source_text, kind="property", names=(entity_name,), policy=policy
        )
        candidate = {
            "entity": entity_name,
            "entity_type": entity_type,
            "property": prop_name,
            "value": value,
            "datatype": _datatype_for(value, prop_doc.get("datatype")),
            "fact_date": _normalise_fact_date(
                fact.get("fact_date") or fact.get("date")
            ),
            "confidence": min(0.95, max(0.3, float(fact.get("confidence") or 0.7))),
        }
        valid_from = _normalise_fact_date(fact.get("valid_from"))
        valid_until = _normalise_fact_date(fact.get("valid_until"))
        if valid_from:
            candidate["valid_from"] = valid_from
        if valid_until:
            candidate["valid_until"] = valid_until
        candidate.update(evidence_lib.fact_evidence_fields(verdict, quote, chunk_index=chunk_index))
        candidate["origin"] = "llm"
        if verdict.get("code"):
            hold("property", f"{entity_name}.{prop_name}", entity_type, verdict, candidate)
            continue
        result.properties.append(candidate)

    result.entities = _dedupe(result.entities, ("name", "entity_type"))
    result.properties = _dedupe(result.properties, ("entity", "property", "value"))
    result.triples = _dedupe(result.triples, ("subject", "predicate", "object"))
    result.unmapped = _dedupe(result.unmapped, ("kind", "label"))
    return result


# Values and periods look alike until something reads them: "2025" beside a
# population is a reporting year, beside an organisation it is a founding date,
# beside a document it is a publication year. The density of numbers is the
# cheapest available proxy for "this span states facts", and it is used only to
# choose *which* spans to read first — never to decide what a span means.
_NUMERIC_SIGNAL = re.compile(
    r"(?:\b\d{1,3}(?:[ ,.]\d{3})+\b|\b\d+(?:\.\d+)?\s?%|\b(?:19|20)\d{2}\b|\bUSD|\bEUR|\$|€)"
)


def _chunk_priority(text: str) -> Tuple[int, int]:
    """How likely a chunk is to carry a checkable fact.

    Numbers first because a contradiction is almost always about one; length
    second as a tie-break, because a longer span within the same budget carries
    more context for the same request.
    """
    return (len(_NUMERIC_SIGNAL.findall(text or "")), len(text or ""))


def _resolve_auto_llm_params(
    p: Dict[str, Any], chunk_count: int, seconds_per_chunk: float
) -> tuple:
    """Resolve the auto (0) chunk ceiling and time budget for one document.

    The fixed default of 40 chunks was a deployment-wide guess standing in for
    a per-document fact: how many chunks the document has and how long one
    chunk actually takes on the model in service. An operator's explicit
    value still wins; 0 means auto. Returns ``(params, auto_ceiling,
    auto_budget)`` so the coverage record can say which values were derived.
    """
    out = dict(p)
    chunks = max(1, int(chunk_count or 1))
    sec = (
        float(seconds_per_chunk)
        if seconds_per_chunk and float(seconds_per_chunk) > 0
        else DEFAULT_SECONDS_PER_CHUNK
    )
    auto_ceiling = int(out.get("llm_max_chunks") or 0) <= 0
    auto_budget = float(out.get("llm_budget_seconds") or 0) <= 0
    limit = chunks if auto_ceiling else max(1, int(out["llm_max_chunks"]))
    if auto_budget:
        covered = min(chunks, limit)
        # 25% headroom over the measured median: a model that is slower than
        # its recent median still finishes the document, and a cap bounds the
        # worst case so one document cannot occupy the model queue all night.
        needed = max(60.0, float(math.ceil(covered * sec * 1.25)))
        cap = float(LLM_AUTO_BUDGET_CAP_SECONDS or 0)
        budget = min(needed, cap) if cap > 0 else needed
    else:
        budget = max(1.0, float(out["llm_budget_seconds"]))
    out["llm_max_chunks"] = limit
    out["llm_budget_seconds"] = round(budget, 1)
    return out, auto_ceiling, auto_budget


def _llm_extract_document(
    text: str,
    index: OntologyIndex,
    document_title: str,
    ontology_version: int,
    *,
    params: Optional[Dict[str, Any]] = None,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    cache: Optional[Any] = None,
    instance_id: Optional[str] = None,
    actor: Optional[str] = None,
    seconds_per_chunk: Optional[float] = None,
) -> Optional[ExtractionResult]:
    """Read a whole document, a chunk at a time, under a stated budget.

    Returns ``None`` only when no chunk produced anything, so the caller can
    tell "the model is unreachable" from "the document yielded nothing". A
    partial read returns what it read and says so in ``coverage``.

    ``params`` are the resolved per-document parameters (defaults from the
    deployment settings, overridden by the document's own settings). Coverage
    records every chunk that was attempted with what it yielded, so the
    extraction efficiency of one run can be read without the server logs.
    """
    p = resolve_params(params)

    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

    cache_hits_start = int(getattr(cache, "hits", 0) or 0) if cache is not None else 0
    specs = chunking.chunk_text(text, max_tokens=int(p["llm_chunk_tokens"]))
    # Resolve the auto (0) chunk ceiling and time budget before any branch so
    # the effective values are recorded even for the fallback paths.
    p, auto_ceiling, auto_budget = _resolve_auto_llm_params(
        p, len(specs) or 1, seconds_per_chunk
    )
    if auto_ceiling or auto_budget:
        # The caller's resolved dict is the same object it reports as
        # ``result.params``; writing the derived values back makes the record
        # state what actually ran rather than the 0 sentinel.
        if isinstance(params, dict):
            params["llm_max_chunks"] = p["llm_max_chunks"]
            params["llm_budget_seconds"] = p["llm_budget_seconds"]
    if not specs:
        report("reading document with the model", 0, 1)
        # No structure to chunk: fall back to the bounded excerpt, which is what
        # this pass did before chunking and is still better than nothing.
        fallback = _llm_extract(
            text,
            index,
            document_title,
            ontology_version,
            entity_budget=int(p["entity_budget"]),
            triple_budget=int(p["triple_budget"]),
            property_budget=int(p["property_budget"]),
            chars_limit=int(p["llm_chars"]),
            reply_tokens=int(p["max_tokens"]),
            evidence_policy=p.get("evidence_policy"),
            cache=cache,
            instance_id=instance_id,
            actor=actor,
        )
        report("reading document with the model", 1, 1)
        return fallback

    total_chars = sum(len(spec.text) for spec in specs)
    if len(specs) == 1:
        # One chunk is the old behaviour exactly, including its budgets: no
        # reason to shrink a request that the budget already fits.
        report("reading document with the model", 0, 1)
        single = _llm_extract(
            specs[0].text,
            index,
            document_title,
            ontology_version,
            entity_budget=int(p["entity_budget"]),
            triple_budget=int(p["triple_budget"]),
            property_budget=int(p["property_budget"]),
            chars_limit=int(p["llm_chars"]),
            reply_tokens=int(p["max_tokens"]),
            chunk_index=0,
            evidence_policy=p.get("evidence_policy"),
            cache=cache,
            instance_id=instance_id,
            actor=actor,
        )
        report("reading document with the model", 1, 1)
        if single is not None:
            single.coverage = {
                "chunks": 1,
                "chunks_read": 1,
                "chars_total": total_chars,
                "chars_read": len(specs[0].text),
                "coverage": 1.0,
                "chunks_coverage": 1.0,
                "truncated": False,
                "stopped_for_time": False,
                "budget_seconds": float(p["llm_budget_seconds"]),
                "seconds_per_chunk": round(
                    float(seconds_per_chunk) if seconds_per_chunk else DEFAULT_SECONDS_PER_CHUNK, 2
                ),
                "auto_resolved": {
                    "llm_max_chunks": auto_ceiling,
                    "llm_budget_seconds": auto_budget,
                },
                "llm_cache_hits": int(getattr(cache, "hits", 0) or 0) - cache_hits_start
                if cache is not None
                else 0,
                "chunk_records": [
                    {
                        "chunk_index": 0,
                        "position": 1,
                        "heading": (getattr(specs[0], "heading", "") or ""),
                        "chars": len(specs[0].text),
                        "status": "ok",
                        "entities": len(single.entities),
                        "triples": len(single.triples),
                        "properties": len(single.properties),
                    }
                ],
            }
        return single

    ranked = sorted(
        range(len(specs)), key=lambda i: _chunk_priority(specs[i].text), reverse=True
    )
    limit = max(1, int(p["llm_max_chunks"]))
    # A fact has a number in it far more often than not, and a document's budget
    # is the scarce resource. When there are more numeric spans than the budget
    # allows, the budget goes to them; when there are fewer, the remaining slots
    # are filled with the longest spans so a number-free narrative is still read.
    numeric = [i for i in ranked if _chunk_priority(specs[i].text)[0] > 0]
    if len(numeric) >= limit:
        chosen = sorted(numeric[:limit])
    else:
        remaining = [i for i in ranked if i not in set(numeric)]
        chosen = sorted(numeric + remaining[: limit - len(numeric)])
    deadline = time.monotonic() + max(10.0, float(p["llm_budget_seconds"]))

    merged: Optional[ExtractionResult] = None
    read = 0
    read_ok = 0
    stopped_for_time = False
    chunk_records: List[Dict[str, Any]] = []
    report(
        f"reading {len(chosen)} of {len(specs)} chunk(s) with the model",
        0,
        len(chosen),
    )
    for position, index_of_chunk in enumerate(chosen):
        if time.monotonic() >= deadline:
            stopped_for_time = True
        spec = specs[index_of_chunk]
        heading = (getattr(spec, "heading", "") or "").strip()
        report(
            f"model read: chunk {position + 1} of {len(chosen)}"
            + (f" — {heading}" if heading else ""),
            position,
            len(chosen),
        )
        if stopped_for_time:
            chunk_records.append(
                {
                    "chunk_index": index_of_chunk,
                    "position": position + 1,
                    "heading": heading,
                    "chars": len(spec.text),
                    "status": "skipped_time",
                    "entities": 0,
                    "triples": 0,
                    "properties": 0,
                }
            )
            break
        label = f"{document_title} [part {position + 1}/{len(chosen)}]"
        # A section that overflows into several chunks carries its heading only
        # in the first. The model is told which section a continuation chunk
        # belongs to; the chunk text itself is left untouched so its embedding
        # does not repeat a heading on every chunk.
        if heading and not spec.text.lstrip().startswith(heading):
            label = f"{document_title} · {heading} [part {position + 1}/{len(chosen)}]"
        part = _llm_extract(
            spec.text,
            index,
            label,
            ontology_version,
            entity_budget=int(p["chunk_entities"]),
            triple_budget=int(p["chunk_triples"]),
            property_budget=int(p["chunk_properties"]),
            # The excerpt limit is for the single-chunk fallback; a chunk must
            # arrive whole so what the model sees is what the chunker produced.
            chars_limit=len(spec.text),
            reply_tokens=int(p["max_tokens"]),
            chunk_index=index_of_chunk,
            evidence_policy=p.get("evidence_policy"),
            cache=cache,
            instance_id=instance_id,
            actor=actor,
        )
        chunk_records.append(
            {
                "chunk_index": index_of_chunk,
                "position": position + 1,
                "heading": heading,
                "chars": len(spec.text),
                "status": "ok" if part is not None else "failed",
                "entities": len(part.entities) if part else 0,
                "triples": len(part.triples) if part else 0,
                "properties": len(part.properties) if part else 0,
            }
        )
        report(
            f"model read: chunk {position + 1} of {len(chosen)} done",
            position + 1,
            len(chosen),
        )
        if part is None:
            # A transport failure on one chunk does not invalidate the others;
            # it is counted so coverage tells the truth.
            continue
        read_ok += 1
        read += len(spec.text)
        merged = part if merged is None else _combine(merged, part)

    if merged is None:
        return None

    merged.method = "llm+chunked"
    merged.coverage = {
        "chunks": len(specs),
        "chunks_read": read_ok,
        "chunks_attempted": len(chunk_records),
        "chars_total": total_chars,
        "chars_read": read,
        # ``coverage`` stays the character share (what the UI shows beside the
        # character count); ``chunks_coverage`` is the chunk share and is what
        # the advisory "X of Y chunk(s) (%)" must use.
        "coverage": round(read / total_chars, 3) if total_chars else 0.0,
        "chunks_coverage": round(read_ok / len(specs), 3) if specs else 0.0,
        "truncated": len(chosen) < len(specs) or stopped_for_time or read_ok < len(chosen),
        "stopped_for_time": stopped_for_time,
        "budget_seconds": float(p["llm_budget_seconds"]),
        "seconds_per_chunk": round(
            float(seconds_per_chunk) if seconds_per_chunk else DEFAULT_SECONDS_PER_CHUNK, 2
        ),
        "auto_resolved": {
            "llm_max_chunks": auto_ceiling,
            "llm_budget_seconds": auto_budget,
        },
        "chunk_ceiling": limit,
        # How many spans were skipped for budget rather than for lacking a
        # number, so "coverage 0.03" can be told from "coverage 0.03 and every
        # numeric span was read".
        "numeric_spans": len(numeric),
        "llm_cache_hits": int(getattr(cache, "hits", 0) or 0) - cache_hits_start
        if cache is not None
        else 0,
        # Per-chunk yield for this run: the record a curator reads to see which
        # chunks produced facts and which were read without finding any.
        "chunk_records": chunk_records[:500],
    }
    if stopped_for_time:
        merged.degraded = (
            f"read {read_ok} of {len(specs)} chunk(s); stopped on the time budget "
            f"({int(p['llm_budget_seconds'])} s)"
        )
    elif len(chosen) < len(specs):
        merged.degraded = (
            f"read {read_ok} of {len(specs)} chunk(s); "
            f"the chunk ceiling is set to {limit}"
        )
    elif read_ok < len(specs):
        merged.degraded = f"read {read_ok} of {len(specs)} chunk(s)"
    return merged


# ----------------------------------------------------------------------
# Gazetteer discovery
# ----------------------------------------------------------------------
def _gazetteer_enabled() -> bool:
    return (os.getenv("KB_GAZETTEER_DISCOVERY") or "on").strip().lower() not in {
        "0", "off", "false", "no",
    }


def _discover_names(
    text: str,
    index: OntologyIndex,
    ontology_version: int,
    *,
    enabled: Optional[bool] = None,
) -> ExtractionResult:
    """Names the text contains, from the vocabulary the deployment ships.

    Structure is what the deterministic passes need and what much of a real
    corpus lacks: 1,424 documents in one instance had no line breaks at all, and
    2,749 extracted documents declared no entity while naming a dozen countries
    and agencies in prose. This reads the text for known names and declares them
    at a lower confidence, marked ``basis: gazetteer`` so the caller can store
    them in the mentioned tier rather than as assertions.
    """
    result = ExtractionResult(method="gazetteer", ontology_version=ontology_version)
    use_gazetteer = _gazetteer_enabled() if enabled is None else bool(enabled)
    if not use_gazetteer or not text:
        return result
    for item in gazetteer_discovery.discover(
        text, available_types=index.types.keys()
    ):
        result.entities.append(item)
    return result


# ----------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------
def extraction_mode() -> str:
    # ``auto`` by default: rules first, and the model only when the rules pass
    # produced no fact. ``rules`` alone records gazetteer entity mentions and no
    # triple or property from a prose document — an instance left on the old
    # default showed "0 triples extracted" for every PDF, which read as broken.
    return (os.getenv("KB_EXTRACTION_MODE") or "auto").strip().lower()


def extract_document(
    text: str,
    ontology_document: Dict[str, Any],
    *,
    document_title: str = "",
    ontology_version: int = 0,
    mode: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    llm_cache: Optional[Any] = None,
    instance_id: Optional[str] = None,
    actor: Optional[str] = None,
    seconds_per_chunk: Optional[float] = None,
) -> ExtractionResult:
    """Extract ontology-bound facts from one document's text.

    ``mode``: ``auto`` (rules; if they produced no fact, try the LLM), ``llm``,
    or ``rules``. ``params`` are optional per-document overrides of the
    extraction parameters (see ``DOCUMENT_PARAM_SPECS``); unspecified keys use
    the deployment defaults. The returned result carries the effective
    parameters and says in ``method`` what actually produced the facts.
    """
    resolved = resolve_params(params)
    mode = (mode or resolved["mode"] or extraction_mode()).lower()

    def report(stage: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(stage, done, total)

    report("extracting facts", 0, 100)
    if mode not in {"auto", "rules", "llm"}:
        mode = extraction_mode()
    language = detect_language(text)
    supported = language_supported(language)

    def finish(result: ExtractionResult) -> ExtractionResult:
        report("validating extracted facts", 0, 1)
        result.language = language
        result.language_supported = supported
        result.params = dict(resolved)
        if resolved["gazetteer"]:
            mentioned = _discover_names(
                text, index, ontology_version, enabled=True
            )
            if mentioned.entities:
                result.entities = _merge_declarations(
                    list(result.entities) + mentioned.entities, index
                )
        return _validate_facts(result, index)

    index = OntologyIndex.build(ontology_document or {})
    if not index.types:
        return finish(
            ExtractionResult(
                method="rules",
                degraded="ontology has no entity types",
                ontology_version=ontology_version,
            )
        )

    report("applying deterministic extraction rules", 0, 100)
    rules = _extract_lines(
        text,
        index,
        document_title,
        ontology_version,
        prose_relations=resolved["prose_relations"],
        max_chars=int(resolved["max_chars"]),
    )
    # A sub-step of extraction must not report itself as complete (1 of 1),
    # because the outer reporter scales the whole extraction phase by
    # done/total and the model pass has not started yet.
    report("applying deterministic extraction rules", 1, 100)

    # A converted record file (any record-oriented XML) is a nested bullet
    # outline, not prose: the table and heading passes above find nothing in it.
    # The generic outline reader matches the outline against whatever ontology
    # this knowledge base has selected.
    from app.services.kb import xml_outline as outline_lib

    if outline_lib.looks_like_outline(text, index):
        report("reading structured XML outline against the ontology", 0, 100)
        outline = outline_lib.extract_outline(
            text, index, document_title=document_title, ontology_version=ontology_version
        )
        rules = _merge_outline(rules, outline)
        report("reading structured XML outline against the ontology", 1, 100)

    if mode == "rules":
        return finish(_merge_with_entities(rules, index, ontology_version))

    if mode == "llm":
        llm = _llm_extract_document(
            text, index, document_title, ontology_version,
            params=resolved, on_progress=on_progress, cache=llm_cache,
            instance_id=instance_id, actor=actor,
            seconds_per_chunk=seconds_per_chunk,
        )
        if llm is None:
            rules.degraded = "llm unavailable; rules used"
            rules.method = "rules"
            return finish(_merge_with_entities(rules, index, ontology_version))
        combined = _combine(rules, llm)
        combined.coverage = llm.coverage
        combined.degraded = llm.degraded
        # A structured XML record file's facts come from the outline reader,
        # which is deterministic and complete; the model pass adds nothing
        # there, so the method keeps naming the reader that produced the
        # structure.
        if rules.method in {"rules+xml", "rules+iati"}:
            combined.method = "rules+xml+llm"
        elif llm.coverage.get("chunks", 0) > 1:
            combined.method = "rules+llm+chunked"
        return finish(_merge_with_entities(combined, index, ontology_version))

    # auto: the rules pass is accepted when it produced *facts*. Names alone are
    # not facts. Measured on a real corpus, the rules pass declared 56,723
    # entities and 149 relationships across 3,168 documents while producing no
    # property value at all — and because a declared name made the result
    # non-empty, the model was never consulted on the prose. That is what left
    # the graph with nothing to compare and therefore no contradictions.
    if rules.properties or len(rules.triples) >= resolved["rules_min_triples"]:
        return finish(_merge_with_entities(rules, index, ontology_version))
    llm = _llm_extract_document(
        text, index, document_title, ontology_version,
        params=resolved, on_progress=on_progress, cache=llm_cache,
        instance_id=instance_id, actor=actor,
        seconds_per_chunk=seconds_per_chunk,
    )
    if llm is None:
        return finish(_merge_with_entities(rules, index, ontology_version))
    combined = _combine(rules, llm)
    combined.coverage = llm.coverage
    combined.degraded = llm.degraded
    if llm.coverage.get("chunks", 0) > 1:
        combined.method = "rules+llm+chunked"
    return finish(_merge_with_entities(combined, index, ontology_version))


def _merge_outline(rules: ExtractionResult, outline: ExtractionResult) -> ExtractionResult:
    """Combine the outline facts with whatever the prose passes found.

    ``method`` names both, because a reader of the extraction record is entitled
    to know that the structure came from the outline reader rather than from a
    table. The reasons a fact was not kept stay on the result.
    """
    combined = ExtractionResult(
        triples=rules.triples + outline.triples,
        properties=rules.properties + outline.properties,
        entities=rules.entities + outline.entities,
        unmapped=rules.unmapped + outline.unmapped,
        rejected=rules.rejected + outline.rejected,
        method="rules+xml",
        degraded=rules.degraded or outline.degraded,
        ontology_version=max(rules.ontology_version, outline.ontology_version),
    )
    combined.triples = _dedupe(combined.triples, ("subject", "predicate", "object"))
    combined.properties = _dedupe(combined.properties, ("entity", "property", "value"))
    combined.entities = _dedupe(combined.entities, ("name", "entity_type"))
    combined.unmapped = _dedupe(combined.unmapped, ("kind", "label"))
    combined.rejected = _dedupe_rejected(combined.rejected)
    return combined


def _combine(rules: ExtractionResult, llm: ExtractionResult) -> ExtractionResult:
    combined = ExtractionResult(
        triples=rules.triples + llm.triples,
        properties=rules.properties + llm.properties,
        entities=rules.entities + llm.entities,
        unmapped=rules.unmapped + llm.unmapped,
        rejected=rules.rejected + llm.rejected,
        method="rules+llm",
        degraded=None,
        ontology_version=max(rules.ontology_version, llm.ontology_version),
    )
    combined.triples = _dedupe(combined.triples, ("subject", "predicate", "object"))
    combined.properties = _dedupe(combined.properties, ("entity", "property", "value"))
    combined.entities = _dedupe(combined.entities, ("name", "entity_type"))
    combined.unmapped = _dedupe(combined.unmapped, ("kind", "label"))
    combined.rejected = _dedupe_rejected(combined.rejected)
    return combined


def _dedupe_rejected(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            out.append({"reason": str(item), "code": "validation_failed"})
            continue
        key = (
            item.get("kind"),
            item.get("name"),
            item.get("entity_type"),
            item.get("reason"),
            item.get("code"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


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
        # ``basis: operand`` marks a name that exists only because it filled a
        # slot in a relation sentence. The validator uses this mark to decide
        # whether a relationship connects two things the document establishes
        # or two substrings a regex happened to capture.
        result.entities.append(
            {
                "name": triple["subject"],
                "entity_type": triple["subject_type"],
                "confidence": triple.get("confidence", 0.6),
                "basis": "operand",
            }
        )
        result.entities.append(
            {
                "name": triple["object"],
                "entity_type": triple["object_type"],
                "confidence": triple.get("confidence", 0.6),
                "basis": "operand",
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
