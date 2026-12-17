"""Merge-proposal guard: generated names are not aliases.

Regression: every unreferenced IATI transaction carried a generated name
("Transaction AME-RB unreferenced 1", "… 2", …) and shared three tokens with
every sibling. The old rule — share any token of three or more characters —
hence proposed 1,239 merges between distinct payments, and the same inflation
reappeared with the activity-scoped names the ontology reader now generates
("Transaction AME-RB 1" vs "… 2", "Transaction 24-GOV-US-013" vs
"Transaction 24-GOV-ES-004").
"""

from __future__ import annotations

from app.services.kb.service import _names_related


def test_ordinal_siblings_are_not_merge_candidates():
    assert not _names_related("Transaction AME-RB 1", "Transaction AME-RB 2")
    assert not _names_related("Transaction AME-RB unreferenced 1", "Transaction AME-RB unreferenced 10")
    assert not _names_related("Budget line AME-RB 1", "Budget line AME-RB 2")


def test_identifier_tokens_are_not_merge_candidates():
    assert not _names_related("Transaction 24-GOV-US-013", "Transaction 24-GOV-ES-004")
    assert not _names_related("Transaction 25-GOV-CA-004", "Transaction 24-GOV-ES-004")
    assert not _names_related("Budget line AME-BRA 1", "Budget line AME-RB 1")
    assert not _names_related("Transaction 2025-AME 1", "Transaction 2025-AME 2")


def test_a_longer_name_containing_the_other_is_still_proposed():
    assert _names_related("Kakuma", "Kakuma Refugee Camp")
    assert _names_related("UNHCR", "UNHCR Kenya")
    assert _names_related("Transaction 22-GOV-DK-001", "Transaction 22-GOV-DK-001")


def test_an_ordinary_spelling_or_plural_variant_is_still_proposed():
    assert _names_related("Underfunded Emergency", "Underfunded Emergencies")


def test_different_subjects_are_not_merge_candidates():
    assert not _names_related(
        "Costa Rica Annual Results Report 2025",
        "Colombia Annual Results Report 2025",
    )
