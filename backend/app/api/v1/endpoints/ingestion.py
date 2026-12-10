from fastapi import UploadFile, File, APIRouter, BackgroundTasks, Depends, Query
from typing import List, Optional
from datetime import datetime
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.services.ingestion.ingestion_pipeline import process_document
from app.core.security import get_api_key
from app.database import get_db
from app.models.sql.website import IngestionJob, DiscoveredFile
import shutil

router = APIRouter()

@router.post("/ingest")
async def ingest_document(
    file: UploadFile = File(...), background_tasks: BackgroundTasks = None, api_key: str = Depends(get_api_key)
):
    temp_path = f"/tmp/{file.filename}"
    with open(temp_path, "wb") as out_file:
        content = await file.read()
        out_file.write(content)
    if background_tasks:
        background_tasks.add_task(process_document, temp_path)
        return {"status": "queued", "filename": file.filename}
    else:
        result = process_document(temp_path)
        return {"status": "processed", "result": result}


class IngestionListItem(BaseModel):
    id: int
    discovered_file_id: int
    name: Optional[str] = None
    url: Optional[str] = None
    status: str
    parsed: bool
    triplets: int = 0
    entities: int = 0
    cards: int = 0
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


@router.get("/list", response_model=List[IngestionListItem])
async def list_ingested_documents(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = 0,
) -> List[IngestionListItem]:
    """List ingestion jobs joined to their discovered file, newest first.

    Backs the Ingestion page, which previously rendered MOCK_DOCS because this
    path did not exist. ``triplets`` is the relationship count extracted by the
    pipeline (a triple is subject-predicate-object); ``entities`` is exposed
    alongside it.
    """
    query = (
        db.query(IngestionJob, DiscoveredFile)
        .outerjoin(DiscoveredFile, DiscoveredFile.id == IngestionJob.discovered_file_id)
        .order_by(IngestionJob.created_at.desc())
    )
    if status:
        query = query.filter(IngestionJob.status == status)
    rows = query.offset(offset).limit(limit).all()

    items: List[IngestionListItem] = []
    for job, discovered in rows:
        job_status = job.status.value if job.status else "pending"
        items.append(
            IngestionListItem(
                id=job.id,
                discovered_file_id=job.discovered_file_id,
                name=(discovered.file_name if discovered else None),
                url=(discovered.url if discovered else None),
                status=job_status,
                parsed=job_status == "completed",
                triplets=job.extracted_relationships_count or 0,
                entities=job.extracted_entities_count or 0,
                cards=0,
                created_at=job.created_at,
                completed_at=job.completed_at,
            )
        )
    return items


@router.post("/batch-ingest")
async def batch_ingest(
    files: List[UploadFile] = File(...), background_tasks: BackgroundTasks = None, api_key: str = Depends(get_api_key)
):
    for file in files:
        tmp = f"/tmp/{file.filename}"
        with open(tmp, "wb") as out_file:
            shutil.copyfileobj(file.file, out_file)
        if background_tasks:
            background_tasks.add_task(process_document, tmp)
        else:
            process_document(tmp)
    return {"status": "queued", "files": [f.filename for f in files]}
