ALTER TABLE items ADD COLUMN job_id TEXT;
ALTER TABLE items ADD COLUMN object_id TEXT;
ALTER TABLE items ADD COLUMN category TEXT DEFAULT 'cd';
ALTER TABLE items ADD COLUMN detection_confidence REAL;
ALTER TABLE items ADD COLUMN ocr_confidence REAL;
ALTER TABLE items ADD COLUMN identification_confidence REAL;
ALTER TABLE items ADD COLUMN identification_status TEXT DEFAULT 'identified';
ALTER TABLE items ADD COLUMN needs_review INTEGER DEFAULT 0;
ALTER TABLE items ADD COLUMN bounding_box TEXT;
ALTER TABLE items ADD COLUMN extracted_text TEXT;
ALTER TABLE items ADD COLUMN identification_evidence TEXT;
ALTER TABLE items ADD COLUMN crop_reference TEXT;
ALTER TABLE items ADD COLUMN barcode TEXT;
ALTER TABLE items ADD COLUMN attempts INTEGER DEFAULT 0;
ALTER TABLE items ADD COLUMN identification_error TEXT;
ALTER TABLE items ADD COLUMN created_at DOUBLE PRECISION;
ALTER TABLE items ADD COLUMN updated_at DOUBLE PRECISION;
CREATE UNIQUE INDEX items_object_id ON items(object_id);
CREATE INDEX items_job ON items(job_id);
CREATE TABLE jobs(
  id TEXT PRIMARY KEY, level TEXT NOT NULL, status TEXT NOT NULL, filename TEXT, sha256 TEXT,
  width INTEGER, height INTEGER, bytes INTEGER, mime TEXT, original_key TEXT, overview_key TEXT,
  meta TEXT, error TEXT, duration_ms INTEGER DEFAULT 0, lease_token TEXT, lease_until DOUBLE PRECISION DEFAULT 0,
  created_at DOUBLE PRECISION, updated_at DOUBLE PRECISION);
CREATE INDEX jobs_sha ON jobs(sha256);
CREATE TABLE api_calls(
  id {{SERIAL}}, job_id TEXT, object_id TEXT, kind TEXT, provider TEXT, model TEXT, image_dims TEXT,
  input_tokens INTEGER, output_tokens INTEGER, units INTEGER, cost_usd REAL, duration_ms INTEGER,
  ok INTEGER, error TEXT, created_at DOUBLE PRECISION);
CREATE TABLE item_images(image_key TEXT PRIMARY KEY, item_id INTEGER, created_at DOUBLE PRECISION);
