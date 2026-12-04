CREATE TABLE IF NOT EXISTS oura_ext_document (
    collection TEXT NOT NULL, document_id TEXT NOT NULL, day TEXT,
    record_json TEXT NOT NULL, content_sha TEXT NOT NULL,
    seq INTEGER NOT NULL, account_id TEXT, origin TEXT, conflict_sha TEXT,
    PRIMARY KEY (collection, document_id)
);
CREATE INDEX IF NOT EXISTS oura_ext_document_day ON oura_ext_document (collection, day);
CREATE TABLE IF NOT EXISTS oura_ext_series (
    dedupe_key TEXT PRIMARY KEY, collection TEXT NOT NULL, ts_us INTEGER NOT NULL,
    value REAL NOT NULL, value_text TEXT, seq INTEGER NOT NULL, account_id TEXT,
    origin TEXT, conflict_sha TEXT, first_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oura_ext_series_time ON oura_ext_series (collection, ts_us);
CREATE TABLE IF NOT EXISTS oura_ext_conflict (
    kind TEXT NOT NULL, key TEXT NOT NULL, account_id TEXT NOT NULL,
    record_json TEXT NOT NULL, content_sha TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY (kind, key, account_id)
);
CREATE TABLE IF NOT EXISTS oura_ext_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
