"""Bringing in documents that are not on a website.

Registering a source is the right path when the documents live somewhere the
crawler can reach. It is the wrong path when a curator already has the files — a
download bundle, a partner's zip of evaluations, a single report someone emailed.
Forcing those through a crawl would mean publishing them somewhere first.

An upload is therefore a **first-class alternative to a source**, not a special
case beside it. It creates (or reuses) a reference site that represents the
upload batch, so:

* the documents carry a real ``site_id`` and the per-source filter works on them
  exactly as it does on crawled ones;
* they enter the registry as **candidates** and wait for review, because an
  uploaded file is no more reviewed than a crawled one;
* content hashing, duplicate suppression and versioning are the same code path
  (``upsert_candidate``), so re-uploading a corrected file is a new version
  rather than a second row.

The site's URL uses the ``upload:`` scheme, which nothing tries to fetch. That is
load-bearing: a site whose URL cannot be crawled must never be handed to the
discovery worker, and ``is_upload_site`` is the single test for it.

Zip handling is bounded and defensive. An archive is untrusted input: it can
declare a million members, decompress to terabytes (a zip bomb), or contain names
like ``../../etc/passwd``. Nothing here writes an extracted file to disk — the
bytes are read in memory and only the text is kept — so a traversal name cannot
escape anywhere. The remaining risks are resource exhaustion, which the caps
below address, and a member count that would make the job look hung, which is
reported rather than silently truncated in the middle of a file.
"""

from __future__ import annotations

import io
import logging
import os
import re
import zipfile
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.sql.kb import KBInstance, KBReferenceSite, KBRegistryDocument
from app.services.kb import discovery
from app.services.kb.service import content_hash, upsert_candidate

log = logging.getLogger(__name__)

UPLOAD_SCHEME = "upload:"

# An archive is untrusted. These bounds are generous for a real document bundle
# and small enough that a zip bomb fails instead of exhausting the worker.
# An archive is untrusted. These bounds are generous enough for a real document
# bundle — "a large collection of documents" is the stated use case — and still
# small enough that a zip bomb fails instead of exhausting the worker.
#
# They are deliberately configurable, because the right ceiling is a property of
# the deployment's disk and of who is allowed to upload, not of the code. They are
# also *published* (GET …/upload-limits) so the UI can state the limit before
# someone spends ten minutes uploading something that will be refused.
MAX_MEMBERS = int(os.getenv("KB_UPLOAD_MAX_MEMBERS", "5000"))
MAX_TOTAL_BYTES = int(os.getenv("KB_UPLOAD_MAX_TOTAL_BYTES", str(8 * 1024 * 1024 * 1024)))
MAX_FILE_BYTES = int(os.getenv("KB_UPLOAD_MAX_FILE_BYTES", str(2 * 1024 * 1024 * 1024)))
# One request may carry several files; their combined size is capped too.
MAX_REQUEST_BYTES = MAX_TOTAL_BYTES


def limits() -> Dict[str, Any]:
    """What this deployment accepts, for the UI to state up front."""
    return {
        "max_file_bytes": MAX_FILE_BYTES,
        "max_total_bytes": MAX_TOTAL_BYTES,
        "max_members": MAX_MEMBERS,
        "max_request_bytes": MAX_REQUEST_BYTES,
    }

# Members that are never documents. macOS resource forks and Office lock files
# are the usual noise in a bundle someone zipped on a desktop.
JUNK_SUFFIXES = (".ds_store", "thumbs.db", ".lock")

# Extensions we can turn into text; anything else is reported, not silently kept.
SUPPORTED = {
    ".pdf", ".docx", ".doc", ".xlsx", ".ods", ".csv", ".txt", ".md",
    ".json", ".xml", ".html", ".htm", ".rtf", ".pptx", ".epub",
}

_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".rtf": "application/rtf",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".epub": "application/epub+zip",
}


def is_upload_site(site: Optional[KBReferenceSite]) -> bool:
    """Whether this 'site' is an upload batch rather than a crawl target."""
    return bool(site is not None and (site.url or "").startswith(UPLOAD_SCHEME))


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-") or "uploads"


def _safe_name(name: str) -> str:
    """A display name with any directory part removed.

    A zip can contain ``../../etc/passwd``; nothing is written to disk, but the
    name still ends up in a URL field and in a title, so only the last segment is
    kept.
    """
    base = name.replace("\\", "/").split("/")[-1].strip()
    return base or "file"


def _is_junk(name: str) -> bool:
    """Archive members that are never documents.

    Matched on the whole path: ``__MACOSX/`` and dot-files live in a directory,
    so testing only the basename would miss them.
    """
    lowered = name.lower().replace("\\", "/")
    if "/__macosx/" in lowered or lowered.startswith("__macosx/"):
        return True
    base = lowered.split("/")[-1]
    if base.startswith(".") or base.startswith("~$"):
        return True
    return base.endswith(JUNK_SUFFIXES)


def upload_site(
    db: Session,
    instance: KBInstance,
    name: Optional[str] = None,
    *,
    actor: str = "system",
) -> KBReferenceSite:
    """The reference site representing an upload batch, created on first use.

    Reused by name so a curator who uploads twice to "Partner evaluations" gets
    one source in the filter, not two.
    """
    label = (name or "").strip() or "Uploaded documents"
    slug = _slugify(label)
    url = f"{UPLOAD_SCHEME}{slug}"

    existing = (
        db.query(KBReferenceSite)
        .filter(KBReferenceSite.instance_id == instance.id, KBReferenceSite.url == url)
        .first()
    )
    if existing is not None:
        return existing

    site = KBReferenceSite(
        instance_id=instance.id,
        name=label,
        url=url,
        scope={"kind": "upload"},
        discovery_mode="one_shot",
        status="active",
    )
    db.add(site)
    db.flush()
    return site


def _members(filename: str, content: bytes) -> Tuple[List[Tuple[str, bytes]], List[str], Dict[str, Any]]:
    """Documents inside an upload: either the file itself, or a zip's members.

    Returns ``(members, problems, summary)``. A problem is a file that was seen
    and skipped, with the reason — an upload that quietly dropped half its bundle
    would be worse than one that refused it.
    """
    problems: List[str] = []
    summary: Dict[str, Any] = {}

    if not filename.lower().endswith(".zip"):
        return [(filename, content)], problems, summary

    members: List[Tuple[str, bytes]] = []
    total = 0
    skipped_junk = 0
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = [e for e in archive.infolist() if not e.is_dir()]
            summary["zip_entries"] = len(entries)
            if len(entries) > MAX_MEMBERS:
                problems.append(
                    f"archive has {len(entries)} files, more than the {MAX_MEMBERS} "
                    "allowed; upload it in parts"
                )
                return [], problems, summary

            for entry in entries:
                name = entry.filename
                if _is_junk(name):
                    skipped_junk += 1
                    continue
                ext = os.path.splitext(name)[1].lower()
                if ext not in SUPPORTED:
                    problems.append(f"{_safe_name(name)}: unsupported type ({ext or 'no extension'})")
                    continue
                if entry.file_size > MAX_FILE_BYTES:
                    problems.append(
                        f"{_safe_name(name)}: {entry.file_size // (1024 * 1024)} MB, over the "
                        f"{MAX_FILE_BYTES // (1024 * 1024)} MB per-file limit"
                    )
                    continue
                total += entry.file_size
                if total > MAX_TOTAL_BYTES:
                    problems.append(
                        f"archive expands beyond the {MAX_TOTAL_BYTES // (1024 * 1024)} MB limit; "
                        "upload it in parts"
                    )
                    break
                try:
                    with archive.open(entry) as handle:
                        # Read one byte over the declared size: a member that
                        # lies about its length is a decompression bomb.
                        data = handle.read(MAX_FILE_BYTES + 1)
                except Exception as exc:  # corrupt member, bad compression method
                    problems.append(f"{_safe_name(name)}: could not be read ({type(exc).__name__})")
                    continue
                if len(data) > MAX_FILE_BYTES:
                    problems.append(
                        f"{_safe_name(name)}: expands beyond the per-file limit"
                    )
                    continue
                members.append((name, data))
    except zipfile.BadZipFile:
        problems.append("not a readable zip archive")
        return [], problems, summary

    summary["skipped_junk"] = skipped_junk
    return members, problems, summary


def import_uploads(
    db: Session,
    instance: KBInstance,
    files: Iterable[Tuple[str, bytes]],
    *,
    source_name: Optional[str] = None,
    source_id: Optional[str] = None,
    actor: str = "system",
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Turn uploaded files into candidate documents against one upload source.

    ``source_id`` lets a curator add to an existing upload batch; otherwise a
    source is created or reused from ``source_name``.

    Every document enters as a **candidate**: an uploaded file is no more reviewed
    than a crawled one. Duplicates are suppressed by content hash, and a changed
    file under the same name becomes a new version — both handled by
    ``upsert_candidate``, so uploads and crawls cannot diverge on those rules.
    """
    if source_id:
        site = db.get(KBReferenceSite, source_id)
        if site is None or site.instance_id != instance.id:
            raise KeyError("Reference site not found")
        if not is_upload_site(site):
            raise ValueError("That source is a website; uploads need an upload source")
    else:
        site = upload_site(db, instance, source_name, actor=actor)

    created: List[Dict[str, Any]] = []
    duplicates = 0
    unreadable: List[str] = []
    problems: List[str] = []
    archive_summary: Dict[str, Any] = {}

    queue = list(files)
    for file_index, (filename, content) in enumerate(queue, start=1):
        if on_progress:
            on_progress(f"reading {_safe_name(filename)}", file_index - 1, len(queue))
        members, member_problems, summary = _members(filename, content or b"")
        problems.extend(member_problems)
        if summary:
            archive_summary.update(summary)

        for inner_name, data in members:
            ext = os.path.splitext(inner_name)[1].lower()
            display = _safe_name(inner_name)
            text, note = discovery.extract_binary_text(
                data, _CONTENT_TYPES.get(ext, ""), inner_name
            )
            if not (text or "").strip():
                reason = f"no text could be extracted ({note})" if note else "no text could be extracted"
                unreadable.append(f"{display}: {reason}")
                continue

            canonical = f"{site.url}/{display.replace(' ', '-')}"
            payload = {
                "url": canonical,
                "canonical_url": canonical,
                "title": os.path.splitext(display)[0],
                "content_type": _CONTENT_TYPES.get(ext, "application/octet-stream"),
                "content_text": text,
                "crawl_metadata": {
                    "kind": "upload",
                    "original_filename": display,
                    "extraction_note": note,
                    "bytes": len(data),
                    "uploaded_by": actor,
                },
            }
            # Was this exact content already registered? Asked before the upsert,
            # because the upsert returns the existing row on a duplicate — which
            # would otherwise be indistinguishable from a newly created one.
            digest = content_hash(text)
            already = (
                db.query(KBRegistryDocument.id)
                .filter(
                    KBRegistryDocument.instance_id == instance.id,
                    KBRegistryDocument.content_hash == digest,
                )
                .first()
                is not None
            )
            doc = upsert_candidate(db, instance, site, payload, actor=actor, commit=False)
            if already:
                duplicates += 1
            else:
                created.append(doc)

    db.commit()
    return {
        "site": site.as_dict(),
        "imported": len(created),
        "duplicates": duplicates,
        "documents": [doc.as_dict() for doc in created],
        "unreadable": unreadable,
        "problems": problems,
        **({"archive": archive_summary} if archive_summary else {}),
    }
