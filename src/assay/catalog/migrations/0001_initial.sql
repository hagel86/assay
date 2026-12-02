CREATE TABLE records (
    task_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    admission_status TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE INDEX records_source_id_idx ON records (source_id);
CREATE INDEX records_content_hash_idx ON records (content_hash);

CREATE TABLE watermarks (
    source_id TEXT PRIMARY KEY,
    watermark_json TEXT NOT NULL
);

CREATE TABLE lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
