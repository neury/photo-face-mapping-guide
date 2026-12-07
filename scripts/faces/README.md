# scripts/faces -- identify who is in each face (server-neutral)

Example scripts, not a product. They read CSV files and an embeddings SQLite file and never
touch your photo server. All thresholds live in `config.example.toml` and are **starting
points that must be recalibrated on your own library**.

## Setup

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt          # only crop_and_embed.py needs insightface etc.
    cp config.example.toml config.toml

Python 3.11+ (uses `tomllib`). `score_faces.py`, `calibrate.py`, `make_review_page.py` and
`ingest_answers.py` need only numpy.

## The loop

1. **Export** the faces from your server (for Synology: `../synology/export_faces.sql`) to `faces.csv`.
2. **Embed**: `python3 crop_and_embed.py --faces faces.csv --photo-root /mnt/photos --db emb.sqlite --crops crops/`
   (resumable; run it again after a crash).
3. **Seed labels** from names already in the server: every face with a `person_label` you trust becomes a row
   `face_id,person_id,source=server` in `labels.csv`. Map names to `person_id` through the roster.
4. **Calibrate**: `python3 calibrate.py --faces faces.csv --db emb.sqlite --labels labels.csv --roster roster.csv --config config.toml`
   prints within/across percentiles and a `[thresholds]` block. Edit `config.toml` by hand.
5. **Score**: `python3 score_faces.py --faces faces.csv --db emb.sqlite --labels labels.csv --roster roster.csv --config config.toml --out decisions.csv`
   (optional `--negatives negatives.csv`, `--pair-gaps pair_gaps.csv`).
6. **Review**: `python3 make_review_page.py --decisions decisions.csv --crops crops/ --db emb.sqlite --config config.toml --labels labels.csv --control-fraction 0.1 --out batch1.html --manifest batch1.json`
   Open the HTML in a browser, answer with keys 1-5, press Export, keep `answers_<batch>.csv`.
7. **Ingest**: `python3 ingest_answers.py --answers answers_<batch>.csv --manifest batch1.json --labels labels.csv --negatives negatives.csv`
   (`--dry-run` first). It refuses the whole file on any problem and writes nothing.
8. **Rescore** (step 5) and repeat 6-8 until the review tiers are small enough.
9. Take the rows with `tier == auto_accept` from `decisions.csv`, **draw a random sample and check it by eye**
   (hidden controls and a 0-wrong sample are your evidence), then convert to the server's write input
   (for Synology: `../synology/write_faces_template.sql`).

## File formats

| file | columns |
|---|---|
| faces.csv | `face_id, photo_path, x1,y1,x2,y2` (fractions of the EXIF-upright frame), optional `lm1x,lm1y ... lm5x,lm5y` (eyes, nose, mouth corners), optional `person_label`, `photo_date` (YYYY-MM-DD or YYYY). Extra columns are ignored. |
| roster.csv | `person_id, display_name, birth_year, protected` (see below) |
| labels.csv | `face_id, person_id, source` -- the anchors (reference faces) |
| negatives.csv | `face_id, person_id, source` -- "this face is NOT that person"; removes the candidate |
| pair_gaps.csv | `person_a, person_b, min_gap` -- min_gap is a number or the word `never` |
| decisions.csv | `face_id, photo_path, photo_date, top{1,2,3}_{id,name,score}, gap, tier, reason, baseline_tier` |
| answers.csv | `batch_id, card_id, face_id, top1_id, top2_id, answer, answered_at` |
| embeddings.sqlite | table `embeddings(face_id TEXT PK, model, dim, vec BLOB float32 L2-normalised)` |

### The roster (`roster.example.csv`)

One row per person you want to identify. `birth_year` is optional; with it, people are eliminated from
photos taken before they were born (or when they would be over 100) and only age-matched anchors
(+-2 years) are used -- the cheapest big precision gain. Leave it empty if unknown (no age logic for that
person). `protected` = 1 marks look-alikes you must never confuse (young siblings): two protected people
as top-1/top-2 can never be auto-accepted, and one protected person needs a larger gap (0.15). The
example rows (`person_a` ...) are fake.

## Tiers

`auto_accept` (score and gap high), `sample_review` (spot-check a sample), `full_review` (review all),
`no_match`, `no_date` (date unknown or a placeholder such as Jan 1 / the epoch / a bulk-import day, when
`dates.unknown_policy = "no_date"`). Ceilings (protected pairs, pair gaps, the same-photo rule) can only
demote. When two rules disagree the stricter tier wins.

## Notes and traps

* Box and landmark fractions refer to the frame **after** applying EXIF rotation; `crop_and_embed.py`
  rotates first and measures from the rotated image.
* The leave-one-out calibration drops near-identical gallery faces (cosine >= 0.985) and same-photo faces;
  without that, validation looks perfect and thresholds come out far too loose.
* Only add pair rules when you have >= 8 confirmed-correct examples and every wrong one sits below the gap.
* Do not use machine-labelled faces as anchors: label noise grows. Only reviewed or server-named faces.
* Scoring is brute force (numpy); fine to a few hundred thousand faces and a few hundred people.
