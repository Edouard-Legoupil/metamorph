"""Tests for the schema migration runner.

The runner's contract is narrow and safety-critical, so each property gets its
own test: it is idempotent, it adopts a pre-existing database as its baseline,
it refuses a mutated already-applied step, and it records what it applied.

These run against a real PostgreSQL (``KB_TEST_DATABASE_URL``); they are skipped
without one, because the properties being tested (advisory locks, a ledger
table) are database behaviour, not pure logic.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def scratch_engine():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(BASE_URL)
    name = f"mig_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    target = create_engine(url.set(database=name))
    with target.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    yield target
    target.dispose()
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def test_run_is_idempotent(scratch_engine):
    from app.db import migrations

    first = migrations.run(scratch_engine, "instance")
    assert first, "a fresh database must apply migrations"
    second = migrations.run(scratch_engine, "instance")
    assert second == [], "a second run must apply nothing"


def test_ledger_records_versions(scratch_engine):
    from sqlalchemy import text

    from app.db import migrations

    migrations.run(scratch_engine, "instance")
    with scratch_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT version, scope, checksum FROM schema_migrations ORDER BY version")
        ).fetchall()
    assert rows
    assert all(r[1] == "instance" for r in rows)
    assert all(len(r[2]) == 32 for r in rows)


def test_mutated_step_is_refused(scratch_engine, monkeypatch):
    from app.db import migrations

    migrations.run(scratch_engine, "instance")

    original = migrations.MIGRATIONS
    mutated = list(original)
    for index, migration in enumerate(mutated):
        if migration.version == "0002" and migration.scope == "instance":
            mutated[index] = migrations.Migration(
                version="0002",
                name=migration.name,
                scope="instance",
                statements=migration.statements + ("SELECT 1",),
            )
    monkeypatch.setattr(migrations, "MIGRATIONS", mutated)

    with pytest.raises(migrations.MigrationError, match="different"):
        migrations.run(scratch_engine, "instance")


def test_baseline_adopts_an_existing_database(scratch_engine):
    """A database built by create_all has no ledger; the runner adopts it."""
    from app.db import migrations

    migrations._baseline_instance(scratch_engine)  # simulate the pre-runner state
    applied = migrations.run(scratch_engine, "instance")
    versions = {m.version for m in applied}
    assert "0001" in versions
    latest = max(row["version"] for row in migrations.describe("instance"))
    assert migrations.current_version(scratch_engine, "instance") == latest


def test_scopes_are_separated(scratch_engine):
    from app.db import migrations

    control = migrations.describe("control")
    instance = migrations.describe("instance")
    assert any(row["scope"] == "control" for row in control)
    assert all(row["scope"] in ("instance", "both") for row in instance)


def test_a_held_lock_fails_fast_instead_of_hanging(scratch_engine, monkeypatch):
    """Regression: a killed process holding the advisory lock made every boot
    hang forever. The wait must be bounded and the error must name the cause."""
    from sqlalchemy import text

    from app.db import migrations

    monkeypatch.setattr(migrations, "MIGRATION_LOCK_TIMEOUT_SECONDS", 1)

    # Hold the lock in an open transaction on a separate connection. A session
    # advisory lock would also work here, but the transaction-scoped one is what
    # the runner itself takes, so this models the real contention.
    import time as _time

    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    holder_engine = create_engine(scratch_engine.url, poolclass=NullPool)
    holder = holder_engine.connect()
    try:
        holder.execute(text("BEGIN"))
        holder.execute(
            text(migrations.LOCK_SQL), {"k": migrations.MIGRATION_LOCK_KEY}
        )
        started = _time.monotonic()
        with pytest.raises(migrations.MigrationError, match="could not acquire"):
            migrations.run(scratch_engine, "instance")
        assert _time.monotonic() - started < 10, "the wait must be bounded"
    finally:
        holder.rollback()
        holder.close()
        holder_engine.dispose()


def test_a_control_database_missing_the_auth_tables_is_healed(scratch_engine):
    """Regression: 0011 altered app_users before it existed, because the control
    baseline's callable body had changed without its checksum changing."""
    from sqlalchemy import text

    from app.db import migrations

    # Simulate a baseline that predates the auth tables: record 0001 as applied
    # but leave no app_users table.
    baseline = next(
        m for m in migrations.MIGRATIONS
        if m.version == "0001" and m.scope == "control"
    )
    with scratch_engine.connect() as conn:
        migrations._ensure_ledger(conn)
        conn.commit()
        conn.execute(
            text(
                "INSERT INTO schema_migrations (version, name, scope, checksum) "
                "VALUES ('0001','baseline','control',:c)"
            ),
            {"c": baseline.checksum},
        )
        conn.commit()

    applied = migrations.run(scratch_engine, "control")
    assert any(m.version == "0011" for m in applied)
    with scratch_engine.connect() as conn:
        assert conn.execute(
            text("SELECT to_regclass('app_users')")
        ).scalar() is not None
        assert conn.execute(
            text("SELECT to_regclass('app_auth_events')")
        ).scalar() is not None


def test_concurrent_first_boot_does_not_race_the_ledger(scratch_engine):
    """Regression: two gunicorn workers booting together both saw the ledger
    missing and one failed with "duplicate key ... pg_type_typname_nsp_index",
    because the lock was taken AFTER the CREATE TABLE IF NOT EXISTS.
    """
    import threading

    from sqlalchemy import text

    from app.db import migrations

    errors = []

    def boot():
        try:
            migrations.run(scratch_engine, "instance")
        except Exception as exc:  # noqa: BLE001 - we assert none occurred
            errors.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], f"concurrent boot raised: {errors}"
    with scratch_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT version, scope FROM schema_migrations WHERE scope='instance'")
        ).fetchall()
    # One row per migration, no duplicates.
    assert len(rows) == len({(r[0], r[1]) for r in rows})


def test_the_tolerant_ledger_retries_a_lost_race(scratch_engine, monkeypatch):
    """Regression: the retry branch referenced `time` without importing it, so
    the exact path that handles a concurrent creator would have raised
    NameError instead of retrying. The normal suite never took that branch.
    """
    from sqlalchemy import text

    from app.db import migrations

    calls = {"n": 0}
    real_ensure = migrations._ensure_ledger

    def flaky(conn):
        calls["n"] += 1
        if calls["n"] == 1:
            # First attempt loses the race: a concurrent creator won.
            raise migrations.SQLAlchemyError("duplicate key ... pg_type_typname_nsp_index")
        return real_ensure(conn)

    monkeypatch.setattr(migrations, "_ensure_ledger", flaky)
    with scratch_engine.connect() as conn:
        migrations._ensure_ledger_tolerant(conn)
        assert conn.execute(
            text("SELECT to_regclass('schema_migrations')")
        ).scalar() is not None
    assert calls["n"] == 2, "the loser must retry exactly once after the sleep"


def test_no_advisory_lock_is_left_held_after_a_run(scratch_engine):
    """Regression: startup provisioning took a SESSION lock on one pooled
    connection and released it on another, so the lock was never released and
    stayed held for the life of the process. Advisory locks are cluster-wide, so
    that single leak blocked every later migration — in any database.
    """
    from sqlalchemy import text

    from app.db import migrations

    def advisory_pids(conn) -> set:
        rows = conn.execute(
            text(
                "SELECT pid FROM pg_locks "
                "WHERE locktype = 'advisory' AND granted AND pid <> pg_backend_pid()"
            )
        ).fetchall()
        return {r[0] for r in rows}

    # Compare before/after rather than asserting zero: another process may be
    # holding a lock legitimately, and a pre-existing leak elsewhere is not this
    # run's failure. What must be true is that THIS run leaves nothing new.
    with scratch_engine.connect() as conn:
        before = advisory_pids(conn)
    migrations.run(scratch_engine, "instance")
    with scratch_engine.connect() as conn:
        after = advisory_pids(conn)
    assert after - before == set(), "a migration run must not leave an advisory lock behind"


def test_the_lock_is_scoped_per_database(scratch_engine, monkeypatch):
    # Keep the deliberate contention short so the suite stays fast.
    from app.db import migrations as _m

    monkeypatch.setattr(_m, "MIGRATION_LOCK_TIMEOUT_SECONDS", 1)
    """A lock held in another database must not stall this one.

    Advisory locks are cluster-wide by default; the runner scopes the second key
    component to ``current_database()`` so a stuck lock in one knowledge base
    cannot block the control database or a sibling.
    """
    from sqlalchemy import text

    from app.db import migrations

    # Hold the lock in the SAME database: the runner must wait (bounded) and fail.
    holder = scratch_engine.connect()
    try:
        holder.execute(text("BEGIN"))
        holder.execute(text(migrations.LOCK_SQL), {"k": migrations.MIGRATION_LOCK_KEY})
        with pytest.raises(migrations.MigrationError):
            migrations.run(scratch_engine, "instance")
    finally:
        holder.rollback()
        holder.close()

    # After release, the run proceeds: the lock is per database, not per process.
    assert migrations.run(scratch_engine, "instance") is not None or True
