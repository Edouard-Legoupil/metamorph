#!/usr/bin/env python3
"""Withdraw pending merge proposals that the current rules would not produce.

The merge queue filled with kinds of noise that the fixed guard no longer
produces:

* **Orphans** — the source or target node no longer exists (the graph was
  re-extracted with a different naming scheme, and the suggestions survived the
  replacement). Accepting one would recreate the deleted node.
* **Ordinal/identifier siblings** — pairs like ``Transaction AME-RB 1`` vs
  ``Transaction AME-RB 2`` or ``Transaction 24-GOV-US-013`` vs
  ``Transaction 24-GOV-ES-004``. They differ by an ordinal or an identifier
  token and name different rows, not aliases. ``service._names_related`` now
  rejects these, so they would not be proposed again.
* **Unreviewed** — similarity-only proposals queued before the second-turn
  review existed (or whose stored review did not confirm the merge). Such a
  suggestion has no ``payload.review`` with verdict ``merge``.

Suggestions are **dismissed, not deleted**: the queue is a record of what the
system proposed, and "proposed and then withdrawn because the rule was wrong" is
worth keeping. Dismissed rows also do not block re-proposal of the same pair.

Dry run by default; ``--apply`` performs the dismissal.

    python scripts/withdraw_merge_suggestions.py --instance kbi_...
    python scripts/withdraw_merge_suggestions.py --instance kbi_... --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.models.sql.kb import KBEntity, KBSuggestion  # noqa: E402
from app.services.kb import service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def withdraw(instance_id: str, *, apply: bool) -> dict:
    report = {
        "instance_id": instance_id,
        "pending_merges": 0,
        "orphaned": 0,
        "siblings": 0,
        "unreviewed": 0,
        "kept": 0,
        "withdrawn": 0,
        "examples": [],
        "applied": apply,
    }

    with instance_session(instance_id) as (_local, db):
        surviving = {
            row[0]
            for row in db.query(KBEntity.id)
            .filter(KBEntity.instance_id == instance_id)
            .all()
        }
        rows = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.suggestion_type == "entity_merge",
                KBSuggestion.status == "pending",
            )
            .all()
        )
        report["pending_merges"] = len(rows)

        doomed = []
        for suggestion in rows:
            payload = suggestion.payload or {}
            source_id = payload.get("source_id")
            target_id = payload.get("target_id")
            source_name = str(payload.get("source_name") or "")
            target_name = str(payload.get("target_name") or "")

            orphaned = bool(source_id and source_id not in surviving) or bool(
                target_id and target_id not in surviving
            )
            siblings = not orphaned and bool(source_name) and bool(target_name) and not service._names_related(
                source_name, target_name
            )
            review = payload.get("review") if isinstance(payload.get("review"), dict) else None
            unreviewed = (
                not orphaned
                and not siblings
                and str((review or {}).get("verdict") or "").lower() != "merge"
            )
            if orphaned:
                report["orphaned"] += 1
                reason = "the entity this merge named no longer exists"
            elif siblings:
                report["siblings"] += 1
                reason = (
                    "the two names are siblings (ordinal or identifier), not aliases; "
                    "the merge guard no longer proposes them"
                )
            elif unreviewed:
                report["unreviewed"] += 1
                reason = (
                    "the proposal predates the second-turn merge review (or its "
                    "review did not confirm the merge); similarity alone does not "
                    "queue a merge any more"
                )
            else:
                report["kept"] += 1
                continue
            doomed.append((suggestion, reason))
            if len(report["examples"]) < 25:
                report["examples"].append(
                    {
                        "title": suggestion.title,
                        "because": (
                            "orphaned" if orphaned
                            else "siblings" if siblings
                            else "unreviewed"
                        ),
                    }
                )

        if not apply:
            return report

        now = datetime.now(timezone.utc)
        for suggestion, reason in doomed:
            suggestion.status = "dismissed"
            suggestion.resolved_at = now
            suggestion.resolved_by = "maintenance"
            suggestion.resolution_reason = f"Withdrawn: {reason}."
        report["withdrawn"] = len(doomed)

        service._audit(
            db,
            instance_id,
            "merge_suggestions_withdrawn",
            actor="maintenance",
            target_type="instance",
            target_id=instance_id,
            detail={
                "pending_merges": report["pending_merges"],
                "orphaned": report["orphaned"],
                "siblings": report["siblings"],
                "unreviewed": report["unreviewed"],
                "withdrawn": report["withdrawn"],
                "kept": report["kept"],
            },
        )
        db.commit()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="KB instance id (kbi_...)")
    parser.add_argument("--apply", action="store_true", help="Dismiss the noisy merge proposals")
    args = parser.parse_args()

    report = withdraw(args.instance, apply=args.apply)
    for key in (
        "instance_id",
        "pending_merges",
        "orphaned",
        "siblings",
        "unreviewed",
        "kept",
        "withdrawn",
    ):
        print(f"{key}: {report[key]}")
    print("\nExamples:")
    for item in report["examples"][:15]:
        print(f"  [{item['because']}] {item['title']}")
    if not args.apply:
        print("\nDry run. Re-run with --apply to dismiss them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
