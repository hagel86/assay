CREATE TABLE eval_denials (
  trial_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  at TEXT NOT NULL,
  host TEXT NOT NULL,
  port INTEGER NOT NULL,
  reason TEXT NOT NULL,
  binary TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (trial_id, seq)
);
