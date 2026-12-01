CREATE TABLE IF NOT EXISTS oura_observation (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    offset_min INTEGER NOT NULL,
    PRIMARY KEY (collection, document_id)
);
