#!/usr/bin/env python3
"""make_review_page.py -- build ONE self-contained HTML review page plus a batch manifest.

Inputs
  --decisions  decisions.csv from score_faces.py
  --crops      directory of <face_id>.jpg review crops (crop_and_embed.py)
  --db         embeddings SQLite (near-duplicate collapse; faces without one are always kept)
  --config     TOML (uses dedupe.near_duplicate, default 0.97)
  --tiers      tiers to review (default sample_review,full_review)
  --labels     optional labels.csv; with --control-fraction F it supplies hidden control cards
Outputs
  --out        the HTML file (crops embedded as data URIs; works offline, no server)
  --manifest   JSON written next to it: batch id, answer columns, allowed answers and every
               card (card_id, face_id, top1/top2 ids, control flag, expected answer).
               ingest_answers.py validates the answers file against it.

The page (one card at a time)
  keys   1 top-1 is right | 2 top-2 is right | 3 neither | 4 unsure | 5 skip
  each answer auto-advances; arrow keys go back/forward; answers live in localStorage
  (survive a reload, per batch id); the Export button downloads answers.csv with the fixed
  columns  batch_id, card_id, face_id, top1_id, top2_id, answer, answered_at.
Ordering (all decided here in Python, none in the page): cards are grouped by top-1 person,
hardest first (lowest gap) inside each group, and near-duplicates (cosine >= 0.97) of a card
already kept in the same group are dropped (listed in the manifest as "collapsed").
Hidden controls: a known-right card (the face's real person shown as top-1, expected 1) and
a known-wrong card (two other people shown, expected 3), mixed into the groups. If one is
answered wrongly the page shows a red warning, and ingest_answers.py refuses the batch.
"""
import argparse
import base64
import hashlib
import json
import random
from collections import defaultdict
from pathlib import Path

import numpy as np

from facelib import load_config, load_embeddings, read_csv

ANSWERS = ["1", "2", "3", "4", "5"]
COLUMNS = ["batch_id", "card_id", "face_id", "top1_id", "top2_id", "answer", "answered_at"]
PLACEHOLDER = ("data:image/svg+xml;base64," + base64.b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"><rect width="160" '
    b'height="160" fill="#ccc"/><text x="80" y="85" text-anchor="middle" font-size="14">no crop</text></svg>'
).decode())


# ----------------------------------------------------------------------------- pure parts

def collapse_near_duplicates(face_ids, emb_by_id, threshold):
    """Greedy, in input order: keep a face unless its cosine to an already kept face is
    >= threshold. A face without an embedding is always kept. Returns (kept, dropped dict
    {dropped_id: kept_id})."""
    kept, dropped, kept_vecs = [], {}, []
    for fid in face_ids:
        v = emb_by_id.get(fid)
        if v is not None and kept_vecs:
            sims = np.array([x[1] for x in kept_vecs]) @ v
            j = int(np.argmax(sims))
            if sims[j] >= threshold:
                dropped[fid] = kept_vecs[j][0]
                continue
        kept.append(fid)
        if v is not None:
            kept_vecs.append((fid, v))
    return kept, dropped


def order_groups(rows):
    """rows: decision dicts. -> {top1_id: rows sorted by ascending gap}, groups sorted by
    size (biggest first) then id. Python 3.7+ dicts keep this order."""
    groups = defaultdict(list)
    for r in rows:
        groups[r["top1_id"]].append(r)
    for g in groups.values():
        g.sort(key=lambda r: (float(r["gap"]) if r.get("gap") else 9.0, r["face_id"]))
    return dict(sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])))


def make_controls(groups, labelled, names, fraction, rng):
    """Control cards inserted into the groups (mutates `groups`; returns list of controls).
    labelled: {person_id: [face_ids]}. Half known-right (own person as top-1), half known-wrong."""
    n_total = sum(len(g) for g in groups.values())
    want = int(n_total * fraction)
    controls = []
    people = [p for p in groups if p in labelled]
    for i in range(want):
        if not people:
            break
        host = rng.choice(people)
        if i % 2 == 0:      # known right: a labelled face of the host person, expected 1
            face = rng.choice(labelled[host])
            card = {"face_id": face, "top1_id": host, "top2_id": "", "gap": "", "expected": "1"}
        else:               # known wrong: a face of someone else, shown under the host person
            others = [p for p in labelled if p != host]
            if not others:
                continue
            owner = rng.choice(others)
            face = rng.choice(labelled[owner])
            second = rng.choice([p for p in labelled if p not in (host, owner)] or [host])
            card = {"face_id": face, "top1_id": host, "top2_id": second if second != host else "",
                    "gap": "", "expected": "3"}
        card.update({"top1_score": "", "top2_score": "", "photo_date": "", "control": True,
                     "top1_name": names.get(host, host), "top2_name": names.get(card["top2_id"], "")})
        pos = rng.randint(0, len(groups[host]))
        groups[host].insert(pos, card)
        controls.append(card)
    return controls


# ----------------------------------------------------------------------------- page

HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Face review</title><style>
body{font:16px system-ui,sans-serif;margin:0;background:#1d1f21;color:#eee;text-align:center}
#top{padding:8px;background:#2a2d30;font-size:14px}#grp{font-size:20px;margin:10px}
img{max-width:min(90vw,480px);max-height:55vh;border:2px solid #555;image-rendering:auto}
#warn{display:none;background:#b00020;padding:8px;font-weight:bold}
.k{display:inline-block;margin:4px 6px;padding:4px 10px;background:#3a3f44;border-radius:4px}
button{font-size:14px;margin:8px}#info{margin:6px;font-size:18px}small{color:#aaa}
</style></head><body>
<div id="warn">A control card was answered wrongly. Slow down; this batch will be refused on ingest.</div>
<div id="top"></div><div id="grp"></div><img id="img" alt="face"><div id="info"></div>
<div><span class="k">1 top-1 right</span><span class="k">2 top-2 right</span><span class="k">3 neither</span>
<span class="k">4 unsure</span><span class="k">5 skip</span></div>
<small>arrows: back / forward</small><br><button id="exp">Export answers CSV</button>
<script>
const D=__DATA__, KEY="review_"+D.batch_id, COLS=__COLS__;
let ans=JSON.parse(localStorage.getItem(KEY)||"{}"), i=0;
for(let j=0;j<D.cards.length;j++){ if(!(D.cards[j].card_id in ans)){i=j;break;} i=D.cards.length-1;}
function bad(){return D.cards.filter(c=>c.expected&&ans[c.card_id]&&ans[c.card_id].a!==c.expected&&!["4","5"].includes(ans[c.card_id].a)).length;}
function show(){
  const c=D.cards[i], a=ans[c.card_id];
  document.getElementById("img").src=c.img;
  document.getElementById("grp").textContent=c.group+"  ("+c.pos+"/"+c.n+")";
  document.getElementById("top").textContent="card "+(i+1)+"/"+D.cards.length+"  answered "+Object.keys(ans).length+
     (a?"   [this card: "+a.a+"]":"");
  const g=c.gap===""?"":"  gap "+c.gap;
  document.getElementById("info").innerHTML="1: <b>"+c.top1_name+"</b> "+c.top1_score+
     (c.top2_name?"<br>2: "+c.top2_name+" "+c.top2_score:"")+"<br><small>"+c.date+g+"</small>";
  document.getElementById("warn").style.display=bad()?"block":"none";
}
function answer(k){const c=D.cards[i];ans[c.card_id]={a:k,t:new Date().toISOString()};
  localStorage.setItem(KEY,JSON.stringify(ans)); if(i<D.cards.length-1)i++; show();}
document.addEventListener("keydown",e=>{
  if("12345".includes(e.key)&&e.key.length===1)answer(e.key);
  else if(e.key==="ArrowLeft"&&i>0){i--;show();}
  else if(e.key==="ArrowRight"&&i<D.cards.length-1){i++;show();}});
document.getElementById("exp").onclick=()=>{
  const q=s=>'"'+String(s).replace(/"/g,'""')+'"';
  const lines=[COLS.join(",")];
  for(const c of D.cards){const a=ans[c.card_id]; if(!a)continue;
    lines.push([D.batch_id,c.card_id,c.face_id,c.top1_id,c.top2_id,a.a,a.t].map(q).join(","));}
  const b=new Blob([lines.join("\\n")+"\\n"],{type:"text/csv"});
  const l=document.createElement("a");l.href=URL.createObjectURL(b);l.download="answers_"+D.batch_id+".csv";l.click();};
show();
</script></body></html>"""


def data_uri(path):
    p = Path(path)
    if not p.exists():
        return PLACEHOLDER
    return "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--decisions", required=True)
    ap.add_argument("--crops", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--tiers", default="sample_review,full_review")
    ap.add_argument("--labels")
    ap.add_argument("--control-fraction", type=float, default=0.0)
    ap.add_argument("--max-cards", type=int, default=300)
    ap.add_argument("--per-group", type=int, default=0, help="max cards per top-1 person (0 = no limit)")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    rng = random.Random(args.seed)
    tiers = set(args.tiers.split(","))
    rows = [r for r in read_csv(args.decisions, ("face_id", "top1_id", "tier")) if r["tier"] in tiers and r["top1_id"]]
    ids, mat = load_embeddings(args.db, {r["face_id"] for r in rows} | set())
    emb = {fid: mat[i] for i, fid in enumerate(ids)}
    names = {}
    for r in rows:
        names[r["top1_id"]] = r.get("top1_name") or r["top1_id"]
        if r.get("top2_id"):
            names[r["top2_id"]] = r.get("top2_name") or r["top2_id"]

    groups, collapsed = {}, {}
    for pid, grp in order_groups(rows).items():
        kept, dropped = collapse_near_duplicates([r["face_id"] for r in grp], emb, cfg["dedupe"]["near_duplicate"])
        collapsed.update(dropped)
        keep = set(kept)
        groups[pid] = [r for r in grp if r["face_id"] in keep][:args.per_group or None]

    # trim to max-cards by cutting from the end of the last groups
    total = 0
    for pid in list(groups):
        room = max(args.max_cards - total, 0)
        groups[pid] = groups[pid][:room]
        total += len(groups[pid])
        if not groups[pid]:
            del groups[pid]

    controls = []
    if args.labels and args.control_fraction > 0:
        lab = defaultdict(list)
        for r in read_csv(args.labels, ("face_id", "person_id")):
            if (Path(args.crops) / f"{r['face_id']}.jpg").exists():
                lab[r["person_id"]].append(r["face_id"])
        controls = make_controls(groups, dict(lab), names, args.control_fraction, rng)

    batch_id = hashlib.sha256(json.dumps([[c["face_id"] for c in g] for g in groups.values()]).encode()).hexdigest()[:10]
    cards = []
    for pid, grp in groups.items():
        for pos, c in enumerate(grp, 1):
            cards.append({
                "card_id": f"c{len(cards)+1:05d}", "face_id": c["face_id"], "group": names.get(pid, pid),
                "pos": pos, "n": len(grp), "top1_id": pid, "top2_id": c.get("top2_id", ""),
                "top1_name": names.get(pid, pid), "top1_score": c.get("top1_score", ""),
                "top2_name": c.get("top2_name", ""), "top2_score": c.get("top2_score", ""),
                "gap": c.get("gap", ""), "date": c.get("photo_date", ""),
                "expected": c.get("expected", ""), "control": bool(c.get("control"))})
    for c in cards:
        c["img"] = data_uri(Path(args.crops) / f"{c['face_id']}.jpg")

    data = json.dumps({"batch_id": batch_id, "cards": cards}).replace("</", "<\\/")
    Path(args.out).write_text(HTML.replace("__DATA__", data).replace("__COLS__", json.dumps(COLUMNS)),
                              encoding="utf-8")
    manifest = {"batch_id": batch_id, "columns": COLUMNS, "allowed_answers": ANSWERS,
                "cards": [{k: c[k] for k in ("card_id", "face_id", "top1_id", "top2_id", "control", "expected")}
                          for c in cards],
                "collapsed": collapsed}
    Path(args.manifest).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"batch {batch_id}: {len(cards)} cards ({len(controls)} controls), "
          f"{len(collapsed)} near-duplicates collapsed, {len(groups)} groups -> {args.out}")


if __name__ == "__main__":
    main()
