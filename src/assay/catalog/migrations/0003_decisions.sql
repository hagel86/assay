-- Why a pull produced no task record (COLLECTOR section 8). A task id is a record
-- or a decision, never both, so the store refuses a decision for an id with a record.
CREATE TABLE decisions (
    task_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('skipped', 'rejected', 'duplicate')),
    code TEXT NOT NULL,
    stage TEXT NOT NULL,
    duplicate_of TEXT,
    collector_version TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE INDEX decisions_source_id_idx ON decisions (source_id);
