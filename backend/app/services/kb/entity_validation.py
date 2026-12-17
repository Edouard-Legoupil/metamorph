"""Check that a name can plausibly be a thing of the type it was assigned.

Why this exists
---------------
Relations were typed by their ontology slot, not by the name that filled it:
"the deal enables Rosatom" made Rosatom an ``InterventionType`` because
``enables`` has range ``InterventionType``, and "52 per cent of the appeal was
funded by November 2022" made a date a ``Donor`` because ``fundedBy`` has range
``Donor``. The graph can afford those as *candidates*; the card factory cannot,
because it proposed a card for every candidate and auto-accepted the ones with
many mentions.

This module is the precision layer the pipeline was missing. It answers one
question — *can this string be a thing of this type?* — using the shapes names
of that type actually take, the ontology's own concept schemes, and small
reference vocabularies. It is deliberately conservative about rejecting: a
wrong name that survives is visible and mergeable, while a real name that is
dropped is silently lost. Where a type's shape is not known, only the universal
guards (a date is not a name, a sentence fragment is not a name) apply.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional, Set

from app.services.kb import gazetteers


# ----------------------------------------------------------------------
# Normalisation
# ----------------------------------------------------------------------
def strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalise(name: str) -> str:
    """A comparison key: accents, case, punctuation and spacing removed."""
    text = strip_accents(name or "").casefold()
    text = text.replace("’", "'").replace("–", "-").replace("—", "-")
    text = re.sub(r"[^a-z0-9'& ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[\s]+", normalise(name)) if t]


def _tokens_original(name: str) -> list[str]:
    return [t for t in re.findall(r"[\w'’&.\-]+", name or "", re.UNICODE) if t]


def _is_upper_word(word: str) -> bool:
    letters = [c for c in word if c.isalpha()]
    return bool(letters) and all(c.isupper() for c in letters)


# ----------------------------------------------------------------------
# Universal shape guards
# ----------------------------------------------------------------------
_DATE_RE = re.compile(
    r"^(?:q[1-4]|h[1-2])\s*(?:19|20)\d{2}$"
    r"|^(?:19|20)\d{2}$"
    r"|^\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?$"
    r"|^\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,9}\s+(?:19|20)\d{2}$"
    r"|^[a-z]{3,9}\s+(?:19|20)\d{2}$"
    r"|^\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}$",
    re.IGNORECASE,
)

_MEASURE_RE = re.compile(
    r"^(?:about|approximately|over|under|around|nearly|some)?\s*"
    r"[$€£]?\s*\d[\d,.\s]*\s*"
    r"(?:million|billion|thousand|hundred|trillion|bn|mn|percent|%|mt|kg|km|ha|m2)?"
    r"(?:\s+(?:people|persons|households|individuals|usd|eur|kg|mt|km))?$",
    re.IGNORECASE,
)

_CLAUSE_TAIL = {
    "and", "or", "but", "that", "which", "who", "whom", "whose", "where",
    "when", "while", "because", "although", "though", "if", "than", "then",
    "of", "in", "on", "at", "to", "for", "with", "by", "from", "as", "into",
    "is", "are", "was", "were", "be", "been", "being", "has", "have", "had",
    "will", "would", "can", "could", "should", "may", "might", "must", "do",
    "does", "did", "it", "its", "they", "them", "their", "he", "she", "his",
    "her", "we", "our", "you", "your", "there", "here", "how", "why", "what",
    "not", "also", "along", "across", "toward", "towards", "upon", "about",
    "reported", "reportedly", "this", "these", "those",
}

_CLAUSE_MARKERS = {
    "that", "which", "who", "whom", "whose", "where", "when", "while",
    "because", "although", "though", "or",
}

_DEMONSTRATIVES = {
    "this", "that", "these", "those", "the", "a", "an", "it", "its",
    "their", "there", "here", "what", "which", "such", "each", "every",
}

_FINITE_VERBS = {
    "is", "are", "was", "were", "has", "have", "had", "will", "would",
    "can", "could", "should", "may", "might", "must", "shall", "enables",
    "enable", "requires", "require", "remains", "remain", "includes",
    "include", "provides", "provide", "supports", "support",
}

_PLACE_KEYWORDS = {
    "camp", "camps", "town", "city", "village", "settlement", "district",
    "province", "county", "governorate", "prefecture", "municipality",
    "neighbourhood", "neighborhood", "island", "port", "region", "zone",
    "area", "valley", "river", "border", "corridor", "state", "suburb",
    "quarter", "territory", "peninsula", "highlands", "basin", "delta",
}

_SITUATION_KEYWORDS = {
    "situation", "crisis", "emergency", "response", "conflict", "war",
    "displacement", "famine", "drought", "flood", "floods", "outbreak",
    "epidemic", "pandemic", "insecurity", "hostilities", "escalation",
    "ceasefire", "stalemate", "offensive", "insurgency", "fragility",
    "collapse", "catastrophe", "disaster", "emergency response",
}

_OPERATION_KEYWORDS = {
    "operation", "operations", "response", "programme", "program", "project",
    "initiative", "mission", "office", "hub", "presence", "delegation",
    "country office",
}

_DOCUMENT_KEYWORDS = {
    "report", "reports", "manual", "guide", "guideline", "guidelines",
    "toolkit", "handbook", "policy", "strategy", "plan", "review",
    "assessment", "evaluation", "study", "paper", "brief", "briefing",
    "note", "minutes", "framework", "standard", "standards", "protocol",
    "tool", "dashboard", "dataset", "statistics", "survey", "analysis",
    "files", "file", "document", "documents", "handbook", "e-book",
}

_GOVERNMENT_KEYWORDS = {
    "government", "ministry", "department", "agency", "authority",
    "commission", "council", "bureau", "office", "secretariat", "committee",
}


def is_date_like(name: str) -> bool:
    key = normalise(name)
    if not key:
        return True
    return bool(_DATE_RE.match(key))


def is_measurement(name: str) -> bool:
    key = normalise(name)
    if not key:
        return True
    if _MEASURE_RE.match(key):
        return True
    words = set(tokens(name))
    if not words:
        return True
    # "374 incidents last month": a leading number plus a time word is a
    # quantity, however many nouns trail it. A date-led title ("2024 HIP") has
    # no time word and is left to the type-specific rules.
    if re.match(r"^[\d$€£]", name.strip()) and words & {
        "last", "month", "year", "week", "day", "quarter", "today",
        "yesterday", "period", "reporting",
    }:
        return True
    return False


def is_clause_like(name: str) -> bool:
    words = tokens(name)
    if not words:
        return True
    stripped = [w.strip(".,;:") for w in words]
    # A single all-capitals token is an acronym, never a clause. "WHO", "UN",
    # "IOM" coincide with English words or function words; the case decides.
    if len(words) == 1 and (name or "").strip().isupper():
        return False
    if stripped[0] in _CLAUSE_TAIL or stripped[0] in _CLAUSE_MARKERS:
        return True
    if stripped[0] in _DEMONSTRATIVES and len(stripped) > 1:
        # "this development", "the deal", "that report". Deliberately narrow:
        # "Ministry of Education" starts with a generic word and is a name.
        return True
    if len(stripped) > 1:
        if stripped[-1] in _CLAUSE_TAIL:
            return True
        if any(w in _CLAUSE_MARKERS for w in stripped[1:]):
            return True
        if any(w in _FINITE_VERBS for w in stripped[1:]):
            return True
    return False


def has_unbalanced_brackets(name: str) -> bool:
    return name.count("(") != name.count(")") or name.count("[") != name.count("]")


def _is_acronym(name: str) -> bool:
    parts = [p for p in re.split(r"[.\s]+", name.strip()) if p]
    if not parts:
        return False
    return all(
        re.fullmatch(r"[A-Z][A-Z0-9&]{0,8}\.?", p) is not None for p in parts
    )


def _has_org_shape(name: str) -> bool:
    key = normalise(name)
    if key in gazetteers.KNOWN_ORGS or key in gazetteers.ARMED_GROUPS:
        return True
    if _is_acronym(name):
        return True
    words = set(tokens(name))
    return bool(words & gazetteers.ORG_KEYWORDS)


def _has_place_shape(name: str) -> bool:
    key = normalise(name)
    if key in gazetteers.PLACES:
        return True
    words = set(tokens(name))
    return bool(words & _PLACE_KEYWORDS)


def _looks_like_person(name: str) -> bool:
    key = normalise(name)
    if key in gazetteers.PLACES or key in gazetteers.KNOWN_ORGS:
        return False
    if key in gazetteers.ARMED_GROUPS:
        return False
    if _has_place_shape(name) or _has_org_shape(name):
        return False
    words = [w for w in tokens(name) if w not in gazetteers.HONORIFICS]
    if not 2 <= len(words) <= 4:
        return False
    if any(any(ch.isdigit() for ch in w) for w in words):
        return False
    if words[0] in gazetteers.GIVEN_NAMES:
        return True
    # "J. Smith" and "A. B. Jones" — an initial plus a surname.
    original = _tokens_original(name)
    if len(original) >= 2 and re.fullmatch(r"[A-Za-z]\.?", original[0]) and len(original[0]) <= 2:
        return True
    return False


def _looks_like_place(name: str) -> bool:
    if _has_place_shape(name):
        return True
    key = normalise(name)
    if key in gazetteers.COUNTRIES:
        return True
    if key in gazetteers.KNOWN_ORGS or key in gazetteers.ARMED_GROUPS:
        return False
    if _looks_like_person(name):
        return False
    original = _tokens_original(name)
    if not original:
        return False
    # A place may be absent from any list we ship, so the shape has to carry
    # it: one to four words, the first capitalised, connectors lower-case
    # ("Ministry of Foreign Affairs" is not a place; "El Fasher" is).
    connectors = {"of", "de", "du", "da", "la", "el", "al", "and", "the"}
    if 1 <= len(original) <= 4 and original[0][:1].isupper():
        # Title case counts too: "East Africa" and "El Fasher" are places, and
        # requiring all-capitals rejected the first. A lower-case word that is
        # not a connector ("governorate killing a") is what keeps clauses out.
        if all(
            _is_upper_word(word)
            or word[:1].isupper()
            or word.lower() in connectors
            for word in original
        ):
            if not is_date_like(name) and not is_measurement(name):
                return True
    return False


def _is_generic(name: str) -> bool:
    words = tokens(name)
    if not words:
        return True
    if normalise(name) in gazetteers.GENERIC_NON_NAMES:
        # Case is the only signal for a word that is both an English word and an
        # agency. An acronym is a name; the lower-case form is not.
        if not (len(words) == 1 and (name or "").strip().isupper()):
            return True
        if normalise(name) in gazetteers.KNOWN_ORGS or normalise(name) in gazetteers.COUNTRIES:
            return False
    # A single all-capitals token that names a known actor is never generic:
    # "UN", "EU", "US" and "UK" are also English words, and the case is the
    # difference between an agency and a pronoun.
    single_acronym = len(words) == 1 and (name or "").strip().isupper()
    if single_acronym and (
        words[0] in gazetteers.KNOWN_ORGS
        or words[0] in gazetteers.COUNTRIES
        or words[0] in {"un", "eu", "us", "uk", "au"}
    ):
        return False
    if len(words) == 1 and words[0] in gazetteers.GENERIC_NON_NAMES:
        return True
    # Every token generic ("UN activities", "Cluster team"): there is no name.
    if all(w in gazetteers.GENERIC_NON_NAMES or w in {"un", "eu", "us", "uk"} for w in words):
        return True
    return False


# ----------------------------------------------------------------------
# Type-specific validators
# ----------------------------------------------------------------------
def _validate_generated_record(name: str, kind: str, max_chars: int, max_tokens: int) -> Optional[str]:
    """A generated record node name (observation, dimension): bounded, readable."""
    text = (name or "").strip()
    if not text:
        return f"empty {kind} name"
    if len(text) > max_chars:
        return f"{kind} name is longer than {max_chars} characters"
    if len(tokens(text)) > max_tokens:
        return f"{kind} name has too many words"
    if not re.search(r"[A-Za-z]", text):
        return f"{kind} name needs words"
    if has_unbalanced_brackets(text):
        return "unbalanced brackets"
    return None


def _validate_indicator_observation(name: str) -> Optional[str]:
    return _validate_generated_record(name, "indicator observation", 180, 20)


def _validate_disaggregation_dimension(name: str) -> Optional[str]:
    return _validate_generated_record(name, "disaggregation dimension", 160, 20)


def _validate_person(name: str) -> Optional[str]:
    if not _looks_like_person(name):
        return "not a person name"
    return None


def _validate_indicator(name: str) -> Optional[str]:
    """An indicator is a measurement definition, not a short entity name.

    Result-framework indicators are written as statements ("04.1.2 Number of
    people who received legal assistance"), often longer than six words and
    containing relative clauses. The generic name guards (six-token ceiling,
    no leading number, not clause-like) are right for actors and places and
    wrong here: they rejected 2,600+ indicator records from one IATI export,
    leaving none of the standard indicators in the graph. This rule keeps the
    universal safety checks (non-empty, bounded, balanced, not a bare date or
    measurement) and lets the definition through.
    """
    text = (name or "").strip()
    if not text:
        return "empty indicator name"
    if len(text) > 300:
        return "indicator name is longer than 300 characters"
    if len(tokens(text)) > 40:
        return "indicator name has too many words"
    if not re.search(r"[A-Za-z]", text):
        return "an indicator name needs words"
    if has_unbalanced_brackets(text):
        return "unbalanced brackets"
    return None


def _validate_organisation(name: str) -> Optional[str]:
    if not _has_org_shape(name):
        return "not an organisation name"
    return None


def _validate_country(name: str) -> Optional[str]:
    key = normalise(name)
    if key in gazetteers.COUNTRIES:
        return None
    words = set(tokens(name))
    if words & {"republic", "kingdom", "state", "federation", "territory"}:
        return None
    # A country the shipped list does not carry is far more likely to be a
    # country named in another language ("Tchad", "Pérou") than a non-country:
    # the universal guards already rejected dates, quantities, clauses and
    # generic words, and a definition sentence ("Le Tchad est un pays") is
    # explicit evidence. Reject only shapes that cannot be a state.
    if _looks_like_person(name) or _has_org_shape(name):
        return "a person or organisation is not a country"
    if key in gazetteers.PLACES or _has_place_shape(name):
        return "a settlement is not a country"
    return None


def _validate_place(name: str) -> Optional[str]:
    key = normalise(name)
    if key in gazetteers.COUNTRIES:
        return "a country is not a settlement"
    if key in gazetteers.KNOWN_ORGS or key in gazetteers.ARMED_GROUPS:
        return "an organisation or armed group is not a place"
    if _looks_like_person(name):
        return "a person is not a place"
    if not _looks_like_place(name):
        return "not a place name"
    return None


def _validate_donor(name: str) -> Optional[str]:
    key = normalise(name)
    if key in gazetteers.DONOR_NAMES or key in gazetteers.COUNTRIES:
        return None
    if is_date_like(name) or is_measurement(name):
        return "a date or measurement is not a donor"
    words = set(tokens(name))
    if words & gazetteers.DONOR_KEYWORDS:
        return None
    if words & _GOVERNMENT_KEYWORDS and (words & {"government", "ministry"} or _has_org_shape(name)):
        return None
    if _has_org_shape(name) and words & {"delegation", "commission", "agency"}:
        return None
    return "not a donor name"


def _validate_intervention(name: str, concepts: Set[str]) -> Optional[str]:
    key = normalise(name)
    allowed = set(concepts)
    allowed.update(normalise(v) for v in gazetteers.INTERVENTION_ALIASES.values())
    allowed.update(normalise(k) for k in gazetteers.INTERVENTION_ALIASES)
    if key in allowed:
        return None
    return "not an intervention category"


def _validate_situation(name: str) -> Optional[str]:
    if _looks_like_person(name):
        return "a person is not a situation"
    if is_date_like(name):
        return "a date is not a situation"
    words = set(tokens(name))
    if words & _SITUATION_KEYWORDS:
        return None
    # "<Country> Response" / "<Place> Operation"
    if tokens(name) and tokens(name)[0] in gazetteers.COUNTRIES and len(tokens(name)) >= 2:
        if words & (_OPERATION_KEYWORDS | _SITUATION_KEYWORDS):
            return None
    return "not a named situation"


def _validate_operation(name: str) -> Optional[str]:
    if _looks_like_person(name) or is_date_like(name):
        return "not an operation name"
    words = list(tokens(name))
    # "2024 HIP": a year-led multi-word name is how programmes are titled.
    if len(words) >= 2 and re.fullmatch(r"(?:19|20)\d{2}", words[0]):
        return None
    words = set(words)
    if words & gazetteers.COUNTRIES:
        return None
    if words & _OPERATION_KEYWORDS:
        return None
    if _has_org_shape(name) and words & {"office", "mission", "delegation"}:
        return None
    return "not an operation name"


def _validate_document(name: str) -> Optional[str]:
    if is_clause_like(name):
        return "a clause is not a document title"
    if _is_generic(name):
        return "a generic word is not a document title"
    return None


_PROGRAMME_LIKE = {
    "programme", "program", "project", "activity", "operation", "interventiontype",
    "intervention type", "initiative",
}

_PROGRAMME_KEYWORDS = {
    "programme", "program", "project", "activity", "activities", "initiative",
    "response", "operation", "scheme", "fund", "facility", "mechanism",
    "plan", "strategy", "campaign",
}


def _validate_named_thing(name: str, entity_type: Optional[str] = None) -> Optional[str]:
    """Default for activity/project/programme/claim-type classes."""
    if is_clause_like(name):
        return "a clause is not a name"
    if is_date_like(name) or is_measurement(name):
        return "a date or measurement is not a name"
    if _is_generic(name):
        return "a generic word is not a name"
    key = normalise(entity_type or "")
    if key in _PROGRAMME_LIKE and _has_place_shape(name):
        if not (set(tokens(name)) & _PROGRAMME_KEYWORDS):
            return "a place is not a programme"
    words = tokens(name)
    if len(words) == 1 and not _is_acronym(name):
        # A single common noun ("key", "renewed") is not a name; a single proper
        # noun or acronym can be ("Kakuma", "CERF").
        original = (name or "").strip()
        if not original[:1].isupper():
            return "a lower-case common noun is not a name"
    return None


_DIGIT_OK_TYPES = {
    "documentaryartifact", "documentary artifact", "documentversion",
    "document version", "situationreport", "situation report",
    "activityreport", "activity report", "operation", "programme", "program",
    "project", "activity", "policy", "evaluation", "assessment",
}

_PLACE_TYPES = {
    "settlement", "region", "geographicentity", "geographic entity",
    "operationalzone", "operational zone", "disasterzone", "disaster zone",
    "border", "location", "place", "district", "province",
}

_TYPE_VALIDATORS = {
    "person": _validate_person,
    "organisation": _validate_organisation,
    "organization": _validate_organisation,
    "country": _validate_country,
    "donor": _validate_donor,
    "interventiontype": _validate_intervention,
    "intervention type": _validate_intervention,
    "situation": _validate_situation,
    "operation": _validate_operation,
    "documentaryartifact": _validate_document,
    "documentary artifact": _validate_document,
    "document": _validate_document,
    "documentversion": _validate_document,
    "document version": _validate_document,
    "implementingpartner": _validate_organisation,
    "implementing partner": _validate_organisation,
}


@dataclass(frozen=True)
class NameVerdict:
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:  # so `if verdict:` reads naturally
        return self.ok


def validate_name(
    name: str,
    entity_type: Optional[str],
    *,
    concepts_by_type: Optional[Dict[str, Set[str]]] = None,
) -> NameVerdict:
    """Whether ``name`` can be a thing of ``entity_type``.

    ``concepts_by_type`` maps an entity type to the normalised labels of the
    ontology concept scheme bound to it. When a type has one, membership is the
    authority for that type (an ``InterventionType`` must be one of the declared
    intervention categories or a recognised alias).
    """
    text = (name or "").strip()
    if not text:
        return NameVerdict(False, "empty name")
    # Indicator definitions are statements, so they are validated before the
    # generic name-shape guards (word count, leading digits, clause shape).
    entity_key = normalise(entity_type or "")
    if entity_key == "indicator":
        reason = _validate_indicator(text)
        return NameVerdict(reason is None, reason or "")
    if entity_key == "indicatorobservation":
        reason = _validate_indicator_observation(text)
        return NameVerdict(reason is None, reason or "")
    if entity_key == "disaggregationdimension":
        reason = _validate_disaggregation_dimension(text)
        return NameVerdict(reason is None, reason or "")
    if "transaction" in entity_key:
        # A transaction node is a generated record keyed by (activity, ref):
        # "Transaction AME-RB 22-GOV-DK-001". The generic six-word ceiling and
        # clause guard are about prose names and rejected 3,310 of 4,552
        # transactions from one IATI export (and "AME-CAN" tripped the finite
        # verb "can"). Keep the universal shape guards: bounded, readable,
        # balanced brackets, not empty.
        reason = _validate_generated_record(text, "transaction", 180, 20)
        return NameVerdict(reason is None, reason or "")
    if len(text) > 120:
        return NameVerdict(False, "name is longer than 120 characters")
    # ``_trim_name`` already bounds a captured name to six words; anything
    # longer is a sentence the trimming could not reduce, not a name.
    if len(tokens(text)) > 6:
        return NameVerdict(False, "name has too many words")
    if has_unbalanced_brackets(text):
        return NameVerdict(False, "unbalanced brackets")
    if re.search(r"[.;:!?]\s", text) or text.rstrip().endswith(("?", "!")):
        return NameVerdict(False, "name contains sentence punctuation")
    if is_date_like(text):
        return NameVerdict(False, "a date is not an entity name")
    if is_measurement(text):
        return NameVerdict(False, "a measurement is not an entity name")
    if is_clause_like(text):
        return NameVerdict(False, "a clause is not an entity name")

    # An intervention category is allowed to be a generic industry word
    # ("Protection", "Health", "Shelter"); membership in the declared scheme or
    # the alias table is the authority, so this check runs before the generic
    # guard that protects named-thing types.
    key = normalise(entity_type or "")
    if key in {"interventiontype", "intervention type"}:
        reason = _validate_intervention(
            text, (concepts_by_type or {}).get(entity_type or "", set())
        )
        return NameVerdict(reason is None, reason or "")

    if _is_generic(text):
        return NameVerdict(False, "a generic word is not an entity name")

    original = _tokens_original(text)
    if original and original[0][:1].islower():
        return NameVerdict(False, "a name does not start in lower case")
    if original and original[0][:1].isdigit():
        # A date-led title is normal for a document or a programme ("2024 HIP",
        # "2023 WASH Annual Report"); for an actor or a place it is a signal
        # that the capture was a quantity, not a name.
        if normalise(entity_type or "") not in _DIGIT_OK_TYPES:
            return NameVerdict(False, "a name does not start with a number")
    if len(original) >= 2 and all(_is_upper_word(w) for w in original):
        if normalise(text) not in gazetteers.KNOWN_ORGS and not _is_acronym(text):
            return NameVerdict(False, "all-capitals heading, not a name")

    key = normalise(entity_type or "")
    if key in _PLACE_TYPES:
        return NameVerdict(_validate_place(text) is None, _validate_place(text) or "")

    validator = _TYPE_VALIDATORS.get(key)
    if validator is _validate_intervention:
        reason = _validate_intervention(
            text, (concepts_by_type or {}).get(entity_type or "", set())
        )
        return NameVerdict(reason is None, reason or "")
    if validator is not None:
        reason = validator(text)
        return NameVerdict(reason is None, reason or "")
    reason = _validate_named_thing(text, entity_type)
    return NameVerdict(reason is None, reason or "")


# ----------------------------------------------------------------------
# Ontology concept schemes
# ----------------------------------------------------------------------
# A concept scheme is only usable as a constraint when it is a typology of the
# entity type itself. Binding broadly would be worse than not binding: a
# document-type scheme would reject every real document title in a corpus.
SCHEME_TYPE_BINDINGS = {
    "InterventionCategoryScheme": "InterventionType",
}



def concepts_by_type(document: Dict[str, Any]) -> Dict[str, Set[str]]:
    """Normalised concept labels allowed for each entity type.

    Only explicit bindings are used. A generic name-similarity fallback looks
    attractive and is wrong: it binds ``DocumentTypeScheme`` to
    ``DocumentaryArtifact`` and then rejects every real document title in a
    corpus. A constraint is only worth having when it is a typology of the
    type, not merely a scheme that shares a word with it.
    """
    if not document:
        return {}
    by_name = {
        t["name"]: t for t in document.get("entity_types") or [] if t.get("name")
    }
    out: Dict[str, Set[str]] = {}

    for scheme in document.get("concept_schemes") or []:
        target = SCHEME_TYPE_BINDINGS.get(scheme.get("name") or "")
        if target is None or target not in by_name:
            continue
        labels = {
            normalise(concept.get("label") or concept.get("name") or "")
            for concept in scheme.get("concepts") or []
        }
        labels.discard("")
        if labels:
            out.setdefault(target, set()).update(labels)
    return out


def type_matches(name: str, entity_type: str, concepts: Optional[Dict[str, Set[str]]] = None) -> bool:
    return bool(validate_name(name, entity_type, concepts_by_type=concepts))


def filter_entities(entities: Iterable[Dict[str, Any]], concepts: Dict[str, Set[str]]) -> list[Dict[str, Any]]:
    """Drop declared entities that cannot be of their assigned type."""
    return [
        entity
        for entity in entities
        if validate_name(
            str(entity.get("name") or ""),
            entity.get("entity_type"),
            concepts_by_type=concepts,
        )
    ]
