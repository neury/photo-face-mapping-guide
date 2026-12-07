#!/usr/bin/env python3
"""Match every media file to its Google Takeout JSON sidecar.

Purpose:  Takeout's sidecar names are inconsistent: "<file>.json", the newer
          "<file>.supplemental-metadata.json", names truncated at about 46
          characters, and "(n)" counters in different places. This script
          matches them per folder in three passes and reports what is left.
Inputs:   --root  Takeout tree (after dedupe_exact.py)
          --db    manifest
Outputs:  table json_match(media_path, json_path, match_type, prefix_len)
          with match_type exact / fuzzy / inherit / unmatched, plus
          unmatched_media.csv and orphan_json.csv in --report-dir.
Pipeline: step 2.

Passes (each JSON is claimed by one media file only):
  1. exact name patterns
  2. longest common prefix: at least 75% of the shorter name AND >= 8 chars;
     ties are left unmatched rather than guessed
  3. a Live Photo video with no sidecar inherits the same-stem still's sidecar
Re-check the unmatched report on every new export; Google changes the naming.
"""
import argparse
import csv
import os
import re
from collections import defaultdict

from takeout_db import IMAGE_EXT, VIDEO_EXT, connect, walk_files

MIN_PREFIX_CHARS = 8
MIN_PREFIX_RATIO = 0.75


def exact_candidates(name):
    """Return (own, counter_variants): JSON names to try for a media file name.

    "own" is tried for every file first. The counter variants are only for
    names like IMG_1259(1).JPG and run second, because the plain "IMG_1259.JPG.json"
    belongs to the file without the counter and must not be stolen by it.
    """
    own = [name + ".json", name + ".supplemental-metadata.json"]
    m = re.match(r"^(.*)\((\d+)\)(\.[^.]*)$", name)  # IMG_1259(1).JPG
    if not m:
        return own, []
    base, n, ext = m.groups()
    b = base + ext
    return own, [f"{b}({n}).json", f"{b}.supplemental-metadata({n}).json",
                 f"{b}({n}).supplemental-metadata.json", b + ".json"]


def json_key(json_name):
    """JSON name without '.json' and without a (possibly truncated) '.supplemental-metadata'."""
    key = re.sub(r"\.json$", "", json_name, flags=re.I)
    return re.sub(r"\.supp[a-z-]*(\(\d+\))?$", "", key, flags=re.I)


def common_prefix_len(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def match_folder(media_names, json_names):
    """Return {media_name: (json_name or None, match_type, prefix_len)} for one folder."""
    by_lower = {j.lower(): j for j in json_names}
    claimed, result = set(), {}

    # Pass 1: exact patterns (own names first for everyone, then the "(n)" variants)
    for stage in (0, 1):
        for m in sorted(n for n in media_names if n not in result):
            for cand in exact_candidates(m)[stage]:
                j = by_lower.get(cand.lower())
                if j and j not in claimed:
                    claimed.add(j)
                    result[m] = (j, "exact", len(m))
                    break

    # Pass 2: fuzzy prefix match for truncated names
    for m in sorted(n for n in media_names if n not in result):
        scored = []
        for j in json_names:
            if j in claimed:
                continue
            key = json_key(j)
            n = common_prefix_len(m.lower(), key.lower())
            if n >= MIN_PREFIX_CHARS and n >= MIN_PREFIX_RATIO * min(len(m), len(key)):
                scored.append((n, j))
        scored.sort(reverse=True)
        if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):  # unique best only
            claimed.add(scored[0][1])
            result[m] = (scored[0][1], "fuzzy", scored[0][0])

    # Pass 3: Live Photo video inherits its still's sidecar
    stills = {os.path.splitext(n)[0].lower(): result[n]
              for n in media_names if n in result and os.path.splitext(n)[1].lower() in IMAGE_EXT}
    for m in sorted(n for n in media_names if n not in result):
        stem, ext = os.path.splitext(m)
        if ext.lower() in VIDEO_EXT and stem.lower() in stills:
            result[m] = (stills[stem.lower()][0], "inherit", 0)

    for m in media_names:
        result.setdefault(m, (None, "unmatched", 0))
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--report-dir", default=".", help="where the two CSV reports go")
    args = ap.parse_args()

    media, jsons = defaultdict(list), defaultdict(list)
    for path in walk_files(os.path.abspath(args.root)):
        folder, name = os.path.split(path)
        ext = os.path.splitext(name)[1].lower()
        if ext == ".json":
            jsons[folder].append(name)
        elif ext in IMAGE_EXT | VIDEO_EXT:
            media[folder].append(name)

    conn = connect(args.db)
    conn.execute("DELETE FROM json_match")  # always recomputed from the current tree
    counts = defaultdict(int)
    unmatched, claimed_json = [], set()
    for folder, names in media.items():
        for name, (j, kind, plen) in match_folder(names, jsons.get(folder, [])).items():
            jp = os.path.join(folder, j) if j else None
            conn.execute("INSERT INTO json_match VALUES (?,?,?,?)", (os.path.join(folder, name), jp, kind, plen))
            counts[kind] += 1
            if kind == "unmatched":
                unmatched.append([os.path.join(folder, name)])
            elif kind != "inherit":
                claimed_json.add(jp)
    conn.commit()

    orphans = [[os.path.join(f, j)] for f, names in jsons.items() for j in names
               if os.path.join(f, j) not in claimed_json]
    os.makedirs(args.report_dir, exist_ok=True)
    for fname, header, rows in (("unmatched_media.csv", "media_path", unmatched),
                                ("orphan_json.csv", "json_path", orphans)):
        with open(os.path.join(args.report_dir, fname), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow([header])
            w.writerows(sorted(rows))
    print("match results:", dict(counts))
    print(f"{len(unmatched)} unmatched media, {len(orphans)} orphan JSON files (see {args.report_dir})")


if __name__ == "__main__":
    main()
