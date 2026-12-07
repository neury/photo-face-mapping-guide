#!/usr/bin/env python3
"""crop_and_embed.py -- turn a faces CSV into ArcFace embeddings plus small review crops.

Inputs
  --faces CSV: face_id, photo_path, x1,y1,x2,y2 (fractions of the EXIF-upright frame),
          optional lm1x,lm1y .. lm5x,lm5y (5 landmarks, fractions, same frame).
  --photo-root  directory prepended to photo_path (the NAS path -> your local mount).
Outputs
  --db     SQLite file, table embeddings(face_id TEXT PK, model, dim, vec BLOB float32,
           L2-normalised). Resumable: face ids already in the table are skipped.
  --crops  directory of review crops, <face_id>.jpg (box + margin, upright, max 192 px).
  --failures  optional CSV listing faces that could not be processed, and why.

Method (insightface buffalo_l, recognition model w600k_r50, 512-d):
  1. open the photo, apply the EXIF orientation, and measure width/height FROM THE ROTATED
     IMAGE (stored pixel sizes may belong to the unrotated frame);
  2. with landmarks: estimate a similarity transform from the 5 points to the ArcFace
     112x112 template (numpy only) and warp;
  3. without landmarks: crop the box with padding, run the detector on the crop, align on the
     detected landmarks; if it finds nothing, resize the plain box crop (flagged "box_only");
  4. recognition.get_feat on the 112x112 BGR crop, then L2-normalise yourself (get_feat
     returns un-normalised vectors).
The coordinate maths (top half of this file) is pure numpy and has no heavy imports.

Requires: pip install -r requirements.txt  (insightface, onnxruntime, opencv, Pillow)
"""
import argparse
import csv
import sqlite3
import sys
from pathlib import Path

import numpy as np

from facelib import LM_COLS, read_csv

MODEL_NAME = "buffalo_l/w600k_r50"

# The canonical ArcFace 112x112 five-point template (eyes, nose, mouth corners).
ARCFACE_TEMPLATE = np.array([
    [38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
    [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float64)


# ----------------------------------------------------------------------------- pure maths

def box_to_pixels(box, width, height):
    """Fraction box (x1,y1,x2,y2) -> integer pixel box, ordered and clipped to the image."""
    xs = sorted((box[0] * width, box[2] * width))
    ys = sorted((box[1] * height, box[3] * height))
    x1, x2 = max(0, int(round(xs[0]))), min(width, int(round(xs[1])))
    y1, y2 = max(0, int(round(ys[0]))), min(height, int(round(ys[1])))
    return x1, y1, x2, y2


def expand_box(pix_box, width, height, margin):
    """Grow a pixel box by `margin` (0.2 = 20% of its size per side), clipped to the image."""
    x1, y1, x2, y2 = pix_box
    mx, my = (x2 - x1) * margin, (y2 - y1) * margin
    return (max(0, int(x1 - mx)), max(0, int(y1 - my)),
            min(width, int(round(x2 + mx))), min(height, int(round(y2 + my))))


def landmarks_to_pixels(lm, width, height):
    """Ten fractions (x,y x5) -> 5x2 pixel array in template order.
    The eye pair and the mouth pair are sorted by x, so it does not matter whether the
    server's "left" means the person's left or the image's left."""
    pts = np.array(lm, dtype=np.float64).reshape(5, 2) * [width, height]
    eyes = pts[:2][np.argsort(pts[:2, 0])]
    mouth = pts[3:][np.argsort(pts[3:, 0])]
    return np.vstack([eyes, pts[2:3], mouth])


def estimate_similarity(src, dst):
    """Least-squares similarity transform (rotation, uniform scale, translation), Umeyama.
    Returns the 2x3 matrix M with dst ~= src @ M[:, :2].T + M[:, 2]."""
    src, dst = np.asarray(src, np.float64), np.asarray(dst, np.float64)
    n = src.shape[0]
    mu_s, mu_d = src.mean(0), dst.mean(0)
    sc, dc = src - mu_s, dst - mu_d
    cov = dc.T @ sc / n
    u, s, vt = np.linalg.svd(cov)
    d = np.ones(2)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        d[-1] = -1
    rot = u @ np.diag(d) @ vt
    var_s = (sc ** 2).sum() / n
    scale = (s * d).sum() / var_s if var_s > 0 else 1.0
    t = mu_d - scale * rot @ mu_s
    return np.hstack([scale * rot, t[:, None]])


def apply_transform(m, pts):
    return np.asarray(pts, np.float64) @ m[:, :2].T + m[:, 2]


def parse_face_row(row):
    """CSV row -> (face_id, path, box tuple, landmarks list or None)."""
    box = tuple(float(row[k]) for k in ("x1", "y1", "x2", "y2"))
    vals = [row.get(c, "") for c in LM_COLS]
    lm = [float(v) for v in vals] if all(v not in ("", None) for v in vals) else None
    return row["face_id"], row["photo_path"], box, lm


# ----------------------------------------------------------------------------- heavy parts

def import_heavy():
    try:
        import cv2
        from PIL import Image, ImageOps
        from insightface.app import FaceAnalysis
    except ImportError as exc:
        sys.exit(f"missing dependency ({exc}). Install with: pip install -r requirements.txt")
    return cv2, Image, ImageOps, FaceAnalysis


def load_upright(path, cv2, Image, ImageOps):
    """Open, apply EXIF orientation, return BGR uint8 array. Size comes from this array."""
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def align_112(img, lm_pixels, cv2):
    m = estimate_similarity(lm_pixels, ARCFACE_TEMPLATE)
    return cv2.warpAffine(img, m, (112, 112), borderValue=0.0)


def embed_face(img, box, lm, app, rec, cv2):
    """Return (L2-normalised vector, method). `img` is the upright BGR photo."""
    h, w = img.shape[:2]
    if lm is not None:
        crop, method = align_112(img, landmarks_to_pixels(lm, w, h), cv2), "landmarks"
    else:
        px = box_to_pixels(box, w, h)
        x1, y1, x2, y2 = expand_box(px, w, h, 0.6)
        pad = img[y1:y2, x1:x2]
        faces = app.get(pad) if pad.size else []
        if faces:
            best = max(faces, key=lambda f: f.det_score)
            crop, method = align_112(pad, np.asarray(best.kps, np.float64), cv2), "detector"
        else:
            x1, y1, x2, y2 = px
            plain = img[y1:y2, x1:x2]
            if plain.size == 0:
                raise ValueError("empty box")
            crop, method = cv2.resize(plain, (112, 112)), "box_only"
    vec = np.asarray(rec.get_feat(crop)).flatten().astype(np.float32)
    norm = float(np.linalg.norm(vec))
    if norm == 0:
        raise ValueError("zero embedding")
    return vec / norm, method


def save_review_crop(img, box, out_path, cv2, max_side=192):
    h, w = img.shape[:2]
    x1, y1, x2, y2 = expand_box(box_to_pixels(box, w, h), w, h, 0.2)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return
    scale = max_side / max(crop.shape[:2])
    if scale < 1:
        crop = cv2.resize(crop, (max(1, int(crop.shape[1] * scale)), max(1, int(crop.shape[0] * scale))))
    cv2.imwrite(str(out_path), crop, [cv2.IMWRITE_JPEG_QUALITY, 85])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--faces", required=True)
    ap.add_argument("--photo-root", default="", help="prefix for photo_path")
    ap.add_argument("--db", required=True, help="SQLite output (created or resumed)")
    ap.add_argument("--crops", required=True, help="review crop directory")
    ap.add_argument("--failures", help="optional CSV of failed faces")
    ap.add_argument("--limit", type=int, default=0, help="stop after N new faces (testing)")
    ap.add_argument("--det-size", type=int, default=640)
    args = ap.parse_args(argv)

    cv2, Image, ImageOps, FaceAnalysis = import_heavy()
    rows = read_csv(args.faces, ("face_id", "photo_path", "x1", "y1", "x2", "y2"))
    Path(args.crops).mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(args.db)
    con.execute("CREATE TABLE IF NOT EXISTS embeddings (face_id TEXT PRIMARY KEY, model TEXT, "
                "dim INTEGER, vec BLOB)")
    done = {r[0] for r in con.execute("SELECT face_id FROM embeddings")}
    todo = sorted((r for r in rows if r["face_id"] not in done), key=lambda r: r["photo_path"])
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(rows)} faces in CSV, {len(done)} already embedded, {len(todo)} to do")

    app = FaceAnalysis(name="buffalo_l", allowed_modules=["detection", "recognition"],
                       providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(args.det_size, args.det_size))
    rec = app.models["recognition"]

    failures, cur_path, img, n_ok = [], None, None, 0
    for i, row in enumerate(todo, 1):
        face_id, rel, box, lm = parse_face_row(row)
        path = str(Path(args.photo_root) / rel.lstrip("/")) if args.photo_root else rel
        try:
            if path != cur_path:  # faces are sorted by photo: decode each photo once
                img, cur_path = load_upright(path, cv2, Image, ImageOps), path
            vec, method = embed_face(img, box, lm, app, rec, cv2)
            save_review_crop(img, box, Path(args.crops) / f"{face_id}.jpg", cv2)
            con.execute("INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?)",
                        (str(face_id), MODEL_NAME, int(vec.shape[0]), vec.tobytes()))
            n_ok += 1
        except Exception as exc:  # one bad photo must not stop a long run
            failures.append({"face_id": face_id, "photo_path": rel, "error": str(exc)[:200]})
            cur_path = None
        if i % 200 == 0:
            con.commit()
            print(f"  {i}/{len(todo)}  ok={n_ok}  failed={len(failures)}", flush=True)
    con.commit()
    con.close()
    print(f"done: {n_ok} embedded, {len(failures)} failed")
    if args.failures and failures:
        with open(args.failures, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["face_id", "photo_path", "error"])
            w.writeheader()
            w.writerows(failures)


if __name__ == "__main__":
    main()
