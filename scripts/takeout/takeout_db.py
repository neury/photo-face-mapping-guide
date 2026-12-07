#!/usr/bin/env python3
"""Shared helper for the Takeout import scripts (used by every other script).

Purpose:  One small SQLite "manifest" file holds the state of the whole
          import: hashes, sidecar matches, per-file metadata, Live Photo
          pairs and a log of every file move. Every script gets the file
          with --db, so each step can be stopped and resumed.
Inputs:   a path to the SQLite file (created if missing).
Outputs:  tables (see SCHEMA) and, when run directly, a way to list or undo
          logged moves:
              python3 takeout_db.py --db manifest.sqlite moves
              python3 takeout_db.py --db manifest.sqlite undo --reason dedupe_exact --apply
Pipeline: shared by all steps; not a step by itself.

Safety:   nothing here deletes files. move_with_log never overwrites an
          existing file (it picks a free name instead).
"""
import argparse
import os
import shutil
import sqlite3
import time
import unicodedata

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mpg", ".mpeg", ".wmv", ".3gp", ".mts", ".m2ts", ".mkv", ".flv", ".webm"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
SKIP_DIRS = {"@eaDir", "#recycle", ".git"}
SKIP_FILES = {".DS_Store", "Thumbs.db"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files_hash (
    path TEXT PRIMARY KEY, hash TEXT, size INTEGER, mtime INTEGER);
CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT, old_path TEXT, new_path TEXT,
    reason TEXT, ts TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS json_match (
    media_path TEXT PRIMARY KEY, json_path TEXT, match_type TEXT, prefix_len INTEGER);
CREATE TABLE IF NOT EXISTS file_manifest (
    path TEXT PRIMARY KEY, date_taken TEXT, date_source TEXT, undated INTEGER,
    lat REAL, lon REAL, has_exif_gps INTEGER, people TEXT, description TEXT,
    favorited INTEGER, is_video INTEGER, embedded INTEGER DEFAULT 0, embed_note TEXT);
CREATE TABLE IF NOT EXISTS live_photo_pairs (
    image_path TEXT PRIMARY KEY, video_path TEXT, content_id TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS video_probe (
    path TEXT PRIMARY KEY, container TEXT, brand TEXT, vcodec TEXT, acodec TEXT,
    action TEXT, flags TEXT);
"""

# (table, column) pairs that hold a file path; kept in sync after a move.
PATH_COLUMNS = [
    ("files_hash", "path"), ("json_match", "media_path"), ("file_manifest", "path"),
    ("live_photo_pairs", "image_path"), ("live_photo_pairs", "video_path"),
    ("video_probe", "path"),
]


def connect(db_path):
    """Open (or create) the manifest and make sure all tables exist."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")      # keep the DB on a local disk, not a network share
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


def nfc(text):
    """Unicode NFC form. macOS often stores NFD; Linux tools expect NFC."""
    return unicodedata.normalize("NFC", text)


def walk_files(root, skip_dirs=()):
    """Yield file paths under root in a stable order.

    Skips @eaDir, #recycle, .DS_Store, AppleDouble ._* files, and any
    absolute folder listed in skip_dirs (for example a holding folder).
    """
    skip_abs = {os.path.abspath(d) for d in skip_dirs}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and os.path.abspath(os.path.join(dirpath, d)) not in skip_abs)
        for name in sorted(filenames):
            if name in SKIP_FILES or name.startswith("._"):
                continue
            yield os.path.join(dirpath, name)


def exists_ci(path):
    """True if path exists, ignoring case (safe on case-insensitive disks)."""
    if os.path.lexists(path):
        return True
    folder, name = os.path.split(path)
    try:
        return any(nfc(n).lower() == nfc(name).lower() for n in os.listdir(folder))
    except OSError:
        return False


def free_name(path):
    """Return path, or 'name__2.ext', 'name__3.ext'... if it is taken."""
    if not exists_ci(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while exists_ci(f"{stem}__{n}{ext}"):
        n += 1
    return f"{stem}__{n}{ext}"


def update_paths(conn, old, new):
    """Point every table at the new path of a moved file."""
    for table, col in PATH_COLUMNS:
        conn.execute(f"UPDATE OR REPLACE {table} SET {col}=? WHERE {col}=?", (new, old))


def move_with_log(conn, src, dst, reason):
    """Move src to dst without ever overwriting; log it; return the final path."""
    final = free_name(dst)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    shutil.move(src, final)
    conn.execute("INSERT INTO moves (old_path, new_path, reason, ts) VALUES (?,?,?,?)",
                 (src, final, reason, time.strftime("%Y-%m-%d %H:%M:%S")))
    update_paths(conn, src, final)
    conn.commit()
    return final


def undo_moves(conn, reason_prefix, apply):
    """Move files back to where they were, newest move first."""
    rows = conn.execute("SELECT id, old_path, new_path FROM moves WHERE undone=0 AND reason LIKE ? "
                        "ORDER BY id DESC", (reason_prefix + "%",)).fetchall()
    done = 0
    for mid, old, new in rows:
        if not os.path.exists(new) or exists_ci(old):
            print(f"skip (missing source or target taken): {new} -> {old}")
            continue
        print(f"{'undo' if apply else 'would undo'}: {new} -> {old}")
        if apply:
            os.makedirs(os.path.dirname(old), exist_ok=True)
            shutil.move(new, old)
            update_paths(conn, new, old)
            conn.execute("UPDATE moves SET undone=1 WHERE id=?", (mid,))
            conn.commit()
        done += 1
    print(f"{done} of {len(rows)} moves {'undone' if apply else 'would be undone (dry run; add --apply)'}")


def main():
    ap = argparse.ArgumentParser(description="Inspect or undo logged moves in the manifest.")
    ap.add_argument("--db", required=True, help="SQLite manifest file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("moves", help="count logged moves per reason")
    u = sub.add_parser("undo", help="move files back (dry run unless --apply)")
    u.add_argument("--reason", required=True, help="reason prefix, e.g. dedupe_exact")
    u.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    conn = connect(args.db)
    if args.cmd == "moves":
        for reason, n, undone in conn.execute("SELECT reason, COUNT(*), SUM(undone) FROM moves GROUP BY reason"):
            print(f"{reason}: {n} moves, {undone} undone")
    else:
        undo_moves(conn, args.reason, args.apply)


if __name__ == "__main__":
    main()
