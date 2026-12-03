-- One audit row per recorded sign-off verdict (E8). The verdict and its reasons are
-- kept even after the record itself has moved on, so a decision can be traced after
-- the fact. No statement text or blob content is stored here.
CREATE TABLE review_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    pruned_json TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE INDEX review_verdicts_by_task ON review_verdicts (task_id, id);
