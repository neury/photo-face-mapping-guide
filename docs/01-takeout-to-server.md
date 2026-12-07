# Part 1: From Google Takeout to a clean library on your server

This part covers getting a Google Photos export into a self-hosted photo server with correct dates, GPS, Live Photo pairs, playable videos and no duplicates. Face mapping (parts 2 and 3) depends on this: the face matcher uses each photo's date to rule people out by age, and every wrong date or duplicate shows up again later as a face problem.

Our run, for scale: about 186,000 files and 500 GB in 9 Takeout ZIPs. It took about two weeks of part-time work. The server then needed more than 50 hours to index everything (about 58 files a minute on a small NAS).

Scripts for this part are in [`scripts/takeout/`](../scripts/takeout/). They share one SQLite manifest file, so every step can be resumed and checked against the others.

---

## The one design idea: keep a manifest

Keep one SQLite database that records every file. It holds the file's hash, which JSON sidecar belongs to it, the date it should have and where that date came from, its Live Photo partner, and every move or exclusion. Every step reads and writes it.

This is what made the job manageable:
- Any step can be stopped and re-run. It skips what is already done.
- Bugs show up when you compare tables. For example, a file has a sidecar match but no date, or a Live Photo pair ended up split across two folders.
- At the end you can reconcile the numbers exactly: files you started with = files on the server + every documented exclusion.

The rule for all moves: **never delete, never overwrite**. Duplicates, RAW files and junk go to holding folders, and each move is logged so it can be undone. Keep the original Takeout ZIPs untouched until the server copy has been verified. They are your backup.

---

## Step 0: pilot first

Before processing anything, copy a handful of files straight to your server and look at them in the web UI and the phone app: a few HEIC photos, a Live Photo, and one video of each kind you have (old phone MP4s, `.3gp`, `.avi`, `.mts`, VP9 from Android, and so on).

We assumed only one video format was a problem. The pilot found several different container problems (see Step 9). This is the cheapest way to learn what your server actually supports. Also check free space: budget 1.5 to 2 times the final size for working copies.

## Step 1: extract and merge the ZIPs

Extract all ZIPs into **one** working folder: `unzip -n` in a loop. `-n` never overwrites, so a re-run only fills gaps, and the parts merge themselves.

Google sometimes puts a photo's JSON sidecar in a different ZIP part than the photo itself. Merging everything first solves that.

Then take a baseline inventory: number of files, bytes, and count per extension. Every later number is reconciled against it.

Set aside what you don't want on the server (moved, not deleted): RAW files (`.nef .arw .dng .cr2`, which are large and usually get poor thumbnails), Takeout's own HTML/JSON bookkeeping files, and non-photo junk (PDFs, receipts). One of our cleanup passes caught real photos by mistake, so keep a restore list.

## Step 2: remove Takeout's own exact duplicates

Takeout writes the same photo into `Photos from <year>/` **and** into every album folder that contains it.

- Hash every file (SHA-256, read in 1 MB chunks) and store path, size, mtime and hash.
- Group by hash. Keep the copy whose path contains `Photos from ` (shortest path if several). If there is none, keep the shortest path and log the group for a look.
- Move the other copies to a `duplicates/` holding folder, keeping their relative paths.

Files ending in `-edited` and true `(1)` name collisions have different content, so they never share a hash and are not touched here.

Script: `dedupe_exact.py`.

## Step 3: match every photo to its JSON sidecar

This is the core of the job. The sidecar holds the real capture date (`photoTakenTime`), GPS, description and favourite flag. Naive matching is how people end up with photos dated in the 1800s.

The naming rules changed over time and are inconsistent:
- Older exports: `IMG_1234.JPG.json`. Newer exports (from late 2024): `IMG_1234.JPG.supplemental-metadata.json`.
- The combined name is truncated at about 46 to 47 characters, sometimes in the middle of a word, so a long file name gets a cut-off sidecar name.
- The `(1)` counter sits in different places: `IMG_1259(1).JPG` may pair with `IMG_1259.JPG(1).json` or `IMG_1259.JPG.supplemental-metadata(1).json`.
- Live Photo videos have no sidecar at all.

What worked is three passes per folder, where each JSON can be claimed by only one media file:
1. **Exact candidates.** Try `M.json` and `M.supplemental-metadata.json`. If the name has a `(n)` suffix, also try every placement of `(n)`.
2. **Prefix match for truncated names.** For each media file still unmatched, compare against the unclaimed JSON names (with the `.json` / `.supplemental-metadata.json` ending removed). Accept the longest common prefix only if it covers at least 75% of the shorter name **and** at least 8 characters.
3. **Live Photo inheritance.** A `.MOV`/`.MP4` with no sidecar takes the sidecar of the image with the same name stem in the same folder.

Write everything left over to an "unmatched media" report and an "orphan JSON" report. Never guess silently. Re-test the matcher on a sample of every new export, because Google keeps changing the naming.

Script: `match_sidecars.py`.

## Step 4: decide each file's real date

Read the embedded metadata of the whole tree in **one** `exiftool -r -json` pass. That is far faster than one exiftool process per file. Then pick the date for each file in this order:

1. The date embedded in the file, accepted only if the year is between 1990 and next year **and** it is not a known clock-reset value (see below).
2. The sidecar's `photoTakenTime`.
3. The sidecar's `creationTime`. This is the upload time, which is often close enough.
4. A date in the file name (`IMG_20240615_…`, `Screenshot_2024-06-15…`, `PXL_2024…`).
5. Nothing found: give it a **sentinel date** (we used 2000-01-01) and mark it as `undated` in the manifest. It lands in a folder you can find and fix by hand, and it can never be mistaken for a real date.

Things to know:
- Sidecar timestamps are UTC epoch seconds. Pick one local timezone up front and convert with it, so a photo taken just before midnight does not jump to the next month.
- **Clock resets.** Cameras and phones with a dead clock battery write `2000-01-01 00:00:00` or similar. That passes a "plausible year" check. We first "recovered" 266 files to that date and renamed them. Check for these values explicitly. For a Live Photo, try the partner file's date: the still and the video were taken at the same moment.
- GPS: take `geoData`, else `geoDataExif`. Treat `(0, 0)` as "no GPS".
- The sidecar's `people[].name` (Google's face tags) and `description` are worth keeping as keywords. They are also a free source of starting labels for part 2.

Script: `build_manifest.py`.

## Step 5: Live Photos

An iPhone Live Photo is a still (HEIC/JPG) plus a short `.MOV` with the same name in the same folder. Servers pair them by an Apple `ContentIdentifier` stored in both files.

- Find candidate pairs: same folder, same stem, one image and one video.
- Read `ContentIdentifier` from both (`exiftool -ContentIdentifier`; the image keeps it in the `Apple` group, the video in `Keys`). If both are equal, nothing to do. If only one has it, copy it to the other. If they differ, the video takes the image's. If both are missing, generate one UUID and write it to both.
- From here on, treat the pair as **one unit** in every step: renaming, folder placement, batching, exclusion. A pair split across two folders is a bug, not an outcome.

**Gotcha:** `exiftool -stay_open` (one long-running exiftool process) hung for us on certain `.mov` files, while a plain call on the same file returned at once. Use one exiftool process per file with a hard timeout, mark timeouts in the manifest and retry them on the next run.

Script: `pair_live_photos.py`.

## Step 6: write the recovered metadata into the files

Most servers read dates from inside the file, not from Google's sidecars, so write the decided values in with exiftool. Work on the extracted copy only; the ZIPs are your backup.

- **Photos:** `-AllDates=…` guarded by `-if "not $DateTimeOriginal"`, so a good embedded date is never overwritten.
- **Videos:** video dates live in different tags. Set the QuickTime tags by name: `QuickTime:CreateDate`, `ModifyDate`, `TrackCreateDate`, `TrackModifyDate`, `MediaCreateDate`, `MediaModifyDate`.
- **GPS:** only if the file has none (`-if "not $GPSLatitude"`), with the N/S and E/W reference tags set from the sign.
- **People and description:** write them to `Keywords` / `XMP-dc:Subject` and `Description`. This is a bonus; the manifest stays the source of truth.

Some formats can't be written (`.avi`, `.mpg`, `.mts`), and some files have the wrong extension (a `.png` that is really a JPEG, a `.heic` that is really a JPEG). For unwritable containers set only the file system date. Rename wrong-extension files to their real type and retry.

Script: `embed_metadata.py`.

## Step 7: clean names and organize by date

- Strip Takeout's numeric `(1)`, `(2)`, `(1)(1)` suffixes. Match only purely numeric ones, so your own `(edited)`-style tags survive. Do this **after** exact deduplication, so anything still suffixed is different content.
- On a name clash, compare **case-insensitively**. macOS and most NAS shares treat `IMG_1.JPG` and `IMG_1.jpg` as the same file, and a case-sensitive check silently overwrote files for us. The clean name goes to the file that had no suffix. The others get their capture date or the first 8 characters of their hash added.
- Make sure an image and its video still share exactly the same stem afterwards.
- Move into `YYYY/MM/` folders by the decided date. Check for clashes again at the destination, because the sentinel folder collects many years.

Script: `organize_by_date.py`.

## Step 8: near-duplicates (look-alikes)

Exact hashing does not catch the same photo saved twice at different compression or size. That is common when a library has been through Google, a phone backup and other services. We ran this after import on about 195,000 stills (jpg, jpeg, png, heic). It took about 40 minutes of fingerprinting and moved 37,089 weaker copies to a review folder. A rerun on your side can do it before import.

How a pair is accepted (all conditions must hold):
- dHash distance ≤ 4 bits **and** pHash distance ≤ 4. Use ≤ 2 when both images have the same resolution, so burst shots, which are near-identical but different moments, survive.
- Aspect ratios within 1%. At least 10,000 pixels.
- Identical EXIF capture time when both have one.
- Mean absolute difference of the two 32×32 grayscale thumbnails ≤ 8, after subtracting each one's mean brightness.

To avoid comparing every image with every other one, split the 64-bit dHash into 5 chunks. Two hashes within 4 bits must share at least one identical chunk (pigeonhole), so only images sharing a chunk value are compared.

There is no chain merging: A≈B and B≈C does not make A≈C. The keeper is the one with the most pixels, then the bigger file, then having an EXIF date, then the shorter path.

Review before moving. Look at a contact sheet of random groups, all borderline pairs and the largest groups. Move non-keepers to a review folder with an undo log.

**Known cost:** nothing is carried over from the removed copy. If the removed copy was in an album, was a favourite, or had a date the keeper lacks, that is lost. In our run, 2,473 removed copies had an EXIF date that their keeper did not. Consider copying the date across before moving.

Script: `find_near_duplicates.py` (needs Pillow, pillow-heif and ImageHash).

## Step 9: videos the server can't play

Probe every video with `ffprobe` and group by **actual codec and container**, not by extension. Make a test batch with one file of each combination, put it on the server, and fix only what is really broken.

What we learned:
- **The container decides, not the codec.** On Synology, H.264 in an `.avi` failed while the same H.264 in `.mp4` played.
- **QuickTime files named `.mp4`** (Takeout does this) showed up as separate, unpaired items. The video half of a Live Photo must be `.mov`. Check exiftool's `MajorBrand` (it contains `qt`) and rename. No re-encode is needed.
- **Old formats** (MPEG-1/2, MPEG-4 part 2, WMV, `.3gp`, `.mts`, VP9) were re-encoded to H.264/AAC MP4: `ffmpeg -i in -c:v libx264 -crf 18 -preset medium -c:a aac -movflags +faststart out.mp4`. Then copy the dates back explicitly (next point).
- **`-c:a copy` can silently lose sound.** ffmpeg exits 0, and the MP4 plays with no audio. Always re-encode audio to AAC, and test sound on more than one device.
- **`exiftool -tagsFromFile` can't invent tags.** Copying dates from an `.avi` into the new `.mp4` reported success for 862 files and wrote nothing, because the source had no date tag that maps across. Those videos showed up in the timeline with a zero date. Write the dates from your manifest instead. **After any metadata fix, re-run the original check. Don't trust the script's own summary.**
- Leave alone: H.264 or HEVC 8-bit with AAC in MP4/MOV. Flag but don't touch audio-only files (voice notes saved as `.3gp`) and anything named like a TV or movie rip (`S01E01`, `720p`, `x264`). Those turn up in Takeouts.
- Keep the original name and extension where you can. On most servers a new file name means a new item, so favourites and albums are lost.

Script: `probe_videos.py`.

## Step 10: copy to the server in batches

- If you can, plug the drive **directly into the server** and copy locally rather than over Wi-Fi or SMB. That removes a whole class of network-mount failures.
- Plan batches of about 1,500 files (500 to 3,000) in date order. Never split a Live Photo pair across batches.
- Copy with `rsync -a --checksum --files-from=<batch>`. Plain `rsync -a` compares only size and time and will skip a corrected file that has the same size and time.
- Mark a batch done **only if rsync exited 0**. Our first tracker marked batches done regardless and lost partial failures.
- Before the next batch, wait until the server has finished indexing (see below).
- Copy as the user who owns the library, or `chown` afterwards. Files owned by root may be invisible to the photo app.

Scripts: `plan_batches.py` and `copy_batches.sh`.

**macOS to Linux file names:** macOS stores accented names in NFD form, and Linux expects NFC. A file list made on a Mac and given to rsync on the NAS silently skipped every file with an accent in its name. Normalize to NFC before writing any list that Linux will read.

---

## Verify before you call it done

- **Counts tie out exactly:** baseline = server + duplicates + RAW + junk + every other exclusion.
- **No duplicate hashes** among the files actually on disk. Check the manifest against the live file system; stale rows drift.
- **Checksum the server copy** against the source after transfer.
- **Spot-check dates:** 50 random files compared with the manifest, and expect 50 out of 50.
- **Look at it:** Live Photos play as Live Photos, videos have sound, and the `undated` folder holds only what you expect.
- Exclude thumbnail and recycle folders from every count. On Synology, `@eaDir` folders turned an expected 186,000 files into a count of 956,000.

---

## Server notes

### Synology Photos (what we used)

- Files under a user's `Photos` folder in their home share land in that user's **personal space**. Synology indexes by watching the file system. There is no import step.
- Thumbnails live in hidden `@eaDir` folders next to the files, together with `.fail` markers for files it could not process. About 12,000 HEIC items needed a fix: delete their `.fail` markers, then trigger a thumbnail reindex (`synowebapi --exec api=SYNO.Foto.Index method=reindex version=1 runner=<user> type=thumbnail`, as root), then verify. For stubborn files, `touch` the file. A full reindex of a big library can take days.
- **"Has it finished indexing?"** There is no official signal. We polled Synology Photos' PostgreSQL every 30 seconds until three things held: the `index_queue` table was empty, no unfinished rows were left in `background_task`, and the `face` count stopped changing for 4 polls in a row. Filter every query by `id_user` on a multi-user NAS. See [appendix](appendix-synology-photos-database.md).
- HEVC playback depends on the DSM version and media packages. Test with the pilot.
- Synology Photos has its own trash, separate from the DSM recycle bin. Check that a "deleted" file is really gone from the file system before you count.

### Other servers (general knowledge, not tested by us; check current docs)

- **Immich:** has an upload CLI and an "external library" mode that scans a mounted folder. The community tool `immich-go` reads Takeout sidecars directly and could replace Steps 3 to 7. Immich pairs Live Photos itself, transcodes video on the fly with ffmpeg (so Step 9 matters less), and has built-in duplicate detection.
- **PhotoPrism:** indexes a mounted "originals" folder, reads EXIF and sidecars, stacks Live Photos by name, and transcodes video itself.
- **Nextcloud (Photos / Memories):** after copying files in, run `occ files:scan`. Memories reads EXIF dates, so Step 6 matters a lot.

On every server, Steps 2 to 6 still pay off, because they fix the files themselves and don't depend on the server's features.
