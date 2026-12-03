-- One audit row per retirement (E9). Retire is not delete: the record and its blobs
-- stay, and this row keeps who retired the task, why, and when — even after the
-- record itself has moved on. No statement text or blob content is stored here.
CREATE TABLE retirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    retired_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    retired_at TEXT NOT NULL
);
CREATE INDEX retirements_by_task ON retirements (task_id, id);
