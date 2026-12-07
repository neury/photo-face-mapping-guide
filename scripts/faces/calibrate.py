#!/usr/bin/env python3
"""calibrate.py -- propose thresholds from your own labelled faces (leave-one-out).

Every labelled face (anchor) is used as a query and scored against the OTHER anchors with
the same scoring function score_faces.py uses (age window, mean of top-k). Collecting the
scores against its own person ("within") and against every other person ("across") gives two
distributions. Thresholds are read off them:

    auto_accept   = median of within
    full_review   = 90th percentile of across
    sample_review = midpoint of the two
    min_gap       = across p90 - across p50, never below 0.02

Anchor-leak guard (important): gallery faces are dropped when they are near-identical to
the query (cosine >= calibration_leak, default 0.985; burst shots and duplicates) or come
from the same photo. Without this the validation looks perfect and the thresholds are far
too optimistic.

Inputs : --faces, --db, --labels (face_id, person_id, source), --config; optional --roster
         (birth years enable the age window), --max-queries N (random sample, default 5000).
Output : percentile tables on stdout and a ready-to-paste [thresholds] block. With
         --out-json the same numbers as JSON. Nothing is modified.

The proposal is a starting point: print the distributions, look at them, then set the
numbers by hand and confirm with a reviewed sample (see make_review_page.py).
"""
import argparse
import json
from collections import defaultdict

import numpy as np

from facelib import load_config, load_embeddings, read_csv
from score_faces import (bulk_days, person_allowed, select_anchor_indices, to_int, topk_mean,
                         usable_year)

PCTS = (1, 5, 10, 25, 50, 75, 90, 95, 99)


def percentiles(values):
    if len(values) == 0:
        return {}
    return {p: float(np.percentile(values, p)) for p in PCTS}


def propose_thresholds(within, across, min_gap_floor=0.02):
    """Pure: two score lists -> proposed thresholds dict (or None if either is empty)."""
    if len(within) == 0 or len(across) == 0:
        return None
    auto = float(np.median(within))
    full = float(np.percentile(across, 90))
    gap = max(min_gap_floor, full - float(np.percentile(across, 50)))
    return {"auto_accept": round(auto, 4), "sample_review": round((auto + full) / 2, 4),
            "full_review": round(full, 4), "min_gap": round(gap, 4)}


def leave_one_out(sim, persons, years, photos, birth, cfg, leak, window, k, max_age,
                  queries, fallback=True):
    """Pure core. sim: anchor x anchor cosine matrix; persons/years/photos: per-anchor lists.
    Returns (within scores, across scores)."""
    by_person = defaultdict(list)
    for j, p in enumerate(persons):
        by_person[p].append(j)
    within, across = [], []
    code = {ph: n for n, ph in enumerate(dict.fromkeys(photos))}
    codes = np.array([code[ph] for ph in photos])
    for i in queries:
        usable = (sim[i] < leak) & (codes != codes[i])
        usable[i] = False
        for p, members in by_person.items():
            if not person_allowed(birth.get(p), years[i], max_age):
                continue
            cand = [j for j in members if usable[j]]
            if not cand:
                continue
            sel = select_anchor_indices([years[j] for j in cand], birth.get(p), years[i],
                                        window, fallback)
            if not sel:
                continue
            s = topk_mean(sim[i, [cand[x] for x in sel]], k)
            (within if p == persons[i] else across).append(s)
    return within, across


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--faces", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--roster")
    ap.add_argument("--config", required=True)
    ap.add_argument("--max-queries", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out-json")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    sc, dcfg = cfg["scoring"], cfg["dates"]
    faces = {r["face_id"]: r for r in read_csv(args.faces, ("face_id", "photo_path"))}
    labels = {r["face_id"]: r["person_id"] for r in read_csv(args.labels, ("face_id", "person_id"))}
    birth = {}
    if args.roster:
        birth = {r["person_id"]: to_int(r.get("birth_year")) for r in read_csv(args.roster, ("person_id",))}

    ids, mat = load_embeddings(args.db, set(labels) & set(faces))
    if len(ids) < 2:
        raise SystemExit("need at least 2 labelled faces with embeddings")
    bulk = bulk_days([(r.get("photo_date") or "")[:10] for r in faces.values()],
                     dcfg["bulk_day_min_faces"])
    persons = [labels[f] for f in ids]
    years = [usable_year(faces[f].get("photo_date"), dcfg, bulk) for f in ids]
    photos = [faces[f]["photo_path"] for f in ids]
    with np.errstate(all="ignore"):   # some BLAS builds emit spurious float32 matmul warnings
        sim = mat @ mat.T

    rng = np.random.default_rng(args.seed)
    n = len(ids)
    queries = rng.permutation(n)[:args.max_queries]
    within, across = leave_one_out(sim, persons, years, photos, birth, cfg,
                                   cfg["dedupe"]["calibration_leak"], sc["age_window_years"],
                                   sc["k"], sc["max_age"], queries, sc["nearest_age_fallback"])
    print(f"{n} anchors, {len(set(persons))} people, {len(queries)} queries")
    print(f"within-person scores: {len(within)}   across-person scores: {len(across)}")
    for name, vals in (("within", within), ("across", across)):
        pc = percentiles(vals)
        print(f"{name:7s} " + "  ".join(f"p{p}={v:.3f}" for p, v in pc.items()))

    proposal = propose_thresholds(within, across)
    if proposal is None:
        raise SystemExit("not enough data to propose thresholds (need 2+ people, 2+ photos each)")
    print("\n# proposed (a starting point; check against a reviewed sample)\n[thresholds]")
    for key, val in proposal.items():
        print(f"{key} = {val}")
    if args.out_json:
        with open(args.out_json, "w") as fh:
            json.dump({"proposal": proposal, "within": percentiles(within),
                       "across": percentiles(across)}, fh, indent=2)


if __name__ == "__main__":
    main()
