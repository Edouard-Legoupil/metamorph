"""Server-side sessions and instance membership.

The cookie carries a random token; the database holds only its keyed hash. That
split is what makes revocation immediate (delete or expire the row) and a
database read insufficient to impersonate anyone (the raw token is not stored).

Sessions are control-database rows: they belong to the deployment, not to a
knowledge base, so signing in once works across every instance the user may
reach.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.core import runtime_settings
from app.core.config import settings
from app.core.security import (
    hash_password,
    hash_session_token,
    new_session_token,
    verify_password,
)
from app.database import SessionLocal
from app.models.sql.auth import AppAuthEvent, AppUser, KbInstanceMember, UserSession

log = logging.getLogger(__name__)

# Policies. Each is configurable so a deployment can tighten without a code
# change, and each default is the safer end of its range.
MIN_PASSWORD_LENGTH = int(os.getenv("AUTH_MIN_PASSWORD_LENGTH", "12"))
PASSWORD_HISTORY = int(os.getenv("AUTH_PASSWORD_HISTORY", "5"))
LOCKOUT_THRESHOLD = int(os.getenv("AUTH_LOCKOUT_THRESHOLD", "5"))
LOCKOUT_MINUTES = int(os.getenv("AUTH_LOCKOUT_MINUTES", "15"))


def _refresh_settings() -> None:
    global MIN_PASSWORD_LENGTH, PASSWORD_HISTORY, LOCKOUT_THRESHOLD, LOCKOUT_MINUTES
    MIN_PASSWORD_LENGTH = runtime_settings.get_int("AUTH_MIN_PASSWORD_LENGTH", 12)
    PASSWORD_HISTORY = runtime_settings.get_int("AUTH_PASSWORD_HISTORY", 5)
    LOCKOUT_THRESHOLD = runtime_settings.get_int("AUTH_LOCKOUT_THRESHOLD", 5)
    LOCKOUT_MINUTES = runtime_settings.get_int("AUTH_LOCKOUT_MINUTES", 15)


runtime_settings.register(_refresh_settings)

# A bcrypt hash of a fixed string, verified against on an unknown email so a
# missing account costs the same time as a wrong password. Without it the login
# form is a user-enumeration oracle at network speed.
_DUMMY_HASH = "$2b$12$C6UzMDM.H6dfI/f/IKcEeO3Iu1eO3v2h8p1b4wJm8U0oQ8b7oYbG2"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ----------------------------------------------------------------------
# Users
# ----------------------------------------------------------------------
def get_user(user_id: str) -> Optional[Dict[str, Any]]:
    db = SessionLocal()
    try:
        row = db.get(AppUser, user_id)
        return row.as_dict() if row else None
    finally:
        db.close()


def get_user_by_email(email: str) -> Optional[AppUser]:
    db = SessionLocal()
    try:
        row = (
            db.query(AppUser)
            .filter(func.lower(AppUser.email) == (email or "").strip().lower())
            .first()
        )
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _password_problem(password: str) -> Optional[str]:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return f"password must be at least {MIN_PASSWORD_LENGTH} characters"
    return None


def _history_contains(history: list, password: str) -> bool:
    from app.core.security import verify_password

    return any(verify_password(password, stored or "") for stored in (history or []))


def create_user(
    email: str,
    password: str,
    *,
    role: str = "viewer",
    display_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a user. Duplicate emails and weak passwords raise ``ValueError``."""
    email = (email or "").strip().lower()
    if "@" not in email:
        raise ValueError("a valid email address is required")
    problem = _password_problem(password)
    if problem:
        raise ValueError(problem)
    db = SessionLocal()
    try:
        existing = db.query(AppUser).filter(func.lower(AppUser.email) == email).first()
        if existing is not None:
            raise ValueError("a user with that email already exists")
        row = AppUser(
            email=email,
            password_hash=hash_password(password),
            display_name=display_name or email.split("@")[0],
            role=role,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.as_dict()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError("a user with that email already exists") from exc
    finally:
        db.close()


def ensure_bootstrap_user() -> Optional[Dict[str, Any]]:
    """Create the first administrator when the deployment has no users.

    Guarded by ``BOOTSTRAP_ADMIN_EMAIL`` / ``BOOTSTRAP_ADMIN_PASSWORD``. Creating
    the first account is the one operation that cannot require an account, so it
    is explicit, logged, and only ever runs against an empty user table.
    """
    import os

    email = (os.getenv("BOOTSTRAP_ADMIN_EMAIL") or "").strip()
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
    if not email or not password:
        return None
    db = SessionLocal()
    try:
        if db.query(AppUser).count() > 0:
            return None
    finally:
        db.close()
    try:
        user = create_user(email, password, role="owner", display_name="Administrator")
        log.warning("bootstrap administrator created for %s", email)
        return user
    except ValueError as exc:
        log.warning("bootstrap administrator not created: %s", exc)
        return None


def set_password(user_id: str, password: str) -> None:
    """Change a password, refusing a weak one or a recent one.

    The old hash is pushed onto the history, so the previous N passwords cannot
    be reused. History holds hashes only.
    """
    problem = _password_problem(password)
    if problem:
        raise ValueError(problem)
    db = SessionLocal()
    try:
        row = db.get(AppUser, user_id)
        if row is None:
            raise KeyError("user not found")
        history = list(row.password_history or [])
        if row.password_hash:
            history.insert(0, row.password_hash)
        if _history_contains(history, password):
            raise ValueError("that password was used recently; choose a new one")
        row.password_history = history[:PASSWORD_HISTORY]
        row.password_hash = hash_password(password)
        db.commit()
    finally:
        db.close()


def authenticate(
    email: str, password: str, *, client_ip: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Verify credentials, enforcing lockout and recording the outcome.

    Returns the user dict on success, else None. Every path takes a comparable
    amount of time for an unknown email and a wrong password.
    """
    row = get_user_by_email(email)
    if row is None:
        # Timing equalisation: verify against a dummy hash so the absence of an
        # account is not distinguishable by response time.
        verify_password(password or "", _DUMMY_HASH)
        _record_auth_event(None, event="login_failure", reason="unknown_email",
                           email=email, client_ip=client_ip)
        return None
    if row.status != "active":
        verify_password(password or "", row.password_hash or _DUMMY_HASH)
        _record_auth_event(row.id, event="login_failure", reason="inactive",
                           email=email, client_ip=client_ip)
        return None
    if _as_utc(row.locked_until) and _as_utc(row.locked_until) > _now():
        _record_auth_event(row.id, event="login_locked", reason="locked",
                           email=email, client_ip=client_ip)
        return None
    if not verify_password(password or "", row.password_hash or ""):
        _register_failure(row, email=email, client_ip=client_ip)
        return None
    _clear_failures(row)
    _record_auth_event(row.id, event="login_success", email=email, client_ip=client_ip)
    return row.as_dict()


def _register_failure(row: AppUser, *, email: str, client_ip: Optional[str]) -> None:
    from datetime import timedelta

    db = SessionLocal()
    try:
        current = db.get(AppUser, row.id)
        if current is None:
            return
        current.failed_attempts = (current.failed_attempts or 0) + 1
        locked = False
        if current.failed_attempts >= LOCKOUT_THRESHOLD:
            current.locked_until = _now() + timedelta(minutes=LOCKOUT_MINUTES)
            current.failed_attempts = 0
            locked = True
        db.commit()
        _record_auth_event(
            row.id, event="login_locked" if locked else "login_failure",
            reason="too_many_attempts" if locked else "bad_password",
            email=email, client_ip=client_ip,
        )
    finally:
        db.close()


def _clear_failures(row: AppUser) -> None:
    db = SessionLocal()
    try:
        current = db.get(AppUser, row.id)
        if current is None:
            return
        current.failed_attempts = 0
        current.locked_until = None
        current.last_login_at = _now()
        db.commit()
    finally:
        db.close()


def _record_auth_event(
    user_id: Optional[str], *, event: str, reason: Optional[str] = None,
    email: Optional[str] = None, client_ip: Optional[str] = None,
) -> None:
    db = SessionLocal()
    try:
        db.add(
            AppAuthEvent(
                user_id=user_id, email=(email or "")[:320] or None,
                event=event, reason=reason, client_ip=client_ip,
            )
        )
        db.commit()
    except Exception as exc:  # auditing must not break signing in
        db.rollback()
        log.warning("auth event not recorded: %s", exc)
    finally:
        db.close()


def auth_events(limit: int = 100) -> List[Dict[str, Any]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(AppAuthEvent)
            .order_by(AppAuthEvent.created_at.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "id": row.id, "email": row.email, "user_id": row.user_id,
                "event": row.event, "reason": row.reason,
                "client_ip": row.client_ip,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    finally:
        db.close()


# ----------------------------------------------------------------------
# Sessions
# ----------------------------------------------------------------------
def create_session(
    user_id: str, *, user_agent: Optional[str] = None, client_ip: Optional[str] = None
) -> str:
    """Create a session and return the raw token (to be set as the cookie)."""
    token = new_session_token()
    db = SessionLocal()
    try:
        db.add(
            UserSession(
                user_id=user_id,
                token_hash=hash_session_token(token),
                user_agent=(user_agent or "")[:400] or None,
                client_ip=client_ip,
                expires_at=_now() + timedelta(hours=settings.session_ttl_hours),
            )
        )
        user = db.get(AppUser, user_id)
        if user is not None:
            user.last_login_at = _now()
        db.commit()
        return token
    finally:
        db.close()


def resolve(token: str) -> Optional[Dict[str, Any]]:
    """The session and its user, or None when absent/expired/revoked."""
    db = SessionLocal()
    try:
        row = (
            db.query(UserSession)
            .filter(UserSession.token_hash == hash_session_token(token))
            .first()
        )
        if row is None or row.revoked_at is not None:
            return None
        if _as_utc(row.expires_at) and _as_utc(row.expires_at) < _now():
            return None
        user = db.get(AppUser, row.user_id)
        if user is None or user.status != "active":
            return None
        row.last_seen_at = _now()
        db.commit()
        return {"session_id": row.id, "user": user.as_dict()}
    finally:
        db.close()


def revoke(token: str, reason: str = "logout") -> bool:
    db = SessionLocal()
    try:
        row = (
            db.query(UserSession)
            .filter(UserSession.token_hash == hash_session_token(token))
            .first()
        )
        if row is None:
            return False
        row.revoked_at = _now()
        row.revoked_reason = reason
        db.commit()
        return True
    finally:
        db.close()


def revoke_all_for_user(user_id: str, reason: str = "password_changed") -> int:
    db = SessionLocal()
    try:
        count = (
            db.query(UserSession)
            .filter(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
            .update({"revoked_at": _now(), "revoked_reason": reason})
        )
        db.commit()
        return int(count or 0)
    finally:
        db.close()


# ----------------------------------------------------------------------
# Membership
# ----------------------------------------------------------------------
def instance_ids_for(user_id: str) -> List[str]:
    """Every instance this user is an active member of."""
    db = SessionLocal()
    try:
        rows = (
            db.query(KbInstanceMember.instance_id)
            .filter(
                KbInstanceMember.user_id == user_id,
                KbInstanceMember.is_active.is_(True),
            )
            .all()
        )
        return [row[0] for row in rows]
    finally:
        db.close()


def membership_role(instance_id: str, user_id: str) -> Optional[str]:
    db = SessionLocal()
    try:
        row = (
            db.query(KbInstanceMember)
            .filter(
                KbInstanceMember.instance_id == instance_id,
                KbInstanceMember.user_id == user_id,
                KbInstanceMember.is_active.is_(True),
            )
            .first()
        )
        return row.role if row else None
    finally:
        db.close()


def list_members(instance_id: str) -> List[Dict[str, Any]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(KbInstanceMember, AppUser)
            .join(AppUser, AppUser.id == KbInstanceMember.user_id)
            .filter(KbInstanceMember.instance_id == instance_id)
            .all()
        )
        out = []
        for member, user in rows:
            data = member.as_dict()
            data["email"] = user.email
            data["display_name"] = user.display_name
            data["deployment_role"] = user.role
            out.append(data)
        return out
    finally:
        db.close()


def add_member(
    instance_id: str, user_id: str, role: str, *, invited_by: Optional[str] = None
) -> Dict[str, Any]:
    from app.core import authz

    if role not in authz.ROLES:
        raise ValueError(f"unknown role {role!r}")
    db = SessionLocal()
    try:
        if db.get(AppUser, user_id) is None:
            raise KeyError("user not found")
        row = (
            db.query(KbInstanceMember)
            .filter(
                KbInstanceMember.instance_id == instance_id,
                KbInstanceMember.user_id == user_id,
            )
            .first()
        )
        if row is None:
            row = KbInstanceMember(
                instance_id=instance_id,
                user_id=user_id,
                role=role,
                invited_by=invited_by,
            )
            db.add(row)
        else:
            row.role = role
            row.is_active = True
        db.commit()
        db.refresh(row)
        return row.as_dict()
    finally:
        db.close()


def remove_member(instance_id: str, user_id: str) -> bool:
    db = SessionLocal()
    try:
        row = (
            db.query(KbInstanceMember)
            .filter(
                KbInstanceMember.instance_id == instance_id,
                KbInstanceMember.user_id == user_id,
            )
            .first()
        )
        if row is None:
            return False
        db.delete(row)
        db.commit()
        return True
    finally:
        db.close()
