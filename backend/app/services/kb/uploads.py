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

import logging
import os
import re
import shutil
import zipfile
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import runtime_settings
from app.models.sql.kb import KBInstance, KBReferenceSite, KBRegistryDocument
from app.services.kb import discovery
from app.services.kb import service
from app.services.kb.service import content_hash, upsert_candidate

log = logging.getLogger(__name__)

UPLOAD_SCHEME = "upload:"


def originals_dir(instance_id: str) -> str:
    """Where an instance's uploaded files are kept after import.

    They used to be discarded: the bytes were parsed from a temp directory and
    the directory was removed, so the registry held the text and nothing else.
    Two consequences, both reported by a curator: the original could not be
    opened, and a document that needed re-conversion could not be re-converted
    because the file it came from no longer existed anywhere.

    ``KB_ORIGINALS_DIR`` (mounted at ``/app/uploads`` in the deployed unit) holds
    one directory per instance, and inside it one file per document named by the
    first 32 characters of its content hash. Content-addressed on purpose: the
    same PDF uploaded twice is one file, and a re-upload of changed bytes is a
    new file rather than an overwrite of the evidence.
    """
    base = os.getenv("KB_ORIGINALS_DIR") or "/app/uploads"
    path = os.path.join(base, instance_id)
    os.makedirs(path, exist_ok=True)
    return path


def store_original(
    instance_id: str, digest: str, filename: str, data: bytes
) -> str:
    """Keep one uploaded file, and return its path and stored name.

    Returns a relative name (``<hash>.<ext>``) so the record survives the
    directory being moved or mounted somewhere else; the absolute path is derived
    at read time from ``originals_dir``.
    """
    suffix = os.path.splitext(filename)[1].lower()
    # Only a plain extension survives sanitisation; anything odd is dropped rather
    # than trusted into a filename.
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix or ""):
        suffix = ""
    stored = f"{digest[:32]}{suffix}"
    path = os.path.join(originals_dir(instance_id), stored)
    if not os.path.exists(path):
        # Write to a temporary name and rename, so a crash mid-write cannot leave a
        # truncated file that looks like the original.
        temporary = f"{path}.part"
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    return stored


def original_path(instance_id: str, stored_name: str) -> Optional[str]:
    """Absolute path of a retained original, or None when it is not there."""
    if not stored_name:
        return None
    candidate = os.path.join(originals_dir(instance_id), os.path.basename(stored_name))
    return candidate if os.path.exists(candidate) else None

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
# Two different ceilings, which were previously one — and that made the stated
# use case impossible. "A large collection of documents" is normally a **zip**,
# and a zip is a single uploaded file: with a 2 GB per-file limit, a 5 GB archive
# could never be accepted however generous the total was.
#
#   MAX_UPLOAD_BYTES  one file as the browser sends it (a zip may be this large)
#   MAX_MEMBER_BYTES  one document extracted from that archive
MAX_UPLOAD_BYTES = int(
    os.getenv("KB_UPLOAD_MAX_FILE_BYTES", str(8 * 1024 * 1024 * 1024))
)
MAX_MEMBER_BYTES = int(os.getenv("KB_UPLOAD_MAX_MEMBER_BYTES", str(2 * 1024 * 1024 * 1024)))
# One request may carry several files; their combined size is capped too.
MAX_REQUEST_BYTES = MAX_TOTAL_BYTES


def _refresh_settings() -> None:
    global MAX_MEMBERS, MAX_TOTAL_BYTES, MAX_UPLOAD_BYTES, MAX_MEMBER_BYTES, MAX_REQUEST_BYTES
    MAX_MEMBERS = runtime_settings.get_int("KB_UPLOAD_MAX_MEMBERS", 5000)
    MAX_TOTAL_BYTES = runtime_settings.get_int("KB_UPLOAD_MAX_TOTAL_BYTES", 8 * 1024 ** 3)
    MAX_UPLOAD_BYTES = runtime_settings.get_int("KB_UPLOAD_MAX_FILE_BYTES", 8 * 1024 ** 3)
    MAX_MEMBER_BYTES = runtime_settings.get_int("KB_UPLOAD_MAX_MEMBER_BYTES", 2 * 1024 ** 3)
    MAX_REQUEST_BYTES = MAX_TOTAL_BYTES


runtime_settings.register(_refresh_settings)


def limits() -> Dict[str, Any]:
    """What this deployment accepts, for the UI to state up front.

    ``max_file_bytes`` is the size of one **uploaded** file — a zip included —
    and ``max_member_bytes`` is the size of one document inside it. The UI needs
    both to explain a refusal correctly: "your zip is too large" and "a document
    inside your zip is too large" have different fixes.
    """
    return {
        "max_file_bytes": MAX_UPLOAD_BYTES,
        "max_member_bytes": MAX_MEMBER_BYTES,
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
    # The lookup above cannot be the whole story: two uploads running at the same
    # time both miss it and both insert, which is how two "Shape" references came
    # to exist over the same `upload:shape` URL. The unique constraint on
    # (instance_id, url) is the real invariant, so losing that race means "the
    # other worker just created it" — reuse theirs, inside a savepoint so the
    # failed INSERT does not abort the upload transaction.
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        if site in db:
            db.expunge(site)
        raced = (
            db.query(KBReferenceSite)
            .filter(KBReferenceSite.instance_id == instance.id, KBReferenceSite.url == url)
            .first()
        )
        if raced is None:  # not the duplicate we assumed; do not hide it
            raise
        return raced
    return site


def _is_zip(filename: str) -> bool:
    return filename.lower().endswith(".zip")


def _plan(filename: str, path: str) -> Tuple[List[Any], List[str], Dict[str, Any]]:
    """What is inside this upload, decided without decompressing it.

    Returns ``(entries, problems, summary)`` where an entry is the zip member
    object or ``None`` for a single file. Reading only the archive's central
    directory means the work list and its size are known before a byte is
    extracted — which is what lets the job report "12 of 340" from the start
    instead of guessing.
    """
    problems: List[str] = []
    summary: Dict[str, Any] = {}

    if not _is_zip(filename):
        return [None], problems, summary

    try:
        with zipfile.ZipFile(path) as archive:
            entries: List[Any] = []
            declared = [e for e in archive.infolist() if not e.is_dir()]
            summary["zip_entries"] = len(declared)
            if len(declared) > MAX_MEMBERS:
                problems.append(
                    f"archive has {len(declared)} files, more than the {MAX_MEMBERS} "
                    "allowed; upload it in parts"
                )
                return [], problems, summary

            total = 0
            skipped_junk = 0
            for entry in declared:
                name = entry.filename
                if _is_junk(name):
                    skipped_junk += 1
                    continue
                ext = os.path.splitext(name)[1].lower()
                if ext not in SUPPORTED:
                    problems.append(
                        f"{_safe_name(name)}: unsupported type ({ext or 'no extension'})"
                    )
                    continue
                if entry.file_size > MAX_MEMBER_BYTES:
                    problems.append(
                        f"{_safe_name(name)}: {entry.file_size // (1024 * 1024)} MB, over the "
                        f"{MAX_MEMBER_BYTES // (1024 * 1024)} MB per-document limit"
                    )
                    continue
                total += entry.file_size
                if total > MAX_TOTAL_BYTES:
                    problems.append(
                        f"archive expands beyond the {MAX_TOTAL_BYTES // (1024 * 1024)} MB "
                        "limit; upload it in parts"
                    )
                    break
                entries.append(entry)

            summary["skipped_junk"] = skipped_junk
            return entries, problems, summary
    except zipfile.BadZipFile:
        problems.append("not a readable zip archive")
        return [], problems, summary


def _read_one(filename: str, path: str, entry: Any) -> Tuple[str, bytes]:
    """The bytes of one document — the file itself, or one zip member.

    One document in memory at a time is the whole point. Reading a 5 GB archive
    into a bytes object, then every member into memory beside it, is how an upload
    turns into swap.
    """
    if entry is None:
        with open(path, "rb") as handle:
            return filename, handle.read(MAX_MEMBER_BYTES + 1)
    with zipfile.ZipFile(path) as archive:
        with archive.open(entry) as handle:
            # One byte over the declared size: a member that lies about its
            # length is a decompression bomb.
            return entry.filename, handle.read(MAX_MEMBER_BYTES + 1)


def _members(filename: str, content: bytes) -> Tuple[List[Tuple[str, bytes]], List[str], Dict[str, Any]]:
    """In-memory variant, kept for callers that already hold the bytes (tests).

    The production path uses ``_plan``/``_read_one`` so that a large archive is
    never held in memory; this exists so a small buffer stays convenient.
    """
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".zip" if _is_zip(filename) else "", delete=False) as handle:
        handle.write(content)
        path = handle.name
    try:
        entries, problems, summary = _plan(filename, path)
        members = [_read_one(filename, path, entry) for entry in entries]
        return members, problems, summary
    finally:
        os.unlink(path)


def import_uploads(
    db: Session,
    instance: KBInstance,
    files: Iterable[Tuple[str, Any]],
    *,
    source_name: Optional[str] = None,
    source_id: Optional[str] = None,
    actor: str = "system",
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Turn uploaded files into candidate documents against one upload source.

    ``files`` is a sequence of ``(display name, path or bytes)``. A **path** is
    preferred and is what the API passes: a 5 GB archive opened by path streams,
    while the same archive passed as bytes is 5 GB of resident memory before any
    extraction begins. Bytes are still accepted for tests and small callers.

    Everything enters as a **candidate**: an uploaded file is no more reviewed
    than a crawled one. Duplicates are suppressed by content hash and a changed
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
    upgraded = 0
    unreadable: List[str] = []
    problems: List[str] = []
    archive_summary: Dict[str, Any] = {}

    # Byte callers are materialised once, in a temp directory cleaned up at the
    # end. Path callers — which is what the API passes — are used as they are.
    import tempfile

    scratch = tempfile.mkdtemp(prefix="kb-upload-")
    resolved: List[Tuple[str, str]] = []
    index = 0
    total_work = 0
    try:
        for position, (display, source) in enumerate(files):
            if isinstance(source, (bytes, bytearray)):
                path = os.path.join(scratch, f"{position}-{_safe_name(display)}")
                with open(path, "wb") as handle:
                    handle.write(bytes(source))
            else:
                path = str(source)
            resolved.append((display, path))

        # Plan every upload first: the archive's central directory is cheap to
        # read and gives the real work count, so the job can say "0 of 340" from
        # the start rather than guessing.
        planned: List[Tuple[str, str, List[Any]]] = []
        for display, path in resolved:
            entries, plan_problems, summary = _plan(display, path)
            problems.extend(plan_problems)
            if summary:
                archive_summary.update(summary)
            planned.append((display, path, entries))
            total_work += len(entries)

        if on_progress:
            on_progress(f"{total_work} document(s) to import", 0, total_work)

        for display, path, entries in planned:
            for entry in entries:
                member_name, data = _read_one(display, path, entry)
                index += 1
                shown = _safe_name(member_name)
                if on_progress:
                    on_progress(f"reading {shown}", index - 1, total_work)

                ext = os.path.splitext(member_name)[1].lower()
                if len(data) > MAX_MEMBER_BYTES:
                    problems.append(f"{shown}: expands beyond the per-document limit")
                    continue
                text, parser_used, note = discovery.extract_binary_markdown(
                    data, _CONTENT_TYPES.get(ext, ""), member_name
                )
                # The file's size, captured before `data` is released. `bytes`
                # means the size of the thing that was ingested everywhere else
                # in the registry — a crawl records the response body — so storing
                # the extracted text length here made an upload report "9 KB" for
                # a 200 KB PDF, and the UI then labelled it "9 KB page".
                file_bytes = len(data)
                text_bytes = len(text or "")
                # The hash is needed before the bytes are released: it names the
                # retained original and identifies the document.
                digest = content_hash(text)
                # Keep the file itself. Without this the registry holds the text
                # and nothing else, so the original cannot be opened and a
                # document that needs re-conversion cannot be re-converted — the
                # bytes it came from existed only in a temp directory that was
                # deleted at the end of the import.
                stored_name: Optional[str] = None
                try:
                    stored_name = store_original(instance.id, digest, shown, data)
                except OSError as exc:  # a full disk must not lose the document
                    problems.append(f"{shown}: original not retained ({type(exc).__name__})")
                    log.warning("could not retain the original for %s: %s", shown, exc)

                canonical = f"{site.url}/{shown.replace(' ', '-')}"
                content_type = _CONTENT_TYPES.get(ext, "application/octet-stream")

                # Re-uploading a file that is already registered: if the existing
                # document was ingested by a converter that kept no structure,
                # this upload is the only way to repair it — so upgrade in place
                # rather than creating a second version of the same file.
                #
                # Matched by canonical URL, not by hash: the new converter
                # produces different text, so the hash differs too, and a
                # hash lookup would treat the same file as a new version and
                # leave it `stale` for someone to validate by hand.
                existing_same_name = (
                    db.query(KBRegistryDocument)
                    .filter(
                        KBRegistryDocument.instance_id == instance.id,
                        KBRegistryDocument.canonical_url == canonical,
                    )
                    .first()
                )
                if (
                    existing_same_name is not None
                    and service.needs_reconversion(existing_same_name)
                ):
                    try:
                        # Not wrapped in a savepoint: re-conversion commits (it
                        # re-ingests, which has its own transaction), and
                        # committing inside a savepoint invalidates it. A failure
                        # rolls the whole attempt back instead, leaving the
                        # document exactly as it was.
                        outcome = service.upgrade_from_original(
                            db,
                            instance,
                            existing_same_name,
                            data,
                            shown,
                            content_type,
                            stored_name=stored_name,
                            actor=actor,
                        )
                        if outcome.get("upgraded"):
                            upgraded += 1
                            del data
                            continue
                    except Exception as exc:  # noqa: BLE001 - one file, not the batch
                        db.rollback()
                        problems.append(
                            f"{shown}: could not be re-converted ({type(exc).__name__})"
                        )
                        log.warning("upgrade of %s failed: %s", shown, exc)
                # Released before the next member is read: one document in memory
                # at a time is the point of streaming.
                del data
                if not (text or "").strip():
                    reason = (
                        f"no text could be extracted ({note})"
                        if note
                        else "no text could be extracted"
                    )
                    unreadable.append(f"{shown}: {reason}")
                    continue

                canonical = f"{site.url}/{shown.replace(' ', '-')}"
                payload = {
                    "url": canonical,
                    "canonical_url": canonical,
                    "title": os.path.splitext(shown)[0],
                    "content_type": content_type,
                    "content_text": text,
                    "content_hash": digest,
                    "crawl_metadata": {
                        "kind": "upload",
                        # The name the file was uploaded under. This is the
                        # "original file label": a curator looking for the source
                        # of a document should see the name they gave it, not a
                        # slug derived from the title.
                        "original_filename": shown,
                        "link_text": shown,
                        "originals_path": stored_name,
                        "extraction_note": note,
                        "parser_used": parser_used,
                        "bytes": file_bytes,
                        "text_bytes": text_bytes,
                        "uploaded_by": actor,
                    },
                }
                # One document's failure must not discard the others. A 2000-file
                # archive whose forty-first member has an unrepresentable
                # character used to roll the whole import back — nothing recorded,
                # and the curator saw a failed job with no documents.
                #
                # A savepoint does that: the failing document is rolled back
                # alone, is reported by name, and the rest commit.
                try:
                    with db.begin_nested():
                        # `digest` was computed above, before the bytes were
                        # released: the retained original is named after it, so
                        # the two must be the same value.
                        already = (
                            db.query(KBRegistryDocument.id)
                            .filter(
                                KBRegistryDocument.instance_id == instance.id,
                                KBRegistryDocument.content_hash == digest,
                            )
                            .first()
                            is not None
                        )
                        doc = upsert_candidate(
                            db, instance, site, payload, actor=actor, commit=False
                        )
                    if already:
                        duplicates += 1
                    else:
                        created.append(doc)
                except Exception as exc:  # noqa: BLE001 - one file, not the batch
                    problems.append(f"{shown}: could not be saved ({type(exc).__name__})")
                    log.warning("upload member %s failed: %s", shown, exc)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if on_progress:
        on_progress("saving", total_work, total_work)

    db.commit()
    return {
        "site": site.as_dict(),
        "imported": len(created),
        "duplicates": duplicates,
        "upgraded": upgraded,
        "documents": [doc.as_dict() for doc in created],
        "unreadable": unreadable,
        "problems": problems,
        **({"archive": archive_summary} if archive_summary else {}),
    }
