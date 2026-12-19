-- What a trial kept of its setup command (assay.eval.setup): how long the command took, and as
-- a JSON list the outermost paths it changed in the trial's tree, which were left out of the
-- patch. The time is NULL where the command could not run, and the list empty where it changed
-- nothing or ended before what it changed was known. One row for each trial whose task's source
-- names a setup command, written with the trial's result in place of any kept before. No row for
-- a trial whose source names none, nor for one recorded before the table existed: of such a
-- trial nothing is said of any setup.
CREATE TABLE eval_trial_setup (
  trial_id TEXT PRIMARY KEY,
  seconds REAL,
  held_json TEXT NOT NULL
);
