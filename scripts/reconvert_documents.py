#!/usr/bin/env python3
"""Re-convert crawled documents from their source URLs.

Every document ingested before the Markdown converters existed holds text that was
flattened to one line: `_clean` collapsed every run of whitespace, newlines
included. Chunking splits on `## `, extraction reads `#`/`|`/`- `, section typing
classifies by heading — against a flattened blob they could only ever answer
"other".

Uploads are repaired by re-uploading the file (their original was never kept). This
repairs the *crawled* ones, whose "original" is a URL and can be fetched again.

Every fetch goes through the same guards as a crawl — outbound policy, robots.txt,
the site's crawl profile, its crawl-delay — because this is a request to someone
else's server and re-reading a document we already hold is not a licence to
hammer it. A robots denial is reported, never worked around.

Dry run by default; it fetches nothing and only reports what it would do. With
`--apply` it re-fetches, re-converts, and re-ingests in place: same document id,
same sources, same place in the registry.

    python scripts/reconvert_documents.py --instance kbi_… --apply
    python scripts/reconvert_documents.py --instance kbi_… --apply --status ingested --limit 20
"""

from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.database import init_db  # noqa: E402
from app.models.sql.kb import KBInstance, KBRegistryDocument  # noqa: E402
from app.services.kb import service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def candidates_for(instance_id: str, *, statuses, limit):
    """Documents worth re-fetching, with the reason each one is a candidate."""
    out = []
    for status in statuses:
        with instance_session(instance_id) as (_local, db):
            query = (
                db.query(KBRegistryDocument)
                .filter(
                    KBRegistryDocument.instance_id == instance_id,
                    KBRegistryDocument.status == status,
                    KBRegistryDocument.canonical_url.like("http%"),
                )
                .order_by(KBRegistryDocument.discovered_at.asc())
            )
            for row in query.all():
                if not service.needs_reconversion(row):
                    continue
                out.append((row.id, row.title, row.canonical_url))
                # The cap is on the whole run, not on each status: `--limit 2` must
                # mean two documents, not two per status.
                if limit and len(out) >= limit:
                    return out
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="KB instance id (kbi_…)")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Fetch and re-convert. Without this, only report what would be done.",
    )
    parser.add_argument(
        "--status",
        action="append",
        choices=["ingested", "candidate", "validated", "stale"],
        help="Status to re-convert; may be repeated. Default: ingested and candidate.",
    )
    parser.add_argument("--limit", type=int, default=0, help="Stop after N documents.")
    args = parser.parse_args()

    statuses = args.status or ["ingested", "candidate"]
    init_db()

    pending = candidates_for(args.instance, statuses=statuses, limit=args.limit)
    print(f"instance  : {args.instance}")
    print(f"statuses  : {', '.join(statuses)}")
    print(f"to convert: {len(pending)}")
    if not pending:
        return 0
    if not args.apply:
        for doc_id, title, url in pending[:40]:
            print(f"  - {doc_id}  {str(title)[:50]:50}  {url[:70]}")
        if len(pending) > 40:
            print(f"  … and {len(pending) - 40} more")
        print("\nNothing was fetched. Re-run with --apply to re-convert.")
        return 2

    converted = 0
    unchanged = 0
    failed = 0
    for index, (doc_id, title, url) in enumerate(pending, start=1):
        with instance_session(args.instance) as (local, db):
            document = db.get(KBRegistryDocument, doc_id)
            if document is None:
                continue
            try:
                outcome = service.reconvert_from_source(
                    db, local, document, actor="maintenance"
                )
            except Exception as exc:  # one document must not stop the run
                db.rollback()
                failed += 1
                print(f"[{index}/{len(pending)}] {doc_id} raised {type(exc).__name__}: {exc}"[:200])
                continue
        if outcome.get("upgraded"):
            converted += 1
            print(
                f"[{index}/{len(pending)}] ok   {doc_id}  "
                f"{outcome['previous_text_bytes']} → {outcome['text_bytes']} chars  "
                f"({outcome['parser_used']})"
            )
        elif outcome.get("error"):
            failed += 1
            print(f"[{index}/{len(pending)}] skip {doc_id}  {outcome['error']}"[:200])
        else:
            unchanged += 1
            print(f"[{index}/{len(pending)}] none {doc_id}  {outcome.get('reason')}"[:200])

    print(
        f"\nconverted: {converted} | unchanged: {unchanged} | failed: {failed} "
        f"| total: {len(pending)}"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
