"""
User Management API Endpoints

API endpoints for managing users and authentication.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field, EmailStr
from datetime import datetime
from sqlalchemy.orm import Session

from app.core.security import get_api_key, hash_password
from app.database import get_db
from app.models.sql.user import User, UserRole, UserStatus

router = APIRouter(prefix="/users", tags=["users"])


# Pydantic models

class UserCreate(BaseModel):
    """Request model for creating a user"""
    email: EmailStr = Field(..., description="User email address")
    password: str = Field(..., min_length=8, description="User password")
    first_name: Optional[str] = Field(None, description="First name")
    last_name: Optional[str] = Field(None, description="Last name")
    display_name: Optional[str] = Field(None, description="Display name")
    role: Optional[UserRole] = Field(UserRole.VIEWER, description="User role")
    
    class Config:
        json_schema_extra = {
            "example": {
                "email": "user@example.com",
                "password": "securepassword123",
                "first_name": "John",
                "last_name": "Doe",
                "role": "viewer",
            }
        }


class UserUpdate(BaseModel):
    """Request model for updating a user"""
    email: Optional[EmailStr] = Field(None, description="User email address")
    first_name: Optional[str] = Field(None, description="First name")
    last_name: Optional[str] = Field(None, description="Last name")
    display_name: Optional[str] = Field(None, description="Display name")
    role: Optional[UserRole] = Field(None, description="User role")
    status: Optional[UserStatus] = Field(None, description="User status")
    max_websites: Optional[int] = Field(None, description="Max websites limit")
    max_storage_gb: Optional[int] = Field(None, description="Max storage in GB")
    timezone: Optional[str] = Field(None, description="Timezone")
    theme: Optional[str] = Field(None, description="UI theme")


class UserResponse(BaseModel):
    """Response model for user"""
    id: int
    email: EmailStr
    first_name: Optional[str]
    last_name: Optional[str]
    display_name: Optional[str]
    role: UserRole
    status: UserStatus
    avatar_url: Optional[str]
    
    max_websites: Optional[int]
    max_storage_gb: Optional[int]
    
    last_login_at: Optional[datetime]
    created_at: datetime
    updated_at: Optional[datetime] = None
    
    class Config:
        from_attributes = True


# API Endpoints

@router.post("/", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    user_data: UserCreate,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> User:
    """
    Create a new user.
    """
    # Check if email already exists
    existing_user = db.query(User).filter(User.email == user_data.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Hash password
    hashed_password = hash_password(user_data.password)
    
    # Create user
    db_user = User(
        email=user_data.email,
        password_hash=hashed_password,
        first_name=user_data.first_name,
        last_name=user_data.last_name,
        display_name=user_data.display_name or f"{user_data.first_name} {user_data.last_name}" if user_data.first_name and user_data.last_name else None,
        role=user_data.role,
        status=UserStatus.ACTIVE,
    )
    
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    
    return db_user


@router.get("/", response_model=List[UserResponse])
async def list_users(
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
    role_filter: Optional[UserRole] = None,
    status_filter: Optional[UserStatus] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[User]:
    """
    List all users.
    """
    query = db.query(User)
    
    if role_filter:
        query = query.filter(User.role == role_filter)
    if status_filter:
        query = query.filter(User.status == status_filter)
    
    query = query.offset(offset).limit(limit)
    
    return query.all()


@router.get("/{user_id:int}", response_model=UserResponse)
async def get_user(
    user_id: int,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> User:
    """
    Get user details by ID.
    """
    db_user = db.query(User).filter(User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@router.put("/{user_id:int}", response_model=UserResponse)
async def update_user(
    user_id: int,
    user_data: UserUpdate,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> User:
    """
    Update user information.
    """
    db_user = db.query(User).filter(User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user_data.email:
        # Check if email is already in use by another user
        existing_user = db.query(User).filter(
            User.email == user_data.email,
            User.id != user_id,
        ).first()
        if existing_user:
            raise HTTPException(status_code=400, detail="Email already in use")
        db_user.email = user_data.email
    
    if user_data.first_name:
        db_user.first_name = user_data.first_name
    if user_data.last_name:
        db_user.last_name = user_data.last_name
    if user_data.display_name:
        db_user.display_name = user_data.display_name
    if user_data.role:
        db_user.role = user_data.role
    if user_data.status:
        db_user.status = user_data.status
    if user_data.max_websites:
        db_user.max_websites = user_data.max_websites
    if user_data.max_storage_gb:
        db_user.max_storage_gb = user_data.max_storage_gb
    if user_data.timezone:
        db_user.timezone = user_data.timezone
    if user_data.theme:
        db_user.theme = user_data.theme
    
    db_user.updated_at = datetime.now()
    db.commit()
    db.refresh(db_user)
    
    return db_user


@router.delete("/{user_id:int}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> None:
    """
    Delete a user.
    """
    db_user = db.query(User).filter(User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    db.delete(db_user)
    db.commit()


# API key generation

@router.post("/{user_id:int}/generate-api-key")
async def generate_user_api_key(
    user_id: int,
    db: Session = Depends(get_db),
    api_key: str = Depends(get_api_key),
) -> Dict[str, Any]:
    """Generate (and store) a fresh API key for a user.

    The SPA's UserManagement page calls this and then refetches the list. The
    key is returned once so it can be shown to the operator; it is also stored
    on the user row (users.api_key). Keys are generated with ``secrets`` so they
    are not predictable, and regenerated on each call.
    """
    import secrets

    db_user = db.query(User).filter(User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    # Regenerate until unique, guarding against a (very unlikely) collision.
    for _ in range(5):
        candidate = secrets.token_urlsafe(24)
        if not db.query(User).filter(User.api_key == candidate).first():
            break
    else:
        raise HTTPException(status_code=500, detail="Could not generate a unique API key")

    db_user.api_key = candidate
    db_user.updated_at = datetime.now()
    db.commit()
    db.refresh(db_user)

    return {"user_id": db_user.id, "api_key": candidate}
