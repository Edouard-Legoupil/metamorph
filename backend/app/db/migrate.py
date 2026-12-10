"""Migration CLI.

    python -m app.db.migrate status
    python -m app.db.migrate upgrade            # control + every instance
    python -m app.db.migrate upgrade --scope control
    python -m app.db.migrate list

Running it is safe at any time: steps already recorded are skipped, and the
advisory lock means two concurrent runs serialise rather than race.
"""

from __future__ import annotations

import argparse
import json
import sys

from app.database import engine
from app.db import migrations


def _instance_engines():
    """Every provisioned instance database, resolved lazily.

    Imported here rather than at module scope so `list`/`status` work even when
    the control schema is not reachable.
    """
    from app.services.kb import provisioning
    from app.services.kb.session import instance_engine

    for row in provisioning.list_instances(include_archived=True):
        database_name = row.get("database_name")
        if not database_name:
            continue
        try:
            yield row.get("slug") or database_name, instance_engine(database_name)
        except Exception as exc:  # unreachable instance must not stop the sweep
            print(f"! {row.get('slug')}: {exc}", file=sys.stderr)


def _upgrade(scope: str) -> int:
    failures = 0
    if scope in ("control", "all"):
        applied = migrations.run(engine, "control")
        print(f"control: applied {len(applied)}")
    if scope in ("instance", "all"):
        for slug, instance_engine in _instance_engines():
            try:
                applied = migrations.run(instance_engine, "instance")
                print(f"{slug}: applied {len(applied)}")
            except Exception as exc:
                failures += 1
                print(f"{slug}: FAILED {exc}", file=sys.stderr)
    return 1 if failures else 0


def _status(scope: str) -> int:
    print(f"control current: {migrations.current_version(engine, 'control')}")
    if scope in ("instance", "all"):
        for slug, instance_engine in _instance_engines():
            try:
                print(f"{slug} current: {migrations.current_version(instance_engine, 'instance')}")
            except Exception as exc:
                print(f"{slug}: {exc}", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Metamorph schema migrations")
    parser.add_argument("command", choices=["upgrade", "status", "list"])
    parser.add_argument("--scope", choices=["control", "instance", "all"], default="all")
    parser.add_argument("--json", action="store_true", help="machine-readable output for 'list'")
    args = parser.parse_args(argv)

    if args.command == "list":
        rows = list(migrations.describe(args.scope))
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(f"{row['version']}  {row['scope']:8s}  {row['name']}")
        return 0
    if args.command == "status":
        return _status(args.scope)
    return _upgrade(args.scope)


if __name__ == "__main__":
    raise SystemExit(main())
