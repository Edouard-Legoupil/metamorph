"""Uploading documents as an alternative to crawling a source.

The interesting cases are all failure modes, because an upload is untrusted input
from someone's desktop: a zip that contains macOS junk, a corrupt member, an
archive that would expand forever, an unsupported file. Each must be reported by
name rather than silently dropped, because a curator who uploaded forty files and
got thirty-six has no way to know which four are missing.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import uploads


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance

    # Originals are kept on disk now, so every import needs somewhere to put them.
    # A deployment that cannot write there reports it per file (see
    # `store_original`), which is the right behaviour and would otherwise make
    # these tests fail for a reason that has nothing to do with what they test.
    monkeypatch.setenv("KB_ORIGINALS_DIR", str(tmp_path / "originals"))

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _zip(entries: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


TEXT = (
    "# Findings\n\nCoverage rose in 2024 by twelve percent across the region. "
    "Households reported better access to services than the previous year."
)


# ----------------------------------------------------------------------
# A single file
# ----------------------------------------------------------------------
def test_one_text_file_becomes_one_candidate(kb):
    db, instance = kb
    result = uploads.import_uploads(
        db, instance, [("report.md", TEXT.encode())], source_name="Partner bundle"
    )
    assert result["imported"] == 1
    assert result["documents"][0]["status"] == "candidate"
    assert result["site"]["url"].startswith("upload:")
    assert result["site"]["name"] == "Partner bundle"


def test_the_document_is_linked_to_the_upload_source(kb):
    """So the per-source filter works on uploads as it does on crawls."""
    db, instance = kb
    result = uploads.import_uploads(db, instance, [("a.txt", b"Some text here, enough to be content.")])
    site_id = result["site"]["id"]
    assert result["documents"][0]["site_id"] == site_id


def test_two_uploads_to_the_same_name_share_one_source(kb):
    db, instance = kb
    first = uploads.import_uploads(db, instance, [("a.txt", b"First document body text.")], source_name="Batches")
    second = uploads.import_uploads(db, instance, [("b.txt", b"Second document body text.")], source_name="Batches")
    assert first["site"]["id"] == second["site"]["id"]


def test_a_file_with_no_extractable_text_is_reported_not_registered(kb):
    db, instance = kb
    result = uploads.import_uploads(db, instance, [("empty.txt", b"   \n  ")])
    assert result["imported"] == 0
    assert any("empty.txt" in line for line in result["unreadable"])


def test_the_same_content_twice_is_a_duplicate_not_a_second_row(kb):
    db, instance = kb
    first = uploads.import_uploads(db, instance, [("a.txt", TEXT.encode())])
    second = uploads.import_uploads(db, instance, [("a.txt", TEXT.encode())])
    assert first["imported"] == 1
    assert second["imported"] == 0
    assert second["duplicates"] == 1


# ----------------------------------------------------------------------
# A zip
# ----------------------------------------------------------------------
def test_a_zip_yields_one_candidate_per_member(kb):
    db, instance = kb
    archive = _zip(
        {
            "reports/one.md": TEXT,
            "reports/two.md": TEXT + "\n\nA second report with different text.",
        }
    )
    result = uploads.import_uploads(db, instance, [("bundle.zip", archive)], source_name="Bundle")
    assert result["imported"] == 2
    assert {d["status"] for d in result["documents"]} == {"candidate"}


def test_macos_junk_is_skipped_without_a_complaint(kb):
    """A zip made on a desktop carries __MACOSX and .DS_Store; they are not errors."""
    db, instance = kb
    archive = _zip(
        {
            "__MACOSX/._report.md": b"resource fork",
            ".DS_Store": b"\x00\x00",
            "report.md": TEXT,
        }
    )
    result = uploads.import_uploads(db, instance, [("b.zip", archive)])
    assert result["imported"] == 1
    assert result["problems"] == []


def test_an_unsupported_member_is_named_in_the_problems(kb):
    db, instance = kb
    archive = _zip({"report.md": TEXT, "photo.png": b"\x89PNG"})
    result = uploads.import_uploads(db, instance, [("b.zip", archive)])
    assert result["imported"] == 1
    assert any("photo.png" in p for p in result["problems"])


def test_a_zip_bomb_member_is_refused_by_size(kb, monkeypatch):
    """A member that decompresses beyond the limit must not be read in full."""
    monkeypatch.setattr(uploads, "MAX_MEMBER_BYTES", 1024)
    db, instance = kb
    archive = _zip({"big.txt": b"x" * 5000})
    result = uploads.import_uploads(db, instance, [("b.zip", archive)])
    assert result["imported"] == 0
    assert any("big.txt" in p for p in result["problems"])


def test_too_many_members_is_refused_with_a_usable_message(kb, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_MEMBERS", 3)
    db, instance = kb
    archive = _zip({f"{i}.txt": b"text body here" for i in range(5)})
    result = uploads.import_uploads(db, instance, [("b.zip", archive)])
    assert result["imported"] == 0
    assert any("more than the 3 allowed" in p for p in result["problems"])


def test_a_corrupt_zip_is_reported_not_raised(kb):
    db, instance = kb
    result = uploads.import_uploads(db, instance, [("broken.zip", b"not a zip at all")])
    assert result["imported"] == 0
    assert "not a readable zip archive" in result["problems"]


def test_a_path_traversal_member_name_is_stripped(kb):
    """Nothing is written to disk, but the name reaches a URL and a title."""
    db, instance = kb
    archive = _zip({"../../etc/passwd.txt": TEXT})
    result = uploads.import_uploads(db, instance, [("b.zip", archive)])
    assert result["imported"] == 1
    doc = result["documents"][0]
    assert ".." not in doc["canonical_url"]
    assert doc["canonical_url"] == "upload:uploaded-documents/passwd.txt"
    assert doc["title"] == "passwd"


# ----------------------------------------------------------------------
# Sources
# ----------------------------------------------------------------------
def test_an_upload_source_is_recognised_and_never_crawled(kb):
    db, instance = kb
    result = uploads.import_uploads(db, instance, [("a.txt", TEXT.encode())], source_name="Up")
    from app.models.sql.kb import KBReferenceSite

    site = db.get(KBReferenceSite, result["site"]["id"])
    assert uploads.is_upload_site(site) is True


def test_adding_to_a_website_source_is_refused(kb):
    db, instance = kb
    from app.models.sql.kb import KBReferenceSite

    site = KBReferenceSite(instance_id=instance.id, name="Site", url="https://site.example/")
    db.add(site)
    db.commit()
    with pytest.raises(ValueError, match="is a website"):
        uploads.import_uploads(db, instance, [("a.txt", TEXT.encode())], source_id=site.id)


def test_uploading_to_a_missing_source_is_a_key_error(kb):
    db, instance = kb
    with pytest.raises(KeyError):
        uploads.import_uploads(db, instance, [("a.txt", TEXT.encode())], source_id="nope")
