#!/usr/bin/env python3
"""ingest_answers.py -- fail-closed ingestion of a review page's answers.csv.

Inputs
  --answers   CSV exported by the review page (batch_id, card_id, face_id, top1_id, top2_id,
              answer, answered_at)
  --manifest  JSON written by make_review_page.py for the same batch
  --labels    labels.csv to append to   (face_id, person_id, source)   created if missing
  --negatives negatives.csv to append to (face_id, person_id, source) created if missing
Effect
  answer 1  -> labels.csv gets (face, top-1 person, source=review)
  answer 2  -> labels.csv gets (face, top-2 person, source=review)
  answer 3  -> negatives.csv gets (face, top-1) and (face, top-2): "neither of these"
  answer 4 / 5 (unsure / skip) -> nothing
  control cards are checked and never written.

Fail closed: the whole file is validated first (columns, batch id, every card against the
manifest, allowed answers, duplicates, wrong control answers, a face already labelled as a
different person). On ANY problem it prints every problem and exits 1 having written
NOTHING. Otherwise both output files are rewritten atomically (temp file, then rename).
Idempotent: running it twice adds zero rows the second time. Use --dry-run to see counts.
"""
import argparse
import csv
import os
import sys
import tempfile

from facelib import read_csv

OUT_COLS = ["face_id", "person_id", "source"]


def validate(rows, file_columns, manifest, labels, ignore_controls=False):
    """Pure: return a list of problem strings (empty = OK).
    labels: {face_id: person_id} already on disk."""
    errors = []
    if list(file_columns) != manifest["columns"]:
        errors.append(f"columns {list(file_columns)} != manifest {manifest['columns']}")
        return errors
    cards = {c["card_id"]: c for c in manifest["cards"]}
    seen = set()
    for n, r in enumerate(rows, 2):  # line numbers as in a spreadsheet (header = 1)
        where = f"line {n}"
        if r["batch_id"] != manifest["batch_id"]:
            errors.append(f"{where}: batch_id {r['batch_id']!r} is not {manifest['batch_id']!r}")
        card = cards.get(r["card_id"])
        if card is None:
            errors.append(f"{where}: unknown card_id {r['card_id']!r}")
            continue
        if r["card_id"] in seen:
            errors.append(f"{where}: duplicate card_id {r['card_id']}")
        seen.add(r["card_id"])
        for key in ("face_id", "top1_id", "top2_id"):
            if r[key] != card[key]:
                errors.append(f"{where}: {key} {r[key]!r} differs from the manifest {card[key]!r}")
        a = r["answer"]
        if a not in manifest["allowed_answers"]:
            errors.append(f"{where}: answer {a!r} is not allowed")
            continue
        if a == "2" and not card["top2_id"]:
            errors.append(f"{where}: answer 2 but the card has no top-2 person")
        if card["control"]:
            if a in ("1", "2", "3") and a != card["expected"] and not ignore_controls:
                errors.append(f"{where}: CONTROL card {r['card_id']} answered {a}, expected {card['expected']}")
            continue
        person = card["top1_id"] if a == "1" else card["top2_id"] if a == "2" else None
        if person and labels.get(card["face_id"], person) != person:
            errors.append(f"{where}: face {card['face_id']} is already labelled {labels[card['face_id']]!r}, "
                          f"answer says {person!r}")
    return errors


def plan_writes(rows, manifest, labels, negatives):
    """Pure: -> (new label rows, new negative rows). Skips controls and rows already present.
    negatives: set of (face_id, person_id)."""
    cards = {c["card_id"]: c for c in manifest["cards"]}
    new_labels, new_negs = [], []
    have_l, have_n = dict(labels), set(negatives)
    for r in rows:
        card = cards[r["card_id"]]
        if card["control"]:
            continue
        a, face = r["answer"], card["face_id"]
        if a in ("1", "2"):
            person = card["top1_id"] if a == "1" else card["top2_id"]
            if face not in have_l:
                new_labels.append({"face_id": face, "person_id": person, "source": "review"})
                have_l[face] = person
        elif a == "3":
            for person in (card["top1_id"], card["top2_id"]):
                if person and (face, person) not in have_n:
                    new_negs.append({"face_id": face, "person_id": person, "source": "review"})
                    have_n.add((face, person))
    return new_labels, new_negs


def read_existing(path):
    if not os.path.exists(path):
        return []
    return read_csv(path, ("face_id", "person_id"))


def atomic_write(path, rows):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=OUT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def main(argv=None):
    import json
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--answers", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--negatives", required=True)
    ap.add_argument("--ignore-controls", action="store_true",
                    help="accept wrong control answers (not recommended)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    with open(args.manifest, encoding="utf-8") as fh:
        manifest = json.load(fh)
    with open(args.answers, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        file_cols, rows = reader.fieldnames or [], list(reader)
    if not rows:
        sys.exit("REFUSED: the answers file has no rows; nothing written")

    old_labels = read_existing(args.labels)
    old_negs = read_existing(args.negatives)
    labels = {r["face_id"]: r["person_id"] for r in old_labels}
    errors = validate(rows, file_cols, manifest, labels, args.ignore_controls)
    if errors:
        print(f"REFUSED: {len(errors)} problem(s); nothing written", file=sys.stderr)
        for e in errors[:50]:
            print("  " + e, file=sys.stderr)
        sys.exit(1)

    new_l, new_n = plan_writes(rows, manifest, labels, {(r["face_id"], r["person_id"]) for r in old_negs})
    print(f"{len(rows)} answers: +{len(new_l)} labels, +{len(new_n)} negatives")
    if args.dry_run:
        print("dry run: nothing written")
        return
    atomic_write(args.labels, old_labels + new_l)
    atomic_write(args.negatives, old_negs + new_n)


if __name__ == "__main__":
    main()
