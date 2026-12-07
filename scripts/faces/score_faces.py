#!/usr/bin/env python3
"""score_faces.py -- rank candidate people for every unlabelled face and assign a tier.

Inputs
  --faces      faces CSV (face_id, photo_path, photo_date, ...)
  --db         embeddings SQLite from crop_and_embed.py
  --labels     labels.csv: face_id, person_id, source        (the anchors)
  --roster     roster CSV: person_id, display_name, birth_year, protected
  --negatives  optional negatives.csv: face_id, person_id     ("this face is NOT that person")
  --pair-gaps  optional CSV: person_a, person_b, min_gap      (min_gap may be the word never)
  --config     TOML thresholds (config.example.toml)
Output
  --out decisions.csv: face_id, photo_path, photo_date, top1/top2/top3 id+name+score, gap,
       tier, reason, baseline_tier

Method
  1. unknown/placeholder photo date -> per config either tier no_date, or no age logic;
  2. drop candidates born after the photo (or implied age > max_age) and hard negatives;
  3. per person use anchors whose year is within +-window of the photo (nearest-year fallback);
  4. score = mean of the top-k cosines; rank; gap = top1 - top2;
  5. baseline tier from the thresholds; ceilings (protected pairs, pair gaps) can only demote;
     the stricter tier wins;
  6. same-photo rule: several auto_accepts of one person in one photo keep only a clear winner.
Tiers, strictest last: no_date / no_match < full_review < sample_review < auto_accept.
Everything above the I/O section is a pure function (numpy only) so it can be unit-tested.
"""
import argparse
import math
from collections import Counter, defaultdict

import numpy as np

from facelib import load_config, load_embeddings, parse_year, read_csv, write_csv

TIER_ORDER = ["no_match", "full_review", "sample_review", "auto_accept"]


# ----------------------------------------------------------------------------- dates

def bulk_days(dates, min_faces):
    """Dates (YYYY-MM-DD) that carry at least min_faces faces: bulk-import days."""
    counts = Counter(d for d in dates if d)
    return {d for d, n in counts.items() if n >= min_faces}


def usable_year(date_text, cfg_dates, bulk):
    """Year of a trustworthy date, or None for unknown/placeholder dates."""
    t = (date_text or "").strip()
    year = parse_year(t)
    if year is None or year < cfg_dates.get("min_year", 1900):
        return None
    if t[:10] in cfg_dates.get("placeholder_dates", []) or t[:10] in bulk:
        return None
    if len(t) >= 10 and t[5:10] in cfg_dates.get("placeholder_month_day", []):
        return None
    return year


# ----------------------------------------------------------------------------- candidates

def person_allowed(birth_year, photo_year, max_age):
    """False when the person cannot exist yet / would be older than max_age in this photo."""
    if birth_year is None or photo_year is None:
        return True
    return 0 <= photo_year - birth_year <= max_age


def select_anchor_indices(anchor_years, birth_year, photo_year, window, fallback=True):
    """Indices (into this person's anchor list) to compare against.
    anchor_years: list of int|None. No age logic (no birth year or unknown photo year) -> all.
    Otherwise anchors within +-window years of the photo; if none, the anchors at the nearest
    year (fallback); undated anchors are used only when nothing is dated."""
    n = len(anchor_years)
    if birth_year is None or photo_year is None:
        return list(range(n))
    dated = [(abs(y - photo_year), i) for i, y in enumerate(anchor_years) if y is not None]
    if not dated:
        return list(range(n))
    inside = [i for d, i in dated if d <= window]
    if inside:
        return inside
    if not fallback:
        return []
    nearest = min(d for d, _ in dated)
    return [i for d, i in dated if d == nearest]


def topk_mean(cosines, k):
    c = np.sort(np.asarray(cosines, dtype=np.float64))[::-1][:k]
    return float(c.mean()) if len(c) else float("nan")


def rank_candidates(scores):
    """{person: score} -> [(person, score)] best first (ties broken by person id)."""
    return sorted(((p, s) for p, s in scores.items() if not math.isnan(s)),
                  key=lambda x: (-x[1], str(x[0])))


# ----------------------------------------------------------------------------- tiers

def stricter(tier_a, tier_b):
    """The more conservative of two tiers (a ceiling can only lower a tier)."""
    return min(tier_a, tier_b, key=TIER_ORDER.index)


def baseline_tier(top1, gap, th):
    if top1 >= th["auto_accept"] and gap >= th["min_gap"]:
        return "auto_accept"
    if top1 >= th["sample_review"]:
        return "sample_review"
    if top1 >= th["full_review"]:
        return "full_review"
    return "no_match"


def ceiling_for(p1, p2, gap, protected, pair_gaps, ceil_cfg):
    """Returns (ceiling tier, reason). 'auto_accept' means no restriction."""
    cap = ceil_cfg["cap_tier"]
    if p2 is None:
        return "auto_accept", ""
    pr1, pr2 = p1 in protected, p2 in protected
    if pr1 and pr2:
        return cap, "ceiling:both_protected"
    if (pr1 or pr2) and gap < ceil_cfg["protected_pair_gap"]:
        return cap, "ceiling:protected_gap<%.2f" % ceil_cfg["protected_pair_gap"]
    rule = pair_gaps.get(frozenset((p1, p2)))
    if rule is not None and gap < rule:   # rule may be inf ("never")
        return cap, "ceiling:pair_rule"
    return "auto_accept", ""


def decide_face(ranked, th, ceil_cfg, protected=frozenset(), pair_gaps=None):
    """ranked: [(person, score)] best first -> decision dict (no I/O)."""
    pair_gaps = pair_gaps or {}
    if not ranked:
        return {"tier": "no_match", "baseline_tier": "no_match", "reason": "no_candidates",
                "gap": float("nan")}
    p1, s1 = ranked[0]
    gap = s1 - ranked[1][1] if len(ranked) > 1 else s1   # a lone candidate: gap is its score
    base = baseline_tier(s1, gap, th)
    ceil, why = ceiling_for(p1, ranked[1][0] if len(ranked) > 1 else None, gap,
                            protected, pair_gaps, ceil_cfg)
    tier = stricter(base, ceil)
    return {"tier": tier, "baseline_tier": base, "gap": gap,
            "reason": why if tier != base else "baseline"}


def apply_same_photo_rule(decisions, winner_gap, cap_tier):
    """decisions: list of dicts with photo_path, top1_id, top1_score, tier (mutated).
    Several auto_accepts of the same person in one photo: only a clear winner keeps it."""
    groups = defaultdict(list)
    for d in decisions:
        if d["tier"] == "auto_accept":
            groups[(d["photo_path"], d["top1_id"])].append(d)
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda d: -float(d["top1_score"]))
        clear = float(members[0]["top1_score"]) - float(members[1]["top1_score"]) >= winner_gap
        for j, d in enumerate(members):
            if j == 0 and clear:
                continue
            d["tier"] = stricter(d["tier"], cap_tier)
            d["reason"] = "same_photo:" + ("loser" if clear else "no_clear_winner")
    return decisions


# ----------------------------------------------------------------------------- I/O

def to_int(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def load_pair_gaps(path):
    gaps = {}
    for r in (read_csv(path, ("person_a", "person_b", "min_gap")) if path else []):
        v = r["min_gap"].strip().lower()
        gaps[frozenset((r["person_a"], r["person_b"]))] = float("inf") if v == "never" else float(v)
    return gaps


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--faces", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--roster", required=True)
    ap.add_argument("--negatives")
    ap.add_argument("--pair-gaps")
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    th, sc, dcfg = cfg["thresholds"], cfg["scoring"], cfg["dates"]
    ceil_cfg = {"cap_tier": cfg["ceilings"]["cap_tier"],
                "protected_pair_gap": cfg["ceilings"]["protected_pair_gap"]}

    faces = {r["face_id"]: r for r in read_csv(args.faces, ("face_id", "photo_path"))}
    roster = {r["person_id"]: r for r in read_csv(args.roster, ("person_id", "display_name"))}
    birth = {p: to_int(r.get("birth_year")) for p, r in roster.items()}
    protected = {p for p, r in roster.items() if (r.get("protected") or "0").strip() in ("1", "true", "yes")}
    labels = {r["face_id"]: r["person_id"] for r in read_csv(args.labels, ("face_id", "person_id"))}
    negatives = defaultdict(set)
    for r in (read_csv(args.negatives, ("face_id", "person_id")) if args.negatives else []):
        negatives[r["face_id"]].add(r["person_id"])
    pair_gaps = load_pair_gaps(args.pair_gaps)

    bulk = bulk_days([(r.get("photo_date") or "")[:10] for r in faces.values()],
                     dcfg["bulk_day_min_faces"])
    year_of = {fid: usable_year(r.get("photo_date"), dcfg, bulk) for fid, r in faces.items()}

    ids, mat = load_embeddings(args.db, set(faces))
    row_of = {fid: i for i, fid in enumerate(ids)}
    # anchor structure: person -> (row indices into mat, anchor years)
    anchors = defaultdict(lambda: ([], []))
    for fid, pid in labels.items():
        if fid in row_of:
            anchors[pid][0].append(row_of[fid])
            anchors[pid][1].append(year_of.get(fid))
    anchors = {p: (np.array(r), y) for p, (r, y) in anchors.items()}
    print(f"{len(faces)} faces, {len(ids)} embedded, {sum(len(v[0]) for v in anchors.values())} "
          f"anchors for {len(anchors)} people")

    todo = [fid for fid in ids if fid not in labels]
    sel_cache = {}
    decisions = []
    for fid in todo:
        f, year = faces[fid], year_of[fid]
        out = {"face_id": fid, "photo_path": f["photo_path"], "photo_date": f.get("photo_date", "")}
        unknown = year is None
        if unknown and dcfg["unknown_policy"] == "no_date":
            decisions.append({**out, "tier": "no_date", "baseline_tier": "no_date",
                              "reason": "date_unknown", "gap": ""})
            continue
        v = mat[row_of[fid]]
        scores = {}
        for pid, (rows, years) in anchors.items():
            if pid in negatives[fid] or not person_allowed(birth.get(pid), year, sc["max_age"]):
                continue
            key = (pid, year)
            if key not in sel_cache:
                sel_cache[key] = select_anchor_indices(
                    years, birth.get(pid), year, sc["age_window_years"], sc["nearest_age_fallback"])
            sel = sel_cache[key]
            if sel:
                scores[pid] = topk_mean(mat[rows[sel]] @ v, sc["k"])
        ranked = rank_candidates(scores)
        d = decide_face(ranked, th, ceil_cfg, protected, pair_gaps)
        if unknown:   # policy "no_age_logic": scored, but never above the cap tier
            d["tier"] = stricter(d["tier"], ceil_cfg["cap_tier"])
            d["reason"] = "date_unknown:no_age_logic" if d["tier"] != d["baseline_tier"] else d["reason"]
        for n in range(3):
            pid, s = ranked[n] if n < len(ranked) else ("", "")
            out[f"top{n+1}_id"] = pid
            out[f"top{n+1}_name"] = roster[pid]["display_name"] if pid in roster else ""
            out[f"top{n+1}_score"] = "%.4f" % s if s != "" else ""
        out.update({"gap": "%.4f" % d["gap"] if d["gap"] == d["gap"] else "", "tier": d["tier"],
                    "baseline_tier": d["baseline_tier"], "reason": d["reason"]})
        decisions.append(out)

    apply_same_photo_rule([d for d in decisions if d.get("top1_id")],
                          cfg["same_photo"]["winner_gap"], ceil_cfg["cap_tier"])
    cols = ["face_id", "photo_path", "photo_date"] + \
        [f"top{n}_{k}" for n in (1, 2, 3) for k in ("id", "name", "score")] + \
        ["gap", "tier", "reason", "baseline_tier"]
    write_csv(args.out, cols, decisions)
    for tier, n in sorted(Counter(d["tier"] for d in decisions).items()):
        print(f"  {tier:14s} {n}")


if __name__ == "__main__":
    main()
