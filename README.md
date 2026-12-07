# From Google Photos to your own server, with the right names on every face

A field guide for people who want to leave Google Photos for a self-hosted photo server **and** keep the "People" feature: every face tagged with the right person.

It is written from a real project: a family library of about 190,000 photos and videos moved from Google Takeout to a Synology NAS, then about 240,000 faces identified across two libraries and written back into Synology Photos. It describes what worked, the numbers we used, and the mistakes that cost us days. The steps are server-neutral where possible, with Synology Photos as the worked example and notes for Immich, PhotoPrism and Nextcloud.

**This is a guide with example code, not a finished product.** The scripts are small, readable starting points. Read them, adapt them, and run them on copies first.

## The three parts

| | Part | What you end up with |
|---|---|---|
| 1 | [From Google Takeout to a clean library on your server](docs/01-takeout-to-server.md) | Every photo on your server with the right date, GPS, Live Photo pairing, playable video and no duplicates |
| 2 | [Working out who is in each face](docs/02-face-identification.md) | A list of face → person decisions, each with a confidence tier, built from your server's own face detections, a roster of people and a review loop |
| 3 | [Writing the names into your photo server](docs/03-writing-faces-to-the-server.md) | The names showing in your server's People view, written safely and verified |
| | [Appendix: the Synology Photos database](docs/appendix-synology-photos-database.md) | Tables, links, foreign-key traps and internal functions for people and faces |

Read them in order. Part 2 depends on the dates from part 1, and part 3 depends on the decisions from part 2.

## The scripts

| Folder | For | Needs |
|---|---|---|
| [`scripts/takeout/`](scripts/takeout/) | Part 1: dedupe, sidecar matching, dates, Live Photos, metadata, folders, videos, batched copy | Python 3.10+, `exiftool`, `ffmpeg`; Pillow, pillow-heif and ImageHash for look-alike detection |
| [`scripts/faces/`](scripts/faces/) | Part 2: crop and embed faces, score, calibrate, review pages, ingest answers | Python 3.11+, numpy; InsightFace, onnxruntime, OpenCV and Pillow for embedding |
| [`scripts/synology/`](scripts/synology/) | Part 3 on Synology: export faces, back up, write faces in one checked transaction, re-key after file changes | SSH and admin access to the NAS |

Each folder has its own README with the order to run things.

## Principles that held up

- **Never delete, never overwrite.** Move things to holding folders with a log, so every step can be undone. Keep the original Takeout ZIPs until the end.
- **Keep a manifest.** One database of every file and every decision makes each step resumable and checkable.
- **Dry run first.** Every script that changes something does nothing until you pass `--apply`. The database write ends in `ROLLBACK` until you change it.
- **A wrong name is worse than no name.** Assign a face automatically only when the score is high **and** clearly ahead of the runner-up. Everything else goes to review.
- **Key on content, not ids.** Servers re-create face ids when files change. Store decisions by photo path + file name + face box.
- **Every check needs a known positive.** A check that finds "0 problems" may simply be unable to find any.
- **Look at the result.** Open the People view and a few photos, on the web and on the phone, and look again the next morning.

## Warnings

- The Synology part uses **undocumented internals** of Synology Photos (recorded on DSM 7.x / Photos 1.9). A Synology update can change them. Take a database backup and prove it restores before writing anything.
- Face recognition of family members, including children, is personal data. Keep embeddings, crops, rosters and review pages on your own machines. Don't commit them to a repository.
- No warranty. See [LICENSE](LICENSE).

## Credits

Written by the library's owner together with Claude (Anthropic's AI assistant), which did most of the scripting and analysis during the original project. Shared so a friend, and anyone else on the same path, can skip the mistakes.
