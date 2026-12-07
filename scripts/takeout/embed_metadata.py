#!/usr/bin/env python3
"""Write the recovered dates, GPS, people and description into the files.

Purpose:  Servers read metadata from inside the file. Takeout photos often
          lost their EXIF; this puts back what the manifest knows.
Inputs:   --db manifest (file_manifest from build_manifest.py), exiftool.
Outputs:  modified media files (only with --apply) and the state column
          file_manifest.embedded: 0 pending, 1 done, -1 failed or missing,
          2 timed out (retried next run).
Pipeline: step 5. Run on the working copy only.

What is written, per file, one exiftool process each (with a timeout):
  * images : -AllDates (never the 2000-01-01 placeholder), only if the file has no DateTimeOriginal
             (-if "not $DateTimeOriginal"), and only when the date did not
             already come from EXIF
  * videos : the six QuickTime date tags written by name, plus FileModifyDate.
             Video dates live in a different tag namespace from EXIF, and
             copying tags from another file cannot invent a missing date.
  * GPS    : only when the sidecar has coordinates and the file has none
             (-if "not $GPSLatitude")
  * people names -> Keywords and XMP-dc:Subject; description -> Description
    and XMP-dc:Description (a bonus; the manifest stays the source of truth)

-overwrite_original skips exiftool's *_original backup copies. That is only
acceptable because your original Takeout ZIPs are the real backup.

Known failures worth handling by hand: AVI/MPG/MTS (exiftool cannot write
them) and files whose extension lies (a .png that is really a JPEG).
"""
import argparse
import json
import os
import subprocess

from takeout_db import connect

TIMEOUT = 30  # seconds per exiftool call
QT_TAGS = ["QuickTime:CreateDate", "QuickTime:ModifyDate", "QuickTime:TrackCreateDate",
           "QuickTime:TrackModifyDate", "QuickTime:MediaCreateDate", "QuickTime:MediaModifyDate"]


def exif_date(value):
    return value.replace("-", ":")  # 'YYYY-MM-DD HH:MM:SS' -> 'YYYY:MM:DD HH:MM:SS'


def build_commands(row):
    """Return a list of exiftool argument lists (without the file name) for one manifest row."""
    path, date, source, lat, lon, has_gps, people, desc, is_video = row
    base = ["exiftool", "-overwrite_original", "-P"]
    cmds = []
    if date and source not in ("exif", "sentinel"):   # never write the placeholder date into a file
        if is_video:
            cmds.append(base + [f"-{t}={exif_date(date)}" for t in QT_TAGS] + [f"-FileModifyDate={exif_date(date)}"])
        else:
            cmds.append(base + ["-if", "not $DateTimeOriginal", f"-AllDates={exif_date(date)}"])
    if lat is not None and lon is not None and not has_gps:
        if is_video:
            gps = [f"-Keys:GPSCoordinates={lat}, {lon}"]
        else:
            gps = [f"-GPSLatitude={abs(lat)}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                   f"-GPSLongitude={abs(lon)}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}"]
        cmds.append(base + ["-if", "not $GPSLatitude"] + gps)
    names = json.loads(people or "[]")
    text = []
    if not is_video:  # list tags are set (not appended), so re-running is harmless
        text += [f"-{tag}={n}" for n in names for tag in ("Keywords", "XMP-dc:Subject")]
    if desc:
        text += [f"-Description={desc}", f"-XMP-dc:Description={desc}"] if not is_video else [f"-Description={desc}"]
    if text:
        cmds.append(base + text)
    return cmds


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--apply", action="store_true", help="really modify files (default: dry run)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N files (good for a first test)")
    ap.add_argument("--ignore-minor", action="store_true", help="pass -m to exiftool (retry files with minor warnings)")
    ap.add_argument("--retry-failed", action="store_true", help="also retry files marked -1")
    args = ap.parse_args()

    conn = connect(args.db)
    states = (0, 2, -1) if args.retry_failed else (0, 2)
    rows = conn.execute(
        "SELECT path, date_taken, date_source, lat, lon, has_exif_gps, people, description, is_video, embedded "
        f"FROM file_manifest WHERE embedded IN ({','.join('?' * len(states))}) ORDER BY path", states).fetchall()
    stats = {"done": 0, "nothing": 0, "failed": 0, "timeout": 0, "missing": 0}
    for n, row in enumerate(rows):
        if args.limit and n >= args.limit:
            break
        path = row[0]
        cmds = build_commands(row[:9])
        if not cmds:                                   # nothing to write: no process is spawned
            stats["nothing"] += 1
            if args.apply:
                conn.execute("UPDATE file_manifest SET embedded=1 WHERE path=?", (path,))
            continue
        if not args.apply:
            if n < 5:
                print("would run:", " ".join(cmds[0][:6]), "...", os.path.basename(path))
            stats["done"] += 1
            continue
        if not os.path.exists(path):
            state, note = -1, "missing"
            stats["missing"] += 1
        else:
            state, note = 1, ""
            for cmd in cmds:
                full = cmd + (["-m"] if args.ignore_minor else []) + [path]
                try:
                    r = subprocess.run(full, capture_output=True, text=True, timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    state, note = 2, "timeout"
                    break
                # exit 2 means the -if guard was false (file already has the tag): that is fine
                if r.returncode not in (0, 2):
                    state, note = -1, (r.stderr or r.stdout).strip()[:200]
                    break
            stats["done" if state == 1 else "timeout" if state == 2 else "failed"] += 1
        conn.execute("UPDATE file_manifest SET embedded=?, embed_note=? WHERE path=?", (state, note, path))
        if n % 100 == 0:
            conn.commit()
    conn.commit()
    print(stats, "" if args.apply else "(dry run; add --apply to modify files)")


if __name__ == "__main__":
    main()
