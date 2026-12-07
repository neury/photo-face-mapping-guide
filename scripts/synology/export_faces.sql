-- export_faces.sql -- READ-ONLY export of faces and persons for ONE account.
--
-- Worked example for Synology Photos. Tested shape: DSM 7.x / Photos 1.9 era (PostgreSQL 11,
-- database "synofoto"). These tables are undocumented internals and may differ on your
-- version. Take a dump first (backup_and_check.sh).
--
-- Usage (run on the NAS; the output files are written by psql itself, so they end up owned
-- by whoever runs psql, usually root under sudo):
--
--   sudo psql -h /run/synofoto -U SynologyPhotos -d synofoto -X -v ON_ERROR_STOP=1 \
--        -v acct=1 -v out_dir=/volume1/exports/faces -f export_faces.sql
--
--   acct     the account id (id_user) whose faces to export. Find it with:
--            SELECT id_user, count(*) FROM face GROUP BY 1;
--   out_dir  an existing directory on a data volume.
--
-- Output:
--   faces.csv    one row per face. The first columns are exactly what scripts/faces/ reads
--                (face_id, photo_path, x1,y1,x2,y2, lm1x..lm5y, person_label, photo_date);
--                the rest (unit_id, item_id, person_id, ...) are kept for the write-back step.
--   persons.csv  one row per person of the account.
--
-- Why \o + COPY ... TO STDOUT instead of \copy: \copy must sit on one line, which makes a
-- query this size unreadable. The effect is the same (the file is written client side).
--
-- Column notes (all "observed on one install", see the manual):
--   face.bounding_box   json {"top_left":{"x","y"},"bottom_right":{"x","y"}}, fractions of the
--                       EXIF-upright frame. Corners can fall slightly outside 0..1.
--   face.landmark       json with left_eye, right_eye, nose, mouth_left, mouth_right ({"x","y"}),
--                       NULL for faces added by hand in the UI. Which eye is "left" is not
--                       certain; crop_and_embed.py sorts the eye pair and mouth pair by x.
--   unit.takentime      epoch seconds.
--   folder              id, id_user, parent, name. The full folder path is rebuilt below by a
--                       recursive walk up the parent chain (a root is a folder whose parent
--                       is NULL or missing). CHECK what folder.name holds on your version: here
--                       it was one path segment; if yours already holds a full path, drop the
--                       recursion and use name directly. Compare a few rows with the real
--                       files before trusting the export.
--   path + unit.filename = the path inside the Photos library. Map it to a local path
--                       with --photo-root in the scripts/faces/ tools.
--   face.ref_id_unit   equals id_unit on the library this was tested on; exported to let you check.

\set QUIET on
\pset pager off

-- READ ONLY + REPEATABLE READ: PostgreSQL itself refuses any write, and every query below
-- sees the same snapshot, so faces.csv and persons.csv agree with each other.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;

\echo === faces ===
\o :out_dir/faces.csv
COPY (
  WITH RECURSIVE tree AS (
    SELECT fo.id, fo.name::text AS path
      FROM folder fo
     WHERE fo.id_user = :acct
       AND NOT EXISTS (SELECT 1 FROM folder pf WHERE pf.id = fo.parent AND pf.id_user = :acct)
    UNION ALL
    SELECT c.id, rtrim(t.path, '/') || '/' || c.name::text
      FROM folder c JOIN tree t ON c.parent = t.id
     WHERE c.id_user = :acct
  )
  SELECT f.id                                         AS face_id,
         rtrim(tr.path, '/') || '/' || u.filename::text AS photo_path,
         (f.bounding_box::jsonb #>> '{top_left,x}')::float8     AS x1,
         (f.bounding_box::jsonb #>> '{top_left,y}')::float8     AS y1,
         (f.bounding_box::jsonb #>> '{bottom_right,x}')::float8 AS x2,
         (f.bounding_box::jsonb #>> '{bottom_right,y}')::float8 AS y2,
         (f.landmark::jsonb #>> '{left_eye,x}')::float8    AS lm1x,
         (f.landmark::jsonb #>> '{left_eye,y}')::float8    AS lm1y,
         (f.landmark::jsonb #>> '{right_eye,x}')::float8   AS lm2x,
         (f.landmark::jsonb #>> '{right_eye,y}')::float8   AS lm2y,
         (f.landmark::jsonb #>> '{nose,x}')::float8        AS lm3x,
         (f.landmark::jsonb #>> '{nose,y}')::float8        AS lm3y,
         (f.landmark::jsonb #>> '{mouth_left,x}')::float8  AS lm4x,
         (f.landmark::jsonb #>> '{mouth_left,y}')::float8  AS lm4y,
         (f.landmark::jsonb #>> '{mouth_right,x}')::float8 AS lm5x,
         (f.landmark::jsonb #>> '{mouth_right,y}')::float8 AS lm5y,
         p.name::text                                AS person_label,
         to_char(to_timestamp(u.takentime) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS photo_date,
         -- the rest is for the write-back step and for debugging
         f.id_unit                                   AS unit_id,
         f.ref_id_unit                               AS ref_unit_id,
         u.id_item                                   AS item_id,
         tr.path                                     AS folder,
         u.filename::text                            AS filename,
         f.id_person                                 AS person_id,
         f.id_person_group                           AS person_group_id,
         f.is_manual                                 AS is_manual,
         f.score                                     AS score,
         f.bounding_box::jsonb::text                 AS bounding_box,
         f.landmark::jsonb::text                     AS landmark
    FROM face f
    -- LEFT JOINs on purpose: a face whose unit or folder cannot be resolved must still show up
    -- (with an empty photo_path) instead of silently vanishing from the export.
    LEFT JOIN unit   u  ON u.id  = f.id_unit  AND u.id_user  = :acct
    LEFT JOIN tree   tr ON tr.id = u.id_folder
    LEFT JOIN person p  ON p.id  = f.id_person AND p.id_user  = :acct
   WHERE f.id_user = :acct
   ORDER BY f.id
) TO STDOUT WITH (FORMAT csv, HEADER true);
\o

\echo === persons ===
\o :out_dir/persons.csv
COPY (
  SELECT p.id                  AS person_id,
         p.name::text          AS name,
         p.normalized_name::text AS normalized_name,
         p.hidden              AS hidden,
         p.cover               AS cover_face_id,
         p.created_time        AS created_time,
         (SELECT count(*) FROM face f WHERE f.id_person = p.id AND f.id_user = :acct) AS face_count,
         coalesce(c.item_count, 0) AS cached_item_count
    FROM person p
    LEFT JOIN person_item_count c ON c.id_person = p.id AND c.id_user = :acct
   WHERE p.id_user = :acct
   ORDER BY p.id
) TO STDOUT WITH (FORMAT csv, HEADER true);
\o

-- Sanity numbers to eyeball: unresolved faces should be 0 on a healthy library.
\echo === sanity ===
SELECT count(*)                                         AS faces,
       count(*) FILTER (WHERE u.id IS NULL)             AS faces_without_unit,
       count(*) FILTER (WHERE u.id IS NOT NULL AND fo.id IS NULL) AS faces_without_folder,
       count(*) FILTER (WHERE f.id_person IS NULL)      AS faces_unassigned,
       count(*) FILTER (WHERE f.landmark IS NULL)       AS faces_without_landmark
  FROM face f
  LEFT JOIN unit   u  ON u.id  = f.id_unit  AND u.id_user  = :acct
  LEFT JOIN folder fo ON fo.id = u.id_folder AND fo.id_user = :acct
 WHERE f.id_user = :acct;

ROLLBACK;  -- nothing to commit; the transaction only pins one consistent snapshot
