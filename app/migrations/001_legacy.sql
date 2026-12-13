CREATE TABLE IF NOT EXISTS photos(hash TEXT PRIMARY KEY, result TEXT);
CREATE TABLE IF NOT EXISTS items(
  id {{SERIAL}}, sku TEXT, artist TEXT, title TEXT, year TEXT, label TEXT,
  catno TEXT, genre TEXT, notes TEXT, price REAL DEFAULT 3.99, condition TEXT DEFAULT 'USED_VERY_GOOD',
  confidence REAL, status TEXT DEFAULT 'draft', offer_id TEXT, listing_id TEXT, error TEXT);
