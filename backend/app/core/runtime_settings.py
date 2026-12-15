"""Runtime settings: administrator overrides layered over the environment.

The catalogue in :mod:`app.core.settings_catalog` documents every setting and the
control database's ``app_settings`` table holds both the documentation and the
administrator's override (``override_value``). This module is the single reader
of that override and the single writer of it.

Precedence
----------
``admin override  >  environment variable  >  catalog default``

How a change reaches the code
-----------------------------
* **Hot settings.** On a change the override is copied into ``os.environ`` for
  the worker that handled the request and a short-TTL cache lets the other
  workers pick it up on their next request (or scheduled tick). Modules whose
  constants were captured at import time register a refresher with
  :func:`register` and recompute those constants when :func:`refresh` runs.
* **Restart-required settings** (middleware chains, the database engine, logging,
  pool sizes, pgvector columns) are *not* hot-applied: they are persisted in the
  usual way and injected into the process environment by :func:`bootstrap` before
  the application imports its configuration, so they take effect on the next
  start. The UI labels them.
* **Secrets** are stored write-only (the API never returns the value) and are
  injected on start like any other variable.

The module deliberately has no import-time dependency on ``app.core.config``:
``config.py`` imports it before constructing ``Settings`` so bootstrapped values
are visible to Pydantic and to every module imported afterwards.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from app.core.settings_catalog import BY_KEY, RESTART_REQUIRED, document

log = logging.getLogger(__name__)

# How long another worker's override may take to become visible. A save is
# applied immediately in the handling worker; the middleware checks freshness so
# the other gunicorn worker converges within this window.
CACHE_TTL_SECONDS = 2.0

_LOCK = threading.RLock()
_OVERRIDES: Dict[str, str] = {}
_LOADED_AT: float = 0.0
_BOOTSTRAPPED = False
# Environment values captured before we overwrite them, so clearing an override
# restores the variable the deployment actually has.
_ENV_BASE: Dict[str, Optional[str]] = {}
_APPLIED: set = set()
_REFRESHERS: Dict[str, Callable[[], None]] = {}


# ----------------------------------------------------------------------
# Refresher registry
# ----------------------------------------------------------------------
def register(refresher: Callable[[], None]) -> None:
    """Register a zero-arg callable that re-reads its module's constants."""
    key = f"{getattr(refresher, '__module__', '')}.{getattr(refresher, '__qualname__', id(refresher))}"
    _REFRESHERS[key] = refresher


def _apply_refreshers() -> None:
    for key, refresher in list(_REFRESHERS.items()):
        try:
            refresher()
        except Exception as exc:  # a bad refresher must not break a request
            log.warning("settings refresher %s failed: %s", key, exc)


# ----------------------------------------------------------------------
# Reading overrides
# ----------------------------------------------------------------------
_SELECT_OVERRIDES = (
    "SELECT key, override_value FROM app_settings "
    "WHERE override_value IS NOT NULL"
)


def _as_url(raw: str) -> str:
    if raw.startswith("postgresql://"):
        return "postgresql+psycopg2://" + raw[len("postgresql://"):]
    if raw.startswith("postgres://"):
        return "postgresql+psycopg2://" + raw[len("postgres://"):]
    return raw


def _query_overrides(engine) -> Optional[Dict[str, str]]:
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            rows = conn.execute(text(_SELECT_OVERRIDES)).fetchall()
    except Exception as exc:
        log.debug("settings overrides unavailable: %s", exc)
        return None
    return {str(row[0]): str(row[1]) for row in rows if row[1] is not None}


def read_overrides_from_db() -> Optional[Dict[str, str]]:
    """Read the override map through the application's control engine.

    Returns ``None`` when the database cannot be reached (or the column does not
    exist yet), which callers treat as "keep what we already had".
    """
    try:
        from app.database import engine
    except Exception as exc:  # circular import while the app is still booting
        log.debug("control engine unavailable for settings: %s", exc)
        return None
    return _query_overrides(engine)


def bootstrap() -> None:
    """Inject persisted overrides into the environment before config imports.

    Runs once per process at import of this module (which ``config.py`` imports
    before constructing ``Settings``). Only the standard ``DATABASE_URL``
    environment variable is used to reach the control database; if the database
    is not reachable yet the boot continues on the environment alone.
    """
    global _BOOTSTRAPPED, _OVERRIDES, _LOADED_AT
    if _BOOTSTRAPPED:
        return
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url.startswith("postgres"):
        return
    _BOOTSTRAPPED = True
    try:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        engine = create_engine(
            _as_url(url), poolclass=NullPool, connect_args={"connect_timeout": 2}
        )
        try:
            rows = _query_overrides(engine)
        finally:
            engine.dispose()
    except Exception as exc:
        log.debug("settings bootstrap skipped: %s", exc)
        return
    if not rows:
        return
    with _LOCK:
        _apply_environ(rows, only_live=False)
        _OVERRIDES = dict(rows)
        _LOADED_AT = time.monotonic()


def refresh(force: bool = False) -> bool:
    """Reload overrides from the database and apply live ones.

    Returns False when the cache is fresh or the database is unavailable.
    Never raises: a settings lookup must not turn a request into a 500.
    """
    global _OVERRIDES, _LOADED_AT
    now = time.monotonic()
    if not force and now - _LOADED_AT < CACHE_TTL_SECONDS:
        return False
    rows = read_overrides_from_db()
    if rows is None:
        _LOADED_AT = now
        return False
    with _LOCK:
        live = {
            key: value
            for key, value in rows.items()
            if key not in RESTART_REQUIRED
        }
        _apply_environ(live, only_live=True)
        _OVERRIDES = dict(rows)
        _LOADED_AT = now
        _apply_refreshers()
    return True


def refresh_if_stale() -> None:
    try:
        refresh(force=False)
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("settings refresh skipped: %s", exc)


def _apply_environ(values: Dict[str, str], *, only_live: bool) -> None:
    """Sync overrides into ``os.environ``.

    ``only_live`` is the steady-state path: it restores keys whose override was
    cleared and tracks what it applied. At bootstrap (``only_live=False``) every
    override is injected — including restart-required ones — and nothing is
    tracked as hot-applied, because a later clear only takes effect on restart.
    """
    if only_live:
        target = set(values)
        # Restore anything we hot-applied earlier that is no longer overridden.
        for key in list(_APPLIED - target):
            base = _ENV_BASE.pop(key, None)
            if base is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = base
            _APPLIED.discard(key)
    for key, value in values.items():
        if only_live and key in RESTART_REQUIRED:
            continue
        if key not in _ENV_BASE:
            _ENV_BASE[key] = os.environ.get(key)
        if os.environ.get(key) != value:
            os.environ[key] = value
        if only_live:
            _APPLIED.add(key)


# ----------------------------------------------------------------------
# Effective values
# ----------------------------------------------------------------------
def raw(key: str, default: Any = None) -> Any:
    """The value a running process should use for ``key``.

    Restart-required settings deliberately ignore a not-yet-applied override:
    they report the value currently in the environment/default until the process
    restarts and :func:`bootstrap` injects the override.
    """
    if key not in RESTART_REQUIRED:
        with _LOCK:
            if key in _OVERRIDES:
                return _OVERRIDES[key]
    value = os.environ.get(key)
    if value is not None and value != "":
        return value
    if default is not None:
        return default
    spec = BY_KEY.get(key)
    return spec.default if spec is not None else None


def get_str(key: str, default: Optional[str] = None) -> Optional[str]:
    value = raw(key, default)
    return None if value is None else str(value)


def get_int(key: str, default: int = 0) -> int:
    value = raw(key, default)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            log.warning("%s=%r is not an integer; using %s", key, value, default)
            return default


def get_float(key: str, default: float = 0.0) -> float:
    value = raw(key, default)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        log.warning("%s=%r is not a number; using %s", key, value, default)
        return default


def get_bool(key: str, default: bool = False) -> bool:
    value = raw(key, "true" if default else "false")
    text_value = str(value).strip().lower()
    if text_value in {"1", "true", "yes", "on"}:
        return True
    if text_value in {"0", "false", "no", "off"}:
        return False
    log.warning("%s=%r is not a boolean; using %s", key, value, default)
    return default


def get_list(key: str, default: Optional[Iterable[str]] = None) -> List[str]:
    value = raw(key, None)
    if value is None:
        return list(default or [])
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def overrides_snapshot() -> Dict[str, str]:
    """The override map currently held by this process (for tests/diagnostics)."""
    with _LOCK:
        return dict(_OVERRIDES)


def reset_cache() -> None:
    """Drop cached state (tests). Does not touch the database."""
    global _OVERRIDES, _LOADED_AT, _BOOTSTRAPPED
    with _LOCK:
        for key in list(_APPLIED):
            base = _ENV_BASE.pop(key, None)
            if base is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = base
        _APPLIED.clear()
        _ENV_BASE.clear()
        _OVERRIDES = {}
        _LOADED_AT = 0.0
        _BOOTSTRAPPED = False


# ----------------------------------------------------------------------
# Writing overrides
# ----------------------------------------------------------------------
_UPSERT_OVERRIDE = """
INSERT INTO app_settings
    (key, value, json_value, description, category, is_required, is_editable,
     override_value, updated_by)
VALUES
    (:key, :value, CAST(:json_value AS JSON), :description, :category,
     :is_required, :is_editable, :override_value, :updated_by)
ON CONFLICT (key) DO UPDATE SET
    override_value = EXCLUDED.override_value,
    updated_by = EXCLUDED.updated_by,
    updated_at = NOW()
"""


def save_overrides(updates: Dict[str, Optional[str]], *, actor: str) -> List[str]:
    """Persist overrides (``None`` clears one) and hot-apply them.

    The write is one transaction: either every key is stored or none is. The
    handling worker refreshes immediately; the other workers converge within
    :data:`CACHE_TTL_SECONDS` via the request middleware.
    """
    from sqlalchemy import text

    from app.database import engine

    if not updates:
        return []
    rows = []
    for key, value in updates.items():
        spec = BY_KEY.get(key)
        if spec is None:
            raise KeyError(f"unknown setting: {key}")
        row = document(spec)
        row["json_value"] = json.dumps(row["json_value"])
        row["override_value"] = value
        row["updated_by"] = actor
        rows.append(row)

    with engine.begin() as conn:
        for row in rows:
            conn.execute(text(_UPSERT_OVERRIDE), row)

    log.info(
        "settings overrides updated by %s: %s",
        actor,
        ", ".join(f"{key}={'<cleared>' if value is None else '<set>'}" for key, value in updates.items()),
    )
    refresh(force=True)
    return list(updates)


# Bootstrap at import for the process environment. ``config.py`` imports this
# module before instantiating Settings; a direct import from another module also
# gets the same treatment before its own module-level constants are evaluated.
bootstrap()
