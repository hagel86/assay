-- That a run was set aside, written when it is marked: the instant of the mark, the run that
-- replaces it (NULL where none is named) and the reason it was given, stored stripped. Marking
-- a run again replaces the mark, and the run's status and its finished_at are not touched: a
-- finished run stays finished, and the mark says it is not to be read. NULL for a run recorded
-- before the columns existed, and nothing is invented for it.
ALTER TABLE eval_runs ADD COLUMN superseded_at TEXT;
ALTER TABLE eval_runs ADD COLUMN superseded_by TEXT;
ALTER TABLE eval_runs ADD COLUMN supersede_reason TEXT;
