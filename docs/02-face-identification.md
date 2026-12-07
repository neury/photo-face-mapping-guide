# Part 2: Working out who is in each face

The goal: for every face the server has detected, decide which person it is, or that we don't know yet. Rule number one: **a wrong name is worse than no name.** A missing tag costs a little search convenience. A wrong tag, such as a child's photo filed under a sibling, is what people notice and stop trusting.

Our run, for scale: about 149,000 faces, 138 people, 15,549 faces reviewed by hand. Of all faces, 59% were assigned automatically, 18% were confirmed by sampling, and 21% were left for review. A second, smaller library (92,000 faces) went through the improved version described here.

Scripts for this part are in [`scripts/faces/`](../scripts/faces/). They don't depend on any particular server. They read a CSV of faces and write a CSV of decisions.

---

## The approach in one picture

```
server's detected faces ──► crop + align ──► 512-d embeddings
                                                     │
roster (people, birth years) ──┐                     ▼
labelled faces ("anchors") ────┴──────────►  score every face against every person
                                                     │
                                             tiers: auto / sample / review / no match
                                                     │
                          review pages ◄─────────────┘
                               │ answers become new anchors and "not this person" vetoes
                               └──► rescore ──► … repeat until the review pile is small
                                                     │
                                             auto list ──► Part 3 (write to server)
```

We tried a different route first: cluster all faces (FAISS nearest neighbours, a mutual-kNN graph, Leiden communities), then name the clusters. It worked, but reviewing "who is this cluster?" was slow, and clusters mixed look-alikes. **Scoring each face against a roster of known people** gave a much better review loop. Skip clustering unless you have no idea who is in your library.

---

## Step 1: use the server's face detections

Your server has already found the faces. Export them: one row per face with the photo's path, the face box, the five facial landmarks if available, the current person name if any, and the photo date. For Synology, see `scripts/synology/export_faces.sql`.

We checked 30 crops spread over rotated photos, old and new years, and group shots. All were correct, so we used the server's boxes as the single source of faces.

**Coordinates are the usual trap.** Synology stores boxes as fractions (0 to 1) of the **upright** image, after applying the EXIF orientation. Its stored "resolution" field is the raw, un-rotated size, which is a different frame. Always rotate the image by its EXIF orientation first, then measure. One of our review tools read the box corners the wrong way round and drew every box in the wrong place. Test the property ("the box lands on the face, also for rotated photos"), not the format ("four numbers between 0 and 1").

**Later, check what the server missed or got wrong.** Run your own detector (SCRFD, which ships with InsightFace) over a sample of whole photos and match its boxes to the server's by overlap (IoU ≥ 0.3).
- A match rate near 99% (ours was 99.2 to 99.4%) proves your coordinate maths is right. Near zero means a rotation or frame bug.
- Server boxes your detector can't find, even in a generously padded crop, are usually not faces: fabric prints, toys, a thumbs-up. Exclude them.
- Detector boxes with no server box are faces the server missed. Creating those in the server is possible but harder (see part 3).

## Step 2: crop, align, embed

- Model: InsightFace's `buffalo_l` pack, recognition model `w600k_r50` (ArcFace ResNet-50). It produces 512 numbers per face.
- Don't re-detect. Warp the upright photo so the five landmarks land on the standard ArcFace 112×112 template (a similarity transform), then run only the recognition model (`get_feat`).
- **Normalize the vectors yourself.** `get_feat()` returns un-normalized vectors (length about 8.6). Store L2-normalized vectors, so cosine similarity is a plain dot product everywhere after that.
- Store them in SQLite (face id, model name, 512 float32 values). Keep face ids as **text** everywhere. Mixing INTEGER and TEXT ids made one of our joins return zero rows without any error.
- NumPy types (`int64`, `float32`) bind to SQLite as raw blobs without error. Cast to `int()`/`float()` before inserting.
- To check reproducibility, re-embed 200 random faces later. They should match the stored vectors at cosine ≥ 0.999.
- Some server crops contain two people side by side. If you fall back to detecting inside a crop, take the face **nearest the centre**, not the biggest one. That one fix cleared almost all of a batch of disputed faces for us.

Script: `crop_and_embed.py`.

## Step 3: a roster and the first labelled faces

**The roster** is a small table with one row per person: an id, a display name, a **birth year** (approximate is fine), and a `protected` flag. Use `protected` for people who must never be confused, typically young siblings. About 100 of our 138 people had no birth date. That's fine; they just skip the age logic.

The birth year is the biggest cheap win: **a photo taken before someone was born can't be them.** It also lets the matcher compare a toddler photo with that person's toddler photos rather than their adult photos.

**Anchors** are faces you know are right. Start with:
- the names already in your server (faces you or the server's own clustering already named, after a quick look),
- Google's face tags from the Takeout sidecars (part 1),
- a few hundred faces you label by hand.

We started with 398 anchors and ended with about 11,900. Almost all the growth came from review answers (Step 6).

**Collapse near-duplicates.** A burst of 20 near-identical frames adds nothing. When picking anchors or review cards, drop any face with cosine ≥ 0.97 to one already kept.

Watch out for people with very few anchors. We made it a rule that anyone with 7 or fewer distinct anchors is never assigned automatically.

## Step 4: score every face

For each face and each candidate person:

1. **Rule out by date.** If the photo was taken before the person's birth year (or they would be over 100), drop that person.
2. **Pick age-matched anchors.** Use only that person's anchors taken within ±2 years of the age they would be in this photo. If there are none, use the anchor nearest in age.
3. **Score** = mean of the top 3 cosine similarities to those anchors. We started with the single best match (k = 1). Validation showed k = 1 only reached zero errors at a very high threshold (0.90), and k = 3 beat both k = 1 and k = 5.
4. **Rank** the people. Keep the best, second and third, and the **gap** between the best and the second.
5. **Remove vetoed people.** If a reviewer said "not this person" for this face, that person is out.

Then give every face a **tier**:

| tier | rule (our starting values; recalibrate for your data) |
|---|---|
| `auto_accept` | best score ≥ 0.68 **and** gap ≥ 0.10 |
| `sample_review` | best score ≥ 0.41 |
| `full_review` | best score ≥ 0.13 |
| `no_match` | below that |
| `no_date` | the photo has no trustworthy date, so the age rules can't run |

**Ceilings can only lower a tier, never raise it.** Compute the normal tier, compute any ceiling, and keep the **stricter** of the two:
- If the best two candidates are both `protected`, never auto-accept.
- If exactly one of them is protected, require a bigger gap (0.15).
- For specific look-alike pairs (siblings, a parent and child at the same age), require a bigger gap or never auto-accept. Only add such a rule when you have evidence: at least 8 confirmed-correct cases, and every wrong case below the gap you choose.
- **Same-photo rule:** two faces in one photo are two different people. If two faces in a photo both come out as the same person, only a clear winner (gap ≥ 0.10 over the other) keeps it. The rest go to review.

Make your rule for dates explicit. One bulk-import day in our data carried 11,321 faces. Treated as a real date, it caused wrong "born after this photo" eliminations. We treated any day with 3,000 or more faces, the Unix epoch, and January 1 of round years as **unknown**.

One limit to know about: the matcher compares a face only with the candidate's own anchors. It never asks whether this face looks 5 or 50, so a father and son can still collide. We tried an apparent-age model only as an extra warning flag, never as a hard rule.

Script: `score_faces.py`, with all thresholds in `config.example.toml`.

## Step 5: calibrate the thresholds on your own data

Our numbers are a starting point, not a law. Calibrate with leave-one-out:
- Treat each anchor as a query, score it against all other anchors with the same scoring code, and split the results into "same person" and "different person".
- Proposed `auto_accept` = median of same-person scores. `full_review` = 90th percentile of different-person scores. `sample_review` = midway between them. Minimum gap = different-person 90th minus 50th percentile.
- Print the distributions and adjust by hand.

**The anchor-leak trap.** Our first validation looked perfect, because the anchors had been cut from the very faces being tested. Each face matched itself. When validating, drop gallery faces with cosine ≥ 0.985 to the query, and hold out the same photo. 9,490 of our 10,145 test faces had such a near-copy.

**A bigger reference set is not always safer.** Adding 78,000 machine-labelled faces as references imported their mistakes. Machine-labelled faces may veto, but should not confirm.

In the second round we moved to **per-person** lines: for each person with at least 30 reviewed faces, the auto line is the lowest score where at most 1% of faces above it were wrong. It can only be raised, never lowered below the global line. One adult's line had to move up a lot, because about a quarter of their top-1 guesses at the global line were wrong.

Script: `calibrate.py`.

## Step 6: review, and let every answer improve the next round

**The review page** is one self-contained HTML file, with no server needed:
- One card at a time: the face crop with its box, the full photo on request, and the machine's best and second-best guesses.
- Keys: `1` = best guess is right, `2` = second guess is right, `3` = neither, `4` = not sure, `5` = skip. The page moves on by itself. Arrow keys go back.
- Answers are saved in the browser and exported as a CSV.

Ordering matters for the reviewer's sanity and accuracy:
- Group cards by the guessed person: all of person A, then all of person B. Never alternate person by person.
- Within a group, hardest first (smallest gap). Collapse near-duplicates. Never show a face that has already been answered.
- About 1 in 10 cards is a hidden **control**: a face known to be right, or known to be wrong. If the reviewer gets a control wrong (they were tired, or the page is buggy), pause the batch.

**Ingest answers carefully.** The script that reads answers is **fail-closed**. It checks every face id, column and answer value against the batch the page was built from, and refuses with zero writes on any surprise. Then:
- every confirmed face becomes a new anchor, which helps that person everywhere;
- every "neither" becomes a veto for that person on that face;
- running it twice adds nothing.

Then rescore and build the next batch. Batch types that paid off:
- **Harvest batches:** about 250 faces per person from the `sample_review` tier. Most are right, and each one confirmed is a new anchor.
- **Pair batches:** the hardest cards between two look-alikes, to set that pair's gap rule.
- **Audit batches** of random auto-accepted faces, to measure the error rate you're actually getting.

For a non-technical reviewer, such as a family member, we designed a simpler grid page: up to 12 faces with the question "is this all the same person?", where they tap the ones that aren't. It showed no scores and took 10 to 15 minutes per batch.

Scripts: `make_review_page.py`, `ingest_answers.py`.

## Step 7: decide when you are done

You can't review 100,000 faces one by one. Accept groups by **sampling**:
- Take a random sample from a group, for example one person's `sample_review` faces.
- If the sample has **0 errors in n cards**, the 95% upper bound on the group's error rate is about **3 / n** (the "rule of three"). 150 clean cards give about 2%, and 300 give about 1%.
- Accept the group only if the sample is clean and the bound is under the error rate you're willing to live with (we used 2%).
- One error in the sample means you don't accept the group. Find the cause, such as a look-alike or a bad anchor, first.

Our results with this approach:
- Harvest batches were about 99% correct.
- Audits of 1,600 auto-accepted faces found zero errors.
- The final account-level rule (k = 3, score ≥ 0.60, gap ≥ 0.15, validated without the anchor leak) auto-accepted 7,868 known faces with zero wrong.

Keep a **priority list** of the people who matter most, such as close family. Spend review time where a wrong or missing name would actually hurt.

---

## Lessons that cost us the most time

- **One wrong anchor poisons a person.** A single mislabelled anchor made two clearly different people look confusable. When something suddenly gets worse, look at recent anchors first.
- **"It ran" isn't "it worked".** One script reported that it had added 6,099 anchors but never included the newest batch, and another round's script was never run at all. Before each round, check the live data for what you expect to be there.
- **Every check needs a known positive.** A check that reports "0 problems in 15,417" may simply be unable to find any. Make sure each check can find something you know exists.
- **Key everything on content, not ids.** If files are replaced (date fixes, deduplication), the server re-detects faces and gives them new ids. Store decisions with photo path + file name + box, so you can re-match them (see part 3).
- **Fix dates before scoring.** Wrong dates drive wrong age eliminations.
- **Measure the detector's recall early,** with your own detector on 1,000 photos. That way "missed faces" is a known number, not a late surprise.

## If we did it again

Keep: server boxes, a roster with birth years, age-matched top-3 scoring, score + gap tiers with ceilings that only lower, harvesting every review answer, hidden controls, sampling with a stated upper bound, and content keys.

Simplify: skip clustering. Plain NumPy dot products over a few hundred thousand 512-d vectors are fast enough. Start with two thresholds, one gap and a protected flag, and add pair rules only when the evidence demands it. Use one configurable review page, not one hand-built page per round. Drop checks that never catch anything. Keep the ones tied to a real loss.
