# Part 3: Writing the names into your photo server

Part 2 ends with a list: face → person. This part gets that list into the server, so the People view, search and the phone app show the right names. This is the only step that changes the server's data, so it is the one to be most careful with.

Our run, for scale: on the first library, 51,077 faces were moved between people in one transaction of about 10 minutes. On the second library, 93 new people were created and 50,070 faces moved, in chunks of 500.

**First choice on any server: use its API.** Only fall back to editing the database when the API can't do the job, and even then only after a tested backup. The rest of this page is mostly about Synology Photos, where we had to use the database. The ideas carry over to any server.

---

## Other servers first (general knowledge, not tested by us)

- **Immich:** has a documented REST API with per-user API keys for people and faces: create a person, rename, reassign a face, merge people. Use it. Don't run "reset/re-run all face recognition" jobs afterwards on faces you have curated.
- **PhotoPrism:** has people/faces in its UI and API. Naming a cluster creates a "subject". Its database is MariaDB or SQLite. The API is the supported path.
- **Nextcloud (Recognize / Memories):** naming is done per cluster in the UI or app API, and bulk moves of single faces are limited.

Whatever the server, the safety rules at the end of this page still apply: back up first, start small, verify against numbers you fixed in advance, and look at the result.

---

## Synology Photos

Recorded versions: DSM 7.x and Synology Photos 1.9, with PostgreSQL 11 underneath. Everything below is **undocumented internals** we worked out by reading the database and testing in a spare account. A Photos update can change it. Note your versions before starting, and stop if they change mid-project.

### Why not the API?

Synology Photos has a web API (`SYNO.Foto.Browse.Person` with `separate`, `merge`, `delete_face` and rename). It's what the web UI calls; you can watch it in the browser's Network tab. We tested it in a spare account and dropped it for bulk work:
- Bad ids inside a batch were **silently ignored**, while the call reported success.
- A person is **deleted automatically** the moment their last face is moved out. Any plan where a person temporarily has zero faces breaks.
- The cached "number of photos" per person went stale for days after API moves.
- The face-listing call returned errors, and there was no way to resume cleanly after a failure half-way through.
- The real job needed thousands of calls.

Direct SQL is atomic: every check runs before the change is kept, and a failed check undoes everything. The cost is that you must keep Synology's internal rules by hand. Those rules are below and in the [appendix](appendix-synology-photos-database.md).

### Connecting

SSH into the NAS as an admin, then:

```bash
sudo psql -h /run/synofoto -U SynologyPhotos -d synofoto -X -v ON_ERROR_STOP=1
```

- The database only listens on that local socket.
- `-X` skips any psql startup file. `ON_ERROR_STOP=1` stops at the first error.
- Stopping the Photos package doesn't give you a quiet database: PostgreSQL keeps running, and the indexer holds a connection. Plan to write with Photos running, using short lock timeouts.
- Run `sudo -v` before backgrounding anything, or a backgrounded `sudo` waits forever for a password. `tmux` isn't installed; use `nohup … &` and write `exit=$?` into the log.

### How Synology stores people (short version)

- `unit` = a photo file. `face` = one detected face, linked to its photo (`id_unit`) and its person (`id_person`).
- A person also owns a chain `person` → `cluster` → `person_group` → faces. That chain is used only by Synology's own future automatic clustering.
- **What the People view shows depends only on `face.id_person` plus a cached count table.** We verified this in the spare account. People, person search and the timeline People filter all followed the faces.
- Every table has `id_user`. Several accounts share one database, so **filter every query and every write by account.**
- Boxes are stored as two corners in fractions of the upright image.

Full table list, the dangerous foreign keys and the triggers: [appendix](appendix-synology-photos-database.md).

### The procedure that worked

1. **Freeze the library.** Turn off phone backup, don't add photos, and wait until indexing is finished: `index_queue` empty and background tasks complete, read twice, 30 minutes apart. Read the face count twice too; it must not change.
2. **Take a fresh export** of faces (`export_faces.sql`). If anything replaced files since your part 2 data, re-key first (below).
3. **Back up and prove the backup.** Run `pg_dump -Fc` to a big data volume, not your home folder: under `sudo`, home sits on the small system partition. Read the dump back fully with `pg_restore` to `/dev/null`, and record its size and SHA-256. Ideally restore it once into a throwaway PostgreSQL instance and compare row counts. Script: `backup_and_check.sh`.
4. **Use a spare account first.** Create a test DSM user, give them a few photos, run your exact SQL on that account, and look at the UI. Look again the next morning, after Synology has had a night to re-process.
5. **Dry run on the real data.** The write file ends with `ROLLBACK`. Run it, read every count it prints, and compare with what you expected.
   - Start with your **smallest** input. In SQL, especially PL/pgSQL `DO` blocks, some errors only surface when that line actually runs, so the small run is effectively your compiler.
   - Then dry-run the full input.
6. **Commit.** Change the last line to `COMMIT` (or use the copy whose file name says COMMIT) and run it with the same input. On the second library we wrote the first 200 faces, looked at the UI, then let the rest run.
7. **Update the caches.** Call Synology's own `recalculate_person_album_item_count(<account id>)`; the template does this. Set covers for new people with `update_person_best_cover`.
8. **Verify.**
   - In the database: the faces are where the plan says, the total face count hasn't changed, and other accounts haven't changed.
   - In the UI: search the biggest people by name, open them, and check that the photo count is plausible and the crops show.
   - On the phone: check the same people, and check again the next morning.

The template `write_faces_template.sql` does steps 5 to 7 in one transaction. Its input is a CSV of `face_id, target person, expected current person`.

### What the write must do (and what Synology normally does for you)

- **Guard every row.** Update a face only if it still belongs to the account and is still at the person your plan expects (`WHERE id = … AND id_person = <expected> AND id_user = <account>`). Then check that the number of updated rows equals the input size. If anything changed since your export, the whole transaction refuses.
- **Create people properly.** That means one `person` row (`normalized_name` is the name in UPPER CASE; we expected lower case and only a sandbox test caught it), one `cluster` with `is_manual = true` and one `person_group` with `is_manual = true`. Take ids from the table sequences, never `max(id) + 1`. We avoided accented names, because Synology's exact normalization of them is unknown.
- **Clean up in order.** If you remove now-empty groups, clusters or persons, delete in the order group → cluster → person. Deleting a `person_group` **cascades to its faces**. Read the foreign keys in the appendix before writing any `DELETE`.
- **Keep the search tables in step.** `filter` and `many_unit_has_many_person` drive person search and filters. Our first write skipped them, because the UI looked fine, and left about 60,000 stale or missing rows. The second write maintained them.
- **Recompute the counts.** `person_item_count` is maintained by application code, not by a database trigger. Call `recalculate_person_album_item_count`.
- **Fix the final numbers in advance.** The data block states the expected numbers: faces moved, people created, total faces unchanged. The final assertions compare against those, never against counts the run computed itself.

### Timeouts and locks

- Set `lock_timeout` (we used 10 s), `statement_timeout` and `idle_in_transaction_session_timeout`, so a stuck write fails instead of freezing the app.
- **Gotcha:** a PL/pgSQL `DO` block is **one statement** for `statement_timeout`. Two of our full rehearsals died at exactly 600 seconds. We spent days suspecting the disk and the WAL before reading the timestamps. Put each batch in its own top-level statement.
- Autovacuum was off on our NAS, and a Synology trigger scans the `version_time_1` table once per moved face. `VACUUM FULL` of the touched tables beforehand halved the cost per face. Don't extrapolate timings from small runs: our estimates were off by 3 to 10 times. The real full run took a third of the predicted time.

### When files were replaced: re-keying

On the second library we replaced 16,421 photo files with date-corrected versions, which kept their album membership and favourites, and moved duplicates away. Synology then **re-detected faces on the replaced files**: face rows were deleted and recreated with **new ids**, and people were re-clustered. Every face id in our decision list was void.

The fix is to match on content, not ids. For each decided face, find the new face in the same folder and file whose box overlaps it:
- a candidate needs IoU ≥ 0.50;
- a match is accepted only at IoU ≥ 0.85, and only if it is unique in both directions.

The statuses are MATCHED, AMBIGUOUS, UNMATCHED_NO_PHOTO (the photo was a removed duplicate) and UNMATCHED_NO_BOX. **Write only MATCHED.** A random check of 122 matches found 0 wrong. Of 92,210 decided faces, 50,070 were written. Most of the rest vanished with deduplicated photos or had no confident match.

Because re-clustering had also scrambled the old person groups, we switched strategy: create **new named people** and move the matched faces into them, rather than renaming existing clusters.

Lesson: **do file replacement and deduplication first, wait for indexing to finish, then export faces and build the final decision list.**

Script: `rekey_faces.py`.

### Things that went wrong, briefly

- **A check that compared two different things.** It passed on the small file, because both sides were 0, and refused on the bigger rehearsal. Every check must pass on a known positive, not just on zero.
- **Missing triggers.** `face` has no INSERT trigger to bump `unit.version`, which is how the phone apps notice changes. Some triggers fire only on certain columns. Read `pg_get_triggerdef`, not just the function bodies.
- **Lost favourites.** One way of replacing files (delete and re-add) creates a new photo item, which loses its favourite and album membership. We tested four replacement methods in the spare account before choosing an in-place swap.
- **Faces with no embedding.** Faces created by SQL for photos the server missed have no feature vector. Whether a future full reindex keeps them is unknown.
- **Silent date misses.** 41 of 16,421 replaced files kept their old date in Synology's index, probably because of the reader chosen by file extension.
- **Terminal paste limits.** Lines over about 1,000 characters were cut off when pasted into the NAS terminal. Copy files over and run them; don't paste long SQL.
- **Root-owned output.** Files written under `sudo` were unreadable afterwards. `chown` them back, for example in an exit trap.

### The minimal safe path for a home user

Our project used heavy process: several AI sessions cross-checking each other, every file pinned by hash, and twelve deliberately broken test inputs. Some of it caught real bugs. A lot of it caught nothing the next check wouldn't have caught. For one person at home, this is enough:

1. Stop other use of the library, and wait for an empty index queue.
2. `pg_dump`, read it back, and ideally restore it once somewhere else.
3. Try the exact SQL in a spare account and look at the UI.
4. Run on the real data with `ROLLBACK`. Read the counts.
5. Run it again with `COMMIT`.
6. Recompute counts and set covers. Check People and a few photos in the UI and on the phone, now and the next morning.
7. Keep the input CSV, the dump and the output log until you are sure.

Also keep two or three deliberately wrong inputs, such as a face from another account or a face that has already moved, and confirm the script refuses them. Those are the guards that protect you from writing into the wrong account.
