# scripts/synology -- worked example: Synology Photos

Reads face data out of Synology Photos' PostgreSQL database and (optionally) writes names back.
Tested shape: **DSM 7.x / Photos 1.9 era, PostgreSQL 11, database `synofoto`**. This is **undocumented
internal schema**. It can differ on your version, and a Photos update can change tables, triggers or the
face model. Pin your versions, and re-check everything after an update. Notes for other servers belong in
the manual, not here.

## Order of use

1. `backup_and_check.sh` -- dump (`pg_dump -Fc`) to a data volume, read the dump back, print size and sha256,
   check the indexer is idle, print face counts per account.
2. `export_faces.sql` -- read-only export of one account's faces and persons to CSV.
3. Identify people with `../faces/` (embed, score, review, ingest).
4. `rekey_faces.py` -- only if the server re-indexed after you exported (face ids changed): carry decisions
   over by photo path + box overlap.
5. `write_faces_template.sql` -- the only script that writes. Dry run (ROLLBACK), then the same command with COMMIT.

## Connecting

    sudo psql -h /run/synofoto -U SynologyPhotos -d synofoto -X -v ON_ERROR_STOP=1 -f FILE.sql

Unix socket only (TCP is refused). `-X` ignores any psqlrc, `ON_ERROR_STOP` stops at the first error.
Run `sudo -v` first if you background anything. Files written by psql under sudo are owned by root.

    sudo ./backup_and_check.sh /volume1/backups/synofoto_before.dump
    sudo psql ... -v acct=1 -v out_dir=/volume1/exports -f export_faces.sql
    sudo python3 rekey_faces.py --old decisions.csv --new /volume1/exports/faces.csv --out rekeyed.csv

## CSV formats

* `export_faces.sql` writes `faces.csv` (leading columns are the format `../faces/` reads; trailing ones
  `unit_id, ref_unit_id, item_id, folder, filename, person_id, person_group_id, is_manual, score, bounding_box, landmark`
  are for the write step) and `persons.csv` (`person_id, name, normalized_name, hidden, cover_face_id, created_time, face_count, cached_item_count`).
* `rekey_faces.py --old` needs `photo_path` (or `folder`+`filename`) and `x1,y1,x2,y2`; output adds
  `status` (MATCHED / AMBIGUOUS / UNMATCHED_NO_PHOTO / UNMATCHED_NO_BOX), `new_face_id`, `iou`, `n_candidates`.
  Candidate IoU >= 0.50, accepted >= 0.85 and unique both ways. Write back MATCHED rows only.
* `write_faces_template.sql` input: `face_id, target_person_name, target_person_id, expected_current_person_id`.
  Exactly one of name/id per row. Names must be plain ASCII.

## The minimal safe path

1. Stop other use of the library (switch off phone backup apps), wait until the indexer is idle.
2. `backup_and_check.sh`; keep the printed sha256 and counts. Do a real test restore once, into a scratch
   PostgreSQL, if you can.
3. Run the write file as ROLLBACK (the default) on a few faces first, then on everything. Read the counts.
4. Change the last line to `COMMIT;` and run the same command again.
5. Look at People and one photo page in the web UI and on a phone app, and again the next morning.

## Warnings

* Undocumented schema; one tested version. Take a dump first, always.
* Use a **sandbox account** (a spare user with a few copied photos) for the first real COMMIT.
* Foreign keys can destroy data silently: deleting a `person_group` deletes its faces (CASCADE); deleting a
  `person` un-assigns faces (SET NULL); deleting a `cluster` is cascaded from the person. The write template
  therefore deletes nothing.
* The Photos API deletes a person the moment it has no faces; the SQL path does not. Emptied persons stay
  as rows until you remove them.
* `person_item_count` (photos per person) is a cache maintained by application code; after SQL moves it is
  stale until `recalculate_person_album_item_count(acct)` runs (the template calls it).
* `face` has no INSERT trigger, so creating faces by SQL will not bump `unit.version` and apps will not
  sync them. This guide only re-assigns existing faces.
* There is no quiet database: Photos keeps a superuser connection. The write takes table locks with a short
  `lock_timeout`; if it times out, retry later.
* A DO block is one statement: `statement_timeout` covers all of it. Keep long loops as top-level statements.
* If Photos re-detects faces (files replaced, re-index) face ids change; export again right before writing.
* Nothing here was run against a live PostgreSQL by the author of these examples: the first run on your
  server is the compiler pass.
