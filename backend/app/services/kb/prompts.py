"""Prompt fragments shared by every model call that reads source text.

The corpora are heavily English, French and Spanish, and the three prompts that
read a document — extraction, narrative, mapping — must give the model the same
instruction about it. Kept here as one constant so a reworded rule cannot be
applied to one path and forgotten on another; the tests assert it appears in all
three.

Why reply in English: the ontology, the relation labels and the card sections are
English. A model that answers in the document's language would produce entity
types and predicates that do not match the closed vocabulary, and the extraction
would either drop them or invent near-duplicates of existing labels. Proper
nouns, acronyms and domain terms stay in their original language because
"Kakuma" and "HCR" are names, not translations.
"""

from __future__ import annotations

import os
from typing import Tuple

MULTILINGUAL_RULE = (
    "The input may be in English, French or Spanish. Reply in English, but keep "
    "proper nouns, acronyms and domain terms in their original language."
)

DEFAULT_LANGUAGES: Tuple[str, ...] = ("en", "fr", "es")


def configured_languages() -> Tuple[str, ...]:
    """The languages the pipeline expects, from ``KB_EXTRACTION_LANGUAGES``.

    A document outside this set is flagged in its extraction metadata rather than
    silently producing nothing — an empty graph is indistinguishable from a
    document with no facts, and an operator needs to know which happened.
    """
    raw = os.getenv("KB_EXTRACTION_LANGUAGES")
    if not raw:
        return DEFAULT_LANGUAGES
    parsed = tuple(
        code.strip().lower() for code in raw.split(",") if code.strip()
    )
    return parsed or DEFAULT_LANGUAGES


def language_supported(language: str) -> bool:
    """Whether a detected language is expected. ``unknown`` is not a failure."""
    if not language or language == "unknown":
        return True
    return language in configured_languages()
