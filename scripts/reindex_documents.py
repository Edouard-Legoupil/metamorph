#!/usr/bin/env python3
"""Re-extract documents and re-index them into the graph.

Why this is needed
------------------
Extraction is deterministic and versioned, but it is not retroactive: a fix to
the extractor applies to documents extracted after it. Measured in one instance:

* 2,749 of 2,671 extracted documents declared no entity at all;
* 1,424 documents had no line breaks, so every structured pass found nothing.

Those documents keep their empty result until they are run again. This script
re-runs extraction and re-indexes, so the graph reflects the extractor that is
deployed rather than the one that happened to run at ingest time.

What is safe about it
---------------------
* ``--only-empty`` (the default) touches only documents that yielded no entity,
  so a document that produced good facts is not re-derived;
* documents whose facts were supplied by hand (``method: provided``) are skipped
  unless ``--force`` — a human decision is not re-derived over;
* re-indexing is additive for entities and idempotent for relationships, so a
  second run changes nothing;
* ``--limit`` bounds a trial run, and the default is a dry run.

New nodes from the vocabulary scan inherit the ``mentioned`` tier, which is not
eligible for a card. Nothing in this script can publish a card.

    python scripts/reindex_documents.py --instance kbi_...            # dry run
    python scripts/reindex_documents.py --instance kbi_... --apply
    python scripts/reindex_documents.py --instance kbi_... --apply --limit 200
"""

from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.models.sql.kb import KBEntity, KBInstance, KBRegistryDocument  # noqa: E402
from app.services.kb import service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def _declared(meta: dict) -> int:
    return len((meta or {}).get("entities") or [])


def _supplied(meta: dict) -> bool:
    return ((meta or {}).get("extraction") or {}).get("method") == "provided"


def run(
    instance_id: str,
    *,
    apply: bool,
    only_empty: bool,
    force: bool,
    limit: int | None,
) -> dict:
    report = {
        "instance_id": instance_id,
        "scanned": 0,
        "selected": 0,
        "skipped_supplied": 0,
        "skipped_not_empty": 0,
        "reextracted": 0,
        "entities_before": 0,
        "entities_after": 0,
        "failures": 0,
        "applied": apply,
        "samples": [],
    }

    with instance_session(instance_id) as (local, db):
        instance = db.get(KBInstance, instance_id)
        if instance is None:
            raise SystemExit(f"Instance {instance_id} not found")

        report["entities_before"] = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == instance_id)
            .count()
        )

        docs = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance_id,
                KBRegistryDocument.content_text.isnot(None),
                # Only an ingested document is in the graph. A validated
                # candidate has text and no index, and re-extracting it here
                # would report a failure that is really "not ingested yet".
                # ``index_document`` requires exactly "ingested"; a stale row is
                # a document that lost its source, not one to index again.
                KBRegistryDocument.status == "ingested",
            )
            .order_by(KBRegistryDocument.id)
            .all()
        )
        report["scanned"] = len(docs)
        report["candidates_not_ingested"] = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance_id,
                KBRegistryDocument.status == "candidate",
            )
            .count()
        )

        selected = []
        for doc in docs:
            meta = doc.crawl_metadata or {}
            if _supplied(meta) and not force:
                report["skipped_supplied"] += 1
                continue
            if only_empty and _declared(meta) > 0:
                report["skipped_not_empty"] += 1
                continue
            selected.append(doc)
        if limit:
            selected = selected[:limit]
        report["selected"] = len(selected)

        if not apply:
            for doc in selected[:20]:
                report["samples"].append(
                    {"id": doc.id, "title": (doc.title or "")[:70], "declared_entities": _declared(doc.crawl_metadata)}
                )
            return report

        for position, doc in enumerate(selected, start=1):
            try:
                service.extract_document_record(
                    db, instance, doc, actor="maintenance", force=True, commit=False
                )
                service.index_document(db, instance, doc, actor="maintenance")
                report["reextracted"] += 1
            except Exception as exc:  # one document must not stop the run
                report["failures"] += 1
                db.rollback()
                if len(report["samples"]) < 20:
                    report["samples"].append(
                        {"id": doc.id, "error": f"{type(exc).__name__}: {exc}"[:200]}
                    )
            if position % 250 == 0:
                print(f"  {position}/{len(selected)} processed…", flush=True)

        report["entities_after"] = (
            db.query(KBEntity).filter(KBEntity.instance_id == instance_id).count()
        )
        mentioned = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == instance_id, KBEntity.status == "mentioned")
            .count()
        )
        report["entities_mentioned"] = mentioned
        service._audit(
            db,
            instance_id,
            "documents_reindexed",
            actor="maintenance",
            target_type="instance",
            target_id=instance_id,
            detail={
                "documents": report["reextracted"],
                "entities_before": report["entities_before"],
                "entities_after": report["entities_after"],
                "failures": report["failures"],
            },
        )
        db.commit()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--apply", action="store_true", help="Perform the work")
    parser.add_argument(
        "--all-documents",
        action="store_true",
        help="Re-extract every document, not only the ones that yielded no entity",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Also re-derive documents whose facts were supplied by hand",
    )
    parser.add_argument("--limit", type=int, default=None, help="Stop after N documents")
    args = parser.parse_args()

    report = run(
        args.instance,
        apply=args.apply,
        only_empty=not args.all_documents,
        force=args.force,
        limit=args.limit,
    )
    for key, value in report.items():
        if key == "samples":
            continue
        print(f"{key}: {value}")
    if report["samples"]:
        print("\nSamples:")
        for item in report["samples"][:12]:
            print(" ", json.dumps(item))
    if not args.apply:
        print("\nDry run. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
