"""
Unit tests for the ingestion log service.

Replaces a set that referenced an undefined ``log_entry`` name and asserted exact
line counts against a shared /tmp directory, so results depended on what had run
before. These use an isolated log directory per test.
"""

import json
from pathlib import Path

import pytest

from app.services.ingestion_logs import IngestionLog, IngestionLogsService


@pytest.fixture
def service(tmp_path):
    svc = IngestionLogsService()
    svc.logs_dir = tmp_path
    svc.logs_dir.mkdir(exist_ok=True)
    return svc


class TestLogRecord:
    def test_dict_contains_the_identity_fields(self):
        entry = IngestionLog(job_id=7, timestamp="t", level="INFO", message="m")
        d = entry.to_dict()
        assert d["job_id"] == 7
        assert d["level"] == "INFO"
        assert d["message"] == "m"

    def test_context_defaults_to_an_empty_mapping(self):
        assert IngestionLog(1, "t", "INFO", "m").context == {}

    def test_json_round_trips(self):
        entry = IngestionLog(1, "t", "INFO", "m", {"file": "a.pdf"})
        assert json.loads(entry.to_json())["context"]["file"] == "a.pdf"


class TestWriting:
    def test_a_message_creates_a_job_log_file(self, service):
        service.log_message(1, "INFO", "started")
        assert (service.logs_dir / "job_1.log").exists()

    def test_messages_accumulate(self, service):
        service.log_message(2, "INFO", "one")
        service.log_message(2, "INFO", "two")
        content = (service.logs_dir / "job_2.log").read_text()
        assert content.count("\n") >= 2
        assert "one" in content and "two" in content

    def test_jobs_are_isolated(self, service):
        service.log_message(1, "INFO", "job one")
        service.log_message(2, "INFO", "job two")
        assert "job one" in (service.logs_dir / "job_1.log").read_text()
        assert "job one" not in (service.logs_dir / "job_2.log").read_text()


class TestReading:
    def test_job_content_reads_back(self, service):
        service.log_message(3, "WARN", "careful")
        assert "careful" in service.get_job_log_file_content(3)

    def test_missing_job_says_so(self, service):
        """Returning '' would look like an empty log rather than an absent one."""
        assert "No logs found" in service.get_job_log_file_content(999)

    def test_download_returns_path_and_suggested_filename(self, service):
        service.log_message(4, "INFO", "payload")
        path, suggested = service.download_job_logs(4)
        assert Path(path).exists()
        assert "payload" in Path(path).read_text()
        assert suggested.startswith("ingestion_job_4_")
        assert suggested.endswith(".log")

    def test_download_of_a_missing_job_is_a_404(self, service):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            service.download_job_logs(999)
        assert exc.value.status_code == 404

    def test_clear_removes_the_job_log(self, service):
        service.log_message(5, "INFO", "gone soon")
        service.clear_job_logs(5)
        assert not (service.logs_dir / "job_5.log").exists()

    def test_summary_lists_existing_jobs(self, service):
        service.log_message(6, "INFO", "a")
        service.log_message(7, "INFO", "b")
        summary = service.get_all_job_logs_summary()
        ids = {row.get("job_id") for row in summary}
        assert {6, 7} <= ids
