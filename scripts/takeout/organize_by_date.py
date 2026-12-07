#!/usr/bin/env python3
"""Clean up file names and move files into <dest>/YYYY/MM.

Purpose:  Takeout adds "(1)", "(2)" to names. After exact duplicates are
          gone, anything still suffixed is different content, so the suffix
          is stripped and real name clashes get a short disambiguator.
Inputs:   --db manifest (file_manifest with dates), --root the tree to
          organize, --dest the clean library folder.
Outputs:  a plan CSV (--plan) always; with --apply, files are moved and every
          move is logged in the manifest (undo: takeout_db.py undo --reason organize).
Pipeline: step 6. JSON sidecars are left behind (the data is embedded now).

Rules
  * Only purely numeric suffixes go: "IMG(1)" and "IMG(1)(1)" yes, "IMG(check)" no.
  * A "unit" is every file with the same folder and stem (a still and its
    Live Photo video). A unit is renamed and moved as one, so both halves
    keep the same stem and land in the same folder (date of the still).
  * Name clashes are compared case-insensitively. The unit with no suffix
    (else the smallest suffix number) keeps the clean name; the others get
    "_<YYYYMMDD-HHMMSS>" from their date, or "_<8 hex of the SHA-256>"
    when that is taken too. Files already in <dest> also count as clashes.
  * Files with no known date go to <dest>/2000/01 (the sentinel folder).
"""
import argparse
import csv
import hashlib
import os
import re
from collections import defaultdict

from takeout_db import IMAGE_EXT, connect, exists_ci, move_with_log, nfc

SUFFIX_RE = re.compile(r"^(?P<base>.*?)(?P<suffix>(?:\(\d+\))+)$")


def split_suffix(stem):
    """'IMG_1(2)' -> ('IMG_1', 2); 'IMG_1' -> ('IMG_1', 0); nested suffixes sum their last number."""
    m = SUFFIX_RE.match(stem)
    if not m or not m.group("base"):
        return stem, 0
    return m.group("base"), int(re.findall(r"\((\d+)\)", m.group("suffix"))[-1])


def short_hash(conn, path):
    row = conn.execute("SELECT hash FROM files_hash WHERE path=?", (path,)).fetchone()
    if row:
        return row[0][:8]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:8]


def build_plan(conn, root, dest):
    """Return plan rows [(old, new, how)] without touching any file."""
    manifest = {p: (d or "2000-01-01 00:00:00") for p, d in conn.execute("SELECT path, date_taken FROM file_manifest")}
    units = defaultdict(list)
    for path in manifest:
        if path.startswith(root + os.sep) and not path.startswith(dest + os.sep) and os.path.exists(path):
            stem = os.path.splitext(os.path.basename(path))[0]
            units[(os.path.dirname(path), stem)].append(path)

    def unit_order(item):
        (folder, stem), _ = item
        return (split_suffix(stem)[1] > 0, split_suffix(stem)[1], len(folder), folder, stem)

    taken, plan = set(), []   # taken: lower-case destination paths already promised
    for (folder, stem), paths in sorted(units.items(), key=unit_order):
        base, num = split_suffix(stem)
        stills = [p for p in paths if os.path.splitext(p)[1].lower() in IMAGE_EXT]
        date = manifest[(stills or paths)[0]]
        out_dir = os.path.join(dest, date[0:4], date[5:7])

        def targets(new_stem):
            return [os.path.join(out_dir, new_stem + os.path.splitext(p)[1]) for p in paths]

        def clash(ts):
            return any(nfc(t).lower() in taken or exists_ci(t) for t in ts)

        new_stem, how = base, ("stripped" if num else "clean")
        if clash(targets(new_stem)):
            stamp = date.replace("-", "").replace(" ", "-").replace(":", "")
            for new_stem, how in ((f"{base}_{stamp}", "disambiguated_date"),
                                  (f"{base}_{short_hash(conn, paths[0])}", "disambiguated_hash")):
                if not clash(targets(new_stem)):
                    break
            else:
                new_stem, how = f"{base}_{short_hash(conn, paths[0])}_{num}", "disambiguated_hash_n"
        for p, t in zip(paths, targets(new_stem)):
            taken.add(nfc(t).lower())
            plan.append((p, t, how))
    return plan


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--root", required=True, help="tree to organize, e.g. <takeout_dir>")
    ap.add_argument("--dest", required=True, help="library folder that receives YYYY/MM, e.g. <library_dir>")
    ap.add_argument("--plan", default="organize_plan.csv", help="plan CSV to write")
    ap.add_argument("--apply", action="store_true", help="really move files (default: dry run)")
    args = ap.parse_args()

    conn = connect(args.db)
    plan = build_plan(conn, os.path.abspath(args.root), os.path.abspath(args.dest))
    with open(args.plan, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["old_path", "new_path", "how"])
        w.writerows(plan)
    counts = defaultdict(int)
    for old, new, how in plan:
        counts[how] += 1
        if args.apply:
            move_with_log(conn, old, new, "organize")
    print(f"{len(plan)} files planned ({dict(counts)}); plan written to {args.plan}")
    print("moved and logged." if args.apply else "dry run only; add --apply to move.")


if __name__ == "__main__":
    main()
