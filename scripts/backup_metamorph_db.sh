#!/usr/bin/env bash
#
# Backup the metamorph PostgreSQL database (parcimonie-pg) to a timestamped dump.
#
# Why this exists: the metamorph tables were found empty on 2026-12-09 with no
# dump, no WAL archive (archive_mode=off) and no snapshot anywhere, so the lost
# rows were unrecoverable. A scheduled dump is the cheapest way to make the next
# loss a restore instead of an outage.
#
# Design notes:
#   * pg_dump runs through `podman exec` against the running container, so no
#     port, password or client install is needed (local socket peer auth).
#   * --no-owner --no-acl so the dump restores under any role.
#   * plain SQL, gzipped, so it can be inspected with zcat and restored with psql
#     without matching a pg_restore version.
#   * written to a .tmp first and moved on success, so an interrupted dump never
#     looks like a good backup.
#
# Env overrides: METAMORPH_PG_CONTAINER, METAMORPH_PG_USER, METAMORPH_PG_DB,
#                METAMORPH_BACKUP_DIR, METAMORPH_BACKUP_KEEP.
set -euo pipefail

CONTAINER="${METAMORPH_PG_CONTAINER:-parcimonie-pg}"
DB_USER="${METAMORPH_PG_USER:-metamorph}"
DB_NAME="${METAMORPH_PG_DB:-metamorph}"
DEST="${METAMORPH_BACKUP_DIR:-/home/edouard/parcimonie/metamorph/backups}"
KEEP="${METAMORPH_BACKUP_KEEP:-14}"

mkdir -p "$DEST"
ts="$(date -u +%Y%m%dT%H%M%SZ)"
out="$DEST/metamorph-$ts.sql.gz"
tmp="$out.tmp"

# pipefail is set, so a failed pg_dump aborts before we move the temp file.
podman exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner --no-acl \
  | gzip -9 > "$tmp"
mv "$tmp" "$out"

# Prove the archive is intact and non-trivial before trusting it.
gzip -t "$out"
size="$(stat -c %s "$out")"
if [ "$size" -lt 200 ]; then
  echo "backup failed: $out is only ${size} bytes" >&2
  rm -f "$out"
  exit 1
fi

# Retention: keep the newest $KEEP dumps, delete older ones.
# shellcheck disable=SC2012
ls -1t "$DEST"/metamorph-*.sql.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f

echo "$(date -u +%FT%TZ) ok $out ${size}B"
