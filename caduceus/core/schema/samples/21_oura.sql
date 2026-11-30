CREATE TABLE IF NOT EXISTS oura_document (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL,
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    day TEXT,
    record_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'wellness',
    UNIQUE (collection, document_id)
);
CREATE INDEX IF NOT EXISTS oura_document_day ON oura_document (collection, day);
