#!/usr/bin/env python3
"""Work out the capture date, GPS, people and description of every file.

Purpose:  Build the per-file metadata manifest that later steps use to embed
          metadata and to choose YYYY/MM folders.
Inputs:   --root  Takeout tree; --db manifest (needs json_match from
          match_sidecars.py); exiftool on PATH; --tz IANA zone name used to
          turn the sidecar's UTC epoch times into local wall-clock time.
Outputs:  table file_manifest (date_taken, date_source, undated, lat, lon,
          has_exif_gps, people, description, favorited, is_video). Rows keep
          their "embedded" progress if you re-run this script.
Pipeline: step 3.

Date precedence (first one that works):
  1. embedded date, if the year is 1990..next year and it is not a
     clock-reset value (2000-01-01 00:00:00)         -> source "exif"
  2. sidecar photoTakenTime                         -> "photoTakenTime"
  3. sidecar creationTime (upload time)             -> "creationTime"
  4. a date in the file name (IMG_20240615_..., Screenshot_2024-06-15...) -> "filename"
  5. same-stem Live Photo partner's date            -> "partner"
  6. sentinel 2000-01-01 00:00:00, flagged undated=1 -> "sentinel"
GPS: sidecar geoData, else geoDataExif; (0, 0) means "no GPS".
Note: QuickTime video dates are UTC in the file; this guide treats all dates
as local wall-clock time for simplicity.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import tempfile
from zoneinfo import ZoneInfo

from takeout_db import MEDIA_EXT, VIDEO_EXT, connect, nfc, walk_files

SENTINEL = "2000-01-01 00:00:00"
DATE_RE = re.compile(r"(\d{4}):(\d\d):(\d\d)[ T](\d\d):(\d\d):(\d\d)")
NAME_RE = re.compile(r"(?<!\d)((?:19|20)\d\d)[-_.]?([01]\d)[-_.]?([0-3]\d)(?!\d)"
                     r"(?:[-_ T]?([0-2]\d)[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?")


def valid_date(y, mo, d, h=0, mi=0, s=0, today=None):
    """Return 'YYYY-MM-DD HH:MM:SS' if it is a real date in 1990..next year, else None."""
    today = today or dt.date.today()
    try:
        value = dt.datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
    except ValueError:
        return None
    if not 1990 <= value.year <= today.year + 1:
        return None
    return value.strftime("%Y-%m-%d %H:%M:%S")


def embedded_date(tags):
    for key in ("DateTimeOriginal", "CreateDate", "MediaCreateDate"):
        m = DATE_RE.match(str(tags.get(key, "")))
        if m:
            value = valid_date(*m.groups())
            if value and value != SENTINEL:   # a dead clock battery reads 2000-01-01 00:00:00
                return value
    return None


def epoch_to_local(sidecar, key, tz):
    try:
        ts = int(sidecar[key]["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    return valid_date(*dt.datetime.fromtimestamp(ts, tz).timetuple()[:6])


def filename_date(name):
    m = NAME_RE.search(name)
    return valid_date(*[g or 0 for g in m.groups()]) if m else None


def sidecar_gps(sidecar):
    for key in ("geoData", "geoDataExif"):
        geo = sidecar.get(key) or {}
        lat, lon = geo.get("latitude", 0), geo.get("longitude", 0)
        if lat or lon:
            return float(lat), float(lon)
    return None, None


def run_exiftool(root):
    """One recursive exiftool pass over the whole tree; returns {nfc path: tags}."""
    cmd = ["exiftool", "-q", "-r", "-json", "-n", "-m", "-charset", "filename=utf8", "-i", "@eaDir",
           "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-GPSLatitude", "-GPSLongitude"]
    for ext in sorted(MEDIA_EXT):
        cmd += ["-ext", ext.lstrip(".")]
    with tempfile.TemporaryFile("w+") as out:
        subprocess.run(cmd + [root], stdout=out, check=False)  # exit code 1 just means some files had warnings
        out.seek(0)
        text = out.read()
        data = json.loads(text) if text.strip() else []
    return {nfc(os.path.abspath(r["SourceFile"])): r for r in data}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--tz", default="UTC", help="IANA zone for sidecar epochs, e.g. Europe/Berlin")
    args = ap.parse_args()

    tz = ZoneInfo(args.tz)
    root = os.path.abspath(args.root)
    conn = connect(args.db)
    print("Running exiftool over the tree (one pass)...")
    exif = run_exiftool(root)
    sidecar_of = dict(conn.execute("SELECT media_path, json_path FROM json_match WHERE json_path IS NOT NULL"))

    rows = {}
    for path in walk_files(root):
        ext = os.path.splitext(path)[1].lower()
        if ext not in MEDIA_EXT:
            continue
        tags = exif.get(nfc(path), {})
        side = {}
        if path in sidecar_of:
            try:
                with open(sidecar_of[path], encoding="utf-8") as f:
                    side = json.load(f)
            except (OSError, ValueError):
                side = {}
        candidates = [("exif", embedded_date(tags)),
                      ("photoTakenTime", epoch_to_local(side, "photoTakenTime", tz)),
                      ("creationTime", epoch_to_local(side, "creationTime", tz)),
                      ("filename", filename_date(os.path.basename(path)))]
        source, value = next(((s, v) for s, v in candidates if v), ("sentinel", SENTINEL))
        lat, lon = sidecar_gps(side)
        xl, xo = tags.get("GPSLatitude"), tags.get("GPSLongitude")
        people = [p["name"] for p in side.get("people", []) if p.get("name")]
        rows[path] = dict(date=value, source=source, lat=lat, lon=lon,
                          exif_gps=int(bool(xl or xo)), people=json.dumps(people),
                          desc=side.get("description") or None, fav=int(bool(side.get("favorited"))),
                          video=int(ext in VIDEO_EXT))

    # A same-stem Live Photo partner often has a good date when this file only has the sentinel.
    by_stem = {}
    for p, r in rows.items():
        by_stem.setdefault((os.path.dirname(p), os.path.splitext(os.path.basename(p))[0].lower()), []).append(r)
    for p, r in rows.items():
        if r["source"] == "sentinel":
            key = (os.path.dirname(p), os.path.splitext(os.path.basename(p))[0].lower())
            good = [o for o in by_stem[key] if o["source"] != "sentinel"]
            if good:
                r["date"], r["source"] = good[0]["date"], "partner"

    for p, r in rows.items():
        conn.execute(
            "INSERT INTO file_manifest (path, date_taken, date_source, undated, lat, lon, has_exif_gps, people,"
            " description, favorited, is_video) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET"
            " date_taken=excluded.date_taken, date_source=excluded.date_source, undated=excluded.undated,"
            " lat=excluded.lat, lon=excluded.lon, has_exif_gps=excluded.has_exif_gps, people=excluded.people,"
            " description=excluded.description, favorited=excluded.favorited, is_video=excluded.is_video",
            (p, r["date"], r["source"], int(r["source"] == "sentinel"), r["lat"], r["lon"], r["exif_gps"],
             r["people"], r["desc"], r["fav"], r["video"]))
    conn.commit()
    summary = conn.execute("SELECT date_source, COUNT(*) FROM file_manifest GROUP BY date_source").fetchall()
    print(f"{len(rows)} files in manifest. Date sources: {dict(summary)}")


if __name__ == "__main__":
    main()
