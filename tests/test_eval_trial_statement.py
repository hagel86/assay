"""What an eval run keeps of the statement each trial ran against (COLLECTOR section 12).

A run is reproducible only from what it recorded, and a task's content hash covers its base
commit and its two patches, never its statement. So a trial row keeps the ref of the statement
its task held when the trial was planned, and the blob it names stays: a statement changed
afterwards cannot change what the run measured.

The catalog is the one ``test_edit_statement`` builds; the run and its arm are the eval store's
own test seed. Nothing runs: no agent, no container.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

from test_catalog_store import make_record
from test_edit_statement import CLEAN, TASK_ID, open_catalog, stored
from test_eval_store import _HASH, _seed_run

from assay.catalog import migrations
from assay.catalog.store import FileCatalog
from assay.eval.store import EvalStore

OTHER = "github:acme/payments-core:2"
STRANGER = "github:acme/payments-core:9"


def kept(store: EvalStore, run_id: str) -> list[tuple[str, int, str | None]]:
    """Each trial of the run as ``(task id, epoch, statement ref)``, in the store's order."""
    return [(one.task_id, one.epoch, one.statement_ref) for one in store.trials(run_id)]


def test_a_trial_keeps_the_ref_of_the_statement_its_task_held_when_it_was_planned(
    tmp_path: Path,
) -> None:
    with open_catalog(tmp_path) as catalog:
        first = stored(catalog).problem_statement_ref
        store = EvalStore(catalog)
        _seed_run(store)

        (trial,) = store.plan_trials("run-1", [("arm-a", TASK_ID, 0)])

        assert trial.statement_ref == first
        assert kept(store, "run-1") == [(TASK_ID, 0, first)]


def test_planning_again_keeps_the_ref_a_trial_was_first_planned_with(tmp_path: Path) -> None:
    with open_catalog(tmp_path) as catalog:
        first = stored(catalog).problem_statement_ref
        store = EvalStore(catalog)
        _seed_run(store)
        store.plan_trials("run-1", [("arm-a", TASK_ID, 0)])

        # The task's statement is another one now; the trial planned before keeps the first.
        catalog.upsert_record(
            replace(stored(catalog), problem_statement_ref=catalog.put_blob(CLEAN.encode("utf-8")))
        )
        second = stored(catalog).problem_statement_ref

        again = store.plan_trials("run-1", [("arm-a", TASK_ID, 0), ("arm-a", TASK_ID, 1)])

        assert [(one.epoch, one.statement_ref) for one in again] == [(0, first), (1, second)]
        assert kept(store, "run-1") == [(TASK_ID, 0, first), (TASK_ID, 1, second)]


def test_each_task_s_trial_keeps_its_own_statement_s_ref(tmp_path: Path) -> None:
    with open_catalog(tmp_path) as catalog:
        first = stored(catalog).problem_statement_ref
        other = make_record(
            OTHER, "payments-core", problem_statement_ref=catalog.put_blob(b"another statement")
        )
        catalog.upsert_record(other)
        store = EvalStore(catalog)
        _seed_run(store)

        store.plan_trials(
            "run-1", [("arm-a", TASK_ID, 0), ("arm-a", OTHER, 0), ("arm-a", TASK_ID, 1)]
        )

        assert kept(store, "run-1") == [
            (TASK_ID, 0, first),
            (OTHER, 0, other.problem_statement_ref),
            (TASK_ID, 1, first),
        ]


def test_a_trial_of_a_task_that_is_no_record_keeps_no_ref(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.record_decision(
            STRANGER,
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version="1.0.0",
            config_hash=_HASH,
        )
        store = EvalStore(catalog)
        _seed_run(store)

        store.plan_trials("run-1", [("arm-a", STRANGER, 0), ("arm-a", "t1", 0)])

        assert kept(store, "run-1") == [(STRANGER, 0, None), ("t1", 0, None)]


def test_a_trial_recorded_before_the_ref_was_kept_reads_none(tmp_path: Path) -> None:
    old = tmp_path / "v13"
    old.mkdir()
    conn = sqlite3.connect(old / "catalog.sqlite")
    for _, script in migrations._migrations()[:13]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 13")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version) VALUES ('run-old', '2026-12-01T00:00:00+00:00', NULL, 'running', "
        "'h', 'h', 'h', 'h', 11, 'docker', '{}', '0.1.0')"
    )
    conn.execute(
        "INSERT INTO eval_trials (trial_id, run_id, arm_id, task_id, epoch, status) VALUES "
        "('t-old', 'run-old', 'arm-a', 'task-1', 0, 'done')"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old) as catalog:
        with catalog.transaction() as opened:
            assert opened.execute("PRAGMA user_version").fetchone()[0] == 14
        # Nothing is invented for a row the column was not there to fill.
        assert kept(EvalStore(catalog), "run-old") == [("task-1", 0, None)]
