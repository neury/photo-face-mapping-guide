#!/usr/bin/env python3
"""Remove Takeout's own exact duplicate copies (moves, never deletes).

Purpose:  Takeout writes one photo into "Photos from <year>" and again into
          every album folder. Files with the same SHA-256 are the same
          content; keep one and move the rest to a holding folder.
Inputs:   --root  the merged, extracted Takeout tree
          --db    manifest (table files_hash is filled in and reused)
Outputs:  non-keepers moved to --holding, keeping their relative paths
          (only with --apply); every move is logged in the manifest.
Pipeline: step 1 (run first, before sidecar matching).

Keeper rule: the copy whose path contains "Photos from " (shortest if
several); if no copy has it, the shortest path, and the group is printed
so you can review it. "-edited" files and "(1)" collisions have different
content, so they never share a hash and are left alone.

Resumable: hashes already stored with the same size and mtime are skipped.
Undo:      python3 takeout_db.py --db manifest.sqlite undo --reason dedupe_exact --apply
"""
import argparse
import hashlib
import os
from collections import defaultdict

from takeout_db import connect, move_with_log, walk_files

CHUNK = 1024 * 1024  # 1 MB


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def hash_tree(conn, root, skip):
    """Hash every non-JSON file under root that is not already in the table."""
    known = {p: (s, m) for p, s, m in conn.execute("SELECT path, size, mtime FROM files_hash")}
    new = 0
    for path in walk_files(root, skip_dirs=skip):
        if path.lower().endswith(".json"):
            continue  # sidecars are handled by match_sidecars.py
        st = os.stat(path)
        if known.get(path) == (st.st_size, int(st.st_mtime)):
            continue
        conn.execute("INSERT OR REPLACE INTO files_hash VALUES (?,?,?,?)",
                     (path, sha256_file(path), st.st_size, int(st.st_mtime)))
        new += 1
        if new % 500 == 0:
            conn.commit()
            print(f"  hashed {new} files...")
    conn.commit()
    return new


def choose_keeper(paths):
    """Return (keeper, used_fallback)."""
    preferred = [p for p in paths if "Photos from " in p]
    pool = preferred or paths
    return min(pool, key=lambda p: (len(p), p)), not preferred


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True, help="extracted Takeout folder, e.g. <takeout_dir>")
    ap.add_argument("--db", required=True)
    ap.add_argument("--holding", required=True, help="folder for moved duplicates, e.g. <work>/Duplicates-Removed")
    ap.add_argument("--apply", action="store_true", help="really move files (default: dry run)")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    holding = os.path.abspath(args.holding)
    conn = connect(args.db)
    print(f"Hashing under {root} ...")
    print(f"  {hash_tree(conn, root, [holding])} new or changed files hashed")

    groups = defaultdict(list)
    for h, path in conn.execute("SELECT hash, path FROM files_hash"):
        if path.startswith(root + os.sep) and os.path.exists(path):
            groups[h].append(path)

    moved = fallback_groups = 0
    for paths in groups.values():
        if len(paths) < 2:
            continue
        keeper, fallback = choose_keeper(paths)
        if fallback:
            fallback_groups += 1
            print(f"REVIEW (no 'Photos from ' copy): keeping {keeper}")
            for p in paths:
                if p != keeper:
                    print(f"    duplicate: {p}")
        for p in paths:
            if p == keeper:
                continue
            dst = os.path.join(holding, os.path.relpath(p, root))
            if args.apply:
                move_with_log(conn, p, dst, "dedupe_exact")
            elif moved < 10:
                print(f"would move: {p} -> {dst}")
            moved += 1

    verb = "moved" if args.apply else "would be moved (dry run; add --apply)"
    print(f"{moved} duplicate files {verb}; {fallback_groups} groups had no 'Photos from ' copy")


if __name__ == "__main__":
    main()
