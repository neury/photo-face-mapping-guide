# Takeout import scripts

Example scripts for moving a Google Photos Takeout export into a self-hosted
photo server. They are meant to be read, adapted and run step by step, not
run blindly. Python 3.10+, standard library only (except step 9).

## Safety model

- Work on a copy. Keep the original Takeout ZIPs untouched: they are the real backup.
- Nothing here deletes a file. Anything that moves or changes files is a dry run
  unless you add `--apply`, and moves never overwrite (a free name is chosen).
- Every move is logged in one SQLite manifest (`--db`), so it can be undone:
  `python3 takeout_db.py --db manifest.sqlite undo --reason organize --apply`
- Every script can be stopped and started again. Keep the manifest on a local disk.
- Placeholders below: `<takeout_dir>` is the merged, extracted export,
  `<work>` is a scratch folder, `<library_dir>` is the clean result.

## Requirements

- `exiftool` (steps 3-5) and `ffmpeg` / `ffprobe` (step 7)
- Optional, step 9 only: `pip install -r requirements-optional.txt` (Pillow, pillow-heif, ImageHash)
- `rsync` and bash for step 10 (the `--chown` option needs GNU rsync, run as root)

## Recommended order

Extract all ZIPs into one folder first (`unzip -n` for each ZIP, so nothing is
overwritten and the parts merge). Move RAW files and non-photo files aside
by hand if your server cannot show them. Then:

| Step | Script | What it does |
|------|--------|--------------|
| - | `takeout_db.py` | Shared helper: manifest tables, file walker, move-with-log, undo. |
| 1 | `dedupe_exact.py` | SHA-256 groups; keeps the "Photos from <year>" copy, moves other copies to a holding folder. |
| 2 | `match_sidecars.py` | Matches each file to its JSON sidecar in three passes; writes unmatched and orphan reports. |
| 3 | `build_manifest.py` | Picks one capture date per file (embedded, sidecar, filename, sentinel), GPS, people, description. |
| 4 | `pair_live_photos.py` | Finds still + video pairs and makes their ContentIdentifier match. |
| 5 | `embed_metadata.py` | Writes dates, GPS, keywords, description into the files with exiftool. |
| 6 | `organize_by_date.py` | Strips `(1)` suffixes, resolves name clashes, moves into `YYYY/MM`. |
| 7 | `probe_videos.py` | Lists distinct video codec/container combos (pilot batch); optional MP4 copies. |
| 8 | (your server) | Copy the sample files from step 7 to the server and check playback first. |
| 9 | `find_near_duplicates.py` | Optional: look-alike photos; plan CSV first, then `--apply-plan` to a review folder. |
| 10 | `plan_batches.py`, `copy_batches.sh` | Chronological batches; rsync them one by one. |

Typical run:

```bash
python3 dedupe_exact.py     --root <takeout_dir> --db <work>/manifest.sqlite --holding <work>/Duplicates-Removed
python3 match_sidecars.py   --root <takeout_dir> --db <work>/manifest.sqlite --report-dir <work>/reports
python3 build_manifest.py   --root <takeout_dir> --db <work>/manifest.sqlite --tz Europe/Berlin
python3 pair_live_photos.py --root <takeout_dir> --db <work>/manifest.sqlite           # dry run
python3 pair_live_photos.py --root <takeout_dir> --db <work>/manifest.sqlite --apply
python3 embed_metadata.py   --db <work>/manifest.sqlite --limit 20 --apply             # try a few first
python3 organize_by_date.py --db <work>/manifest.sqlite --root <takeout_dir> --dest <library_dir>
python3 probe_videos.py     --root <library_dir> --db <work>/manifest.sqlite
python3 plan_batches.py     --root <library_dir> --out-dir <work>/batches
./copy_batches.sh <library_dir> <server_photo_dir> <work>/batches <work>/copied.txt
```

Add `--apply` to the dedupe and organize steps once the dry-run output looks right.
Re-run `match_sidecars.py` and read its reports on every new export: Google
has changed the sidecar naming over time.

## Things to know

- `embed_metadata.py` uses `-overwrite_original`. That is only acceptable because the ZIPs are the backup.
- exiftool cannot write AVI/MPG/MTS files; those rows are marked `-1` in `file_manifest.embedded`.
- Write the Live Photo identifier of a still only works for files that already have Apple maker notes (real phone photos).
- Videos are classified by codec and container, not extension. Audio is always re-encoded to AAC when converting.
- `plan_batches.py` writes NFC file names so a list made on macOS works on Linux.
- Manifest tables: `files_hash`, `moves`, `json_match`, `file_manifest`, `live_photo_pairs`, `video_probe`, `image_fp`.
