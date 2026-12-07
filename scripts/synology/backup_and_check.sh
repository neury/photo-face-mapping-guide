#!/usr/bin/env bash
# backup_and_check.sh -- dump the Synology Photos database, prove the dump is readable,
# and check that the indexer is idle before you read or write anything.
#
# Worked example for Synology Photos. Tested shape: DSM 7.x / Photos 1.9 era (PostgreSQL 11,
# database "synofoto"). Undocumented internals, may differ on your version, take a dump first
# (this script is that dump).
#
# Usage (as an admin on the NAS; sudo needed for the /run/synofoto socket):
#   sudo ./backup_and_check.sh /volume1/backups/synofoto_before_write.dump
#
# What it does, in order:
#   1. refuses to overwrite an existing file, and refuses a relative or home-directory path
#      (under sudo, HOME is on the small system partition -- put the dump on a data volume);
#   2. pg_dump -Fc (custom format; includes the large objects that hold face crops);
#   3. reads the whole dump back with pg_restore into /dev/null (proves it is readable);
#   4. prints size and sha256 (write them down; compare before restoring one day);
#   5. checks the indexer is idle: index_queue empty and no unfinished background_task;
#   6. prints face counts per account (your "before" numbers for write_faces_template.sql).
#
# Exit codes: 0 all good and idle, 3 dump OK but the indexer looks busy, other = failure.
# No passwords are used: the socket connection is trusted for the local admin.
# Nothing is written to the database; the only file created is the dump.

set -euo pipefail

SOCKET_DIR="${PGSOCKET_DIR:-/run/synofoto}"
DB_USER="${PGUSER_PHOTOS:-SynologyPhotos}"
DB_NAME="${PGDATABASE_PHOTOS:-synofoto}"

if [ $# -ne 1 ]; then
  echo "usage: $0 /absolute/path/on/a/data/volume/name.dump" >&2
  exit 2
fi
OUT="$1"

case "$OUT" in
  /*) ;;
  *) echo "refusing: give an absolute path, got '$OUT'" >&2; exit 2 ;;
esac
case "$OUT" in
  /root/*|/home/*|/var/services/homes/*|/tmp/*)
    echo "refusing: '$OUT' is on a small or temporary partition; use a data volume" >&2; exit 2 ;;
esac
if [ -e "$OUT" ]; then
  echo "refusing: '$OUT' already exists (never overwrite a backup)" >&2; exit 2
fi
OUT_DIR="$(dirname "$OUT")"
[ -d "$OUT_DIR" ] || { echo "refusing: directory '$OUT_DIR' does not exist" >&2; exit 2; }

# psql form from the research note: socket, -X (ignore psqlrc), stop on first error.
psql_q() {
  psql -h "$SOCKET_DIR" -U "$DB_USER" -d "$DB_NAME" -X -v ON_ERROR_STOP=1 -At -F ' | ' "$@"
}

echo "== server version"
psql_q -c "SELECT version();"

echo "== pg_dump -Fc -> $OUT"
START=$(date +%s)
pg_dump -h "$SOCKET_DIR" -U "$DB_USER" -d "$DB_NAME" -Fc -f "$OUT"
chmod 600 "$OUT"
echo "dump finished in $(( $(date +%s) - START )) s"

echo "== read-back: pg_restore of the entire dump to /dev/null"
pg_restore -f /dev/null "$OUT"
echo "read-back OK"

SIZE=$(wc -c < "$OUT" | tr -d ' ')
if command -v sha256sum >/dev/null 2>&1; then
  SUM=$(sha256sum "$OUT" | cut -d' ' -f1)
else
  SUM=$(shasum -a 256 "$OUT" | cut -d' ' -f1)
fi
echo "size_bytes=$SIZE"
echo "sha256=$SUM"

echo "== indexer idle check"
QUEUE=$(psql_q -c "SELECT count(*) FROM index_queue;")
TASKS=$(psql_q -c "SELECT count(*) FROM background_task WHERE completion < total;")
echo "index_queue rows              : $QUEUE"
echo "unfinished background tasks   : $TASKS"

echo "== face counts per account (record these)"
psql_q -c "SELECT 'account ' || id_user, count(*) AS faces,
                  count(*) FILTER (WHERE id_person IS NULL) AS unassigned
             FROM face GROUP BY id_user ORDER BY id_user;"
echo "persons per account:"
psql_q -c "SELECT 'account ' || id_user, count(*) FROM person GROUP BY id_user ORDER BY id_user;"

if [ "$QUEUE" != "0" ] || [ "$TASKS" != "0" ]; then
  echo "INDEXER_BUSY: wait, then run the idle check again (psql lines above) before any write" >&2
  echo "DUMP_READY (but not idle) $OUT"
  exit 3
fi
echo "INDEXER_IDLE (this is a single reading: repeat after 30 minutes, counts should not move)"
echo "DUMP_READY $OUT"
