#!/usr/bin/env bash
# Postgres backup for the Maestro stack (U-23).
#
# Dumps the `maestro` and `windmill` databases (custom format, pg_restore-able)
# plus role definitions from the running postgres container, then prunes dumps
# older than KEEP_DAYS. Safe to run while the stack is live (pg_dump takes a
# consistent snapshot; it never locks writers out).
#
# Usage:
#   ./infra/backup.sh                       # defaults below
#   BACKUP_DIR=/mnt/nas/maestro KEEP_DAYS=30 ./infra/backup.sh
#
# Scheduled by infra/systemd/maestro-backup.timer (daily 00:30 — before the
# 1AM shutdown window). Restore procedure: docs/DEPLOY.md §Backups.
set -euo pipefail

BACKUP_DIR=${BACKUP_DIR:-/opt/maestro/backups}
KEEP_DAYS=${KEEP_DAYS:-14}
CONTAINER=${CONTAINER:-infra-postgres-1}
STAMP=$(date +%Y%m%d-%H%M%S)

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "error: postgres container '$CONTAINER' not found (is the stack up?)" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"

# Write to .tmp and mv into place only on success: the host-side redirect
# creates the file BEFORE pg_dump runs, so a mid-dump failure (disk full,
# container restart) would otherwise leave a truncated dump with a legitimate
# name — the exact corruption a backup exists to prevent.
trap 'rm -f "$BACKUP_DIR"/*."tmp-$STAMP"' EXIT

for db in maestro windmill; do
  out="$BACKUP_DIR/${db}-${STAMP}.dump"
  docker exec "$CONTAINER" pg_dump -U maestro -Fc "$db" > "$out.tmp-$STAMP"
  mv "$out.tmp-$STAMP" "$out"
  echo "dumped $db -> $out ($(du -h "$out" | cut -f1))"
done

# Roles/globals (tiny, plain SQL — pg_dump doesn't include them).
out="$BACKUP_DIR/globals-${STAMP}.sql"
docker exec "$CONTAINER" pg_dumpall -U maestro --globals-only > "$out.tmp-$STAMP"
mv "$out.tmp-$STAMP" "$out"

# Prune old backups (the dir is dedicated to these files).
find "$BACKUP_DIR" -name '*.dump' -mtime +"$KEEP_DAYS" -delete
find "$BACKUP_DIR" -name 'globals-*.sql' -mtime +"$KEEP_DAYS" -delete

echo "backup complete: $BACKUP_DIR (stamp $STAMP, keeping $KEEP_DAYS days)"
