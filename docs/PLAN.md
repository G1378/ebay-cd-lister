# Implementation plan

## Existing architecture (as inspected)
- FastAPI (`app/main.py`), one static page, SQLite (`items`, `photos`), eBay publish (`app/ebay.py`).
- Upload: EXIF transpose, shrink to 1568px q80 (original discarded), one OpenRouter call (max_tokens 4000),
  parse first `[` to last `]`, insert rows. No tests, no auth.

## Problems found (fixed first)
1. Items lacking artist OR title were silently dropped, but counted as "added".
2. A truncated/malformed reply failed the whole photo.
3. Original photo discarded; ~50 items shared one 1568px image.
4. No authentication on publish/delete/AI routes.
5. SQLite and local image files cannot persist on Vercel.

## Order of work
storage + DB migrations -> universal items -> imaging -> OCR/barcode -> detection -> crop identification
-> scoring -> levels -> validation -> costs -> evaluation -> tests.

## Decisions
- Existing `items` table is extended, never rebuilt. `artist` column is exposed as `creator`.
- No Ultralytics dependency: AGPL-3.0 (closed SaaS needs Enterprise licence) and COCO has no CD/DVD classes.
  Detector interface: `vlm` (tiled OpenRouter vision) or `http` (your own detector service).
- Vercel: Postgres + private Blob; client-driven resumable job steps instead of background workers.
- Local/Docker keeps SQLite + files.
- Only confirmed/identified CDs can be published (the eBay code is CD-specific).
