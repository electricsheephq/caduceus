-- Allergies, intolerances and past operations, from records or added by the user; additive for existing vaults.
CREATE TABLE IF NOT EXISTS health_history (
    id INTEGER PRIMARY KEY,
    subject_id INTEGER NOT NULL DEFAULT 1 REFERENCES subject(id),
    kind TEXT NOT NULL CHECK (kind IN ('allergy', 'procedure')),
    code_system TEXT,
    code TEXT,
    name TEXT NOT NULL,
    occurred TEXT,                             -- onset or operation date, as precise as given: 2019, 2019-05, 2019-05-03
    recorded TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',   -- the other displayed fields (health/history.py)
    category TEXT NOT NULL DEFAULT 'records',
    source TEXT NOT NULL,
    source_id INTEGER REFERENCES source_artifact(id),
    dedupe_key TEXT NOT NULL UNIQUE,
    raw_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS health_history_kind ON health_history(kind, occurred);
