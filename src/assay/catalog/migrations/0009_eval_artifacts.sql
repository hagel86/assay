CREATE TABLE eval_artifacts (
  trial_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('transcript','agent_stdout','agent_stderr')),
  blob_ref TEXT NOT NULL,
  redacted INTEGER NOT NULL DEFAULT 1,
  truncated INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (trial_id, kind)
);
