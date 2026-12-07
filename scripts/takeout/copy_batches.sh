#!/usr/bin/env bash
# Copy the planned batches to the photo server, one batch at a time.
#
# Purpose:  rsync each batch_NNNN.txt (from plan_batches.py) and remember which
#           batches finished, so an interrupted run can simply be started again.
# Inputs:   SRC_ROOT   the organized library (same folder you gave plan_batches.py)
#           DEST_ROOT  the server's photo folder (local path or host:path)
#           BATCH_DIR  folder with batch_NNNN.txt files
#           STATE_FILE text file listing finished batches (created if missing)
# Outputs:  files copied to DEST_ROOT; one line per finished batch in STATE_FILE.
# Pipeline: step 10, after plan_batches.py. Copies only; never deletes anything.
#
# Usage:    ./copy_batches.sh SRC_ROOT DEST_ROOT BATCH_DIR STATE_FILE
# Optional environment:
#   CHOWN="user:group"   passed to rsync --chown (needs root on the receiving side)
#   SETTLE_CMD="..."     command run after each batch, e.g. a script that waits
#                        until the server's indexer is idle
#
# Run it as the right user. Photo servers usually only index files owned by the
# account whose library they belong to. If you run as root (needed for --chown),
# set CHOWN, or run chown -R on the destination afterwards. Do not use sudo
# inside a long unattended run: it can ask for a password halfway through and hang.
#
# --checksum compares file contents, not just size and mtime, so a corrected
# file with the same size and date is not skipped by mistake.
set -euo pipefail

if [ "$#" -ne 4 ]; then
    echo "usage: $0 SRC_ROOT DEST_ROOT BATCH_DIR STATE_FILE" >&2
    exit 2
fi
SRC_ROOT=$1
DEST_ROOT=$2
BATCH_DIR=$3
STATE_FILE=$4
touch "$STATE_FILE"

extra=()
if [ -n "${CHOWN:-}" ]; then
    extra+=("--chown=$CHOWN")
fi

# Plain read loop (works on bash 3.2 too; batch names contain no spaces)
batches=()
while IFS= read -r line; do batches+=("$line"); done < <(find "$BATCH_DIR" -maxdepth 1 -name 'batch_*.txt' -print | sort)

for batch in "${batches[@]}"; do
    name=$(basename "$batch")
    if grep -qxF "$name" "$STATE_FILE"; then
        echo "skip $name (already done)"
        continue
    fi
    echo "copying $name ($(wc -l < "$batch") files)"
    rc=0
    rsync -a --checksum "${extra[@]+"${extra[@]}"}" --files-from="$batch" "$SRC_ROOT/" "$DEST_ROOT/" || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "rsync failed with exit code $rc on $name; not marking it done. Fix and re-run." >&2
        exit "$rc"
    fi
    echo "$name" >> "$STATE_FILE"          # only reached when rsync exited 0
    if [ -n "${SETTLE_CMD:-}" ]; then
        echo "waiting: $SETTLE_CMD"
        bash -c "$SETTLE_CMD"
    fi
done
echo "all batches done"
