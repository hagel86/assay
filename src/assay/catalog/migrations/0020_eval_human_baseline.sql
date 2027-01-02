-- A human baseline is a run of the store with one arm (SPEC 5: a human baseline runs as just
-- another harness against the same tasks and scorer), and the run's sandbox_backend carries a
-- CHECK from 0008 that names two values. SQLite cannot alter a CHECK in place, so eval_runs is
-- rebuilt in the manner SQLite documents: the new table with every column 0008 to 0020 made,
-- the rows copied, the old one dropped, the new one renamed. No index, trigger or foreign key
-- names eval_runs (checked on 19 Dec 2026), so the rebuild takes nothing else with it.
-- baseline_json holds what a baseline is: its label, who recorded it, when, and the counts --
-- NULL for a run an agent made, and nothing invented for it.
CREATE TABLE eval_runs_new (
  run_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running','finished','interrupted','failed')),
  config_hash TEXT NOT NULL,
  config_blob TEXT NOT NULL,
  task_set_hash TEXT NOT NULL,
  prompt_hash TEXT NOT NULL,
  seed INTEGER NOT NULL,
  sandbox_backend TEXT NOT NULL CHECK (sandbox_backend IN ('docker','openshell','human')),
  budget_json TEXT NOT NULL,
  assay_version TEXT NOT NULL,
  config_hash_no_budget TEXT,
  token_cap_rule TEXT,
  setup_hash TEXT,
  superseded_at TEXT,
  superseded_by TEXT,
  supersede_reason TEXT,
  baseline_json TEXT
);
INSERT INTO eval_runs_new (run_id, created_at, finished_at, status, config_hash, config_blob,
  task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, assay_version,
  config_hash_no_budget, token_cap_rule, setup_hash, superseded_at, superseded_by,
  supersede_reason)
  SELECT run_id, created_at, finished_at, status, config_hash, config_blob, task_set_hash,
  prompt_hash, seed, sandbox_backend, budget_json, assay_version, config_hash_no_budget,
  token_cap_rule, setup_hash, superseded_at, superseded_by, supersede_reason FROM eval_runs;
DROP TABLE eval_runs;
ALTER TABLE eval_runs_new RENAME TO eval_runs;
