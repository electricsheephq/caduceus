CREATE TABLE IF NOT EXISTS oura_cursor (
    collection TEXT PRIMARY KEY,
    next_day TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oura_heart_rate_range (
    day TEXT PRIMARY KEY,
    minimum REAL NOT NULL,
    maximum REAL NOT NULL
);
-- Sample migration markers commit with the samples they describe.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
