#!/usr/bin/env python3
"""Remove every knowledge card in an instance, keeping the knowledge.

Why this exists
---------------
The suggestion engine used to propose a card for every entity whose type had a
template, score it by how many documents *mentioned the name*, and auto-accept
anything above 0.9. On a real corpus that produced cards for a person as a
settlement, a date as a donor, and a sanctions list as an intervention — 64
cards, 51 of them with no source documents at all.

The gate that caused it is fixed (``services/kb/eligibility.py``), but the cards
it already created are still there. This removes them and, optionally, the
card proposals that were produced by the same ungated logic, without touching a
single entity, fact, relationship or source document.

A card is a view built from the graph. Deleting the view must not delete the
knowledge, so this script only removes page rows and card suggestions.

    python scripts/reset_knowledge_cards.py --instance kbi_... --apply
    python scripts/reset_knowledge_cards.py --instance kbi_... --apply --regenerate

Dry run by default. ``--remember`` records each deletion as a dismissal, which
stops the engine proposing the same card again; it is off by default here
because a clean-out means starting over, not vetoing every card.
"""

from __future__ import annotations

import argparse
import os
import sys

# Run from the repository root or from /app in the image.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.models.sql.kb import (  # noqa: E402
    KBInstance,
    KBSuggestion,
    KBWikiPage,
)
from app.services.kb import service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402

CARD_SUGGESTIONS = ("new_card", "card_update")


def reset(
    instance_id: str,
    *,
    apply: bool,
    remember: bool,
    regenerate: bool,
    clear_merges: bool = False,
) -> dict:
    report = {
        "instance_id": instance_id,
        "pages_found": 0,
        "pages_deleted": 0,
        "card_suggestions_found": 0,
        "card_suggestions_deleted": 0,
        "merge_suggestions_deleted": 0,
        "other_suggestions_kept": {},
        "suggestions_after": 0,
        "applied": apply,
    }

    with instance_session(instance_id) as (local, db):
        instance = db.get(KBInstance, instance_id)
        if instance is None:
            raise SystemExit(f"Instance {instance_id} not found")

        pages = db.query(KBWikiPage).filter(KBWikiPage.instance_id == instance_id).all()
        report["pages_found"] = len(pages)

        suggestions = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.suggestion_type.in_(CARD_SUGGESTIONS),
            )
            .all()
        )
        report["card_suggestions_found"] = len(suggestions)

        others = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.suggestion_type.notin_(CARD_SUGGESTIONS),
            )
            .all()
        )
        for row in others:
            report["other_suggestions_kept"][row.suggestion_type] = (
                report["other_suggestions_kept"].get(row.suggestion_type, 0) + 1
            )

        if not apply:
            return report

        if pages:
            result = service.delete_pages(
                db,
                instance,
                [page.id for page in pages],
                actor="maintenance",
                remember=remember,
                reason="clean-out of cards produced before the eligibility gate",
            )
            report["pages_deleted"] = result["deleted"]

        for row in suggestions:
            db.delete(row)
        db.flush()
        report["card_suggestions_deleted"] = len(suggestions)
        service._audit(
            db,
            instance_id,
            "cards_cleared",
            actor="maintenance",
            target_type="instance",
            target_id=instance_id,
            detail={
                "pages": report["pages_deleted"],
                "card_suggestions": report["card_suggestions_deleted"],
                "remember": remember,
            },
        )
        db.commit()

        if clear_merges:
            # Merge proposals are also one-shot artifacts of the old extraction.
            # The similarity rule that produced "UN's work" → "EU's work" is
            # replaced, so a proposal made by it is not a proposal anymore; it
            # will be re-derived, more strictly, as documents are re-indexed.
            stale_merges = (
                db.query(KBSuggestion)
                .filter(
                    KBSuggestion.instance_id == instance_id,
                    KBSuggestion.suggestion_type == "entity_merge",
                    KBSuggestion.status == "pending",
                )
                .all()
            )
            for row in stale_merges:
                db.delete(row)
            db.flush()
            report["merge_suggestions_deleted"] = len(stale_merges)

        if regenerate:
            # Re-populate the queue under the new gate, so the counts reported
            # back are what a curator will actually see.
            service.generate_suggestions(db, instance, actor="maintenance")
            db.commit()

        report["suggestions_after"] = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.status == "pending",
            )
            .count()
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="KB instance id (kbi_...)")
    parser.add_argument("--apply", action="store_true", help="Perform the deletion")
    parser.add_argument(
        "--remember",
        action="store_true",
        help="Record each deletion as a dismissal so the card is not proposed again",
    )
    parser.add_argument(
        "--clear-merges",
        action="store_true",
        help="Also drop pending entity-merge proposals made by the old similarity rule",
    )
    parser.add_argument(
        "--regenerate",
        action="store_true",
        help="Re-run the suggestion engine afterwards, under the eligibility gate",
    )
    args = parser.parse_args()

    report = reset(
        args.instance,
        apply=args.apply,
        remember=args.remember,
        regenerate=args.regenerate,
        clear_merges=args.clear_merges,
    )
    for key, value in report.items():
        print(f"{key}: {value}")
    if not args.apply:
        print("\nDry run. Re-run with --apply to delete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
