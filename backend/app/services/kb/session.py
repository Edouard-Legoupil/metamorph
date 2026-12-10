"""Per-instance database connections.

Each knowledge base owns a PostgreSQL database. This module is the single place
that knows how to turn an instance row into an engine and a session, and it is
the only place that caches them.

Why a cache keyed by database name rather than by instance id: the database is
the isolation boundary, and two instance rows must never share an engine unless
they also share a database. The cache is small (one entry per live instance) and
is cleared explicitly when a database is dropped.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Dict, Iterator, Optional, Tuple

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.database import SessionLocal
from app.models.sql.kb import KBInstance

_ENGINES: Dict[str, Engine] = {}
_LOCK = threading.Lock()


class InstanceNotFound(LookupError):
    """No knowledge base has this id (deleted, or never created here)."""


class InstanceUnavailable(RuntimeError):
    """The instance exists but its database was not provisioned, or is gone.

    Distinguished from :class:`InstanceNotFound` because the operator's fix is
    different: a missing instance is a bad id, an unavailable one is a broken
    deployment. Both must reach the caller as a clear status, not a 500.
    """


def control_session() -> Session:
    """Session against the control database (instance registry only)."""
    return SessionLocal()


def _base_url():
    return make_url(settings.sqlalchemy_database_url)


def instance_database_url(database_name: str):
    """Return a URL object, not a string.

    ``str(URL)`` re-encodes credentials, and psycopg2 then fails authentication
    with the exact same password that works when the URL object is passed
    through. Keeping the object avoids that class of bug entirely.
    """
    return _base_url().set(database=database_name)


def admin_url() -> str:
    """Connection used for CREATE/DROP DATABASE.

    Connects to the maintenance database ``postgres`` rather than the control
    database, because PostgreSQL refuses to create or drop a database from a
    session connected to it.
    """
    return _base_url().set(database="postgres")


def instance_engine(database_name: str) -> Engine:
    if not database_name:
        raise RuntimeError("Instance has no dedicated database yet")
    with _LOCK:
        engine = _ENGINES.get(database_name)
        if engine is None:
            engine = create_engine(
                instance_database_url(database_name),
                pool_size=5,
                max_overflow=5,
                pool_pre_ping=True,
                pool_recycle=3600,
            )
            _ENGINES[database_name] = engine
        return engine


def dispose_engine(database_name: str) -> None:
    with _LOCK:
        engine = _ENGINES.pop(database_name, None)
    if engine is not None:
        engine.dispose()


@contextmanager
def instance_session_for_row(row: KBInstance) -> Iterator[Tuple[KBInstance, Session]]:
    """Open a session in the instance's own database.

    The row yielded is the instance row *inside that database*. Every builder
    table — including ``kb_instances`` — exists there, so foreign keys resolve
    locally and the database is a self-contained export of one knowledge base.
    """
    engine = instance_engine(row.database_name or "")
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    try:
        instance = db.get(KBInstance, row.id)
        if instance is None:
            raise InstanceUnavailable(
                f"Instance {row.id} has no row in its dedicated database "
                f"{row.database_name}. The database was dropped or restored from a "
                "different generation; re-provision the instance."
            )
        yield instance, db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def instance_session(instance_id: str) -> Iterator[Tuple[KBInstance, Session]]:
    """Resolve the control row, then open the instance database.

    Before anything is opened, the request's permitted-instance scope is checked
    (``core.authz``). A route that forgets its permission decorator therefore
    still cannot reach a knowledge base the caller may not see — the guarantee
    lives here, at the one place every instance-scoped call goes through, not in
    each of the sixty routes.
    """
    from app.core import authz

    if not authz.is_instance_permitted(instance_id):
        # Deliberately the same answer as "does not exist": a caller who may not
        # see an instance should not be able to enumerate it.
        raise InstanceNotFound(f"Knowledge base instance {instance_id} not found")

    control = control_session()
    try:
        row: Optional[KBInstance] = control.get(KBInstance, instance_id)
        if row is None:
            raise InstanceNotFound(f"Knowledge base instance {instance_id} not found")
        if not row.database_name:
            raise InstanceUnavailable(
                f"Instance {instance_id} is still being provisioned (no database yet)"
            )
    finally:
        control.close()
    # ``yield from`` on another context manager yields the manager itself, not
    # its value; the nested ``with`` is what actually forwards (instance, db).
    with instance_session_for_row(row) as pair:
        yield pair


def get_control_instance(instance_id: str) -> KBInstance:
    control = control_session()
    try:
        row = control.get(KBInstance, instance_id)
        if row is None:
            raise InstanceNotFound(f"Knowledge base instance {instance_id} not found")
        # Detach a plain copy: callers may outlive the session.
        control.expunge(row)
        return row
    finally:
        control.close()
