#!/usr/bin/env python3
"""Re-chunk and re-embed documents whose stored chunks predate a chunker fix.

Why this exists
---------------
Chunking is deterministic but not retroactive: a fix to the section assembly or
the sliver rule applies to documents ingested after it. The corpus keeps the
chunks it was given. Measured on the UNHCR instance before the fix: 6,789 chunks
were nothing but a heading (935 documents) and 4,282 were under 40 characters,
mostly OCR debris like "📌" — each one embedded as a document that says nothing.

This re-runs ``ingest_document`` for a document by invalidating its recorded
content hash (the key is present, the value is None), which is the documented
signal "re-read this document" — distinct from a legacy row that has no hash at
all. Chunks and vectors are replaced; the text and the registry row are not.

Selection is by defect, not by date: ``--limit`` takes the documents with the
most degenerate chunks first, so a bounded run fixes the worst of the corpus and
can be repeated.

Usage::

    python scripts/rechunk_documents.py --instance kbi_...            # report
    python scripts/rechunk_documents.py --instance kbi_... --apply
    python scripts/rechunk_documents.py --instance kbi_... --apply --limit 200
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import text  # noqa: E402

from app.services.kb import service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_WORD = re.compile(r"[^\W\d_]{2,}", re.UNICODE)


def is_degenerate(content: str | None) -> bool:
    """A chunk that carries no content: a heading only, or typographic debris."""
    body = (content or "").strip()
    if not body:
        return True
    lines = [line for line in body.splitlines() if line.strip()]
    if lines and all(_HEADING.match(line) for line in lines):
        return True
    return not _WORD.search(body) and len(body) < 200


def report(db, instance_id: str) -> list[tuple[str, str, int, int]]:
    rows = db.execute(
        text(
            """
            SELECT document_id, MIN(content), COUNT(*) AS n
            FROM kb_chunks
            WHERE instance_id = :instance
            GROUP BY document_id
            """
        ),
        {"instance": instance_id},
    ).fetchall()
    by_doc = {}
    for document_id, content, count in rows:
        by_doc.setdefault(document_id, [0, 0])
        by_doc[document_id][0] += count
    degenerate = db.execute(
        text(
            """
            SELECT document_id, content
            FROM kb_chunks
            WHERE instance_id = :instance
            """
        ),
        {"instance": instance_id},
    ).fetchall()
    for document_id, content in degenerate:
        if document_id in by_doc and is_degenerate(content):
            by_doc[document_id][1] += 1
    worst = sorted(
        ((doc, total, bad) for doc, (total, bad) in by_doc.items()),
        key=lambda item: item[2],
        reverse=True,
    )
    return worst


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--apply", action="store_true", help="Perform the work")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N documents")
    args = parser.parse_args()

    with instance_session(args.instance) as (instance, db):
        worst = report(db, instance.id)
        targets = [row for row in worst if row[2] > 0]
        if args.limit:
            targets = targets[: args.limit]
        print(f"{len(worst)} document(s) with chunks; {sum(1 for r in worst if r[2])} have degenerate chunks")
        print(f"{len(targets)} selected")
        total_bad = sum(row[2] for row in targets)
        print(f"degenerate chunks in selection: {total_bad}")
        if not args.apply:
            for document_id, total, bad in targets[:10]:
                print(f"  {document_id}  {bad}/{total} degenerate")
            print("\nDry run. Re-run with --apply.")
            return 0

        from app.models.sql.kb import KBRegistryDocument

        changed = 0
        for position, (document_id, total, bad) in enumerate(targets, start=1):
            document = db.get(KBRegistryDocument, document_id)
            if document is None or document.status != "ingested":
                continue
            metadata = dict(document.crawl_metadata or {})
            # Present-but-empty hash: "re-read this document", as opposed to a
            # legacy row that never recorded one.
            metadata["ingested_hash"] = None
            document.crawl_metadata = metadata
            try:
                outcome = service.ingest_document(db, instance, document, actor="maintenance")
                db.commit()
                changed += 1
                if position % 25 == 0 or position == len(targets):
                    print(f"  {position}/{len(targets)}  {document_id}: "
                          f"{bad} -> {outcome.get('chunks')} chunk(s)")
            except Exception as exc:  # one document must not stop the run
                db.rollback()
                print(f"  {document_id}: failed ({type(exc).__name__}: {exc})")

        print(f"\nRe-chunked {changed} document(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
