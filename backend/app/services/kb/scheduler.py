"""Recurring discovery for reference sites.

A site can be declared ``recurring`` with a weekly or daily schedule. Until now
that was stored metadata only: nothing ever ran, so the "schedule" was a promise
the system did not keep.

This module runs due sites on a timer. Two constraints shape it:

* **One run per site.** The application runs several worker processes, each with
  its own scheduler. A PostgreSQL advisory lock per site means the work happens
  once even when four workers notice the same site at the same moment, and the
  lock is released by the database if a worker dies mid-run.
* **A failure is not a crash.** A site that is unreachable, protected or slow is
  logged and retried on its next interval. One bad reference site must not stop
  every other site from being refreshed.

The scheduler is deliberately in-process rather than a separate service: this
deployment already runs APScheduler for knowledge-base discovery, and a second
scheduler process would need its own supervision for one periodic query.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from app.core import runtime_settings
from app.models.sql.kb import KBInstance, KBReferenceSite
from app.services.kb.session import control_session, instance_engine, instance_session

log = logging.getLogger(__name__)

# How often the timer wakes. Due-ness is computed per site from its schedule, so
# this only bounds how late a run can start, not how often sites are crawled.
TICK_SECONDS = int(os.getenv("KB_DISCOVERY_TICK_SECONDS", "60"))


def _refresh_settings() -> None:
    global TICK_SECONDS
    TICK_SECONDS = runtime_settings.get_int("KB_DISCOVERY_TICK_SECONDS", 60)


runtime_settings.register(_refresh_settings)

# A run that has held its lock longer than this is treated as stuck; the lock is
# advisory, so it disappears with the session that took it.
INTERVAL = {
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "monthly": timedelta(days=30),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _lock_key(site_id: str) -> int:
    """A stable 63-bit integer for pg_try_advisory_lock."""
    digest = hashlib.sha256(site_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF


def is_due(site: KBReferenceSite, now: Optional[datetime] = None) -> bool:
    """Whether a recurring site is due for another discovery."""
    if site.discovery_mode != "recurring" or site.status != "active":
        return False
    schedule = (site.schedule or "").strip().lower()
    period = INTERVAL.get(schedule)
    if period is None:
        # A recurring site with an unrecognised schedule would otherwise be
        # crawled on every tick.
        return False
    now = now or _now()
    last = _as_utc(site.last_discovered_at)
    if last is None:
        return True
    return now - last >= period


def due_sites() -> List[Dict[str, Any]]:
    """Every recurring site that is due, across every instance."""
    control = control_session()
    try:
        rows = (
            control.query(KBInstance)
            .filter(KBInstance.database_name.isnot(None))
            .filter(KBInstance.status == "active")
            .all()
        )
        instances = [
            {"id": row.id, "slug": row.slug, "database_name": row.database_name} for row in rows
        ]
    finally:
        control.close()

    now = _now()
    due: List[Dict[str, Any]] = []
    for instance in instances:
        try:
            engine_for_instance = instance_engine(instance["database_name"])
            from sqlalchemy.orm import sessionmaker

            db = sessionmaker(bind=engine_for_instance, autoflush=False, expire_on_commit=False)()
            try:
                sites = (
                    db.query(KBReferenceSite)
                    .filter(KBReferenceSite.instance_id == instance["id"])
                    .filter(KBReferenceSite.discovery_mode == "recurring")
                    .all()
                )
                for site in sites:
                    if is_due(site, now):
                        due.append(
                            {
                                "instance_id": instance["id"],
                                "site_id": site.id,
                                "site_name": site.name,
                                "schedule": site.schedule,
                                "database_name": instance["database_name"],
                            }
                        )
            finally:
                db.close()
        except Exception as exc:
            log.warning("Could not list due sites for %s: %s", instance["slug"], exc)
    return due


@contextmanager
def site_lock(database_name: str, site_id: str):
    """Hold a per-site advisory lock for the duration of one run.

    ``pg_advisory_lock`` is **session-scoped**, so the lock belongs to one
    connection and can only be released by that same connection. Acquiring on one
    pooled connection and releasing on another would leave the lock held forever,
    which is why the connection is held open here rather than returned to the
    pool between the two calls.
    """
    engine_for_instance = instance_engine(database_name)
    connection = None
    acquired = False
    try:
        connection = engine_for_instance.connect()
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": _lock_key(site_id)}
            ).scalar()
        )
        yield acquired
    except Exception as exc:
        log.warning("Advisory lock failed for %s: %s", site_id, exc)
        yield False
    finally:
        if connection is not None:
            if acquired:
                try:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(:k)"), {"k": _lock_key(site_id)}
                    )
                    connection.commit()
                except Exception:
                    pass
            connection.close()


def run_site(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Run discovery for one due site, guarded by an advisory lock."""
    from app.services.kb import service

    with site_lock(entry["database_name"], entry["site_id"]) as acquired:
        if not acquired:
            log.info("Discovery for %s skipped: another worker holds it", entry["site_name"])
            return None
        try:
            with instance_session(entry["instance_id"]) as (instance, db):
                result = service.discover_site(
                    db, instance, entry["site_id"], actor="scheduler"
                )
            log.info(
                "Scheduled discovery %s: %s new, %s updated, %s unchanged",
                entry["site_name"],
                result.get("created"),
                result.get("updated"),
                result.get("duplicates"),
            )
            return result
        except Exception as exc:
            log.warning("Scheduled discovery failed for %s: %s", entry["site_name"], exc)
            return None


def run_due_sites() -> List[Dict[str, Any]]:
    """One scheduler tick: run every due site, sequentially.

    Sequential rather than parallel on purpose: discovery already uses threads
    inside one crawl, and running several sites at once competes for the same
    embedding server if ingestion follows.
    """
    from app.core import runtime_settings

    runtime_settings.refresh_if_stale()
    results: List[Dict[str, Any]] = []
    for entry in due_sites():
        result = run_site(entry)
        if result is not None:
            results.append({"site_id": entry["site_id"], **result})
    return results


_SCHEDULER = None


def start_scheduler() -> None:
    """Start the in-process timer once per worker.

    Disabled with ``KB_DISCOVERY_SCHEDULER=off``; the advisory lock makes it safe
    for every worker to run one, and the lock is what prevents duplicate crawls.
    """
    global _SCHEDULER
    if os.getenv("KB_DISCOVERY_SCHEDULER", "on").lower() in {"off", "0", "false"}:
        log.info("KB discovery scheduler disabled by KB_DISCOVERY_SCHEDULER")
        return
    if _SCHEDULER is not None:
        return

    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        run_due_sites,
        "interval",
        seconds=TICK_SECONDS,
        id="kb_discovery",
        max_instances=1,
        coalesce=True,
        # The first run is deliberately delayed: a worker booting must not start
        # crawling before it can serve a request.
        next_run_time=_now() + timedelta(seconds=min(120, TICK_SECONDS * 2)),
    )
    scheduler.start()
    _SCHEDULER = scheduler
    log.info("KB discovery scheduler started (tick %ss)", TICK_SECONDS)


def stop_scheduler() -> None:
    global _SCHEDULER
    if _SCHEDULER is not None:
        try:
            _SCHEDULER.shutdown(wait=False)
        except Exception:
            pass
        _SCHEDULER = None
