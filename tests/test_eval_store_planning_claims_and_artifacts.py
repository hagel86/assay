"""The eval store's arms list, trial planning, claims and requeues, and trial artifacts.

The catalog is bare (the tasks planned here are no records, so no trial carries a statement
ref); the run and its arm are the eval store's own test seed. Nothing runs: no agent, no
container.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_eval_store import _HASH, _blob_count, _seed_run

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalArtifact, EvalStore, EvalStoreError

_AT = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
_STARTED = "2026-12-08T12:00:00+00:00"


def test_the_arms_of_a_run_come_back_ordered_by_id_carrying_the_fields_they_were_given(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (seeded,) = store.arms("run-1")
        added = replace(
            seeded, arm_id="arm-0", model="m0", credential="cred-0", bundle_digest=_HASH
        )
        store.add_arm(added)
        # "arm-0" was recorded after "arm-a", yet comes first: the order is the arm's id,
        # and every field is the one the arm was given.
        arms = store.arms("run-1")
        assert arms == (added, seeded), arms


def test_each_planned_trial_comes_back_as_its_pending_row_in_the_order_planned(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        planned = store.plan_trials(
            "run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 1), ("arm-a", "t1", 1)]
        )
        assert [(t.run_id, t.arm_id, t.task_id, t.epoch, t.status) for t in planned] == [
            ("run-1", "arm-a", "t1", 0, "pending"),
            ("run-1", "arm-a", "t2", 1, "pending"),
            ("run-1", "arm-a", "t1", 1, "pending"),
        ]
        # One trial of its own per item, and nothing known about it yet: no result, no
        # times, and no statement ref, for the tasks here are no records.
        assert len({t.trial_id for t in planned}) == 3
        assert all(
            t.outcome is None
            and t.score is None
            and t.started_at is None
            and t.finished_at is None
            and t.statement_ref is None
            for t in planned
        )


def test_planning_under_an_arm_the_run_does_not_have_is_refused_naming_arm_and_run(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        with pytest.raises(EvalStoreError) as exc:
            store.plan_trials("run-1", [("arm-z", "t1", 0)])
        assert str(exc.value) == "unknown arm 'arm-z' for run 'run-1'", str(exc.value)
        # Refused before anything was written: the run has no trials.
        assert store.trials("run-1") == ()


def test_a_claim_sets_the_trial_running_and_stamps_its_start_with_the_store_s_clock(
    tmp_path: Path,
) -> None:
    # started_at is what says when a trial's work began; a claim that stored none would
    # leave every claimed trial with no start at all.
    with FileCatalog(tmp_path, clock=lambda: _AT) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        claimed = store.claim_trial("run-1", trial_id=trial.trial_id)
        assert claimed is not None
        assert (claimed.status, claimed.started_at) == ("running", _STARTED), (
            claimed.status,
            claimed.started_at,
        )
        assert (claimed.finished_at, claimed.outcome, claimed.score) == (None, None, None)
        # The claim took the trial's one pending state: claiming it again by its id finds
        # no pending row and hands back nothing.
        assert store.claim_trial("run-1", trial_id=trial.trial_id) is None


def test_a_claim_without_an_id_hands_out_the_pending_trials_in_the_order_they_were_planned(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        first, second, third = store.plan_trials(
            "run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0), ("arm-a", "t3", 0)]
        )
        one = store.claim_trial("run-1")
        assert one is not None and one.trial_id == first.trial_id
        two = store.claim_trial("run-1")
        assert two is not None and two.trial_id == second.trial_id
        three = store.claim_trial("run-1", trial_id=third.trial_id)
        assert three is not None and three.trial_id == third.trial_id
        # Nothing pending is left, with or without an id.
        assert store.claim_trial("run-1") is None
        assert store.claim_trial("run-1", trial_id=first.trial_id) is None


def test_requeue_refuses_a_finished_trial_whose_result_is_not_retried_saying_so_in_full(
    tmp_path: Path,
) -> None:
    # The refusal is what a resume reads when it is offered a finished trial again: it
    # names the trial, the result it ended with, and that this one is not retried.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        store.finish_trial(trial.trial_id, "passed", f2p_passed=1, f2p_total=1)
        with pytest.raises(EvalStoreError) as exc:
            store.requeue_trial(trial.trial_id)
        assert str(exc.value) == (
            f"trial {trial.trial_id!r} finished as 'passed', which is not retried; "
            "it cannot be requeued"
        ), str(exc.value)


def test_requeue_of_a_trial_that_was_never_planned_is_refused_naming_the_id(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        with pytest.raises(EvalStoreError) as exc:
            store.requeue_trial("no-such-trial")
        assert str(exc.value) == "unknown trial: 'no-such-trial'", str(exc.value)


def test_a_requeued_trial_is_pending_again_with_no_result_left_and_can_be_claimed_anew(
    tmp_path: Path,
) -> None:
    # A retried trial starts over: the result it ended with, when it ran, and what its
    # sandbox signalled are all taken back, so the retry is not read as the old attempt.
    with FileCatalog(tmp_path, clock=lambda: _AT) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        claimed = store.claim_trial("run-1", trial_id=trial.trial_id)
        assert claimed is not None and claimed.started_at == _STARTED
        store.finish_trial(
            trial.trial_id,
            "infra_error",
            error_code="sandbox_infra",
            provider_signal="provider_limit",
        )
        store.requeue_trial(trial.trial_id)
        (row,) = store.trials("run-1")
        assert (row.status, row.outcome, row.score, row.error_code) == (
            "pending",
            None,
            None,
            None,
        )
        assert (row.started_at, row.finished_at, row.provider_signal) == (None, None, None)
        again = store.claim_trial("run-1", trial_id=trial.trial_id)
        assert again is not None
        assert (again.status, again.started_at) == ("running", _STARTED)


def test_an_artifact_is_redacted_and_not_truncated_until_the_caller_says_otherwise(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        plain = store.put_artifact(trial.trial_id, "transcript", b"body")
        assert plain == EvalArtifact(
            trial_id=trial.trial_id,
            kind="transcript",
            blob_ref=plain.blob_ref,
            redacted=True,
            truncated=False,
        ), plain
        assert cat.get_blob(plain.blob_ref) == b"body"
        # Read back as stored, not merely as returned.
        assert store.artifacts(trial.trial_id) == (plain,)
        marked = store.put_artifact(
            trial.trial_id, "transcript", b"out", redacted=False, truncated=True
        )
        assert (marked.redacted, marked.truncated) == (False, True)
        assert store.artifacts(trial.trial_id) == (marked,)


def test_an_artifact_of_a_kind_the_store_does_not_keep_is_refused_and_writes_no_blob(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        before = _blob_count(tmp_path)
        with pytest.raises(EvalStoreError) as exc:
            store.put_artifact(trial.trial_id, "notes", b"kept nowhere")
        assert str(exc.value) == "invalid artifact kind: 'notes'", str(exc.value)
        assert _blob_count(tmp_path) == before
        assert store.artifacts(trial.trial_id) == ()


def test_an_artifact_for_a_trial_that_does_not_exist_is_refused_naming_the_id(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        before = _blob_count(tmp_path)
        with pytest.raises(EvalStoreError) as exc:
            store.put_artifact("no-such-trial", "transcript", b"stranded")
        assert str(exc.value) == "unknown trial: 'no-such-trial'", str(exc.value)
        # The refusal comes before the blob is written: nothing is stranded.
        assert _blob_count(tmp_path) == before


def test_a_trial_s_artifacts_come_back_ordered_by_kind_and_no_other_trial_s(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        mine, other = store.plan_trials("run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0)])
        transcript = store.put_artifact(mine.trial_id, "transcript", b"the transcript")
        warnings = store.put_artifact(mine.trial_id, "agent_stderr", b"the warnings")
        output = store.put_artifact(mine.trial_id, "agent_stdout", b"the output")
        # Recorded transcript first, read back by kind.
        assert store.artifacts(mine.trial_id) == (warnings, output, transcript)
        assert store.artifacts(other.trial_id) == ()
