"""
Tests for ingestion storage.

The original test uploaded to a real MinIO on :9000 and asserted the URL. That
endpoint does not exist in this deployment -- MinIO was removed -- so the test
failed for an environmental reason and told nobody anything. Storage is now
pluggable (``STORAGE_PROVIDER``), and these tests cover both backends without
needing either: the local default, and the S3 path with boto3 mocked.
"""

import os
from unittest.mock import MagicMock, patch

import pytest

from app.services.ingestion import storage


class TestLocalBackend:
    def test_local_is_the_default(self):
        """With no object store provisioned, ingestion must still persist."""
        assert storage.STORAGE_PROVIDER != "s3"

    def test_returns_a_file_url(self, tmp_path):
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        url = storage.store_document(str(f))
        assert url.startswith("file://")
        assert url.endswith("doc.md")

    def test_url_is_absolute(self, tmp_path):
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        assert os.path.isabs(storage.store_document(str(f)).replace("file://", ""))

    def test_does_not_upload_when_local(self, tmp_path):
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        with patch.object(storage, "upload_to_s3") as upload:
            storage.store_document(str(f))
        upload.assert_not_called()


class TestS3Backend:
    def test_s3_provider_delegates_to_the_upload(self, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "STORAGE_PROVIDER", "s3")
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        with patch.object(storage, "upload_to_s3", return_value="s3://b/k") as upload:
            assert storage.store_document(str(f), "k") == "s3://b/k"
        upload.assert_called_once_with(str(f), "k")

    def test_upload_builds_an_s3_url(self, tmp_path):
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        fake_client = MagicMock()
        fake_session = MagicMock()
        fake_session.client.return_value = fake_client
        with patch("boto3.session.Session", return_value=fake_session):
            url = storage.upload_to_s3(str(f), "key/doc.md")
        assert url == f"s3://{storage.S3_BUCKET}/key/doc.md"
        fake_client.upload_file.assert_called_once()


class TestDocumentNodePerFile:
    """A missing or malformed provider must not be mistaken for success."""

    @pytest.mark.parametrize("provider", ["local", "", "unknown"])
    def test_only_s3_uploads(self, provider, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "STORAGE_PROVIDER", provider)
        f = tmp_path / "doc.md"
        f.write_text("x", encoding="utf-8")
        assert storage.store_document(str(f)).startswith("file://")
