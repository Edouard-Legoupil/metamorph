"""Shared test configuration.

Two environment decisions live here because they are properties of the *test
harness*, not of the application:

* **Loopback is an allowed outbound destination** for the suite. Several tests
  start a local HTTP fixture server and crawl it; the outbound guard correctly
  refuses loopback by default, so the harness declares its own network. This is
  the same declaration a production operator makes for an internal site in
  ``OUTBOUND_ALLOWED_CIDRS`` — it is not a weakening of the guard.
* **Extraction runs in deterministic (rules) mode**, so a suite run never waits
  on a model server and never becomes flaky when one is present.
"""

from __future__ import annotations

import os

os.environ.setdefault("OUTBOUND_ALLOWED_CIDRS", "127.0.0.1/32,::1/128")
os.environ.setdefault("KB_EXTRACTION_MODE", "rules")
os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
# Tests that exercise ingestion write into the working directory; keep those
# artefacts inside a temp tree so a run never litters the checkout.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
# Uploads now retain the original file on disk, so any test that imports one needs
# a writable directory. The deployment mounts /app/uploads; a test process has no
# reason to be able to write there, and a failure to do so surfaces as a per-file
# problem (correctly) that would fail tests for an unrelated reason.
import tempfile as _tempfile  # noqa: E402

os.environ.setdefault(
    "KB_ORIGINALS_DIR", _tempfile.mkdtemp(prefix="kb-test-originals-")
)


# ----------------------------------------------------------------------
# Schema provisioning
# ----------------------------------------------------------------------
import pytest  # noqa: E402  (after the environment above, which it depends on)


@pytest.fixture(scope="session", autouse=True)
def _provision_schema():
    """Create the schema once per session when a PostgreSQL URL is configured.

    A third property of the harness, and the one that was missing: several unit
    tests query ``kb_instances``, ``kg_entities`` and the knowledge-card tables
    directly, and nothing had ever created them. They passed on a developer
    machine whose test database had been migrated by an earlier run, and failed
    on the first CI run against an empty PostgreSQL with
    ``relation "kb_instances" does not exist`` — the suite depended on state
    outside itself.

    ``init_db`` is exactly what the application runs at boot, so the schema under
    test is the one production gets: the migration ledger (including its baseline
    adoption), the control schema, and every instance database. It is idempotent,
    so a database already at the current version is untouched.

    Skipped when no PostgreSQL URL is set: the SQLite-backed unit tests do not
    need it, and a run with no database at all should not fail in a fixture it
    never asked for.
    """
    url = (os.environ.get("DATABASE_URL") or os.environ.get("KB_TEST_DATABASE_URL") or "")
    if not url.startswith("postgresql"):
        yield
        return

    os.environ.setdefault("DATABASE_URL", url)
    from app.database import init_db

    init_db()
    yield
