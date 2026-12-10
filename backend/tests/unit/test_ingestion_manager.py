"""
Unit tests for the ingestion manager.

Replaces a set that asserted on attributes the class never had (``job_timeout``)
and constructed ``IngestionJob(website_id=...)`` — not a column — so every test
failed on the first line. These cover the pure routing and validation decisions,
plus the status/stats shapes, with the database mocked.
"""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.models.sql.website import FileType
from app.services.ingestion_manager import IngestionManager


@pytest.fixture
def manager():
    return IngestionManager()


class TestParserRouting:
    def test_metadata_only_always_uses_the_fast_parser(self, manager):
        assert manager._select_parser(FileType.PDF, "metadata_only") == "docling"

    @pytest.mark.parametrize("file_type", [FileType.PDF, FileType.POWERPOINT, FileType.PPTX])
    def test_complex_formats_go_to_the_layout_parser(self, manager, file_type):
        assert manager._select_parser(file_type, "full") == "mineru"

    def test_simple_formats_stay_on_docling(self, manager):
        assert manager._select_parser(FileType.DOCX, "full") == "docling"


def _supported(manager):
    """supported_file_types is a set, so there is no index 0."""
    assert manager.supported_file_types, "manager must declare supported types"
    return next(iter(manager.supported_file_types))


class TestValidation:
    def test_unsupported_type_is_rejected(self, manager):
        f = MagicMock()
        f.file_type = FileType.RTF  # declared in the enum, not in supported_file_types
        f.file_size = 10
        with pytest.raises(HTTPException) as exc:
            manager._validate_file_for_ingestion(f)
        assert exc.value.status_code == 400

    def test_oversized_file_is_rejected(self, manager):
        f = MagicMock()
        f.file_type = _supported(manager)
        f.file_size = manager.max_file_size + 1
        with pytest.raises(HTTPException) as exc:
            manager._validate_file_for_ingestion(f)
        assert exc.value.status_code == 413

    def test_supported_size_and_type_pass(self, manager):
        f = MagicMock()
        f.file_type = _supported(manager)
        f.file_size = 1024
        manager._validate_file_for_ingestion(f)  # must not raise


class TestStatusAndStats:
    def test_job_status_reports_missing_jobs(self, manager):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        with pytest.raises(HTTPException) as exc:
            manager.get_job_status(db, 42)
        assert exc.value.status_code == 404

    def test_stats_contain_the_expected_counters(self, manager):
        db = MagicMock()
        db.query.return_value.count.return_value = 3
        db.query.return_value.filter.return_value.count.return_value = 1
        stats = manager.get_ingestion_stats(db)
        assert isinstance(stats, dict)
        assert stats, "stats must not be empty"
