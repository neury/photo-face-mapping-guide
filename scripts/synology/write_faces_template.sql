-- write_faces_template.sql -- move faces to named persons in Synology Photos, in ONE transaction.
--
-- THIS IS THE ONLY FILE IN THE GUIDE THAT WRITES TO THE PHOTO SERVER.
-- It ends with ROLLBACK. Nothing is kept until you change the last line to COMMIT, and you
-- should do that only after a dry run whose printed counts you have checked by eye.
--
-- Worked example for Synology Photos. Tested shape: DSM 7.x / Photos 1.9 era (PostgreSQL 11,
-- database "synofoto"). Undocumented internals, may differ on your version, take a dump first
-- (backup_and_check.sh) and rehearse on a sandbox account. This file was checked by careful
-- reading against the research notes, not executed against a live PostgreSQL by its author:
-- the first run on your server is the compiler pass, so run it on a handful of faces first.
--
-- Run (twice with identical arguments: ROLLBACK first, then COMMIT):
--   sudo psql -h /run/synofoto -U SynologyPhotos -d synofoto -X -v ON_ERROR_STOP=1 \
--     -v acct=<id_user> \
--     -v expect_moved=250 -v expect_new_persons=3 \
--     -v expect_total_faces=<faces of acct> -v expect_other_faces=<faces of other accounts> \
--     -f write_faces_template.sql  <  moves.csv
-- The input CSV is read from psql's standard input (the `< moves.csv` at the end), because
-- psql does not substitute variables inside a \copy command.
--
-- Required variables (all fixed by YOU in advance, from the export / backup counts; the final
-- assertions compare against these, never against numbers the run computed itself):
--   acct                account id (id_user) to write to
--   moves.csv (stdin)   CSV with header: face_id,target_person_name,target_person_id,expected_current_person_id
--                       * exactly one of target_person_name / target_person_id per row
--                       * expected_current_person_id = the person the face is at NOW (blank = none)
--   expect_moved        number of rows in the CSV (every row must move a face)
--   expect_new_persons  how many names in the CSV do not exist yet
--   expect_total_faces  count(*) of face WHERE id_user = acct, before AND after
--   expect_other_faces  count(*) of face WHERE id_user <> acct, before AND after
-- If one is missing psql sends the literal ":name" to the server and stops with a syntax error.
--
-- Timeouts: lock_timeout / statement_timeout below apply PER STATEMENT. A DO block is ONE
-- statement to the server, so statement_timeout covers the whole block, not each line in it.
-- Keep DO blocks short (the heavy UPDATE is deliberately a plain top-level statement).
-- For inputs beyond a few thousand faces, split the CSV and run several transactions.
--
-- What it does NOT do: delete anything. Emptied old persons, clusters and groups are left in
-- place. Deleting a person_group cascades to its faces (FK ON DELETE CASCADE) and a person
-- delete silently un-assigns faces (SET NULL); do cleanup by hand, later, after reading the manual.
--
-- Not covered: the account's other tables (albums, shared space). "Personal space" only.

\set ON_ERROR_STOP on
\set maintain_filter true
-- maintain_filter: also keep the `filter` / `many_unit_has_many_person` search tables in step
-- (the people filter on the timeline). Set to false to skip; see the manual for the trade-off.

BEGIN;

SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';
SET LOCAL idle_in_transaction_session_timeout = '120s';

-- Pass the psql variables to the DO blocks (psql does not substitute inside $$ ... $$).
SELECT set_config('wf.acct',               :'acct', true)               AS acct,
       set_config('wf.expect_moved',       :'expect_moved', true)       AS expect_moved,
       set_config('wf.expect_new_persons', :'expect_new_persons', true) AS expect_new_persons,
       set_config('wf.expect_total_faces', :'expect_total_faces', true) AS expect_total_faces,
       set_config('wf.expect_other_faces', :'expect_other_faces', true) AS expect_other_faces;

-- ---------------------------------------------------------------------------------------
-- 0. Lock. Readers keep working (the UI degrades instead of hanging); writers wait or fail
--    after lock_timeout. Photos keeps running during the write: there is no quiet database.
-- ---------------------------------------------------------------------------------------
LOCK TABLE face, person, cluster, person_group, person_item_count IN EXCLUSIVE MODE;

-- ---------------------------------------------------------------------------------------
-- 1. Load the input.
-- ---------------------------------------------------------------------------------------
CREATE TEMP TABLE _in (
  face_id                   bigint,
  target_person_name        text,
  target_person_id          integer,
  expected_current_person_id integer
) ON COMMIT DROP;

\copy _in FROM pstdin WITH (FORMAT csv, HEADER true)

-- ---------------------------------------------------------------------------------------
-- 2. Guards. Every failure is a RAISE EXCEPTION with counts, which aborts the transaction.
--    (RAISE: each % consumes one argument, a literal percent is %%, which consumes none.)
-- ---------------------------------------------------------------------------------------
DO $guards$
DECLARE
  v_acct   integer := current_setting('wf.acct')::integer;
  v_exp    integer := current_setting('wf.expect_moved')::integer;
  v_n      integer;
  v_bad    integer;
BEGIN
  SELECT count(*) INTO v_n FROM _in;
  IF v_n = 0 OR v_n <> v_exp THEN
    RAISE EXCEPTION 'GUARD input rows: % loaded, % expected', v_n, v_exp;
  END IF;

  SELECT count(*) - count(DISTINCT face_id) INTO v_bad FROM _in;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD duplicate face_id in input: % extra rows', v_bad;
  END IF;

  SELECT count(*) INTO v_bad FROM _in
   WHERE face_id IS NULL
      OR (target_person_name IS NULL) = (target_person_id IS NULL);   -- need exactly one
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % rows without exactly one of target_person_name / target_person_id', v_bad;
  END IF;

  -- account scope: the account has faces at all, and every input face exists AND is ours
  SELECT count(*) INTO v_n FROM face WHERE id_user = v_acct;
  IF v_n = 0 THEN
    RAISE EXCEPTION 'GUARD account % has no faces; wrong acct?', v_acct;
  END IF;

  SELECT count(*) INTO v_bad FROM _in i WHERE NOT EXISTS (SELECT 1 FROM face f WHERE f.id = i.face_id);
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % input faces do not exist (re-export: face ids change when files are re-indexed)', v_bad;
  END IF;

  SELECT count(*) INTO v_bad FROM _in i JOIN face f ON f.id = i.face_id WHERE f.id_user <> v_acct;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % input faces belong to another account', v_bad;
  END IF;

  -- stale input: the face must still be where the plan says (blank = no person)
  SELECT count(*) INTO v_bad FROM _in i JOIN face f ON f.id = i.face_id
   WHERE f.id_person IS DISTINCT FROM i.expected_current_person_id;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % faces are no longer at their expected person (stale input; re-export)', v_bad;
  END IF;

  -- explicit target ids must be persons of this account
  SELECT count(*) INTO v_bad FROM _in i
   WHERE i.target_person_id IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM person p WHERE p.id = i.target_person_id AND p.id_user = v_acct);
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % rows name a target_person_id that is not a person of account %', v_bad, v_acct;
  END IF;

  -- target names: printable ASCII only (Synology's normalisation of other characters is unknown),
  -- no leading/trailing space, not empty
  SELECT count(*) INTO v_bad FROM _in
   WHERE target_person_name IS NOT NULL
     AND (target_person_name !~ '^[ -~]+$' OR target_person_name <> btrim(target_person_name));
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % rows have a target name that is non-ASCII, empty, or has edge spaces', v_bad;
  END IF;

  -- a face already at its target is a planning error, not a no-op (keeps the counts honest)
  SELECT count(*) INTO v_bad FROM _in i
   WHERE i.target_person_id IS NOT NULL AND i.target_person_id = i.expected_current_person_id;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % faces are already at their target person', v_bad;
  END IF;

  -- every id column we insert into must have a default from a sequence (never max(id)+1)
  SELECT count(*) INTO v_bad
    FROM (VALUES ('person'), ('cluster'), ('person_group')) t(tbl)
   WHERE NOT EXISTS (
     SELECT 1 FROM information_schema.columns c
      WHERE c.table_schema = 'public' AND c.table_name = t.tbl AND c.column_name = 'id'
        AND (c.column_default LIKE 'nextval(%' OR c.is_identity = 'YES'));
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'GUARD % of person/cluster/person_group have no sequence default on id', v_bad;
  END IF;

  RAISE NOTICE 'guards passed: % input faces', v_exp;
END
$guards$;

-- ---------------------------------------------------------------------------------------
-- 3. Resolve target names to persons; create the missing ones (person + manual cluster +
--    manual person_group). Ids come from the sequences through the column defaults.
-- ---------------------------------------------------------------------------------------
CREATE TEMP TABLE _names ON COMMIT DROP AS
SELECT DISTINCT btrim(target_person_name) AS name,
       (SELECT array_agg(p.id ORDER BY p.id) FROM person p
         WHERE p.id_user = current_setting('wf.acct')::integer
           AND (p.normalized_name = upper(btrim(i.target_person_name))
                OR upper(p.name::text) = upper(btrim(i.target_person_name)))) AS existing_ids,
       NULL::integer AS person_id,
       false         AS created
  FROM _in i
 WHERE target_person_name IS NOT NULL;

DO $create$
DECLARE
  v_acct integer := current_setting('wf.acct')::integer;
  v_exp  integer := current_setting('wf.expect_new_persons')::integer;
  r      record;
  v_pid  integer;
  v_cid  integer;
  v_now  bigint;
  v_ms   integer;
  v_s    integer;
  v_made integer := 0;
BEGIN
  -- ambiguous name: refuse rather than guess which duplicate to use
  IF EXISTS (SELECT 1 FROM _names WHERE array_length(existing_ids, 1) > 1) THEN
    RAISE EXCEPTION 'GUARD % names match more than one existing person; merge or use target_person_id',
      (SELECT count(*) FROM _names WHERE array_length(existing_ids, 1) > 1);
  END IF;
  -- two spellings that normalise to the same name would create two look-alike persons
  IF (SELECT count(*) FROM _names) <> (SELECT count(DISTINCT upper(name)) FROM _names) THEN
    RAISE EXCEPTION 'GUARD target names differ only by letter case';
  END IF;
  UPDATE _names SET person_id = existing_ids[1] WHERE existing_ids IS NOT NULL;

  IF (SELECT count(*) FROM _names WHERE person_id IS NULL) <> v_exp THEN
    RAISE EXCEPTION 'GUARD % new persons would be created, % expected',
      (SELECT count(*) FROM _names WHERE person_id IS NULL), v_exp;
  END IF;

  -- created_time: use the unit the account already uses (seconds or milliseconds)
  SELECT count(*) FILTER (WHERE created_time >= 100000000000),
         count(*) FILTER (WHERE created_time > 0 AND created_time < 100000000000)
    INTO v_ms, v_s FROM person WHERE id_user = v_acct;
  IF v_ms >= v_s AND v_ms > 0 THEN
    v_now := (extract(epoch FROM clock_timestamp()) * 1000)::bigint;
  ELSE
    v_now := extract(epoch FROM clock_timestamp())::bigint;
  END IF;

  FOR r IN SELECT name FROM _names WHERE person_id IS NULL ORDER BY name LOOP
    INSERT INTO person (id_user, name, hidden, custom_cover, cover, normalized_name, created_time)
         VALUES (v_acct, r.name, false, false, NULL, upper(r.name), v_now)
      RETURNING id INTO v_pid;
    INSERT INTO cluster (id_person, id_user, is_manual)
         VALUES (v_pid, v_acct, true) RETURNING id INTO v_cid;
    INSERT INTO person_group (weight, feature, id_user, id_cluster, is_manual)
         VALUES (NULL, NULL, v_acct, v_cid, true);
    UPDATE _names SET person_id = v_pid, created = true WHERE name = r.name;
    v_made := v_made + 1;
  END LOOP;
  RAISE NOTICE 'persons created: %', v_made;
END
$create$;

-- ---------------------------------------------------------------------------------------
-- 4. One target person_group per target person: reuse the person's manual group if it has
--    one, otherwise create a manual cluster + group.
-- ---------------------------------------------------------------------------------------
CREATE TEMP TABLE _targets ON COMMIT DROP AS
SELECT DISTINCT p AS person_id, NULL::integer AS group_id
  FROM (SELECT target_person_id AS p FROM _in WHERE target_person_id IS NOT NULL
        UNION SELECT person_id FROM _names) x;

UPDATE _targets t SET group_id = (
  SELECT g.id FROM person_group g JOIN cluster c ON c.id = g.id_cluster
   WHERE c.id_person = t.person_id AND c.id_user = current_setting('wf.acct')::integer
     AND g.is_manual AND c.is_manual
   ORDER BY g.id LIMIT 1);

DO $groups$
DECLARE
  v_acct integer := current_setting('wf.acct')::integer;
  r      record;
  v_cid  integer;
  v_gid  integer;
BEGIN
  FOR r IN SELECT person_id FROM _targets WHERE group_id IS NULL ORDER BY person_id LOOP
    INSERT INTO cluster (id_person, id_user, is_manual) VALUES (r.person_id, v_acct, true)
      RETURNING id INTO v_cid;
    INSERT INTO person_group (weight, feature, id_user, id_cluster, is_manual)
      VALUES (NULL, NULL, v_acct, v_cid, true) RETURNING id INTO v_gid;
    UPDATE _targets SET group_id = v_gid WHERE person_id = r.person_id;
  END LOOP;
END
$groups$;

-- ---------------------------------------------------------------------------------------
-- 5. The plan: one row per face with where it is and where it goes.
-- ---------------------------------------------------------------------------------------
CREATE TEMP TABLE _plan ON COMMIT DROP AS
SELECT i.face_id,
       i.expected_current_person_id AS p_from,
       f.ref_id_unit                AS unit_id,
       t.person_id                  AS p_to,
       t.group_id                   AS g_to
  FROM _in i
  JOIN face f ON f.id = i.face_id
  LEFT JOIN _names n ON n.name = btrim(i.target_person_name)
  JOIN _targets t ON t.person_id = coalesce(i.target_person_id, n.person_id);

DO $plancheck$
BEGIN
  IF (SELECT count(*) FROM _plan) <> (SELECT count(*) FROM _in) THEN
    RAISE EXCEPTION 'GUARD plan has % rows for % input rows', (SELECT count(*) FROM _plan), (SELECT count(*) FROM _in);
  END IF;
  IF EXISTS (SELECT 1 FROM _plan WHERE p_from IS NOT DISTINCT FROM p_to) THEN
    RAISE EXCEPTION 'GUARD % faces are already at their target person',
      (SELECT count(*) FROM _plan WHERE p_from IS NOT DISTINCT FROM p_to);
  END IF;
END
$plancheck$;

-- ---------------------------------------------------------------------------------------
-- 6. The move. Guarded: a row only changes if the face is still at its expected person.
--    Plain top-level statement, so statement_timeout applies to it alone. The affected
--    rows are recorded and counted (a data-modifying CTE feeds an INSERT).
-- ---------------------------------------------------------------------------------------
CREATE TEMP TABLE _moved (face_id bigint PRIMARY KEY) ON COMMIT DROP;

WITH u AS (
  UPDATE face f
     SET id_person = p.p_to, id_person_group = p.g_to
    FROM _plan p
   WHERE f.id = p.face_id
     AND f.id_user = current_setting('wf.acct')::integer
     AND f.id_person IS NOT DISTINCT FROM p.p_from
  RETURNING f.id
)
INSERT INTO _moved SELECT id FROM u;

DO $rowcount$
BEGIN
  IF (SELECT count(*) FROM _moved) <> (SELECT count(*) FROM _plan)
     OR (SELECT count(*) FROM _plan) <> current_setting('wf.expect_moved')::integer THEN
    RAISE EXCEPTION 'ASSERT moved % faces, plan has %, expected %',
      (SELECT count(*) FROM _moved), (SELECT count(*) FROM _plan), current_setting('wf.expect_moved');
  END IF;
END
$rowcount$;

-- ---------------------------------------------------------------------------------------
-- 7. Search side tables (optional, :maintain_filter). Synology's people filter reads `filter`
--    rows (id_unit, id_filter = person id, filter_type 'person'); a trigger on `filter` keeps
--    many_unit_has_many_person in step. Add rows for the targets, drop rows for a source
--    person that no longer has any face on that photo.
-- ---------------------------------------------------------------------------------------
\if :maintain_filter
INSERT INTO public.filter (id_unit, id_filter, filter_type, id_user)
SELECT DISTINCT p.unit_id, p.p_to, 'person', current_setting('wf.acct')::integer
  FROM _plan p
 WHERE p.unit_id IS NOT NULL
ON CONFLICT DO NOTHING;

DELETE FROM public.filter x
 USING (SELECT DISTINCT unit_id, p_from FROM _plan WHERE p_from IS NOT NULL AND unit_id IS NOT NULL) s
 WHERE x.id_unit = s.unit_id AND x.id_filter = s.p_from AND x.filter_type = 'person'
   AND x.id_user = current_setting('wf.acct')::integer
   AND NOT EXISTS (SELECT 1 FROM face f
                    WHERE f.ref_id_unit = s.unit_id AND f.id_person = s.p_from);
\endif

-- ---------------------------------------------------------------------------------------
-- 8. Photo counts and covers, using Synology's own functions.
--    recalculate_person_album_item_count upserts counts for the whole account and removes
--    would-be-zero rows. update_person_best_cover picks the best-scoring face; a face with a
--    NULL score can win that ordering, so look at the new covers in the UI.
-- ---------------------------------------------------------------------------------------
DO $counts$
DECLARE
  v_acct integer := current_setting('wf.acct')::integer;
  r      record;
  v_fn   integer;
BEGIN
  IF to_regprocedure('public.recalculate_person_album_item_count(integer)') IS NULL THEN
    RAISE EXCEPTION 'recalculate_person_album_item_count(integer) not found in this version';
  END IF;
  PERFORM public.recalculate_person_album_item_count(v_acct);

  SELECT count(*) INTO v_fn FROM pg_proc WHERE proname = 'update_person_best_cover';
  IF v_fn <> 1 THEN
    RAISE EXCEPTION 'update_person_best_cover: % candidates found, expected exactly 1', v_fn;
  END IF;
  -- cover missing, or pointing at a face that is not this person's: ask Synology to choose.
  -- Argument list as seen in the researched version: (person id, schema name). Check yours.
  FOR r IN SELECT DISTINCT t.person_id FROM _targets t JOIN person p ON p.id = t.person_id
            WHERE p.cover IS NULL
               OR NOT EXISTS (SELECT 1 FROM face f WHERE f.id = p.cover AND f.id_person = p.id)
            ORDER BY t.person_id LOOP
    EXECUTE format('SELECT public.update_person_best_cover(%s, %L)', r.person_id, 'public');
  END LOOP;
END
$counts$;

-- ---------------------------------------------------------------------------------------
-- 9. Final assertions against values fixed in advance (variables), plus invariants that do
--    not depend on this file's own logic: a move never creates or destroys a face.
-- ---------------------------------------------------------------------------------------
DO $final$
DECLARE
  v_acct   integer := current_setting('wf.acct')::integer;
  v_total  integer;
  v_other  integer;
  v_bad    integer;
BEGIN
  SELECT count(*) INTO v_total FROM face WHERE id_user = v_acct;
  IF v_total <> current_setting('wf.expect_total_faces')::integer THEN
    RAISE EXCEPTION 'FINAL total faces of account % is %, expected %',
      v_acct, v_total, current_setting('wf.expect_total_faces');
  END IF;

  SELECT count(*) INTO v_other FROM face WHERE id_user <> v_acct;
  IF v_other <> current_setting('wf.expect_other_faces')::integer THEN
    RAISE EXCEPTION 'FINAL faces of other accounts: %, expected %',
      v_other, current_setting('wf.expect_other_faces');
  END IF;

  SELECT count(*) INTO v_bad FROM _plan p JOIN face f ON f.id = p.face_id
   WHERE f.id_person IS DISTINCT FROM p.p_to OR f.id_person_group IS DISTINCT FROM p.g_to;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'FINAL % moved faces are not at their target', v_bad;
  END IF;

  -- new persons exist exactly once, each with a manual cluster
  SELECT count(*) INTO v_bad FROM _names n
   WHERE n.created AND (SELECT count(*) FROM cluster c WHERE c.id_person = n.person_id) <> 1;
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'FINAL % created persons do not have exactly one cluster', v_bad;
  END IF;

  -- the cached photo count of each touched person equals the formula (distinct photos with a
  -- major unit). If your version's person_face_view differs this is the check to adapt.
  SELECT count(*) INTO v_bad FROM _targets t
   WHERE coalesce((SELECT c.item_count FROM person_item_count c
                    WHERE c.id_person = t.person_id AND c.id_user = v_acct), 0)
      <> (SELECT count(DISTINCT v.id_item) FROM person_face_view v
           WHERE v.id_person = t.person_id AND v.is_major);
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'FINAL % touched persons have a stale photo count', v_bad;
  END IF;

  -- every touched person's cover is one of its own faces
  SELECT count(*) INTO v_bad FROM _targets t JOIN person p ON p.id = t.person_id
   WHERE p.cover IS NULL OR NOT EXISTS (SELECT 1 FROM face f WHERE f.id = p.cover AND f.id_person = p.id);
  IF v_bad <> 0 THEN
    RAISE EXCEPTION 'FINAL % touched persons have no cover of their own', v_bad;
  END IF;

  RAISE NOTICE 'final assertions passed';
END
$final$;

-- ---------------------------------------------------------------------------------------
-- 10. Report. Read this before you change the last line.
-- ---------------------------------------------------------------------------------------
\echo '--- report: faces moved per target person ---'
SELECT p.p_to AS person_id, pe.name, count(*) AS faces_moved
  FROM _plan p JOIN person pe ON pe.id = p.p_to
 GROUP BY p.p_to, pe.name ORDER BY faces_moved DESC LIMIT 50;

\echo '--- report: source persons left with no faces (kept, not deleted) ---'
SELECT s.p_from AS person_id, pe.name
  FROM (SELECT DISTINCT p_from FROM _plan WHERE p_from IS NOT NULL) s
  JOIN person pe ON pe.id = s.p_from
 WHERE NOT EXISTS (SELECT 1 FROM face f WHERE f.id_person = s.p_from);

-- =========================================================================================
-- THE SWITCH. Default is ROLLBACK (dry run: everything above ran, nothing is kept).
-- Only after the dry run printed the notices, the assertions passed and the report looks
-- right, change the next line to COMMIT; and run the SAME command again.
-- =========================================================================================
ROLLBACK;
-- COMMIT;
