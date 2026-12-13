"""Find the entities a document names, without parsing its sentences.

Why this exists
---------------
The deterministic extractor needs structure: a heading that declares a type, a
table with columns the ontology knows, or a sentence shaped like a relation. A
large part of a real corpus has none of those. Measured on the UNHCR instance:

* 1,424 documents have no line breaks at all (a PDF converted to one paragraph);
* 2,749 extracted documents declared no entity, and most of them name a dozen
  countries and agencies in plain prose.

A ReliefWeb country page is a heading and a list of links; a security manual
chapter is a table whose cell boundaries were lost; a daily digest is prose with
no relation verb the ontology declares. All of them name things. None of them
produced a single node.

This pass reads the text for names it already knows, and declares them. It is
the cheapest recall available: no model, no structure, a scan over a vocabulary
the deployment already ships.

What it does not do
-------------------
A mention is not an assertion. "Afghanistan is named in this document" is true
and useful — it is how search finds a document, and how a curator sees coverage —
but it is not the same claim as "UNHCR funds the Kakuma WASH Project". So a
gazetteer entity is marked ``basis: gazetteer`` and given the ``mentioned``
status, which excludes it from card eligibility and from the graph view by
default. That distinction is the lesson of the cleanup this module follows: the
graph was polluted by nodes nobody had asserted, and the fix is a separate tier,
not a tighter filter over one tier.

Precision
---------
Matching a vocabulary is easy to get wrong in the direction that matters. A
lowercase "who" is a pronoun; "WHO" is an agency. A bare "Care" is an English
word; "CARE" is an organisation. So:

* a match must contain an upper-case letter — the surface form in the text
  decides, not the vocabulary entry;
* single-word matches whose surface is a common English word are skipped
  entirely ("Mission", "Trust", "Group"), because a heading word is not an
  agency;
* the longest match wins and overlapping ones are dropped, so "United States
  Virgin Islands" does not also yield "United States" and "Virgin Islands";
* URL targets are removed first: a link path contains a country name without
  saying anything about it.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Tuple

from app.services.kb import gazetteers

# The status a gazetteer hit gets. It is visible to a reader and searchable, and
# it is not evidence a card may be built on.
MENTIONED = "mentioned"

MAX_ENTITIES = 40

# A single word that is also ordinary English. Skipped as a standalone match;
# the multi-word form ("Concern Worldwide", "Ministry of Health") is still read.
_AMBIGUOUS_SINGLE_WORDS = {
    "mission", "trust", "group", "state", "bank", "fund", "office", "network",
    "unit", "team", "corps", "board", "council", "committee", "commission",
    "authority", "agency", "department", "service", "services", "society",
    "college", "university", "court", "institute", "centre", "center",
    "school", "church", "government", "ministry", "support", "access",
    "response", "development", "international", "national", "regional",
    "global", "world", "people", "persons", "children", "women", "food",
    "health", "education", "water", "energy", "security", "protection",
    "nutrition", "shelter", "logistics", "care", "concern", "plan", "action",
    "hope", "mercy", "goal", "gift", "vision", "relief", "aid", "help",
    "may", "march", "bill", "mark", "will", "grace", "faith", "joy",
}

# Ordered by precedence: the first vocabulary that claims a phrase sets its type.
# A country is a country even when it is also a listed donor; a donor agency is a
# donor even when it is also a known organisation.
_VOCABULARY_ORDER: List[Tuple[Iterable[str], str]] = [
    (gazetteers.COUNTRIES, "Country"),
    (gazetteers.PLACES, "GeographicEntity"),
    (gazetteers.ARMED_GROUPS, "Organisation"),
    (gazetteers.DONOR_NAMES, "Donor"),
    (gazetteers.KNOWN_ORGS, "Organisation"),
]

# Place names that are a settlement, not just a region, so the graph can answer
# "where is Kakuma" as well as "where is Kenya".
_SETTLEMENT_HINTS = {
    "camp", "camps", "settlement", "town", "city", "village", "district",
}

_INDEX: Optional[Dict[str, str]] = None
_PATTERN: Optional[re.Pattern] = None


def _build() -> Tuple[Dict[str, str], re.Pattern]:
    global _INDEX, _PATTERN
    if _INDEX is not None and _PATTERN is not None:
        return _INDEX, _PATTERN

    index: Dict[str, str] = {}
    for phrases, entity_type in _VOCABULARY_ORDER:
        for phrase in phrases:
            key = _normalise_phrase(phrase)
            if not key:
                continue
            # First vocabulary wins; a later one only fills a gap.
            index.setdefault(key, entity_type)

    phrases = sorted(index, key=len, reverse=True)
    body = "|".join(re.escape(phrase).replace(r"\ ", r"\s+") for phrase in phrases)
    _INDEX = index
    _PATTERN = re.compile(rf"(?<![\w])(?:{body})(?![\w])", re.IGNORECASE | re.UNICODE)
    return _INDEX, _PATTERN


def _normalise_phrase(phrase: str) -> str:
    text = (phrase or "").strip().lower()
    text = text.replace("’", "'")
    return re.sub(r"\s+", " ", text)


_LINK_TARGET = re.compile(r"\]\([^)]*\)")
_BARE_URL = re.compile(r"https?://\S+")


def _clean_text(text: str) -> str:
    """Remove link targets and bare URLs.

    A ReliefWeb page carries ``/report/kiribati/...`` in every href, so the
    country name appears dozens of times without being said. Keeping the link
    text and dropping the target is what a reader does.
    """
    text = _LINK_TARGET.sub("]", text or "")
    return _BARE_URL.sub(" ", text)


def _is_plausible_match(surface: str, key: str) -> bool:
    """Whether the text really names this thing, rather than using the word."""
    if not surface or not surface[0].isupper():
        return False
    if not any(char.isupper() for char in surface):
        return False
    all_caps = surface.isupper()
    if " " not in key and key in _AMBIGUOUS_SINGLE_WORDS and not all_caps:
        # "Care" is an English word; "CARE" is an organisation. The case is the
        # only signal, so an ambiguous word is only a name when it is an acronym.
        return False
    if " " not in key and len(key) <= 3 and not surface.isupper():
        # "Au" is the French article; "AU" is the African Union. Three letters
        # or fewer carry no information beyond their case, so the case decides.
        return False
    return True


_CONNECTORS = {"and", "of", "the", "for", "a", "an", "on", "in", "to", "de", "du", "la", "el"}


def _canonical(key: str, surface: str = "") -> str:
    """The node name for a vocabulary phrase, whatever the text's casing.

    A graph wants one node per thing. The document writes "SiDA", another writes
    "SIDA", an OCR pass writes "Sida" — canonicalising to the vocabulary's own
    form stops the same donor becoming three nodes, and is why the alias table
    is not the first line of defence here.
    """
    words = key.split()
    # A short form written in capitals is an acronym: "CAR" is the Central
    # African Republic, "USA" is the country. A place name in capitals is a
    # heading ("GAZA"), not an acronym.
    if (
        " " not in key
        and len(key) <= 4
        and surface.isupper()
        and key not in gazetteers.PLACES
    ):
        return key.upper()
    if len(words) == 1 and len(key) <= 7 and key.isalpha():
        if (
            key not in gazetteers.PLACES
            and key not in gazetteers.COUNTRIES
            and key not in _AMBIGUOUS_SINGLE_WORDS
        ):
            return key.upper()
    return " ".join(
        word if (index and word in _CONNECTORS) else word.capitalize()
        for index, word in enumerate(words)
    )


def _entity_type(key: str) -> str:
    entity_type = (_INDEX or {}).get(key) or "Entity"
    if entity_type == "GeographicEntity":
        words = set(key.split())
        if words & _SETTLEMENT_HINTS:
            return "GeographicEntity"
    return entity_type


def discover(
    text: str,
    *,
    available_types: Optional[Iterable[str]] = None,
    limit: int = MAX_ENTITIES,
) -> List[Dict[str, object]]:
    """Entities this text names, as declarations the caller can store.

    ``available_types`` narrows the result to types the instance's ontology
    actually declares: a Country node in a vocabulary with no Country class is
    the old failure in a new costume.
    """
    index, pattern = _build()
    if not text:
        return []
    allowed = set(available_types) if available_types is not None else None
    cleaned = _clean_text(text)

    found: List[Dict[str, object]] = []
    taken: List[Tuple[int, int]] = []
    for match in pattern.finditer(cleaned):
        key = _normalise_phrase(match.group(0))
        surface = match.group(0)
        if key not in index:
            continue
        start, end = match.span()
        if any(start < other_end and end > other_start for other_start, other_end in taken):
            continue
        if not _is_plausible_match(surface, key):
            continue
        entity_type = _entity_type(key)
        if allowed is not None and entity_type not in allowed:
            # Fall back to a declared supertype when the vocabulary has one:
            # a Settlement hit is still a place in an ontology with only
            # GeographicEntity.
            for fallback in ("GeographicEntity", "Organisation", "Entity"):
                if fallback in allowed:
                    entity_type = fallback
                    break
            else:
                continue
        taken.append((start, end))
        canonical = _canonical(key, surface)
        if any(
            item["name"].lower() == canonical.lower()
            and item["entity_type"] == entity_type
            for item in found
        ):
            continue
        found.append(
            {
                "name": _canonical(key, surface),
                "entity_type": entity_type,
                "confidence": 0.6,
                "basis": "gazetteer",
            }
        )
        if len(found) >= limit:
            break
    return found
