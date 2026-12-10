"""
Scheduling Service for Website Re-scraping

Handles scheduled scraping of websites with incremental updates.
Supports daily, weekly, monthly schedules with change detection.
"""

from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta, timezone
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.database import SessionLocal

from app.models.sql.website import Website, WebsiteStatus, DiscoveredFile, ScrapeSession, ScrapeSessionStatus
from app.services.website_crawler.crawler import WebsiteCrawler


def _now() -> datetime:
    """Timezone-aware now.

    The schedule columns are DateTime(timezone=True): a value read back from
    Postgres is tz-aware, while datetime.now() is naive, and subtracting them
    raises TypeError. Writing aware timestamps makes the comparison valid in
    both directions.
    """
    return datetime.now(timezone.utc)


class SchedulingService:
    """Service for managing scheduled website scraping"""
    
    def __init__(self):
        self.scheduler = BackgroundScheduler()
        self.scheduler.start()
        # No shared crawler instance: WebsiteCrawler is bound to one base_url at
        # construction, so a single instance cannot serve every site. The crawler
        # is built per run in _run_scrape_session. Constructing it here without a
        # URL raised TypeError on import, which took the whole API down because
        # app.main imports the websites router that imports this module.
        self.max_concurrent_jobs = 3
        self.active_jobs = {}
        self.supported_frequencies = ['daily', 'weekly', 'monthly', 'hourly', 'manual']
    
    def _get_cron_trigger(self, frequency: str) -> CronTrigger:
        """Convert frequency to APScheduler cron trigger"""
        if frequency == 'hourly':
            return CronTrigger(hour='*')
        elif frequency == 'daily':
            return CronTrigger(day='*', hour='0')  # Midnight every day
        elif frequency == 'weekly':
            return CronTrigger(day_of_week='0', hour='0')  # Sunday midnight
        elif frequency == 'monthly':
            return CronTrigger(day='1', hour='0')  # First of month midnight
        else:
            raise ValueError(f"Unsupported frequency: {frequency}")
    
    def _get_interval_trigger(self, frequency: str) -> IntervalTrigger:
        """Convert frequency to APScheduler interval trigger"""
        if frequency == 'hourly':
            return IntervalTrigger(hours=1)
        elif frequency == 'daily':
            return IntervalTrigger(days=1)
        elif frequency == 'weekly':
            return IntervalTrigger(weeks=1)
        elif frequency == 'monthly':
            return IntervalTrigger(days=30)  # Approximate month
        else:
            raise ValueError(f"Unsupported frequency: {frequency}")
    
    def _calculate_next_scrape_time(self, frequency: str, last_scraped_at: Optional[datetime] = None) -> datetime:
        """Calculate next scrape time based on frequency"""
        now = _now()
        
        if not last_scraped_at:
            # If never scraped, start immediately
            return now + timedelta(minutes=5)
        
        if frequency == 'hourly':
            next_time = last_scraped_at + timedelta(hours=1)
        elif frequency == 'daily':
            next_time = last_scraped_at + timedelta(days=1)
        elif frequency == 'weekly':
            next_time = last_scraped_at + timedelta(weeks=1)
        elif frequency == 'monthly':
            next_time = last_scraped_at + timedelta(days=30)
        else:
            return None
        
        # If next time is in the past, schedule for next occurrence
        if next_time < now:
            return self._calculate_next_scrape_time(frequency, now)
        
        return next_time
    
    def _validate_website_for_scheduling(self, website: Website) -> None:
        """Validate that a website can be scheduled"""
        if website.status not in [WebsiteStatus.ACTIVE, WebsiteStatus.PENDING]:
            raise HTTPException(
                status_code=400,
                detail=f"Website must be ACTIVE or PENDING to schedule (current: {website.status.value})"
            )
        
        if website.scrape_frequency not in self.supported_frequencies:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported scrape frequency: {website.scrape_frequency}"
            )
    
    def _create_scrape_session(self, db: Session, website_id: int, is_scheduled: bool = True) -> ScrapeSession:
        """Create a new scrape session record"""
        # ScrapeSession has no is_scheduled / session_type columns. The kind of run
        # is recorded in session_name, which does exist, and started_at is left
        # NULL until the scrape actually begins -- the model's own status enum
        # already distinguishes PENDING from RUNNING, so stamping a start time at
        # creation made an unstarted session look like it had begun.
        session = ScrapeSession(
            website_id=website_id,
            status=ScrapeSessionStatus.PENDING,
            session_name='SCHEDULED' if is_scheduled else 'MANUAL',
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        return session
    
    def _update_website_schedule(self, db: Session, website_id: int, next_scrape_at: datetime) -> None:
        """Update website schedule information"""
        website = db.query(Website).filter(Website.id == website_id).first()
        if website:
            website.next_scrape_at = next_scrape_at
            website.status = WebsiteStatus.ACTIVE
            db.commit()
    
    def _detect_changes(self, db: Session, website_id: int, current_files: List[Dict]) -> Dict[str, Any]:
        """Detect new or changed files compared to previous scrape"""
        # Get previously discovered files
        previous_files = db.query(DiscoveredFile).filter(
            DiscoveredFile.website_id == website_id
        ).all()
        
        previous_urls = {f.url: f for f in previous_files}
        current_urls = {f['url']: f for f in current_files}
        
        # Find new files
        new_files = []
        for url, file_data in current_urls.items():
            if url not in previous_urls:
                new_files.append(file_data)
            else:
                # Check if file has changed (simple size check for now)
                previous_file = previous_urls[url]
                if previous_file.file_size != file_data.get('file_size'):
                    new_files.append(file_data)
        
        return {
            'new_files_count': len(new_files),
            'total_files_count': len(current_files),
            'previous_files_count': len(previous_files),
            'new_files': new_files
        }
    
    def _perform_scheduled_scrape(self, db: Session, website_id: int, session_id: int) -> Dict[str, Any]:
        """Run one scrape against a caller-supplied session.

        Synchronous, and takes an explicit session, because it is called two ways:
        in-request from ``trigger_immediate_scrape`` (where the request's session is
        correct and closed by the dependency), and from the scheduler through
        ``_run_scheduled_scrape``, which supplies its own.

        It is deliberately *not* a coroutine. APScheduler's BackgroundScheduler
        cannot await one: calling an ``async def`` job returned a coroutine object
        that nobody awaited, so a scheduled scrape did nothing at all and left a
        "coroutine was never awaited" warning behind.
        """
        try:
            # Get website
            website = db.query(Website).filter(Website.id == website_id).first()
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            
            # Update session status
            session = db.query(ScrapeSession).filter(ScrapeSession.id == session_id).first()
            if session:
                session.status = ScrapeSessionStatus.RUNNING
                db.commit()
            
            # Perform crawling
            crawl_config = {
                'max_pages': website.max_pages,
                'max_depth': website.max_depth,
                'respect_robots': website.respect_robots,
                'crawl_delay': website.crawl_delay,
                'same_domain_only': website.same_domain_only
            }
            
            # Use the website crawler service. Built here, not in __init__: the
            # crawler is bound to one site. ``crawl_website`` was never a method on
            # WebsiteCrawler (it only ever had ``crawl()``), so this call site could
            # not have run; it now drives the real API and normalises the dataclass
            # to the dict shape the rest of this method expects.
            crawler = WebsiteCrawler(
                website.url,
                max_pages=crawl_config['max_pages'],
                max_depth=crawl_config['max_depth'],
                respect_robots=crawl_config['respect_robots'],
                crawl_delay=crawl_config['crawl_delay'],
                same_domain_only=crawl_config['same_domain_only'],
            )
            crawl_result_obj = crawler.crawl()
            crawl_result = {
                "status": crawl_result_obj.status,
                "discovered_files": crawl_result_obj.discovered_files,
                "discovered_urls": crawl_result_obj.discovered_urls,
                "errors": crawl_result_obj.errors,
            }
            
            # Detect changes
            change_detection = self._detect_changes(db, website_id, crawl_result.get('discovered_files', []))
            
            # Update session with results
            if session:
                session.status = ScrapeSessionStatus.COMPLETED
                session.completed_at = _now()
                session.files_discovered = len(crawl_result.get('discovered_files', []))
                # files_selected is the column that exists; "new files" is what this
                # run selected for ingestion. There is no files_new column, so the
                # assignment raised AttributeError on every completed scrape.
                session.files_selected = change_detection['new_files_count']
                session.errors = None
                db.commit()
            
            # Update website statistics
            website.total_files_discovered += change_detection['new_files_count']
            website.last_scraped_at = _now()
            db.commit()
            
            # Calculate next scrape time
            next_scrape_time = self._calculate_next_scrape_time(website.scrape_frequency, website.last_scraped_at)
            self._update_website_schedule(db, website_id, next_scrape_time)
            
            return {
                'success': True,
                'website_id': website_id,
                'session_id': session_id,
                'files_discovered': len(crawl_result.get('discovered_files', [])),
                'new_files': change_detection['new_files_count'],
                'next_scrape_at': next_scrape_time,
                'status': 'COMPLETED'
            }
            
        except Exception as e:
            # Update session with error
            session = db.query(ScrapeSession).filter(ScrapeSession.id == session_id).first()
            if session:
                session.status = ScrapeSessionStatus.FAILED
                session.errors = str(e)
                session.completed_at = _now()
                db.commit()
            
            raise HTTPException(
                status_code=500,
                detail=f"Scheduled scrape failed: {str(e)}"
            )
        
        finally:
            # Remove from active jobs
            self.active_jobs.pop(website_id, None)

    def _run_scheduled_scrape(self, website_id: int, session_id: int) -> Optional[Dict[str, Any]]:
        """Scheduler entry point: open a session, scrape, close it.

        This is the fix for the locking bug. ``schedule_website`` used to pass the
        request's ``Session`` into ``add_job(args=[db, ...])``. APScheduler keeps
        that job object alive indefinitely, so the session was never closed and sat
        ``idle in transaction`` holding locks on ``websites`` -- measured
        2026-12-08: two such connections blocked a TRUNCATE for over two minutes,
        and would equally block a migration or an ALTER TABLE.

        A background job outlives the request that scheduled it, so it must own its
        connection. The session is opened here and closed by the context manager as
        soon as the run finishes.
        """
        with SessionLocal() as db:
            try:
                return self._perform_scheduled_scrape(db, website_id, session_id)
            except HTTPException as exc:
                # The session/website rows are already updated to FAILED inside
                # _perform_scheduled_scrape; there is no request to answer, so the
                # failure is logged rather than raised into the scheduler thread.
                import logging

                logging.getLogger(__name__).error(
                    "scheduled scrape failed for website %s (session %s): %s",
                    website_id,
                    session_id,
                    exc.detail,
                )
                return None
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "scheduled scrape crashed for website %s (session %s)",
                    website_id,
                    session_id,
                )
                return None
    
    def schedule_website(self, db: Session, website_id: int) -> Dict[str, Any]:
        """Schedule a website for regular scraping"""
        # Get website
        website = db.query(Website).filter(Website.id == website_id).first()
        if not website:
            raise HTTPException(status_code=404, detail="Website not found")
        
        # Validate website
        self._validate_website_for_scheduling(website)
        
        # Calculate next scrape time
        next_scrape_time = self._calculate_next_scrape_time(
            website.scrape_frequency,
            website.last_scraped_at
        )
        
        # Create scrape session
        session = self._create_scrape_session(db, website_id)
        
        # Update website schedule
        self._update_website_schedule(db, website_id, next_scrape_time)
        
        # Schedule the job
        job_id = f"website_{website_id}_scrape"
        
        # Use interval trigger for simplicity
        trigger = self._get_interval_trigger(website.scrape_frequency)
        
        self.scheduler.add_job(
            self._run_scheduled_scrape,
            trigger=trigger,
            # Ids only. The session and the db handle belong to the request, and
            # APScheduler outlives it -- see _run_scheduled_scrape.
            args=[website_id, session.id],
            id=job_id,
            replace_existing=True,
            max_instances=1,
            # Honour the calculated first run instead of waiting a whole interval.
            # An interval trigger's first fire is otherwise now+interval, so a daily
            # job scheduled "for 00:05" would not scrape for 24 hours.
            next_run_time=next_scrape_time,
        )
        self.active_jobs[website_id] = job_id
        
        return {
            'success': True,
            'website_id': website_id,
            'schedule_frequency': website.scrape_frequency,
            'next_scrape_at': next_scrape_time,
            'session_id': session.id,
            'job_id': job_id
        }
    
    def update_website_schedule(self, db: Session, website_id: int, new_frequency: str) -> Dict[str, Any]:
        """Update the schedule frequency for a website"""
        # Get website
        website = db.query(Website).filter(Website.id == website_id).first()
        if not website:
            raise HTTPException(status_code=404, detail="Website not found")
        
        if new_frequency not in self.supported_frequencies:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported frequency: {new_frequency}. Must be one of: {', '.join(self.supported_frequencies)}"
            )
        
        # Remove existing job
        job_id = f"website_{website_id}_scrape"
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
        
        # Update website frequency
        website.scrape_frequency = new_frequency
        db.commit()
        
        # Re-schedule with new frequency
        return self.schedule_website(db, website_id)
    
    def cancel_website_schedule(self, website_id: int) -> Dict[str, Any]:
        """Cancel scheduled scraping for a website"""
        job_id = f"website_{website_id}_scrape"
        
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
            # active_jobs mirrors the live scheduler; leaving the id behind makes
            # get_scheduling_stats report a job that no longer exists.
            self.active_jobs.pop(website_id, None)
            return {'success': True, 'message': 'Schedule cancelled'}
        else:
            return {'success': True, 'message': 'No active schedule found'}
    
    def get_website_schedule(self, website_id: int) -> Dict[str, Any]:
        """Get schedule information for a website"""
        job_id = f"website_{website_id}_scrape"
        job = self.scheduler.get_job(job_id)
        
        if job:
            next_run = job.next_run_time
            return {
                'scheduled': True,
                'next_run_time': next_run,
                'job_id': job_id,
                'trigger': str(job.trigger)
            }
        else:
            return {
                'scheduled': False,
                'message': 'No active schedule found'
            }
    
    def get_all_schedules(self) -> List[Dict[str, Any]]:
        """Get all scheduled scraping jobs"""
        jobs = self.scheduler.get_jobs()
        
        return [{
            'job_id': job.id,
            'next_run_time': job.next_run_time,
            'trigger': str(job.trigger),
            'pending': job.next_run_time is not None
        } for job in jobs]
    
    def trigger_immediate_scrape(self, db: Session, website_id: int) -> Dict[str, Any]:
        """Trigger an immediate scrape of a website (outside of schedule)"""
        # Create manual scrape session
        session = self._create_scrape_session(db, website_id, is_scheduled=False)
        
        # Perform scrape immediately
        return self._perform_scheduled_scrape(db, website_id, session.id)
    
    def pause_all_schedules(self) -> Dict[str, Any]:
        """Pause all scheduled scraping jobs"""
        self.scheduler.pause()
        return {'success': True, 'message': 'All schedules paused'}
    
    def resume_all_schedules(self) -> Dict[str, Any]:
        """Resume all scheduled scraping jobs"""
        self.scheduler.resume()
        return {'success': True, 'message': 'All schedules resumed'}
    
    def get_scheduling_stats(self, db: Session) -> Dict[str, Any]:
        """Get statistics about scheduled scraping"""
        total_websites = db.query(Website).count()
        scheduled_websites = db.query(Website).filter(
            Website.scrape_frequency != 'manual',
            Website.scrape_frequency != None
        ).count()
        
        # ScrapeSession has no is_scheduled column. "Scheduled" is a property of the
        # website (scrape_frequency), not of the session, so the previous filter
        # referenced an attribute that never existed and answered 500. The join
        # below expresses the original intent against columns that are real.
        scheduled_sessions = db.query(ScrapeSession).join(
            Website, ScrapeSession.website_id == Website.id
        ).filter(
            Website.scrape_frequency != 'manual',
            Website.scrape_frequency.isnot(None),
        )

        active_sessions = scheduled_sessions.filter(
            ScrapeSession.status.in_([ScrapeSessionStatus.PENDING, ScrapeSessionStatus.RUNNING])
        ).count()

        completed_sessions = scheduled_sessions.filter(
            ScrapeSession.status == ScrapeSessionStatus.COMPLETED
        ).count()
        
        return {
            'total_websites': total_websites,
            'scheduled_websites': scheduled_websites,
            'active_sessions': active_sessions,
            'completed_sessions': completed_sessions,
            'active_jobs': len(self.active_jobs),
            'scheduler_state': self.scheduler.state
        }
    
    def shutdown(self) -> None:
        """Shutdown the scheduler"""
        self.scheduler.shutdown()


# Singleton instance
scheduling_service = SchedulingService()