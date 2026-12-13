# Media Lister (formerly CD Lister)

Photo of up to ~50 CDs, DVDs, Blu-rays, records, games or books -> one inventory record per physical object ->
review -> publish CDs to eBay.

## Old vs new

| | Old | New |
|---|---|---|
| Photo | shrunk to 1568px, original discarded | original stored untouched; per-object crops from full resolution |
| Calls | 1 per photo | detection tiles (5; high: 14) + 1 per object (economy: 1 per 6) + retries/escalation |
| Missing artist/title | silently dropped | kept as needs_review / unidentified |
| Bad or truncated reply | whole photo failed | salvaged per object; failed objects retried alone |
| Categories | CD | cd, dvd, bluray, vinyl, game, book, unknown |
| Access | open to anyone | APP_PASSWORD (mandatory on Vercel) |
| Measured accuracy/latency/cost | none | none yet; see `eval/README.md` |

The new pipeline makes many more calls than the old one, so expect a **higher** cost per photo, most for
Standard/High on full photos. Whether the accuracy gain justifies it must be measured (`GET /api/stats`, eval).

## Architecture
upload (3 MB parts) -> job -> `step` calls from the page: detect (tiles + conservative box merge) -> records
saved -> crops -> OCR/barcode -> vision model -> MusicBrainz/Open Library -> evidence score -> record saved.
Code: `app/pipeline/` (imaging, detect, ocr, barcode, identify, validate, scoring, jobs, llm), `app/db.py`,
`app/storage.py`, `app/config.py`.

Levels: Economy (batched, smaller crops, no database checks), Standard (tight + context crop, database checks),
High (3x3 detection, larger crops, second pass only for items not confidently identified).

## Scores (provisional, not probabilities)
0.40 title returned; +0.20 printed text or +0.10 artwork; +0.05 model certain / -0.15 unsure; up to +0.20 OCR
agreement; +0.15 database title match or +0.30 barcode match (-0.20 barcode conflict); +/-0.05 category;
-0.10/-0.20 partial/poor visibility; -0.05 ambiguity; second pass +0.15 (different model) or +0.05 (same),
-0.20 and forced review if it disagrees. Identified >= 0.65; high >= 0.80; medium >= 0.55.

## Deploy to Vercel
1. Use a Pro plan for commercial use. Import the repo (FastAPI is detected from `app/main.py`).
2. Storage tab: add a Postgres database (e.g. Neon) and a **private** Blob store, and connect both.
3. Set `APP_PASSWORD`, `OPENROUTER_API_KEY`, the `EBAY_*` values (see `env.example`).
4. Deploy. Migrations run on the first request. Log in with any username and the password.
5. Existing data, from your machine (before adding anything in the new app):
   `DATABASE_URL=... BLOB_READ_WRITE_TOKEN=... python -m scripts.import_sqlite data/cds.db`
6. `logo.png` in a data folder does not work on Vercel; set `LOGO_URL`.

OCR on Vercel: `none` or `google`. Tesseract needs a system binary (Docker: `apt-get install tesseract-ocr`).

## Docker / local
`docker compose up -d --build` as before (SQLite + files in `./data`). **Back up `./data` first**: the schema
is upgraded on start. Tests: `pip install -r requirements-dev.txt && pytest`
(`TEST_DATABASE_URL` runs them on a disposable Postgres database, which is wiped).

## Database migrations (`app/migrations`, plus steps in `app/db.py`)
001 is the old schema. 002 adds columns to `items` (nothing removed; `artist` is exposed as `creator`),
and tables `jobs`, `api_calls`, `item_images`. It restores items the old app dropped (from the saved AI replies)
and registers old listing photos.

## Behaviour changes
- Only **identified CDs** can be published; others report why. Correcting or confirming an item counts.
- `/api/upload` still works (`added` is now the object count) but large photos should use the page.
- Model output never overwrites a correction you made.

## Detection: why not YOLO
Ultralytics is AGPL-3.0 (a closed SaaS needs their Enterprise licence) and pretrained COCO weights have a
`book` class but none for CDs or DVDs. Default detection uses the vision model. If benchmarks show poor recall,
try another `DETECTOR_MODEL`, or train a detector (permissive licence) and host it behind
`DETECTOR_PROVIDER=http` (contract in `app/pipeline/detect.py`).

## Known limitations
- Never run against a real model, real photos, real eBay, Vercel or Blob. Models and Blob were faked in tests.
- Vision-model boxes can be loose: stacks and spines may be missed, and loose boxes can create extra records.
  Extra records are preferred to lost ones; delete them in review.
- Processing advances only while the page is open; reopen it and press Resume.
- Without OCR or a database match, artwork-only identifications always go to review.
- DVD/Blu-ray/game titles have no database check (TMDB, IGDB, Discogs need keys; add in `validate.py`).
- Single shared login, inventory and eBay account: **not multi-tenant**.
- HEIC is rejected (browsers on phones usually convert to JPEG).
- Unfinished upload parts are not cleaned up automatically.
- A worst-case run of slow, retried calls can exceed 300 s; the step is then repeated (and billed again).

## Next steps
1. Label 30+ photos and run the eval. 2. Compare detector/identification models, including newer Claude Haiku.
3. Calibrate scores. 4. Per-user accounts before selling as SaaS. 5. Per-category eBay listing support.
