"""
Team Management API Endpoints

Top-level team CRUD at /api/v1/teams.

Team endpoints already existed, but they were nested under the users router at
/api/v1/users/teams. The SPA calls /api/v1/teams directly (TeamManagement.tsx),
so every team list/create/update/delete answered 404. This router serves the
path the frontend uses and accepts the payload it sends, including the
total_storage_gb and owner_id fields the nested version ignored.
"""

import re
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.security import get_api_key
from app.database import get_db
from app.models.sql.user import Team, User

router = APIRouter(prefix="/teams", tags=["teams"])


# Pydantic models

class TeamCreate(BaseModel):
    """Request model for creating a team (matches the SPA team form)."""
    name: str = Field(..., min_length=2, max_length=200)
    description: Optional[str] = None
    slug: Optional[str] = None
    is_public: Optional[bool] = False
    max_members: Optional[int] = None
    max_websites: Optional[int] = None
    total_storage_gb: Optional[int] = 10
    owner_id: Optional[int] = None


class TeamUpdate(BaseModel):
    """Request model for updating a team. All fields optional."""
    name: Optional[str] = Field(None, min_length=2, max_length=200)
    description: Optional[str] = None
    slug: Optional[str] = None
    is_public: Optional[bool] = None
    max_members: Optional[int] = None
    max_websites: Optional[int] = None
    total_storage_gb: Optional[int] = None
    owner_id: Optional[int] = None


class TeamResponse(BaseModel):
    """Response model for team (field set the SPA renders)."""
    id: int
    name: str
    description: Optional[str]
    slug: str
    owner_id: Optional[int]
    is_public: bool
    max_members: Optional[int]
    max_websites: Optional[int]
    total_storage_gb: int
    total_websites: int
    total_files: int
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


def _slugify(value: str) -> str:
    slug = re.sub(r"[^\w\-]", "-", value.lower())
    return re.sub(r"-+", "-", slug).strip("-") or "team"


def _validate_owner(db: Session, owner_id: Optional[int]) -> None:
    if owner_id is not None and not db.query(User).filter(User.id == owner_id).first():
        raise HTTPException(status_code=404, detail="Owner user not found")


# Endpoints

@router.get("/", response_model=List[TeamResponse])
async def list_teams(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
    limit: int = 100,
    offset: int = 0,
) -> List[Team]:
    """List all teams."""
    return db.query(Team).offset(offset).limit(limit).all()


@router.post("/", response_model=TeamResponse, status_code=status.HTTP_201_CREATED)
async def create_team(
    team_data: TeamCreate,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Team:
    """Create a team."""
    slug = team_data.slug or _slugify(team_data.name)

    if db.query(Team).filter(Team.name == team_data.name).first():
        raise HTTPException(status_code=400, detail="Team name already exists")
    if db.query(Team).filter(Team.slug == slug).first():
        raise HTTPException(status_code=400, detail="Team slug already exists")
    _validate_owner(db, team_data.owner_id)

    db_team = Team(
        name=team_data.name,
        description=team_data.description,
        slug=slug,
        owner_id=team_data.owner_id,
        is_public=bool(team_data.is_public),
        max_members=team_data.max_members,
        max_websites=team_data.max_websites,
        total_storage_gb=team_data.total_storage_gb if team_data.total_storage_gb is not None else 10,
    )
    db.add(db_team)
    db.commit()
    db.refresh(db_team)
    return db_team


@router.get("/{team_id}", response_model=TeamResponse)
async def get_team(
    team_id: int,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Team:
    """Get a team by ID."""
    db_team = db.query(Team).filter(Team.id == team_id).first()
    if not db_team:
        raise HTTPException(status_code=404, detail="Team not found")
    return db_team


@router.put("/{team_id}", response_model=TeamResponse)
async def update_team(
    team_id: int,
    team_data: TeamUpdate,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Team:
    """Update a team."""
    db_team = db.query(Team).filter(Team.id == team_id).first()
    if not db_team:
        raise HTTPException(status_code=404, detail="Team not found")

    if team_data.name is not None and team_data.name != db_team.name:
        if db.query(Team).filter(Team.name == team_data.name, Team.id != team_id).first():
            raise HTTPException(status_code=400, detail="Team name already exists")
        db_team.name = team_data.name
    if team_data.slug is not None and team_data.slug != db_team.slug:
        if db.query(Team).filter(Team.slug == team_data.slug, Team.id != team_id).first():
            raise HTTPException(status_code=400, detail="Team slug already exists")
        db_team.slug = team_data.slug
    if team_data.owner_id is not None:
        _validate_owner(db, team_data.owner_id)
        db_team.owner_id = team_data.owner_id
    if team_data.description is not None:
        db_team.description = team_data.description
    if team_data.is_public is not None:
        db_team.is_public = team_data.is_public
    if team_data.max_members is not None:
        db_team.max_members = team_data.max_members
    if team_data.max_websites is not None:
        db_team.max_websites = team_data.max_websites
    if team_data.total_storage_gb is not None:
        db_team.total_storage_gb = team_data.total_storage_gb

    db_team.updated_at = datetime.now()
    db.commit()
    db.refresh(db_team)
    return db_team


@router.delete("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_team(
    team_id: int,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> None:
    """Delete a team (its memberships cascade)."""
    db_team = db.query(Team).filter(Team.id == team_id).first()
    if not db_team:
        raise HTTPException(status_code=404, detail="Team not found")
    db.delete(db_team)
    db.commit()
