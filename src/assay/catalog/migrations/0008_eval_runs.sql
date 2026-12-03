CREATE TABLE eval_runs (
  run_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running','finished','interrupted','failed')),
  config_hash TEXT NOT NULL,
  config_blob TEXT NOT NULL,
  task_set_hash TEXT NOT NULL,
  prompt_hash TEXT NOT NULL,
  seed INTEGER NOT NULL,
  sandbox_backend TEXT NOT NULL CHECK (sandbox_backend IN ('docker','openshell')),
  budget_json TEXT NOT NULL,
  assay_version TEXT NOT NULL
);
CREATE TABLE eval_arms (
  run_id TEXT NOT NULL,
  arm_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  harness TEXT NOT NULL,
  harness_version TEXT NOT NULL,
  bundle_digest TEXT,
  credential TEXT,
  model TEXT NOT NULL,
  params_json TEXT NOT NULL,
  PRIMARY KEY (run_id, arm_id)
);
CREATE TABLE eval_trials (
  trial_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  arm_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  epoch INTEGER NOT NULL CHECK (epoch >= 0),
  status TEXT NOT NULL CHECK (status IN ('pending','running','done')),
  outcome TEXT,
  score INTEGER,
  error_code TEXT,
  started_at TEXT,
  finished_at TEXT,
  agent_wall_seconds REAL,
  agent_exit_code INTEGER,
  f2p_passed INTEGER,
  f2p_total INTEGER,
  p2p_passed INTEGER,
  p2p_total INTEGER,
  input_tokens INTEGER,
  output_tokens INTEGER,
  egress_denied INTEGER NOT NULL DEFAULT 0,
  patch_ref TEXT,
  agent_log_ref TEXT,
  grade_log_ref TEXT,
  flags_json TEXT NOT NULL DEFAULT '[]',
  UNIQUE (run_id, arm_id, task_id, epoch)
);
CREATE INDEX eval_trials_by_run ON eval_trials(run_id, arm_id, task_id);
