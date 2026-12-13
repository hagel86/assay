"""Acceptance tests for the run rows and arm rows of EvalStore: made, read, finished, refused."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_eval_store import _HASH, _seed_run

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalStoreError

_CREATED_AT = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
_FINISHED_AT = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)
# A finished-at a caller hands in: the row keeps that moment, not the store clock's.
_GIVEN_FINISHED_AT = datetime(2026, 12, 8, 9, 45, tzinfo=UTC)


def _pinned_clock(*moments: datetime) -> Callable[[], datetime]:
    """A catalog clock handing out the moments in order, then holding the last of them."""
    handed = iter(moments)
    return lambda: next(handed, moments[-1])


def test_a_created_run_returns_the_row_it_wrote_and_get_run_reads_it_back(tmp_path: Path) -> None:
    # create_run hands back the row it wrote, and get_run hands the same row back again:
    # the created_at is the catalog clock's moment, and finished_at holds nothing yet.
    with FileCatalog(tmp_path, clock=_pinned_clock(_CREATED_AT)) as cat:
        store = EvalStore(cat)
        run = store.create_run(
            run_id="run-1",
            config_hash=_HASH,
            config_blob="sha256:" + "b" * 64,
            task_set_hash="sha256:" + "c" * 64,
            prompt_hash="sha256:" + "d" * 64,
            seed=11,
            sandbox_backend="docker",
            budget_json='{"max_trials": 10, "max_wall_hours": 1}',
            assay_version="0.1.0",
        )
        expected = EvalRun(
            run_id="run-1",
            created_at="2026-12-09T12:00:00+00:00",
            finished_at=None,
            status="running",
            config_hash=_HASH,
            config_blob="sha256:" + "b" * 64,
            task_set_hash="sha256:" + "c" * 64,
            prompt_hash="sha256:" + "d" * 64,
            seed=11,
            sandbox_backend="docker",
            budget_json='{"max_trials": 10, "max_wall_hours": 1}',
            assay_version="0.1.0",
            config_hash_no_budget=None,
        )
        assert run == expected, (run, expected)
        assert store.get_run("run-1") == expected, store.get_run("run-1")
        assert store.get_run("no-such-run") is None


def test_a_run_status_the_store_does_not_know_is_refused_by_name_and_writes_nothing(
    tmp_path: Path,
) -> None:
    # A status outside the four the store knows (running, finished, interrupted, failed) is
    # not a state a run can be in. Both makers refuse it and name the status they were
    # given; nothing a refusal touched is written.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        with pytest.raises(EvalStoreError, match="invalid run status: 'paused'"):
            store.create_run(
                run_id="run-2",
                config_hash=_HASH,
                config_blob=_HASH,
                task_set_hash=_HASH,
                prompt_hash=_HASH,
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
                status="paused",
            )
        assert store.get_run("run-2") is None

        # The positive control: one of the four the store knows is recorded as it was given.
        made = store.create_run(
            run_id="run-2",
            config_hash=_HASH,
            config_blob=_HASH,
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            status="interrupted",
        )
        assert made.status == "interrupted", made.status

        with pytest.raises(EvalStoreError, match="invalid run status: 'queued'"):
            store.set_run_status("run-2", "queued")
        after = store.get_run("run-2")
        assert after is not None
        assert (after.status, after.finished_at) == ("interrupted", None), (
            after.status,
            after.finished_at,
        )


def test_finishing_a_run_records_the_finished_at_the_caller_gave(tmp_path: Path) -> None:
    # A caller that knows when the run ended hands the moment in: the row keeps exactly
    # that moment, not one the store's clock happened to say instead.
    with FileCatalog(tmp_path, clock=_pinned_clock(_CREATED_AT, _FINISHED_AT)) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        store.set_run_status("run-1", "finished", finished_at=_GIVEN_FINISHED_AT)
        run = store.get_run("run-1")
        assert run is not None
        assert (run.status, run.finished_at) == ("finished", "2026-12-08T09:45:00+00:00"), (
            run.status,
            run.finished_at,
        )


def test_finishing_a_run_without_a_given_time_records_the_store_clock(tmp_path: Path) -> None:
    # A run the store itself finishes keeps the moment its catalog clock said: that is
    # what the report shows. No moment, no row.
    with FileCatalog(tmp_path, clock=_pinned_clock(_CREATED_AT, _FINISHED_AT)) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        store.set_run_status("run-1", "finished")
        run = store.get_run("run-1")
        assert run is not None
        assert (run.status, run.finished_at) == ("finished", "2026-12-09T15:30:00+00:00"), (
            run.status,
            run.finished_at,
        )


def test_a_run_set_back_to_running_holds_no_finished_at(tmp_path: Path) -> None:
    # A resume re-opens the run it resumes: run.py sets it back to "running". A run that
    # is running has not finished, so the row holds no finished_at, even though one was
    # set when the run was interrupted.
    with FileCatalog(tmp_path, clock=_pinned_clock(_CREATED_AT, _FINISHED_AT)) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        store.set_run_status("run-1", "interrupted")
        interrupted = store.get_run("run-1")
        assert interrupted is not None
        assert (interrupted.status, interrupted.finished_at) == (
            "interrupted",
            "2026-12-09T15:30:00+00:00",
        ), (interrupted.status, interrupted.finished_at)

        store.set_run_status("run-1", "running")
        reopened = store.get_run("run-1")
        assert reopened is not None
        assert (reopened.status, reopened.finished_at) == ("running", None), (
            reopened.status,
            reopened.finished_at,
        )


def test_an_added_arm_reads_back_with_every_field_as_given(tmp_path: Path) -> None:
    # An arm's row is the arm as the run recorded it: every field read back whole, and the
    # arms of a run read in the order their ids sort.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        second = EvalArm(
            run_id="run-1",
            arm_id="arm-b",
            fingerprint="sha256:" + "e" * 64,
            harness="openshell",
            harness_version="2.1.14",
            bundle_digest="sha256:" + "f" * 64,
            credential="sub",
            model="m2",
            params_json='{"temperature": 0}',
        )
        store.add_arm(second)
        arms = store.arms("run-1")
        assert arms == (
            EvalArm(
                run_id="run-1",
                arm_id="arm-a",
                fingerprint=_HASH,
                harness="fake",
                harness_version="1.0",
                bundle_digest=None,
                credential=None,
                model="m1",
                params_json="{}",
            ),
            second,
        ), arms
