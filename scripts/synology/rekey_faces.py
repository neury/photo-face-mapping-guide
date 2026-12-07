#!/usr/bin/env python3
"""rekey_faces.py -- carry old face decisions over to a fresh face export, by content.

Why: when the server re-indexes (files replaced, library rebuilt, package upgrade) it may
delete and re-create face rows with NEW ids. Decisions keyed on old face ids are then void.
Photo path and box position survive, so match on those. Never talks to a database.

Inputs
  --old  CSV of decided faces. Needs a path (either `photo_path`, or `folder` + `filename`)
         and a box `x1,y1,x2,y2` (fractions of the EXIF-upright frame). Any other columns
         (old face id, person, decision...) are carried through to the output.
  --new  fresh export of live faces (export_faces.sql output): `face_id, photo_path, x1..y2`.
  --out  output CSV: all old columns plus
           status       MATCHED | AMBIGUOUS | UNMATCHED_NO_PHOTO | UNMATCHED_NO_BOX
           new_face_id  the live face (MATCHED only)
           iou          IoU of the best candidate (blank if none)
           n_candidates live faces on that photo with IoU >= candidate threshold

Rules (thresholds are flags; defaults from the research note)
  candidate   IoU >= 0.50
  accept      best IoU >= 0.85, no second candidate, AND the live face is claimed by no other
              old row (unique both ways). Anything in between is AMBIGUOUS.
  NO_PHOTO    no live face on that path at all (photo gone, renamed, deduplicated)
  NO_BOX      photo has live faces but none overlaps the old box enough
Only MATCHED rows should ever be written back to the server.

Example
  python3 rekey_faces.py --old decisions.csv --new faces_now.csv --out rekeyed.csv
"""
import argparse
import csv
import sys
import unicodedata
from collections import defaultdict


def iou(a, b):
    """Intersection over union of two boxes (x1, y1, x2, y2). 0.0 for degenerate boxes."""
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    inter = ix * iy
    area_a = max(a[2] - a[0], 0.0) * max(a[3] - a[1], 0.0)
    area_b = max(b[2] - b[0], 0.0) * max(b[3] - b[1], 0.0)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def norm_path(path, strip_prefix=""):
    """Comparable path: NFC unicode (macOS and NAS differ), forward slashes, no repeated or
    trailing slashes, optional leading prefix removed. Case is kept (file systems differ)."""
    p = unicodedata.normalize("NFC", path.strip()).replace("\\", "/")
    while "//" in p:
        p = p.replace("//", "/")
    if strip_prefix and p.startswith(strip_prefix):
        p = p[len(strip_prefix):]
    return p.rstrip("/")


def row_path(row, strip_prefix=""):
    if row.get("photo_path"):
        raw = row["photo_path"]
    else:
        raw = (row.get("folder") or "").rstrip("/") + "/" + (row.get("filename") or "")
    return norm_path(raw, strip_prefix)


def row_box(row):
    try:
        return tuple(float(row[k]) for k in ("x1", "y1", "x2", "y2"))
    except (KeyError, TypeError, ValueError):
        return None


def rekey(old_rows, new_rows, cand_iou=0.50, accept_iou=0.85, old_prefix="", new_prefix=""):
    """Return one result dict per old row, in order: status, new_face_id, iou, n_candidates."""
    by_path = defaultdict(list)
    for r in new_rows:
        box = row_box(r)
        if box is not None:
            by_path[row_path(r, new_prefix)].append((r["face_id"], box))

    results = []
    for r in old_rows:
        box = row_box(r)
        faces = by_path.get(row_path(r, old_prefix), [])
        res = {"status": "", "new_face_id": "", "iou": "", "n_candidates": 0, "_best": None}
        if not faces:
            res["status"] = "UNMATCHED_NO_PHOTO"
        else:
            scored = sorted(((iou(box, b), fid) for fid, b in faces), reverse=True) if box else []
            cands = [(v, fid) for v, fid in scored if v >= cand_iou]
            res["n_candidates"] = len(cands)
            if not cands:
                res["status"] = "UNMATCHED_NO_BOX"
            else:
                best_iou, best_id = cands[0]
                res["iou"] = "%.4f" % best_iou
                if best_iou >= accept_iou and len(cands) == 1:
                    res["status"] = "MATCHED"
                    res["new_face_id"] = best_id
                    res["_best"] = best_id
                else:
                    res["status"] = "AMBIGUOUS"
        results.append(res)

    # unique both ways: a live face claimed by two old rows is ambiguous for both
    claims = defaultdict(list)
    for i, res in enumerate(results):
        if res["status"] == "MATCHED":
            claims[res["_best"]].append(i)
    for idxs in claims.values():
        if len(idxs) > 1:
            for i in idxs:
                results[i]["status"] = "AMBIGUOUS"
                results[i]["new_face_id"] = ""
    for res in results:
        res.pop("_best")
    return results


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        return reader.fieldnames or [], list(reader)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--old", required=True, help="CSV of decided faces (path + box)")
    ap.add_argument("--new", required=True, help="fresh face export CSV")
    ap.add_argument("--out", required=True, help="output CSV")
    ap.add_argument("--candidate-iou", type=float, default=0.50)
    ap.add_argument("--accept-iou", type=float, default=0.85)
    ap.add_argument("--old-strip-prefix", default="", help="path prefix to remove from --old paths")
    ap.add_argument("--new-strip-prefix", default="", help="path prefix to remove from --new paths")
    args = ap.parse_args(argv)

    old_cols, old_rows = read_csv(args.old)
    _, new_rows = read_csv(args.new)
    if not old_rows or not new_rows:
        sys.exit("refusing: one of the inputs has no rows")
    for need, cols in (("x1", old_cols), ("y1", old_cols), ("x2", old_cols), ("y2", old_cols)):
        if need not in cols:
            sys.exit("refusing: --old has no column %r" % need)
    if "photo_path" not in old_cols and not {"folder", "filename"} <= set(old_cols):
        sys.exit("refusing: --old needs photo_path, or folder + filename")
    if "face_id" not in new_rows[0] or "photo_path" not in new_rows[0]:
        sys.exit("refusing: --new needs face_id and photo_path columns")

    results = rekey(old_rows, new_rows, args.candidate_iou, args.accept_iou,
                    args.old_strip_prefix, args.new_strip_prefix)
    extra = ["status", "new_face_id", "iou", "n_candidates"]
    out_cols = [c for c in old_cols if c not in extra] + extra
    counts = defaultdict(int)
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=out_cols, extrasaction="ignore")
        w.writeheader()
        for old, res in zip(old_rows, results):
            w.writerow({**old, **res})
            counts[res["status"]] += 1
    for status in ("MATCHED", "AMBIGUOUS", "UNMATCHED_NO_PHOTO", "UNMATCHED_NO_BOX"):
        print("%-20s %d" % (status, counts[status]))


if __name__ == "__main__":
    main()
