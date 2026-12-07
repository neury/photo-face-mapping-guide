#!/usr/bin/env python3
"""Find Live Photo pairs and make their ContentIdentifier values match.

Purpose:  A Live Photo is a still plus a short video that share one
          ContentIdentifier. Takeout often loses or changes it. Servers use
          it (and the shared file stem) to show the pair as one item.
Inputs:   --root Takeout tree, --db manifest, exiftool on PATH.
Outputs:  table live_photo_pairs(image_path, video_path, content_id, status).
          With --apply, missing or different identifiers are written to the
          files. Without it, only a report is printed (dry run).
Pipeline: step 4 (before embed_metadata.py and organize_by_date.py).

A pair = same folder, same stem, one image (heic/jpg/jpeg/png) and one video
(mov/mp4). Four cases, given the image id (I) and the video id (V):
  both present and equal -> nothing to do             status "equal"
  only one present       -> copy it to the other      "copied_to_video" / "copied_to_image"
  both present, differ   -> video takes the image's   "video_took_image"
  both missing           -> new UUID written to both  "generated"

GOTCHA - why one subprocess per file: exiftool's -stay_open mode (one
long-lived process fed through a pipe) hung on certain .mov files while a
plain call on the same file returned at once, probably from stdout
buffering. Each call here is a separate subprocess with a hard timeout;
timeouts are stored as status "timeout" and retried on the next run.

Writing an image's ContentIdentifier only works when the file already has
Apple maker notes (real iPhone photos do). If it does not stick, the status
is "image_write_failed" and the pair is left as it is.
"""
import argparse
import os
import subprocess
import uuid
from collections import defaultdict

from takeout_db import connect, walk_files

IMAGE_EXT = {".heic", ".jpg", ".jpeg", ".png"}
VIDEO_EXT = {".mov", ".mp4"}
TIMEOUT = 25  # seconds per exiftool call


def find_pairs(root):
    """Yield (image_path, video_path) for same-folder same-stem pairs."""
    groups = defaultdict(lambda: {"img": [], "vid": []})
    for path in walk_files(root):
        stem, ext = os.path.splitext(path)
        ext = ext.lower()
        if ext in IMAGE_EXT:
            groups[stem.lower()]["img"].append(path)
        elif ext in VIDEO_EXT:
            groups[stem.lower()]["vid"].append(path)
    for g in groups.values():
        if len(g["img"]) == 1 and len(g["vid"]) == 1:
            yield g["img"][0], g["vid"][0]


def read_id(path, timeout=TIMEOUT):
    """Return the ContentIdentifier ('' if none). Raises subprocess.TimeoutExpired."""
    out = subprocess.run(["exiftool", "-ContentIdentifier", "-s3", path],
                         capture_output=True, text=True, timeout=timeout)
    return out.stdout.strip()


def write_id(path, value, is_video, timeout=TIMEOUT):
    tag = "Keys:ContentIdentifier" if is_video else "ContentIdentifier"   # videos need the Keys group named
    subprocess.run(["exiftool", "-overwrite_original", "-m", f"-{tag}={value}", path],
                   capture_output=True, text=True, timeout=timeout)
    return read_id(path, timeout) == value  # verify, because exiftool may silently skip the write


def reconcile(img_id, vid_id):
    """Pure decision: returns (final_id, status)."""
    if img_id and vid_id:
        return (img_id, "equal") if img_id == vid_id else (img_id, "video_took_image")
    if img_id:
        return img_id, "copied_to_video"
    if vid_id:
        return vid_id, "copied_to_image"
    return str(uuid.uuid4()).upper(), "generated"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--apply", action="store_true", help="write identifiers (default: dry run)")
    args = ap.parse_args()

    conn = connect(args.db)
    done = {p for (p,) in conn.execute(
        "SELECT image_path FROM live_photo_pairs WHERE status NOT IN ('timeout', 'image_write_failed', 'video_write_failed')")}
    tally = defaultdict(int)
    for img, vid in find_pairs(os.path.abspath(args.root)):
        if img in done:
            continue
        try:
            final, status = reconcile(read_id(img), read_id(vid))
            if args.apply and status != "equal":
                ok_vid = status == "copied_to_image" or write_id(vid, final, True)
                ok_img = status in ("copied_to_video", "video_took_image") or write_id(img, final, False)
                if not (ok_vid and ok_img):
                    status = "video_write_failed" if not ok_vid else "image_write_failed"
        except subprocess.TimeoutExpired:
            final, status = "", "timeout"
            print(f"timeout, will retry next run: {img}")
        tally[status] += 1
        if args.apply:
            conn.execute("INSERT OR REPLACE INTO live_photo_pairs VALUES (?,?,?,?)", (img, vid, final, status))
            conn.commit()
        elif status != "equal":
            print(f"would fix [{status}]: {os.path.basename(img)} + {os.path.basename(vid)}")
    print(dict(tally), "" if args.apply else "(dry run; add --apply to write)")


if __name__ == "__main__":
    main()
