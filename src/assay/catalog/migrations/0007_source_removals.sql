CREATE TABLE source_removals (
    source_id TEXT PRIMARY KEY,
    policy TEXT NOT NULL,
    removed_by TEXT NOT NULL,
    removed_at TEXT NOT NULL
);
