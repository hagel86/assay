-- What a run's trials ran as their setup (assay.eval.setup), written when the run is planned: a
-- hash of each setup command with its time, by source, over the sources the run's tasks are from,
-- or "none" where no task of the run is from a source the config names a command for. NULL for a
-- run recorded before the column existed, whatever setup it ran under, and none is invented for
-- it. A resumed run keeps what it stored.
ALTER TABLE eval_runs ADD COLUMN setup_hash TEXT;
