"""
Unit tests for scheduler behaviour that does not need a database.

Complements ``test_scheduling_sessions.py`` (which covers the session-ownership
regression). This file replaces a set that asserted on methods that never existed
— ``add_website_schedule``, ``_validate_frequency``, ``_validate_time_format``,
``change_detection_enabled`` — and therefore failed on every attribute.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.services.scheduling_service import SchedulingService, _now


@pytest.fixture
def service():
    with patch("app.services.scheduling_service.BackgroundScheduler"):
        svc = SchedulingService()
    svc.scheduler = MagicMock()
    return svc


class TestTriggers:
    @pytest.mark.parametrize("frequency", ["hourly", "daily", "weekly", "monthly"])
    def test_supported_frequencies_produce_a_trigger(self, service, frequency):
        assert service._get_interval_trigger(frequency) is not None

    def test_unsupported_frequency_raises(self, service):
        with pytest.raises(ValueError):
            service._get_interval_trigger("fortnightly")

    def test_cron_trigger_rejects_manual(self, service):
        with pytest.raises(ValueError):
            service._get_cron_trigger("manual")


class TestNextScrapeTime:
    def test_never_scraped_means_soon(self, service):
        nxt = service._calculate_next_scrape_time("daily", None)
        assert nxt > _now()
        assert nxt - _now() <= timedelta(minutes=10)

    @pytest.mark.parametrize(
        "frequency,delta",
        [
            ("hourly", timedelta(hours=1)),
            ("daily", timedelta(days=1)),
            ("weekly", timedelta(weeks=1)),
        ],
    )
    def test_next_run_follows_the_frequency(self, service, frequency, delta):
        last = _now()
        nxt = service._calculate_next_scrape_time(frequency, last)
        assert abs((nxt - last) - delta) < timedelta(seconds=1)

    def test_past_schedule_rolls_forward(self, service):
        """A site last scraped a year ago must not be scheduled in the past."""
        stale = _now() - timedelta(days=365)
        assert service._calculate_next_scrape_time("daily", stale) > _now()


class TestValidation:
    def test_inactive_website_cannot_be_scheduled(self, service):
        from app.models.sql.website import WebsiteStatus

        website = MagicMock(status=WebsiteStatus.PAUSED, scrape_frequency="daily")
        with pytest.raises(HTTPException) as exc:
            service._validate_website_for_scheduling(website)
        assert exc.value.status_code == 400

    def test_unknown_frequency_is_rejected(self, service):
        from app.models.sql.website import WebsiteStatus

        website = MagicMock(status=WebsiteStatus.ACTIVE, scrape_frequency="whenever")
        with pytest.raises(HTTPException) as exc:
            service._validate_website_for_scheduling(website)
        assert "Unsupported scrape frequency" in exc.value.detail

    def test_active_website_with_known_frequency_passes(self, service):
        from app.models.sql.website import WebsiteStatus

        website = MagicMock(status=WebsiteStatus.ACTIVE, scrape_frequency="daily")
        service._validate_website_for_scheduling(website)  # must not raise


class TestCancelAndQuery:
    def test_cancel_removes_the_job_and_the_tracking_entry(self, service):
        service.scheduler.get_job.return_value = MagicMock()
        service.active_jobs[3] = "website_3_scrape"
        service.cancel_website_schedule(3)
        service.scheduler.remove_job.assert_called_once_with("website_3_scrape")
        assert 3 not in service.active_jobs

    def test_cancel_of_an_unknown_site_is_not_an_error(self, service):
        service.scheduler.get_job.return_value = None
        assert service.cancel_website_schedule(99)["success"] is True

    def test_get_schedule_reports_scheduled(self, service):
        service.scheduler.get_job.return_value = MagicMock(
            next_run_time=_now(), trigger="interval"
        )
        assert service.get_website_schedule(1)["scheduled"] is True

    def test_get_schedule_reports_absent(self, service):
        service.scheduler.get_job.return_value = None
        assert service.get_website_schedule(1)["scheduled"] is False

    def test_get_all_schedules_maps_jobs(self, service):
        job = MagicMock(id="website_1_scrape", next_run_time=_now(), trigger="t")
        service.scheduler.get_jobs.return_value = [job]
        rows = service.get_all_schedules()
        assert rows[0]["job_id"] == "website_1_scrape"
        assert rows[0]["pending"] is True


class TestPauseResume:
    def test_pause_calls_the_scheduler(self, service):
        service.pause_all_schedules()
        service.scheduler.pause.assert_called_once()

    def test_resume_calls_the_scheduler(self, service):
        service.resume_all_schedules()
        service.scheduler.resume.assert_called_once()


class TestStats:
    def test_stats_shape(self, service):
        db = MagicMock()
        db.query.return_value.count.return_value = 2
        db.query.return_value.filter.return_value.count.return_value = 1
        db.query.return_value.join.return_value.filter.return_value.count.return_value = 0
        stats = service.get_scheduling_stats(db)
        for key in (
            "total_websites",
            "scheduled_websites",
            "active_sessions",
            "completed_sessions",
            "active_jobs",
            "scheduler_state",
        ):
            assert key in stats
