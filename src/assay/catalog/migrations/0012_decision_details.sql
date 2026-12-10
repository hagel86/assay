-- Why a pull was refused, in one line, and the test runs made before it was (COLLECTOR 5.5).
-- logs holds a JSON list with one object a run: its state, its number, its exit code, and
-- the blob holding what it printed with its size and how much of it was cut. A decision
-- written before this migration has no detail and no runs.
ALTER TABLE decisions ADD COLUMN detail TEXT NOT NULL DEFAULT '';
ALTER TABLE decisions ADD COLUMN logs TEXT NOT NULL DEFAULT '[]';
