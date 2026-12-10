"""Session hardening: lockout, password history, CSRF, and auth audit.

These are the policies Evidence Lab implements and Metamorph lacked. The tests
drive them through the real service functions against a real control database.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def users():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    os.environ["DATABASE_URL"] = BASE_URL
    from app.database import init_db
    from app.services import auth_sessions

    init_db()
    created = []

    def make(**kwargs):
        email = f"t-{uuid.uuid4().hex[:8]}@example.org"
        user = auth_sessions.create_user(email, kwargs.pop("password", "correct-horse-battery"), **kwargs)
        created.append(user["id"])
        return user, email

    yield make, auth_sessions

    from app.database import SessionLocal
    from app.models.sql.auth import AppUser

    db = SessionLocal()
    try:
        for user_id in created:
            row = db.get(AppUser, user_id)
            if row is not None:
                db.delete(row)
        db.commit()
    finally:
        db.close()


def test_a_short_password_is_refused(users):
    make, auth = users
    with pytest.raises(ValueError, match="at least"):
        auth.create_user(f"x-{uuid.uuid4().hex[:6]}@example.org", "short")


def test_the_previous_password_cannot_be_reused(users):
    make, auth = users
    user, _ = make(password="first-password-123")
    auth.set_password(user["id"], "second-password-456")
    with pytest.raises(ValueError, match="used recently"):
        auth.set_password(user["id"], "first-password-123")


def test_a_change_to_an_unrelated_password_is_allowed(users):
    make, auth = users
    user, _ = make(password="first-password-123")
    auth.set_password(user["id"], "second-password-456")
    assert auth.authenticate(user["email"], "second-password-456")


def test_repeated_failures_lock_the_account(users, monkeypatch):
    make, auth = users
    user, email = make(password="correct-horse-battery")
    # Make the threshold small so the test is fast and deterministic.
    monkeypatch.setattr(auth, "LOCKOUT_THRESHOLD", 3)

    for _ in range(3):
        assert auth.authenticate(email, "wrong") is None
    # Now locked: even the right password is refused.
    assert auth.authenticate(email, "correct-horse-battery") is None

    # ...and the lock is a timestamp the operator can see.
    from app.database import SessionLocal
    from app.models.sql.auth import AppUser

    db = SessionLocal()
    try:
        row = db.query(AppUser).filter(AppUser.email == email).one()
        assert row.locked_until is not None
    finally:
        db.close()


def test_a_successful_login_clears_the_failure_counter(users, monkeypatch):
    make, auth = users
    user, email = make(password="correct-horse-battery")
    monkeypatch.setattr(auth, "LOCKOUT_THRESHOLD", 5)

    assert auth.authenticate(email, "wrong") is None
    assert auth.authenticate(email, "correct-horse-battery") is not None

    from app.database import SessionLocal
    from app.models.sql.auth import AppUser

    db = SessionLocal()
    try:
        row = db.query(AppUser).filter(AppUser.email == email).one()
        assert row.failed_attempts == 0
        assert row.locked_until is None
    finally:
        db.close()


def test_an_unknown_email_is_recorded_as_a_failure(users):
    make, auth = users
    assert auth.authenticate(f"nobody-{uuid.uuid4().hex[:6]}@example.org", "x") is None
    events = auth.auth_events(limit=50)
    assert any(e["event"] == "login_failure" and e["reason"] == "unknown_email" for e in events)


def test_a_successful_login_is_audited(users):
    make, auth = users
    user, email = make(password="correct-horse-battery")
    assert auth.authenticate(email, "correct-horse-battery") is not None
    events = auth.auth_events(limit=50)
    assert any(e["event"] == "login_success" and e["email"] == email for e in events)


def test_a_session_can_be_revoked(users):
    make, auth = users
    user, _ = make(password="correct-horse-battery")
    token = auth.create_session(user["id"])
    assert auth.resolve(token) is not None
    assert auth.revoke(token) is True
    assert auth.resolve(token) is None
