# Appendix: the Synology Photos database (people and faces)

Recorded on DSM 7.x, Synology Photos 1.9 and PostgreSQL 11. This is **undocumented** and may change with any update. Facts marked *verified* were seen in read-only queries or in tests on a spare account. Facts marked *from code* come from reading the database's own functions and triggers, but were not tested.

Connect on the NAS: `sudo psql -h /run/synofoto -U SynologyPhotos -d synofoto -X`. The database is `synofoto`. It only listens on the local socket. *(verified)*

## Tables that matter

| table | what it is | key columns |
|---|---|---|
| `unit` | one photo or video file (a version of an "item") | `id`, `id_item`, `id_user`, `id_folder`, `filename`, `version` |
| `folder` | the folders of the library | `id`, `id_user`, `parent`, `name`. We rebuilt each full path by walking `parent` with a recursive query. Check what `name` holds on your version. |
| `face` | one detected face | `id`, `id_user`, `id_unit`, `id_person`, `id_person_group`, `bounding_box` (json), `landmark` (json), `feature` (embedding), `picture` (crop image), `score`, `is_manual` |
| `person` | one entry in the People view | `id`, `id_user`, `name`, `normalized_name` (UPPER CASE), `hidden`, `cover` (a face id), `custom_cover` |
| `cluster` | the person's set of groups | `id`, `id_person`, `id_user`, `is_manual` |
| `person_group` | a group of similar faces inside a cluster | `id`, `id_cluster`, `id_user`, `weight`, `feature`, `is_manual` |
| `person_item_count` | cached "number of photos" per person | `id_person`, `id_user`, `item_count` |
| `filter`, `many_unit_has_many_person` | search and filter side tables | `id_unit`, `id_filter` / `id_person`, `filter_type`, `id_user` |
| `index_queue`, `background_task` | indexing work still pending | used to tell when indexing has finished |
| `version_time_1` | change log the apps use to sync | `version`, `modified_time` |

Every table carries `id_user`. One database serves every account. *(verified)*

Check the column names on your own system with `\d face`, `\d unit` and so on before running anything. They are the part most likely to differ between versions.

## How things link

- Face → photo: `face.id_unit` → `unit.id`. `unit.id_item` is the logical photo, and `unit.id_folder` (→ `folder`) + `unit.filename` give the file.
- Face → person: directly through `face.id_person`, and also `face.id_person_group` → `person_group.id_cluster` → `cluster.id_person`.
- **What the UI shows follows `face.id_person` and the `person_item_count` cache.** The group/cluster chain only feeds Synology's future automatic clustering. *(verified in a spare account)*
- Boxes: `{"top_left": {x, y}, "bottom_right": {x, y}}` as fractions of the **upright** image, after the EXIF rotation. Values can fall slightly outside 0..1. *(verified)*

## Foreign keys that can destroy data silently *(verified from the catalogue)*

| relation | on delete |
|---|---|
| `face.id_person_group` → `person_group` | **CASCADE**: deleting a group deletes its faces |
| `face.id_person` → `person` | SET NULL: the face silently loses its name |
| `cluster.id_person` → `person` | CASCADE |
| `person_group.id_cluster` → `cluster` | SET NULL |
| `person.cover` → `face` | SET NULL |

Rules on `face` unlink the crop image (a large object) when `picture` changes or a face is deleted. Moving a face doesn't touch `picture`, so moves are safe. Nothing in the database checks that `face.id_person` matches its cluster's person.

## What Synology maintains in application code (so SQL must do it)

- **`person_item_count`**: call `recalculate_person_album_item_count(<id_user>)` after any change. It never writes zero; it deletes the row instead. *(verified)*
- **Covers**: a trigger repairs the old person's cover if the moved face was it. New people start with `cover = NULL`. Set it with `update_person_best_cover(<person id>, 'public')`. *(from code)* Cover choice sorts by `score DESC`, and in PostgreSQL NULL sorts first, so a face with a NULL score would win.
- **Removing empty persons, clusters and groups** is done by the app, not the database. Order: group, then cluster, then person. *(verified)*
- **`unit.version`** is bumped by a trigger when a face's person changes. That's how phones notice. There is no INSERT trigger on `face`, and the trigger doesn't fire when assigning from NULL. *(from code)*
- **Person ids** come from sequences. Never use `max(id) + 1`. *(verified)*

## Creating a person *(verified in a spare account, then in production)*

```sql
INSERT INTO person (id_user, name, normalized_name, hidden, custom_cover, cover, created_time)
VALUES (:acct, :name, upper(:name), false, false, NULL, :now)   -- created_time: same unit (s or ms) your account already uses
RETURNING id;
INSERT INTO cluster (id_person, id_user, is_manual) VALUES (:person_id, :acct, true) RETURNING id;
INSERT INTO person_group (id_cluster, id_user, weight, feature, is_manual) VALUES (:cluster_id, :acct, NULL, NULL, true);
```

The People view showed these people with a name and cover, and name search found them.

## Re-detection

- After a restart and a night of indexing, faces moved by SQL stayed where we put them. *(verified)*
- **Replacing a file** makes Synology re-detect its faces with **new ids** and re-cluster people. *(verified: 55 of 100 sampled replaced files lost and regained face rows)* Boxes stay in the same place, which is why re-keying by path + box works.
- Whether a full reindex after a package upgrade would regroup curated faces was never tested.

## Useful read-only checks

```sql
-- is indexing finished? (all should be 0)
SELECT count(*) FROM index_queue;
SELECT count(*) FROM background_task WHERE completion < total;   -- check the column names with \d background_task

-- faces and named people for one account
SELECT count(*) FROM face WHERE id_user = :acct;
SELECT count(*) FROM person WHERE id_user = :acct AND name <> '';
```
