"""Identity and membership tables (control database).

Why a separate module from ``models/sql/user.py``
-------------------------------------------------
``user.py`` already defines ``User``/``Team``/``TeamMember``, but nothing ever
wrote to them: the whole API was gated by one shared service key, so a row there
had no meaning. This module defines the tables the API actually uses, and keeps
them in the control database (they are deployment-wide, not per knowledge base).

Roles are deliberately few. ``owner``/``admin`` may administer the instance,
``editor`` may curate knowledge, ``viewer`` may read. The permission matrix that
maps a role to actions lives in ``app/core/authz.py`` and is the single place
that decides who may do what.
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)

from .base import Base


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class AppUser(Base):
    """A person who signs in."""

    __tablename__ = "app_users"

    id = Column(String(64), primary_key=True, default=lambda: new_id("usr"))
    email = Column(String(320), nullable=False, unique=True, index=True)
    password_hash = Column(String(500), nullable=True)
    display_name = Column(String(200), nullable=True)
    # Deployment-wide role: the floor for every knowledge base. A per-instance
    # membership can grant more (see KbInstanceMember).
    role = Column(String(20), nullable=False, default="viewer")
    status = Column(String(20), nullable=False, default="active")  # active|suspended
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    # Session hardening. History stores only bcrypt hashes, so it cannot be used
    # to recover a password; it exists to refuse reuse.
    password_history = Column(JSON, nullable=False, default=list)
    failed_attempts = Column(Integer, nullable=False, default=0)
    locked_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "email": self.email,
            "display_name": self.display_name,
            "role": self.role,
            "status": self.status,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
            "locked_until": self.locked_until.isoformat() if self.locked_until else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class UserSession(Base):
    """A server-side session behind the signed cookie.

    The cookie carries only the session id; the row is the authority, which is
    what makes revocation immediate. ``token_hash`` is stored instead of the raw
    id so a database read cannot impersonate a live session.
    """

    __tablename__ = "app_user_sessions"

    id = Column(String(64), primary_key=True, default=lambda: new_id("ses"))
    user_id = Column(
        String(64), ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    user_agent = Column(String(400), nullable=True)
    client_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    revoked_reason = Column(String(120), nullable=True)


class KbInstanceMember(Base):
    """A user's role on one knowledge base.

    Knowledge bases are the isolation boundary (one database each), so
    membership is a per-instance grant rather than a team-wide one.
    """

    __tablename__ = "kb_instance_members"
    __table_args__ = (
        UniqueConstraint("instance_id", "user_id", name="uq_kb_member_instance_user"),
        Index("ix_kb_member_user", "user_id"),
    )

    id = Column(String(64), primary_key=True, default=lambda: new_id("kbm"))
    instance_id = Column(String(64), nullable=False, index=True)
    user_id = Column(
        String(64), ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role = Column(String(20), nullable=False, default="viewer")
    is_active = Column(Boolean, nullable=False, default=True)
    invited_by = Column(String(120), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "instance_id": self.instance_id,
            "user_id": self.user_id,
            "role": self.role,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class AppAuthEvent(Base):
    """An authentication event, recorded whether or not it succeeded.

    Deployment-wide rather than per instance: signing in happens before any
    knowledge base is chosen, and a failed sign-in is exactly the event an
    operator needs to see across the whole deployment.
    """

    __tablename__ = "app_auth_events"
    __table_args__ = (Index("ix_app_auth_events_time", "created_at"),)

    id = Column(String(64), primary_key=True, default=lambda: new_id("aut"))
    email = Column(String(320), nullable=True)
    user_id = Column(String(64), nullable=True)
    event = Column(String(40), nullable=False)  # login_success | login_failure | ...
    reason = Column(String(120), nullable=True)
    client_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
