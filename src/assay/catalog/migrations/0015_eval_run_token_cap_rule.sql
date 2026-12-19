-- The rule a run's per-trial token cap is counted by, by name, written when the run is planned:
-- "cache_read_tenth" where a token read from the provider's cache counts as a tenth of one. A
-- resumed run keeps what it stored. NULL for a run recorded before the column existed, and no
-- rule is invented for it.
ALTER TABLE eval_runs ADD COLUMN token_cap_rule TEXT;
