-- The ref of the statement each trial's task held when the trial was planned (section 12). A
-- task's content hash covers its base commit and its patches alone, so this is what ties a
-- run's measurement to the text its agents were given. NULL for a task that is no record, and
-- for a trial recorded before the column existed.
ALTER TABLE eval_trials ADD COLUMN statement_ref TEXT;
