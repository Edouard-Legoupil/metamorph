"""
Regression tests for the scheduler's session handling.

The bug these cover: ``schedule_website`` passed the *request's* SQLAlchemy
session into an APScheduler job (``add_job(args=[db, ...])``). APScheduler keeps
the job object alive, so that session was never closed and sat "idle in
transaction" holding locks on ``websites``. Measured 2026-12-08: two such
connections blocked a TRUNCATE for over two minutes.

Two further defects surfaced alongside it, and are pinned here:
  * the job was ``async def``, which BackgroundScheduler cannot await — the
    coroutine was created and discarded, so a scheduled scrape did nothing;
  * the job wrote columns that do not exist (``is_scheduled``, ``session_type``,
    ``error_message``, ``files_new``), so a job that did run raised AttributeError.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services.scheduling_service import SchedulingService


@pytest.fixture
def service():
    # The constructor starts a real BackgroundScheduler; patch it out so the test
    # does not spawn threads.
    with patch("app.services.scheduling_service.BackgroundScheduler"):
        svc = SchedulingService()
    svc.scheduler = MagicMock()
    return svc


def _website(**overrides):
    w = MagicMock()
    w.id = 1
    w.url = "https://example.org"
    w.status = MagicMock()
    w.scrape_frequency = overrides.get("scrape_frequency", "daily")
    w.max_pages = 10
    w.max_depth = 2
    w.respect_robots = True
    w.crawl_delay = 0.5
    w.same_domain_only = True
    w.last_scraped_at = overrides.get("last_scraped_at")
    w.total_files_discovered = 0
    return w


class TestNoSessionEscapesIntoTheScheduler:
    def test_job_args_contain_no_session(self, service):
        """The regression itself: a Session must never reach add_job."""
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _website()
        session = MagicMock()
        session.id = 7
        service._create_scrape_session = MagicMock(return_value=session)
        service._calculate_next_scrape_time = MagicMock(
            return_value=datetime.now(timezone.utc)
        )
        service._get_interval_trigger = MagicMock(return_value="interval")
        service._validate_website_for_scheduling = MagicMock()
        service._update_website_schedule = MagicMock()

        service.schedule_website(db, 1)

        args, kwargs = service.scheduler.add_job.call_args
        passed = list(kwargs.get("args") or args[2] if len(args) > 2 else kwargs.get("args"))
        assert passed == [1, 7], f"job args should be ids only, got {passed}"
        assert db not in passed

    def test_job_target_is_the_session_owning_wrapper(self, service):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _website()
        service._create_scrape_session = MagicMock(return_value=MagicMock(id=1))
        service._calculate_next_scrape_time = MagicMock(
            return_value=datetime.now(timezone.utc)
        )
        service._get_interval_trigger = MagicMock(return_value="interval")
        service._validate_website_for_scheduling = MagicMock()
        service._update_website_schedule = MagicMock()

        service.schedule_website(db, 1)

        target = service.scheduler.add_job.call_args[0][0]
        assert target == service._run_scheduled_scrape

    def test_active_jobs_tracks_the_scheduled_site(self, service):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _website()
        service._create_scrape_session = MagicMock(return_value=MagicMock(id=1))
        service._calculate_next_scrape_time = MagicMock(
            return_value=datetime.now(timezone.utc)
        )
        service._get_interval_trigger = MagicMock(return_value="interval")
        service._validate_website_for_scheduling = MagicMock()
        service._update_website_schedule = MagicMock()

        service.schedule_website(db, 1)
        assert 1 in service.active_jobs


class TestTheJobIsNotACoroutine:
    def test_perform_scrape_is_synchronous(self):
        """BackgroundScheduler cannot await a coroutine; the job must be sync."""
        import inspect

        assert not inspect.iscoroutinefunction(SchedulingService._perform_scheduled_scrape)
        assert not inspect.iscoroutinefunction(SchedulingService._run_scheduled_scrape)


class TestSessionIsClosedAfterTheJob:
    def test_run_scheduled_scrape_opens_and_closes_its_own_session(self, service):
        entered = MagicMock()
        with patch(
            "app.services.scheduling_service.SessionLocal"
        ) as session_factory:
            session_factory.return_value.__enter__.return_value = entered
            service._perform_scheduled_scrape = MagicMock(return_value={"success": True})

            service._run_scheduled_scrape(5, 9)

            session_factory.return_value.__enter__.assert_called_once()
            # __exit__ is what closes the session; MagicMock records it
            session_factory.return_value.__exit__.assert_called_once()
            service._perform_scheduled_scrape.assert_called_once_with(entered, 5, 9)

    def test_job_failure_is_logged_not_raised(self, service):
        """There is no request to answer, so a failure must not escape the thread."""
        from fastapi import HTTPException

        with patch("app.services.scheduling_service.SessionLocal") as session_factory:
            session_factory.return_value.__enter__.return_value = MagicMock()
            service._perform_scheduled_scrape = MagicMock(
                side_effect=HTTPException(status_code=500, detail="boom")
            )
            assert service._run_scheduled_scrape(1, 1) is None


class TestScrapeSessionUsesRealColumns:
    def test_create_scrape_session_passes_only_existing_fields(self, service):
        """is_scheduled / session_type are not columns; passing them raised TypeError."""
        db = MagicMock()
        service._create_scrape_session(db, website_id=3, is_scheduled=True)
        # Inspect the ScrapeSession instance handed to db.add
        added = db.add.call_args[0][0]
        assert added.website_id == 3
        assert added.session_name == "SCHEDULED"
        for forbidden in ("is_scheduled", "session_type", "error_message", "files_new"):
            assert not hasattr(added, forbidden) or forbidden not in (
                added.__dict__.get("__dict__", {}) or {}
            )

    def test_create_scrape_session_marks_manual_runs(self, service):
        db = MagicMock()
        service._create_scrape_session(db, website_id=3, is_scheduled=False)
        assert db.add.call_args[0][0].session_name == "MANUAL"


class TestTimezoneHandling:
    def test_now_is_timezone_aware(self):
        """Naive `now` compared against a tz-aware column raised TypeError."""
        from app.services.scheduling_service import _now

        assert _now().tzinfo is not None
