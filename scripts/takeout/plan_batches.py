#!/usr/bin/env python3
"""Split the finished library into copy batches for the server.

Purpose:  Copying everything at once overloads a server's indexer and makes
          failures hard to recover from. Chronological batches of about
          1,500 files let you copy, wait for the server to settle, and resume.
Inputs:   --root the organized library (<library_dir>/YYYY/MM/...)
Outputs:  --out-dir/batch_0001.txt, batch_0002.txt ... : relative paths, one
          per line, ready for  rsync --files-from=batch_0001.txt  (see
          copy_batches.sh). Also batch_index.tsv with the count per batch.
Pipeline: step 10 (last import step). Reads only; changes no media file.

Rules
  * Files are ordered by relative path (YYYY/MM first, then name).
  * A Live Photo pair (same folder and stem, image + video) is one unit and
    never split across batches.
  * A batch closes once it reaches --target files (default 1500). A short
    last batch (< --min, default 500) is merged into the previous one, or
    the two are re-balanced if that would pass --max (default 3000).
  * Paths are written in Unicode NFC. macOS may store NFD names, and a list
    with NFD names silently misses accented files on Linux. If your tree is
    on a Linux disk that really stores NFD names, use --keep-form.
"""
import argparse
import os
from collections import defaultdict

from takeout_db import IMAGE_EXT, VIDEO_EXT, nfc, walk_files


def make_units(rel_paths):
    """Group sorted relative paths into units: a pair stays together, others are alone."""
    by_stem = defaultdict(list)
    for p in rel_paths:
        by_stem[os.path.splitext(p)[0].lower()].append(p)
    units, seen = [], set()
    for p in rel_paths:
        key = os.path.splitext(p)[0].lower()
        if key in seen:
            continue
        seen.add(key)
        group = by_stem[key]
        exts = {os.path.splitext(g)[1].lower() for g in group}
        is_pair = len(group) == 2 and exts & IMAGE_EXT and exts & VIDEO_EXT
        units.extend([group] if is_pair else [[g] for g in group])
    return units


def chunk(units, target, minimum, maximum):
    batches, current, count = [], [], 0
    for u in units:
        if count and count + len(u) > maximum:
            batches.append(current)
            current, count = [], 0
        current.append(u)
        count += len(u)
        if count >= target:
            batches.append(current)
            current, count = [], 0
    if current:
        batches.append(current)
    if len(batches) > 1 and sum(len(u) for u in batches[-1]) < minimum:
        last = batches.pop()
        merged = batches.pop() + last
        if sum(len(u) for u in merged) <= maximum:
            batches.append(merged)
        else:                                   # too big to merge: split in the middle instead
            half = len(merged) // 2
            batches += [merged[:half], merged[half:]]
    return batches


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True, help="organized library, e.g. <library_dir>")
    ap.add_argument("--out-dir", required=True, help="where batch_NNNN.txt files are written")
    ap.add_argument("--target", type=int, default=1500)
    ap.add_argument("--min", type=int, default=500)
    ap.add_argument("--max", type=int, default=3000)
    ap.add_argument("--keep-form", action="store_true", help="do not convert paths to NFC")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    rel = []
    for path in walk_files(root):
        r = os.path.relpath(path, root)
        if "\n" in r:
            print(f"skipping name with a newline: {r!r}")
            continue
        rel.append(r if args.keep_form else nfc(r))
    rel.sort(key=lambda p: (os.path.dirname(p), os.path.basename(p).lower()))

    batches = chunk(make_units(rel), args.target, args.min, args.max)
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "batch_index.tsv"), "w") as index:
        for n, units in enumerate(batches, 1):
            files = [p for u in units for p in u]
            name = f"batch_{n:04d}.txt"
            with open(os.path.join(args.out_dir, name), "w", encoding="utf-8") as f:
                f.write("\n".join(files) + "\n")
            index.write(f"{name}\t{len(files)}\t{files[0]}\n")
    print(f"{len(rel)} files in {len(batches)} batches written to {args.out_dir}")


if __name__ == "__main__":
    main()
