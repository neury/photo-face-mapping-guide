"""facelib.py -- small shared helpers for the scripts in this folder (no heavy imports).

CSV and SQLite conventions used everywhere:
  faces.csv     face_id, photo_path, x1, y1, x2, y2, [lm1x..lm5y], [person_label], [photo_date]
  embeddings    SQLite table embeddings(face_id TEXT PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB)
                float32, L2-normalised
Face ids are always handled as text.
"""
import csv
import sqlite3
import sys
import tomllib

import numpy as np

LM_COLS = [f"lm{i}{a}" for i in range(1, 6) for a in "xy"]


def load_config(path):
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def read_csv(path, required=()):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        missing = [c for c in required if c not in cols]
        if missing:
            sys.exit(f"{path}: missing column(s) {missing}")
        return list(reader)


def write_csv(path, cols, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_embeddings(db_path, face_ids=None):
    """Return (ids list, float32 matrix [n, dim]) from the embeddings table.
    Restrict to face_ids (set of str) if given. Vectors are re-normalised defensively."""
    con = sqlite3.connect(db_path)
    ids, vecs = [], []
    for fid, dim, blob in con.execute("SELECT face_id, dim, vec FROM embeddings ORDER BY face_id"):
        if face_ids is not None and fid not in face_ids:
            continue
        v = np.frombuffer(blob, dtype=np.float32)
        if v.shape[0] != dim:
            sys.exit(f"{db_path}: face {fid} has {v.shape[0]} floats, expected {dim}")
        ids.append(fid)
        vecs.append(v)
    con.close()
    if not vecs:
        return [], np.zeros((0, 0), dtype=np.float32)
    m = np.vstack(vecs).astype(np.float32)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return ids, m / np.where(norms == 0, 1.0, norms)


def parse_year(date_text):
    """'2019-05-02' or '2019' -> 2019; anything else -> None."""
    t = (date_text or "").strip()
    if len(t) >= 4 and t[:4].isdigit():
        return int(t[:4])
    return None
