"""
Scraping API Endpoints

Exposes scrape sessions (app.models.sql.website.ScrapeSession) as "jobs" for the
Scraping page. Until now the page rendered MOCK_JOBS and this path did not exist,
so /api/v1/scraping/jobs answered 404. Each row is a crawl session joined to its
website to supply the human-readable source.
"""

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.security import get_api_key
from app.database import get_db
from app.models.sql.website import ScrapeSession, Website

router = APIRouter(prefix="/scraping", tags=["scraping"])


class ScrapeJobResponse(BaseModel):
    id: int
    website_id: int
    source: Optional[str] = None
    session_name: Optional[str] = None
    status: str
    pages_crawled: int = 0
    files_discovered: int = 0
    files_selected: int = 0
    files_ingested: int = 0
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


@router.get("/jobs", response_model=List[ScrapeJobResponse])
async def list_scrape_jobs(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
    website_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[ScrapeJobResponse]:
    """List scrape sessions as jobs, newest first."""
    query = (
        db.query(ScrapeSession, Website)
        .outerjoin(Website, Website.id == ScrapeSession.website_id)
        .order_by(ScrapeSession.created_at.desc())
    )
    if website_id is not None:
        query = query.filter(ScrapeSession.website_id == website_id)
    rows = query.offset(offset).limit(limit).all()

    jobs: List[ScrapeJobResponse] = []
    for session, website in rows:
        jobs.append(
            ScrapeJobResponse(
                id=session.id,
                website_id=session.website_id,
                source=(website.url if website else None),
                session_name=session.session_name,
                status=session.status.value if session.status else "pending",
                pages_crawled=session.pages_crawled or 0,
                files_discovered=session.files_discovered or 0,
                files_selected=session.files_selected or 0,
                files_ingested=session.files_ingested or 0,
                started_at=session.started_at,
                completed_at=session.completed_at,
                created_at=session.created_at,
            )
        )
    return jobs
