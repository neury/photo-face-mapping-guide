#!/usr/bin/env python3
"""Find look-alike (near duplicate) photos: same picture, different file.

Purpose:  After import, the library holds re-compressed or resized copies of
          the same photo. This finds them and keeps the best one of each
          group. It only writes a plan CSV; moving is a separate, explicit
          step (--apply-plan) that moves files to a review folder.
Inputs:   --root image tree, --db manifest (fingerprint cache table
          image_fp), Pillow + pillow-heif + ImageHash (see
          requirements-optional.txt; imported only when fingerprinting).
Outputs:  --plan CSV (group_id, role keeper/remove, path, distances, ...).
          With --apply-plan: non-keepers moved (never deleted) to
          --review-dir; undo with
          python3 takeout_db.py --db manifest.sqlite undo --reason neardup --apply
Pipeline: step 9 (optional; run on a local mirror, not over the network).
Self-test: python3 find_near_duplicates.py --self-test   (no Pillow needed)

Method: dHash and pHash (64 bit each) + a 32x32 grayscale thumbnail per
image. Candidates come from multi-index hashing: split the dHash into
max_dist+1 = 5 chunks; two hashes within 4 bits must share one identical
chunk (pigeonhole), so only images sharing a chunk are compared (buckets
over 3000 are skipped). A pair is accepted only if ALL hold:
  dHash dist <= 4, pHash dist <= 4 (<= 2 if both have the same resolution,
  to protect burst shots), aspect ratios within 1%, >= 10,000 pixels,
  equal EXIF dates when both have one, and the mean absolute difference of
  the mean-subtracted thumbnails <= 8.
Groups: best-ranked image first; only images that matched it directly join
(no chain merging). Keeper rank: pixels, file size, has EXIF date, short path.
Cost: removed copies do not pass albums/favourites/descriptions to the keeper.
"""
import argparse
import csv
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

MAX_DIST = 4
SAME_RES_PHASH_DIST = 2
BUCKET_CAP = 3000
MIN_PIXELS = 10000
ASPECT_TOL = 0.01
MAX_MAD = 8.0
IMG_EXT = {".jpg", ".jpeg", ".png", ".heic"}


# ---- pure functions (no Pillow needed) -------------------------------------

def hamming(a, b):
    return bin(a ^ b).count("1")


def chunk_bounds(bits=64, max_dist=MAX_DIST):
    n = max_dist + 1
    cuts = [round(i * bits / n) for i in range(n + 1)]
    return list(zip(cuts[:-1], cuts[1:]))


def mih_candidates(dhashes, max_dist=MAX_DIST, cap=BUCKET_CAP):
    """dhashes: {id: 64-bit int}. Returns a set of (i, j) id pairs, i < j, that share a chunk."""
    pairs = set()
    for lo, hi in chunk_bounds(64, max_dist):
        mask = (1 << (hi - lo)) - 1
        buckets = defaultdict(list)
        for ident, h in dhashes.items():
            buckets[(h >> lo) & mask].append(ident)
        for members in buckets.values():
            if 1 < len(members) <= cap:
                members.sort()
                pairs.update((a, b) for i, a in enumerate(members) for b in members[i + 1:])
    return pairs


def mad_after_mean(t1, t2):
    """Mean absolute difference of two equal-length byte sequences, each minus its own mean."""
    m1, m2 = sum(t1) / len(t1), sum(t2) / len(t2)
    return sum(abs((a - m1) - (b - m2)) for a, b in zip(t1, t2)) / len(t1)


def accept_pair(a, b):
    """a, b: dicts with dhash, phash (ints), w, h, exif_date, thumb. Returns (ok, dd, pd, mad)."""
    dd, pd = hamming(a["dhash"], b["dhash"]), hamming(a["phash"], b["phash"])
    limit = SAME_RES_PHASH_DIST if (a["w"], a["h"]) == (b["w"], b["h"]) else MAX_DIST
    ok = (dd <= MAX_DIST and pd <= limit
          and a["w"] * a["h"] >= MIN_PIXELS and b["w"] * b["h"] >= MIN_PIXELS
          and abs((a["w"] / a["h"]) / (b["w"] / b["h"]) - 1) <= ASPECT_TOL
          and not (a["exif_date"] and b["exif_date"] and a["exif_date"] != b["exif_date"]))
    mad = mad_after_mean(a["thumb"], b["thumb"]) if ok else -1.0
    return ok and mad <= MAX_MAD, dd, pd, mad


def rank_key(info):
    """Sort key: best keeper first."""
    return (-info["w"] * info["h"], -info["size"], 0 if info["exif_date"] else 1, len(info["path"]), info["path"])


def group_pairs(infos, accepted):
    """infos: {id: info}; accepted: set of (i, j). No chain merging. Returns [[keeper_id, member_id, ...]]."""
    neighbours = defaultdict(set)
    for i, j in accepted:
        neighbours[i].add(j)
        neighbours[j].add(i)
    assigned, groups = set(), []
    for ident in sorted(infos, key=lambda k: rank_key(infos[k])):
        if ident in assigned or not neighbours[ident]:
            continue
        members = [j for j in sorted(neighbours[ident], key=lambda k: rank_key(infos[k])) if j not in assigned]
        if members:
            assigned.update([ident] + members)
            groups.append([ident] + members)
    return groups


def self_test():
    assert hamming(0b1011, 0b0010) == 2
    h = {1: 0, 2: 1 << 63 | 5, 3: 3, 4: (1 << 64) - 1}
    pairs = mih_candidates(h)
    assert (1, 3) in pairs and (1, 4) not in pairs and (1, 2) in pairs
    assert mih_candidates({i: 0 for i in range(5)}, cap=3) == set()      # bucket cap
    assert mad_after_mean([10, 20, 30], [110, 120, 130]) == 0            # brightness ignored
    big = dict(path="a", w=4000, h=3000, size=5, exif_date="x")
    small = dict(path="bb", w=400, h=300, size=9, exif_date=None)
    assert rank_key(big) < rank_key(small)
    infos = {1: big, 2: small, 3: dict(small, path="c"), 4: dict(small, path="d")}
    # 1-2 and 2-3 match but 1-3 does not: no chain merging, 3 stays out of 1's group
    groups = group_pairs(infos, {(1, 2), (2, 3)})
    assert groups == [[1, 2]], groups
    a = dict(dhash=0, phash=0, w=100, h=100, exif_date=None, thumb=bytes(range(20)))
    b = dict(a, phash=0b111)                       # phash dist 3: ok for different size, not for same size
    assert accept_pair(a, dict(b, w=200, h=200))[0] and not accept_pair(a, b)[0]
    assert not accept_pair(dict(a, exif_date="1"), dict(a, exif_date="2"))[0]
    print("self-test passed")


# ---- fingerprinting (needs Pillow, pillow-heif, ImageHash) -----------------

def fingerprint(path):
    try:
        from PIL import Image, ImageOps
        import imagehash
        import pillow_heif
    except ImportError as exc:
        raise SystemExit(f"Missing optional dependency ({exc}). Install with: "
                         "pip install -r requirements-optional.txt")
    pillow_heif.register_heif_opener()
    with Image.open(path) as im:
        exif_date = (im.getexif().get_ifd(0x8769).get(36867) or "") if im.getexif() else ""
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        thumb = im.convert("L").resize((32, 32)).tobytes()
        return (path, "%016x" % int(str(imagehash.dhash(im)), 16), "%016x" % int(str(imagehash.phash(im)), 16),
                w, h, os.path.getsize(path), exif_date, thumb)


def fingerprint_tree(conn, root, workers):
    from takeout_db import walk_files
    conn.execute("CREATE TABLE IF NOT EXISTS image_fp (path TEXT PRIMARY KEY, dhash TEXT, phash TEXT, "
                 "w INTEGER, h INTEGER, size INTEGER, exif_date TEXT, thumb BLOB)")
    known = {p for (p,) in conn.execute("SELECT path FROM image_fp")}
    todo = [p for p in walk_files(root) if os.path.splitext(p)[1].lower() in IMG_EXT and p not in known]
    with ThreadPoolExecutor(workers) as pool:
        for n, res in enumerate(pool.map(lambda p: safe(fingerprint, p), todo), 1):
            if res:
                conn.execute("INSERT OR REPLACE INTO image_fp VALUES (?,?,?,?,?,?,?,?)", res)
            if n % 500 == 0:
                conn.commit()
                print(f"  fingerprinted {n}/{len(todo)}")
    conn.commit()


def safe(fn, path):
    try:
        return fn(path)
    except SystemExit:
        raise
    except Exception as exc:  # unreadable image: skip it, keep going
        print(f"skip {path}: {exc}")


def make_plan(conn, root, plan_path):
    infos = {}
    for i, (p, d, ph, w, h, size, ed, thumb) in enumerate(conn.execute("SELECT * FROM image_fp")):
        if p.startswith(root + os.sep) and os.path.exists(p) and w and h:
            infos[i] = dict(path=p, dhash=int(d, 16), phash=int(ph, 16), w=w, h=h, size=size, exif_date=ed, thumb=thumb)
    accepted = set()
    for i, j in mih_candidates({k: v["dhash"] for k, v in infos.items()}):
        ok, *_ = accept_pair(infos[i], infos[j])
        if ok:
            accepted.add((i, j))
    groups = group_pairs(infos, accepted)
    with open(plan_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["group_id", "role", "path", "keeper_path", "dhash_dist", "phash_dist", "mad", "pixels", "bytes"])
        for gid, (keeper, *rest) in enumerate(groups, 1):
            k = infos[keeper]
            w.writerow([gid, "keeper", k["path"], k["path"], 0, 0, 0, k["w"] * k["h"], k["size"]])
            for m in rest:
                _, dd, pd, mad = accept_pair(k, infos[m])
                w.writerow([gid, "remove", infos[m]["path"], k["path"], dd, pd, round(mad, 2),
                            infos[m]["w"] * infos[m]["h"], infos[m]["size"]])
    print(f"{len(groups)} groups, {sum(len(g) - 1 for g in groups)} files to review; plan: {plan_path}")


def apply_plan(conn, plan_path, review_dir, root):
    from takeout_db import move_with_log
    n = 0
    with open(plan_path, newline="") as f:
        for row in csv.DictReader(f):
            if row["role"] == "remove" and os.path.exists(row["path"]):
                move_with_log(conn, row["path"], os.path.join(review_dir, os.path.relpath(row["path"], root)), "neardup")
                n += 1
    print(f"{n} files moved to {review_dir} (nothing deleted)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--root")
    ap.add_argument("--db")
    ap.add_argument("--plan", default="neardup_plan.csv")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply-plan", action="store_true", help="move non-keepers listed in --plan")
    ap.add_argument("--review-dir", help="folder for moved files (needed with --apply-plan)")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not (args.root and args.db):
        ap.error("--root and --db are required")
    from takeout_db import connect
    conn = connect(args.db)
    root = os.path.abspath(args.root)
    if args.apply_plan:
        if not args.review_dir:
            ap.error("--review-dir is required with --apply-plan")
        return apply_plan(conn, args.plan, os.path.abspath(args.review_dir), root)
    fingerprint_tree(conn, root, args.workers)
    make_plan(conn, root, args.plan)


if __name__ == "__main__":
    main()
