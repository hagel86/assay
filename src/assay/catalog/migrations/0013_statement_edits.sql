-- One audit row per edit of a statement (section 12). The text is a blob each time, and the
-- blobs stay: the row keeps who rewrote the statement, why, when, and the refs of the text
-- before and after, so both can be read again. No statement text is stored here.
CREATE TABLE statement_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    old_ref TEXT NOT NULL,
    new_ref TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE INDEX statement_edits_by_task ON statement_edits (task_id, id);
