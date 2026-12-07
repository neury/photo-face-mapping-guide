#!/usr/bin/env python3
"""Probe every video and find out which ones need attention (the "pilot batch").

Purpose:  The container and codec decide whether a server can play a video,
          not the file extension. This script classifies every video by
          real codec + container, prints a table of the distinct combos with
          one sample file each, so you can test just those samples on your
          server before converting anything.
Inputs:   --root video tree, --db manifest, ffprobe (and ffmpeg for transcoding).
Outputs:  table video_probe; a combo table on screen (and --csv); with
          --transcode-dir, H.264/AAC MP4 *copies* of flagged files.
          Originals are never touched, renamed or deleted.
Pipeline: step 7 (after organizing; test the samples on your server first).

Actions: ok | transcode (old codec or legacy container) | audio_fix (video
is fine, audio is not AAC) | rename_to_mov (QuickTime inside a .mp4; report
only) | audio_only and review_scene_name (S01E02, 720p, HDTV, x264...) are
flagged, never acted on | unreadable.

GOTCHA - silent audio: "ffmpeg -c:a copy" exits 0 even when the audio codec
cannot live in MP4, and the result plays without sound. So audio is always
re-encoded to AAC here, never copied. Listen to a converted sample anyway.
"""
import argparse
import csv
import json
import os
import re
import subprocess
from collections import defaultdict

from takeout_db import VIDEO_EXT, connect, walk_files

LEGACY_EXT = {".mpg", ".mpeg", ".avi", ".wmv", ".3gp", ".mts", ".m2ts", ".mkv", ".flv"}
OK_VIDEO = {"h264", "hevc"}
SCENE_RE = re.compile(r"S\d{2}E\d{2}|\b(720p|1080p|HDTV|x264|WEB-DL|BluRay)\b", re.I)


def ffprobe(path, timeout=60):
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return json.loads(out.stdout) if out.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError):
        return None


def classify(path, info):
    """Pure decision from ffprobe output: returns (container, brand, vcodec, acodec, action, flags)."""
    ext = os.path.splitext(path)[1].lower()
    flags = ["scene_name"] if SCENE_RE.search(os.path.basename(path)) else []
    if not info:
        return "", "", "", "", "unreadable", ",".join(flags)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format", {})
    container = fmt.get("format_name", "")
    brand = (fmt.get("tags", {}).get("major_brand") or "").strip()
    vcodec = video["codec_name"] if video else ""
    acodec = audio["codec_name"] if audio else ""
    if not video:
        return container, brand, vcodec, acodec, "audio_only", ",".join(flags + ["audio_only"])
    if ext in LEGACY_EXT or vcodec not in OK_VIDEO:
        action = "transcode"
    elif ext == ".mp4" and brand == "qt":
        action = "rename_to_mov"
    elif audio and acodec != "aac":
        action = "audio_fix"
    else:
        action = "ok"
    if "scene_name" in flags and action != "ok":
        action = "review_scene_name"   # looks like a downloaded TV/movie rip: a human decides
    return container, brand, vcodec, acodec, action, ",".join(flags)


def ffmpeg_cmd(src, dst, action):
    if action == "transcode":
        v = ["-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p"]
    else:
        v = ["-c:v", "copy"]
    return (["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", src, *v,
             "-c:a", "aac", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", "-f", "mp4", dst])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--csv", help="also write the combo table to this CSV")
    ap.add_argument("--transcode-dir", help="write MP4 copies of flagged files here (opt-in)")
    ap.add_argument("--timeout", type=int, default=3600, help="seconds allowed per ffmpeg run")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    conn = connect(args.db)
    done = {p for (p,) in conn.execute("SELECT path FROM video_probe")}   # resumable
    for path in walk_files(root):
        if os.path.splitext(path)[1].lower() in VIDEO_EXT and path not in done:
            conn.execute("INSERT OR REPLACE INTO video_probe VALUES (?,?,?,?,?,?,?)",
                         (path, *classify(path, ffprobe(path))))
    conn.commit()

    combos = defaultdict(lambda: [0, ""])
    for path, container, brand, vcodec, acodec, action, flags in conn.execute("SELECT * FROM video_probe"):
        if not path.startswith(root + os.sep):
            continue
        key = (os.path.splitext(path)[1].lower(), container, brand, vcodec, acodec, action, flags)
        combos[key][0] += 1
        combos[key][1] = combos[key][1] or path
    header = ["ext", "container", "brand", "video", "audio", "action", "flags", "count", "sample"]
    rows = [[*k, n, s] for k, (n, s) in sorted(combos.items(), key=lambda kv: -kv[1][0])]
    print("\t".join(header))
    for r in rows:
        print("\t".join(str(x) for x in r))
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            csv.writer(f).writerows([header] + rows)

    if args.transcode_dir:
        out_root = os.path.abspath(args.transcode_dir)
        for path, action in conn.execute("SELECT path, action FROM video_probe "
                                         "WHERE action IN ('transcode','audio_fix')").fetchall():
            if not path.startswith(root + os.sep):
                continue
            rel = os.path.splitext(os.path.relpath(path, root))[0]
            dst = os.path.join(out_root, rel + ".mp4")
            if os.path.exists(dst):  # e.g. a.avi and a.mpg would both want a.mp4
                dst = os.path.join(out_root, rel + "_" + os.path.splitext(path)[1].lstrip(".").lower() + ".mp4")
            if os.path.exists(dst):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            part = dst + ".partial"   # a failed run leaves a .partial file; it is never mistaken for a result
            try:
                r = subprocess.run(ffmpeg_cmd(path, part, action), capture_output=True, text=True, timeout=args.timeout)
                ok = r.returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            if ok:
                os.rename(part, dst)
            print(("converted: " if ok else "FAILED: ") + path)


if __name__ == "__main__":
    main()
