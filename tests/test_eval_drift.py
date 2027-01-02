"""Drift alerts: runs are grouped by the fingerprint, the task set and the setup that a
comparison needs equal — finished, not set aside, no baseline among them — and in a group
each run is measured against the run made before it: a pass rate that drifted is an alert
under Holm, a share of broken trials that rose is one under Fisher's own test, a share
over the exclusion bound is one with or without a baseline, and everything else is a
note or nothing."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.config import parse_eval_config
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
TASKS = [f"github:acme/repo:{500 + number}" for number in range(10)]
FINGERPRINT = "fp-drift-1"


def _seed_catalog(tmp_path: Path) -> Path:
    """A catalog of ten admitted tasks and the eval config over it."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for name in TASKS:
            cat.upsert_unique_record(
                TaskRecord(
                    task_id=name,
                    content_hash="sha256:" + hashlib.sha256(name.encode()).hexdigest(),
                    source=SourceInfo(
                        source_id="src1",
                        provider="github",
                        host="github.com",
                        owner="acme",
                        repo="repo",
                        pull_id=1,
                        base_commit="1" * 40,
                        merge_commit="2" * 40,
                        created_at=now,
                        merged_at=now,
                        first_commit_at=now,
                    ),
                    tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                    environment=EnvironmentRef("e1", HASH, None, ("pytest",), "pytest_json"),
                    problem_statement_ref=ref,
                    hints_ref=None,
                    test_patch_ref=ref,
                    gold_patch_ref=ref,
                    fail_to_pass=("tests/test_a.py::test_one",),
                    pass_to_pass=("tests/test_a.py::test_two",),
                    difficulty=Difficulty("s", "under_15_min", 15, "estimated"),
                    gates=GateResults(True, True, 3, "not_run", (), 0),
                    admission_status=AdmissionStatus.ADMITTED,
                    rejection_code=None,
                    tenant="default",
                    visibility="public",
                    source_status="active",
                    collector_version="0.1.0",
                    config_hash=HASH,
                    canary_id=cat.canary_id,
                    watermark=Watermark(now, 1),
                    flake_runs=3,
                    collected_at=now,
                    updated_at=now,
                )
            )
    (tmp_path / "assay-eval.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog": f"file://{cat_dir}",
                "workdir": "/tmp/assay-drift-work",
                "epochs": 1,
                "stats": {"bootstrap": 50},
                "budget": {"max_trials": 200, "max_wall_hours": 1},
                "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
            }
        ),
        encoding="utf-8",
    )
    return cat_dir


def _cfg(tmp_path: Path) -> Any:
    return parse_eval_config(
        yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
    )


def _arm_run(
    store: EvalStore,
    catalog: FileCatalog,
    config: Any,
    run_id: str,
    arm_id: str,
    outcomes: list[str],
    *,
    task_set: str = HASH,
    fingerprint: str = FINGERPRINT,
    blob: bytes | None = None,
) -> None:
    """A finished run of one arm, its trials finished in the order of ``outcomes``: each
    a word of passed, failed, infra or grader. The run is stamped when the clock stands.
    The stored config is ``blob`` where one is given, else the empty config."""
    from assay.eval.types import prompt_hash

    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}" if blob is None else blob),
        task_set_hash=task_set,
        prompt_hash=prompt_hash(config.prompt),
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    store.add_arm(EvalArm(run_id, arm_id, fingerprint, "fake", "1.0", None, None, "m1", "{}"))
    planned = store.plan_trials(run_id, [(arm_id, name, 0) for name in TASKS[: len(outcomes)]])
    word = {
        "passed": Outcome.PASSED,
        "failed": Outcome.FAILED_TESTS,
        "infra": Outcome.INFRA_ERROR,
        "grader": Outcome.GRADER_ERROR,
    }
    for trial, one in zip(planned, outcomes, strict=True):
        store.finish_trial(trial.trial_id, word[one])
    store.set_run_status(run_id, "finished")


def _drift(cat_dir: Path, tmp_path: Path, run_ids: list[str] | None = None) -> Any:
    from assay.eval.drift import drift_alerts

    with FileCatalog(cat_dir) as cat:
        return drift_alerts(EvalStore(cat), _cfg(tmp_path), run_ids, catalog=cat)


def test_a_run_is_measured_against_the_run_made_before_it_in_its_group(
    tmp_path: Path,
) -> None:
    """Three runs of one fingerprint, task set and setup: the second reads against the
    first and the third against the second, and a run of another task set is no part of
    the group and breaks nobody's chain."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 3 + ["failed"] * 7)
        clock.advance(timedelta(minutes=1))
        _arm_run(
            store,
            cat,
            config,
            "other",
            "arm-a",
            ["passed"] * 10,
            task_set="sha256:" + "b" * 64,
        )
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        held = _drift(cat_dir, tmp_path)
    said = {one.run_id: one for one in held.alerts}
    # run-2 passes the seven run-1 failed: an alert whose baseline is run-1 — not the
    # newer run of the other task set, which stands in no group of run-2's. The numbers
    # are the run's own movement against the run before it: seventy points up, inside
    # the interval the pair carries.
    assert ("run-2") in said
    assert said["run-2"].baseline_id == "run-1"
    assert said["run-2"].direction == "better"
    assert said["run-2"].arm_id == "arm-a"
    assert said["run-2"].p == pytest.approx(2 / 128)
    assert said["run-2"].delta == pytest.approx(0.7)
    assert said["run-2"].ci[0] <= said["run-2"].delta <= said["run-2"].ci[1]
    assert "+70.0 points" in said["run-2"].said
    assert said["run-2"].said == (
        "pass_rate_drift: run-2:arm-a drifted better against run-1 by +70.0 points"
        " (40.0%, 97.7%), adjusted p 0.0156"
    )


def _baseline_run(
    store: EvalStore, catalog: FileCatalog, config: Any, run_id: str, outcomes: list[str]
) -> None:
    """A finished baseline run of one human arm, its record saying what it holds."""
    import json

    from assay.eval.types import prompt_hash

    word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}"),
        task_set_hash=HASH,
        prompt_hash=prompt_hash(config.prompt),
        seed=11,
        sandbox_backend="human",
        budget_json="{}",
        assay_version="0.1.0",
        status="finished",
        baseline_json=json.dumps(
            {
                "label": "a person",
                "by": "hana",
                "at": "2026-12-19T09:00:00+00:00",
                "tasks": len(outcomes),
                "passed": outcomes.count("passed"),
            }
        ),
    )
    store.add_arm(EvalArm(run_id, "human", FINGERPRINT, "human", "", None, None, "human", "{}"))
    planned = store.plan_trials(run_id, [("human", name, 0) for name in TASKS[: len(outcomes)]])
    for trial, one in zip(planned, outcomes, strict=True):
        store.finish_trial(trial.trial_id, word[one])


def _planned_run(
    store: EvalStore,
    catalog: FileCatalog,
    config: Any,
    run_id: str,
    *,
    arm_id: str = "arm-a",
    harness: str = "fake",
    second: str | None = None,
    finished: bool = False,
) -> None:
    """A run whose trials are planned and none finished — running, or finished where
    ``finished`` asks. One arm by its id and harness, and a second arm named where one
    is asked for."""
    from assay.eval.types import prompt_hash

    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}"),
        task_set_hash=HASH,
        prompt_hash=prompt_hash(config.prompt),
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    store.add_arm(EvalArm(run_id, arm_id, FINGERPRINT, harness, "1.0", None, None, "m1", "{}"))
    if second is not None:
        store.add_arm(EvalArm(run_id, second, FINGERPRINT, "fake", "1.0", None, None, "m2", "{}"))
    store.plan_trials(run_id, [(arm_id, name, 0) for name in TASKS])
    if finished:
        store.set_run_status(run_id, "finished")


def test_superseded_runs_and_baselines_are_nobody_in_a_group(tmp_path: Path) -> None:
    """A run that was set aside stands in no group and leaves its successor to the run
    before it; a recorded baseline, and a run that is still going, are no part of one
    either — run-3 reads against run-1, and nothing names the runs that stand aside."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 3 + ["failed"] * 7)
        clock.advance(timedelta(minutes=1))
        _baseline_run(store, cat, config, "person", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _planned_run(store, cat, config, "going")
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", ["passed"] * 10)
        store.supersede("run-2", reason="recorded twice", by="run-3")
        held = _drift(cat_dir, tmp_path)
    # run-2 was set aside: it stands in no group, so run-3 reads against run-1 — not the
    # baseline, and not the run that is still going.
    (alert,) = [one for one in held.alerts if one.kind == "pass_rate_drift"]
    assert alert.run_id == "run-3"
    assert alert.baseline_id == "run-1"
    for one in held.alerts + held.notes:
        assert "person" not in (one.run_id, one.baseline_id)
        assert "going" not in (one.run_id, one.baseline_id)


def _setup_run(
    store: EvalStore, catalog: FileCatalog, config: Any, run_id: str, outcomes: list[str]
) -> None:
    """A finished run that recorded no setup hash, whose trials each kept a setup
    command: what a comparison reads of its setup is its own, and no other run's."""
    from assay.eval.store import SetupRecord
    from assay.eval.types import prompt_hash

    word = {
        "passed": Outcome.PASSED,
        "failed": Outcome.FAILED_TESTS,
        "infra": Outcome.INFRA_ERROR,
        "grader": Outcome.GRADER_ERROR,
    }
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}"),
        task_set_hash=HASH,
        prompt_hash=prompt_hash(config.prompt),
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    store.add_arm(EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
    planned = store.plan_trials(run_id, [("arm-a", name, 0) for name in TASKS[: len(outcomes)]])
    for trial, one in zip(planned, outcomes, strict=True):
        store.finish_trial(trial.trial_id, word[one])
        store.note_setup(SetupRecord(trial.trial_id, 1.0, ("deps",)))
    store.set_run_status(run_id, "finished")


def test_runs_of_another_recorded_setup_are_never_paired(tmp_path: Path) -> None:
    """Two runs that differ in nothing but a setup command a trial kept — neither
    recorded a hash — stand in groups of their own, as a comparison reads them: each is
    first in its own, and nothing measures the one against the other."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _setup_run(store, cat, config, "set-1", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _setup_run(store, cat, config, "set-2", ["passed"] * 2 + ["failed"] * 8)
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    assert held.notes == ()


def test_a_pass_rate_that_drifts_is_an_alert_under_holm(tmp_path: Path) -> None:
    """Two groups — two fingerprints of the same arm — each dropping the same way: each
    raw exact p is 2/128, and Holm across the alerts of the report doubles it, so each
    adjusted p is 4/128, twice what one alert alone would carry."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        clock.advance(timedelta(minutes=1))
        _arm_run(
            store,
            cat,
            config,
            "run-3",
            "arm-a",
            ["passed"] * 9 + ["failed"],
            fingerprint="fp-drift-2",
        )
        clock.advance(timedelta(minutes=1))
        _arm_run(
            store,
            cat,
            config,
            "run-4",
            "arm-a",
            ["passed"] * 2 + ["failed"] * 8,
            fingerprint="fp-drift-2",
        )
        held = _drift(cat_dir, tmp_path)
    said = {one.run_id: one for one in held.alerts if one.kind == "pass_rate_drift"}
    assert set(said) == {"run-2", "run-4"}
    assert said["run-2"].baseline_id == "run-1"
    assert said["run-4"].baseline_id == "run-3"
    assert said["run-2"].direction == "worse"
    assert said["run-2"].p == pytest.approx(2 * 2 / 128)
    assert said["run-4"].p == pytest.approx(2 * 2 / 128)
    # the numbers are the run's movement: seventy points down, inside the interval.
    for one in said.values():
        assert one.delta == pytest.approx(-0.7)
        assert one.ci[0] <= one.delta <= one.ci[1]
        assert "-70.0 points" in one.said


def test_a_tie_is_no_alert(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        # run-2 passes exactly what run-1 passed: a tie, and no word about it.
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 5 + ["failed"] * 5)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 5 + ["failed"] * 5)
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    assert held.notes == ()


def test_an_underpowered_difference_is_a_note_and_no_alert(tmp_path: Path) -> None:
    """run-2 drops one task outright and a tenth of each of six more: seven differences
    of a kind, the exact p of 2/128, but the gap is narrower than what differences of
    that spread could have detected — a note, never an alert."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        store.create_run(
            run_id="run-2",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-2", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "run-2",
            [("arm-a", TASKS[0], 0)]
            + [("arm-a", name, e) for name in TASKS[1:7] for e in range(10)],
        )
        store.finish_trial(planned[0].trial_id, Outcome.FAILED_TESTS)
        # Nine of each task's ten epochs pass: the score of each is 9/10, so d against
        # the all-passing run is +1 once and +1/10 six times.
        for number, trial in enumerate(planned[1:]):
            store.finish_trial(
                trial.trial_id, Outcome.PASSED if number % 10 != 9 else Outcome.FAILED_TESTS
            )
        store.set_run_status("run-2", "finished")
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    (note,) = [one for one in held.notes if one.run_id == "run-2"]
    assert note.baseline_id == "run-1"


def test_a_binary_pair_the_power_cannot_call_is_a_note_as_compare_says(
    tmp_path: Path,
) -> None:
    """Seven tasks, six discordant the one way: the exact test of the discordant tasks
    reads under the level, and the gap is one no count of seven could have detected at
    four-fifths power — the comparison calls that better_but_underpowered, and the drift
    reader says no more of it than comparison does: a note, never an alert."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] + ["failed"] * 6)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 7)
        from assay.eval.compare import BETTER_BUT_UNDERPOWERED, compare

        held_pair = compare(store, "run-1:arm-a", "run-2:arm-a")
        (verdict,) = {one.verdict for one in held_pair.comparisons}
    held = _drift(cat_dir, tmp_path)
    assert verdict == BETTER_BUT_UNDERPOWERED
    assert held.alerts == ()
    (note,) = [one for one in held.notes if one.run_id == "run-2"]
    assert note.baseline_id == "run-1"


def test_two_arms_of_one_run_are_never_each_others_baseline(tmp_path: Path) -> None:
    """One finished run of two arms that share a fingerprint: no arm of a run stands
    against the run made before it, and the run made before an arm is never itself —
    nothing pairs the arms, whatever drifts between them."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
        store.create_run(
            run_id="solo",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        for arm_id, outcomes in (
            ("arm-a", ["passed"] * 9 + ["failed"]),
            ("arm-b", ["passed"] * 2 + ["failed"] * 8),
        ):
            store.add_arm(
                EvalArm("solo", arm_id, FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            planned = store.plan_trials("solo", [(arm_id, name, 0) for name in TASKS])
            for trial, one in zip(planned, outcomes, strict=True):
                store.finish_trial(trial.trial_id, word[one])
        store.set_run_status("solo", "finished")
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "after", "arm-a", ["passed"] * 10)
        held = _drift(cat_dir, tmp_path)
    # the plain arm of "solo" stands in the group after its fellow: the run after the
    # run reads against that fellow, and the pair the two arms never make is no
    # measure of the run after them
    (alert,) = [one for one in held.alerts if one.kind == "pass_rate_drift"]
    assert alert.run_id == "after"
    assert alert.baseline_id == "solo"
    assert held.notes == ()
    # and the run's own report keeps silent about the run itself: nothing stands
    # before the run itself, so there is no baseline to say "no drift alert" against
    from assay.eval.drift import drift_section

    said = drift_section(EvalStore(FileCatalog(cat_dir)), _cfg(tmp_path), "solo")
    assert said is None


def test_a_rise_in_broken_trials_is_an_alert_under_fisher(tmp_path: Path) -> None:
    """The baseline broke no trial and the run broke five of ten: the two-sided Fisher
    p of that table is 504/15504, and the share rose."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5)
        held = _drift(cat_dir, tmp_path)
    (alert,) = [one for one in held.alerts if one.kind == "infra_failure_drift"]
    assert alert.run_id == "run-2"
    assert alert.arm_id == "arm-a"
    assert alert.baseline_id == "run-1"
    assert alert.p == pytest.approx(504 / 15504)
    assert alert.direction == "rise"
    assert alert.share == pytest.approx(0.5)
    assert alert.baseline_share == pytest.approx(0.0)
    assert alert.said == (
        "infra_failure_drift: run-2:arm-a holds 50% of its trials broken"
        " against run-1's 0%, adjusted p 0.0325"
    )


def test_a_fall_in_broken_trials_is_no_alert(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["infra"] + ["passed"] * 9)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        held = _drift(cat_dir, tmp_path)
    # run-1 holds exactly the bound's tenth — not over it — and run-2's share fell to
    # nothing, so nothing is alerted of the fall.
    assert held.alerts == ()


def test_a_share_over_the_bound_is_an_alert_with_or_without_a_baseline(
    tmp_path: Path,
) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["infra"] * 2 + ["passed"] * 8)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 9 + ["failed"])
        held = _drift(cat_dir, tmp_path)
    # run-1 holds a fifth of its trials broken, over the tenth the config allows, and
    # nothing stands before it: the bound alone says so.
    (alert,) = [one for one in held.alerts if one.kind == "infra_share_high"]
    assert alert.run_id == "run-1"
    assert alert.arm_id == "arm-a"
    assert alert.direction == "over"
    assert alert.share == pytest.approx(0.2)
    assert alert.baseline_id is None


def test_a_baseline_too_small_to_compare_is_a_note(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", [])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    assert any(note.run_id == "run-2" for note in held.notes)


def test_two_candidates_at_the_level_are_notes_naming_the_adjusted_p(
    tmp_path: Path,
) -> None:
    """Two groups, each losing half a task-point over twenty tasks: the stored settings
    draw thirty-nine sign assignments, so each raw exact p is one over forty, and Holm
    across the report's two candidates doubles it to the level itself — a note names
    that number, and no alert stands. Kills assay.eval.drift.x__told__mutmut_13, which
    makes the level check a strict one: a p at the level is not under it, and this is
    the pair that stands there."""
    twenty = [f"github:acme/repo:{900 + number}" for number in range(20)]
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        blob = cat.put_blob(b'{"stats": {"permutations": 39}}')
        for fingerprint in ("fp-note-1", "fp-note-2"):
            for half in ("base", "run"):
                run_id = f"{fingerprint}-{half}"
                store.create_run(
                    run_id=run_id,
                    config_hash=HASH,
                    config_blob=blob,
                    task_set_hash=HASH,
                    prompt_hash=HASH,
                    seed=11,
                    sandbox_backend="docker",
                    budget_json="{}",
                    assay_version="0.1.0",
                )
                store.add_arm(
                    EvalArm(run_id, "arm-a", fingerprint, "fake", "1.0", None, None, "m1", "{}")
                )
                planned = store.plan_trials(
                    run_id, [("arm-a", name, epoch) for name in twenty for epoch in range(2)]
                )
                for trial in planned:
                    store.finish_trial(
                        trial.trial_id,
                        Outcome.PASSED
                        if half == "base" or trial.epoch == 1
                        else Outcome.FAILED_TESTS,
                    )
                store.set_run_status(run_id, "finished")
                clock.advance(timedelta(seconds=1))
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    said = [one.said for one in held.notes]
    assert len(said) == 2
    for line in said:
        assert "the family-adjusted p of 0.0500 is not under the level" in line
    carried = {(one.run_id, one.arm_id, one.baseline_id) for one in held.notes}
    assert carried == {
        ("fp-note-1-run", "arm-a", "fp-note-1-base"),
        ("fp-note-2-run", "arm-a", "fp-note-2-base"),
    }


def test_the_runs_named_are_the_ones_read(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        held = _drift(cat_dir, tmp_path, ["run-1", "run-3"])
    # run-2 was not asked for, yet it stands in the chain: run-3 reads against it, not
    # against the run before that.
    said = {one.run_id: one for one in held.alerts if one.kind == "pass_rate_drift"}
    assert set(said) == {"run-3"}
    assert said["run-3"].baseline_id == "run-2"


def test_the_report_section_adjusts_over_the_runs_own_group(tmp_path: Path) -> None:
    """The Alerts section of a run's report adjusts over the candidates of the run's own
    reading: another group drifting elsewhere in the store does not double its p."""
    from assay.eval.drift import drift_section

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        clock.advance(timedelta(minutes=1))
        _arm_run(
            store,
            cat,
            config,
            "run-3",
            "arm-a",
            ["passed"] * 9 + ["failed"],
            fingerprint="fp-other-1",
        )
        clock.advance(timedelta(minutes=1))
        _arm_run(
            store,
            cat,
            config,
            "run-4",
            "arm-a",
            ["passed"] * 2 + ["failed"] * 8,
            fingerprint="fp-other-1",
        )
    said = drift_section(
        EvalStore(FileCatalog(cat_dir)), config, "run-2", catalog=FileCatalog(cat_dir)
    )
    assert said == (
        "Alerts\npass_rate_drift: run-2:arm-a drifted worse against run-1 by -70.0 points"
        " (-90.0%, -40.0%), adjusted p 0.0156"
    )


def test_the_section_reads_the_stats_the_run_stored(tmp_path: Path) -> None:
    """A run whose own config drew its interval with twenty-five resamples: the section
    reads the run the way the run was held, not by the config at hand."""
    from assay.eval.drift import drift_section
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        blob = cat.put_blob(b'{"stats": {"bootstrap": 25}}')
        for run_id, outcomes in (
            ("held-1", ["passed"] * 9 + ["failed"]),
            ("held-2", ["passed"] * 2 + ["failed"] * 8),
        ):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=blob,
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(
                EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            planned = store.plan_trials(run_id, [("arm-a", name, 0) for name in TASKS[:10]])
            for trial, one in zip(planned, outcomes, strict=True):
                store.finish_trial(trial.trial_id, word[one])
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
    said = drift_section(
        EvalStore(FileCatalog(cat_dir)), config, "held-2", catalog=FileCatalog(cat_dir)
    )
    assert said == (
        "Alerts\npass_rate_drift: held-2:arm-a drifted worse against held-1 by -70.0 points"
        " (-84.0%, -40.0%), adjusted p 0.0156"
    )


def test_the_section_says_both_of_a_runs_alerts(tmp_path: Path) -> None:
    """A run that holds two alerts — its broken share over the bound, and the rise the
    Fisher test caught — has both lines in its section, the bound first."""
    from assay.eval.drift import drift_section

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5)
    said = drift_section(
        EvalStore(FileCatalog(cat_dir)), config, "run-2", catalog=FileCatalog(cat_dir)
    )
    assert said == (
        "Alerts\n"
        "infra_share_high: run-2:arm-a holds 50% of its trials broken, over the 10%"
        " the config allows\n"
        "infra_failure_drift: run-2:arm-a holds 50% of its trials broken against"
        " run-1's 0%, adjusted p 0.0325"
    )


def test_the_section_carries_the_notes_of_a_run_with_no_alert(tmp_path: Path) -> None:
    """A run with no alert but a note — its movement wider than its spread could have
    detected — has the section say no drift alert was found, and the note under it."""
    from assay.eval.drift import drift_section

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        store.create_run(
            run_id="run-2",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-2", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "run-2",
            [("arm-a", TASKS[0], 0)]
            + [("arm-a", name, e) for name in TASKS[1:7] for e in range(10)],
        )
        store.finish_trial(planned[0].trial_id, Outcome.FAILED_TESTS)
        for number, trial in enumerate(planned[1:]):
            store.finish_trial(
                trial.trial_id, Outcome.PASSED if number % 10 != 9 else Outcome.FAILED_TESTS
            )
        store.set_run_status("run-2", "finished")
    said = drift_section(
        EvalStore(FileCatalog(cat_dir)), config, "run-2", catalog=FileCatalog(cat_dir)
    )
    assert said == (
        "Alerts\nno drift alert against run run-2\n"
        "run-2:arm-a moved -22.9 points against run-1, wider than its spread could have"
        " detected: no alert"
    )


def test_the_section_carries_two_notes_of_a_run_with_no_alert(tmp_path: Path) -> None:
    """A run that holds two notes and no alert — a movement its spread could not have
    detected, and a rise in broken trials whose exact p is over the level — has both
    said under the word that no drift alert was found."""
    from assay.eval.drift import drift_section

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] + ["failed"] * 6 + ["passed"] * 3)
    said = drift_section(
        EvalStore(FileCatalog(cat_dir)), config, "run-2", catalog=FileCatalog(cat_dir)
    )
    assert said == (
        "Alerts\nno drift alert against run run-2\n"
        "run-2:arm-a moved -66.7 points against run-1, wider than its spread could have"
        " detected: no alert\n"
        "run-2:arm-a drifted against run-1, and the family-adjusted p of 1.0000 is not"
        " under the level"
    )


def test_the_gap_the_spread_could_not_quite_detect_stays_a_note(
    tmp_path: Path,
) -> None:
    """Six tasks each a fifteenth lower and one gone altogether: the exact p reads under
    the level, and the gap is a shade narrower than what differences of this spread
    could have detected — a note, never an alert, at seven tasks."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
    seven = TASKS[:7]
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        for run_id, plan in (
            ("edge-1", [(name, "passed") for name in seven for _ in range(20)]),
            (
                "edge-2",
                [(seven[0], "failed")] * 20
                + [
                    (name, "failed" if epoch >= 17 else "passed")
                    for name in seven[1:]
                    for epoch in range(20)
                ],
            ),
        ):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=cat.put_blob(b"{}"),
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(
                EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            held: dict[str, list[str]] = {}
            for name, kind in plan:
                held.setdefault(name, []).append(kind)
            planned = store.plan_trials(
                run_id,
                [("arm-a", name, e) for name, kinds in held.items() for e in range(len(kinds))],
            )
            for trial in planned:
                store.finish_trial(trial.trial_id, word[held[trial.task_id][trial.epoch]])
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
        report = _drift(cat_dir, tmp_path)
    assert report.alerts == ()
    (note,) = [one for one in report.notes if one.run_id == "edge-2"]
    assert note.arm_id == "arm-a"
    assert note.baseline_id == "edge-1"


def test_a_rise_over_a_baseline_that_broke_one_trial_is_measured_by_its_own_counts(
    tmp_path: Path,
) -> None:
    """The baseline broke one trial of its ten and the run five of its ten: the exact
    test reads the two-by-two table the two runs' own counts name, and its p is over
    the level — a note, said with that number."""
    from assay.eval.drift import drift_alerts

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["infra"] + ["passed"] * 9)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5)
        held = drift_alerts(EvalStore(FileCatalog(cat_dir)), config, catalog=cat)
    kinds = [one.kind for one in held.alerts]
    assert kinds == ["infra_share_high"]
    said = [one.said for one in held.notes]
    assert said == [
        "run-2:arm-a drifted against run-1, and the family-adjusted p of 0.1409"
        " is not under the level"
    ]


def test_a_fractional_pair_that_drifts_is_an_alert(tmp_path: Path) -> None:
    """Five tasks a fifth lower and five two tenths lower, each task held over ten
    epochs: the exact test reads far under the level and the spread could detect the
    gap many times over — an alert, at fractional scores."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    ten = TASKS[:10]
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        for run_id, drop in (("half-1", None), ("half-2", (0.4, 0.2))):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=cat.put_blob(b"{}"),
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(
                EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            planned = store.plan_trials(
                run_id, [("arm-a", name, epoch) for name in ten for epoch in range(10)]
            )
            for trial in planned:
                lost = (
                    0
                    if drop is None
                    else (
                        round(drop[0] * 10) if ten.index(trial.task_id) < 5 else round(drop[1] * 10)
                    )
                )
                outcome = Outcome.PASSED if trial.epoch >= lost else Outcome.FAILED_TESTS
                store.finish_trial(trial.trial_id, outcome)
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
        report = _drift(cat_dir, tmp_path)
    (alert,) = [one for one in report.alerts if one.kind == "pass_rate_drift"]
    assert alert.run_id == "half-2"
    assert alert.baseline_id == "half-1"
    assert alert.delta == pytest.approx(-0.3)
    assert alert.p == pytest.approx(2 / 1024)


def test_a_pair_that_cannot_be_compared_leaves_the_pairs_after_it_alone(
    tmp_path: Path,
) -> None:
    """The first pair of a chain holds no finished task in common and is said so; the
    pair after it is still measured, against the run before it."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        store.create_run(
            run_id="empty",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("empty", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        store.set_run_status("empty", "finished")
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        report = _drift(cat_dir, tmp_path)
    said = {one.run_id: one for one in report.alerts}
    assert said["run-3"].baseline_id == "run-2"
    (note,) = [one for one in report.notes if one.run_id == "run-2"]
    assert note.arm_id == "arm-a"
    assert note.baseline_id == "empty"
    notes = [one.said for one in report.notes if one.run_id == "run-2"]
    assert len(notes) == 1
    assert notes[0] == (
        "run-2:arm-a holds no finished task in common with empty, so nothing is compared"
    )


def test_the_alerts_numbers_are_taken_at_the_draws_and_the_seed_the_run_stored(
    tmp_path: Path,
) -> None:
    """Twenty tasks at two epochs, eighteen of them discordant, so the exact test is
    sampled and not closed: the interval comes at the fifty resamples the run stored
    and the p at its hundred draws and its own seed.

    Kills the mutants that read the interval at another seed, and the p at another
    seed or at none."""
    from assay.eval.drift import drift_alerts
    from assay.eval.paired import paired_bootstrap_ci, sign_flip_test
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    twenty = [
        *TASKS,
        *(f"github:acme/repo:{600 + number}" for number in range(10)),
    ]
    word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        blob = cat.put_blob(b'{"stats": {"bootstrap": 50, "permutations": 1000}}')
        for run_id, plan in (
            (
                "drawn-1",
                [(name, "failed") for name in twenty[:10] for _ in range(4)]
                + [
                    (name, "passed" if epoch < 2 else "failed")
                    for name in twenty[10:18]
                    for epoch in range(4)
                ]
                + [(twenty[18], "passed")] * 4
                + [(twenty[19], "failed")] * 4,
            ),
            (
                "drawn-2",
                [(name, "passed") for name in twenty[:10] for _ in range(4)]
                + [
                    (name, "failed" if epoch < 3 else "passed")
                    for name in twenty[10:18]
                    for epoch in range(4)
                ]
                + [(twenty[18], "passed")] * 4
                + [(twenty[19], "failed")] * 4,
            ),
        ):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=blob,
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=7,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(
                EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            held: dict[str, list[str]] = {}
            for name, kind in plan:
                held.setdefault(name, []).append(kind)
            planned = store.plan_trials(
                run_id,
                [("arm-a", name, e) for name, kinds in held.items() for e in range(len(kinds))],
            )
            for trial in planned:
                store.finish_trial(trial.trial_id, word[held[trial.task_id][trial.epoch]])
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
        report = drift_alerts(EvalStore(FileCatalog(cat_dir)), config, catalog=cat)
    (alert,) = [one for one in report.alerts if one.kind == "pass_rate_drift"]
    a_scores = (
        {name: 0.0 for name in twenty[:10]}
        | {name: 0.75 for name in twenty[10:18]}
        | {twenty[18]: 1.0, twenty[19]: 0.0}
    )
    b_scores = (
        {name: 1.0 for name in twenty[:10]}
        | {name: 0.5 for name in twenty[10:18]}
        | {twenty[18]: 1.0, twenty[19]: 0.0}
    )
    d = [b_scores[task] - a_scores[task] for task in sorted(a_scores)]
    assert len([one for one in d if one != 0.0]) == 18
    assert alert.ci == paired_bootstrap_ci(d, resamples=50, seed=7)
    assert alert.p == sign_flip_test(d, draws=1000, seed=7)


def test_an_arm_the_human_is_written_over_is_no_part_of_a_group(
    tmp_path: Path,
) -> None:
    """A finished run of four arms — one the human is written over the arm's id, one
    the human is written over the harness, one the human is written over both, and
    one plain arm of the fingerprint — holds no part of any group: the pair the plain
    arm reads and the pair that reads it are notes of no finished task in common, and
    no alert stands."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-a", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        store.create_run(
            run_id="labeled",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        for arm_id, harness in (
            ("arm-x", "human"),
            ("human", "fake"),
            ("arm-y", "fake"),
        ):
            store.add_arm(
                EvalArm("labeled", arm_id, FINGERPRINT, harness, "1.0", None, None, "m1", "{}")
            )
        # the two arms the human is written over hold drifting trials of their own: a
        # reading that took either for a plain arm would measure them, and alert
        word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
        for arm_id, _harness in (("arm-x", "human"), ("human", "fake")):
            planned = store.plan_trials("labeled", [(arm_id, name, 0) for name in TASKS])
            for trial in planned:
                store.finish_trial(
                    trial.trial_id, word["passed"] if trial.epoch % 5 == 0 else word["failed"]
                )
        store.plan_trials("labeled", [("arm-y", name, 0) for name in TASKS])
        store.set_run_status("labeled", "finished")
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-b", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()
    notes = [one.said for one in held.notes]
    assert len(notes) == 2
    assert notes[0] == (
        "labeled:arm-y holds no finished task in common with run-a, so nothing is compared"
    )
    assert notes[1] == (
        "run-b:arm-a holds no finished task in common with labeled, so nothing is compared"
    )
    by_run = {one.run_id: one for one in held.notes}
    assert by_run["labeled"].arm_id == "arm-y"
    assert by_run["labeled"].baseline_id == "run-a"
    assert by_run["run-b"].arm_id == "arm-a"
    assert by_run["run-b"].baseline_id == "labeled"


def test_the_bound_is_the_config_at_hand_s_own(tmp_path: Path) -> None:
    """The exclusion bound is the config at hand's own: a run holding three broken
    trials of its ten — under the thirty-five hundredths the config allows, over the
    tenth a default would hold — is no alert."""
    cat_dir = _seed_catalog(tmp_path)
    document = yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
    document["stats"]["max_excluded_share"] = 0.35
    (tmp_path / "assay-eval.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["infra"] * 3 + ["passed"] * 7)
    held = _drift(cat_dir, tmp_path)
    assert held.alerts == ()


def test_the_bound_reads_every_run_the_reading_measures(tmp_path: Path) -> None:
    """A run nobody named stands before the one that is named: the named run's share
    over the bound is said all the same."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "quiet", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "loud", "arm-a", ["infra"] * 5 + ["passed"] * 5)
    held = _drift(cat_dir, tmp_path, ["loud"])
    (alert,) = [one for one in held.alerts if one.kind == "infra_share_high"]
    assert alert.run_id == "loud"
    assert alert.share == pytest.approx(0.5)


def test_a_run_of_two_arms_is_measured_arm_by_arm(tmp_path: Path) -> None:
    """Two runs each of two arms of different fingerprints, both arms dropping seventy
    points: each arm of the later run is measured against the same arm of the run
    before it — two alerts, one per arm, not the one arm a pairs' last write kept.

    Kills the defect the pairs' run-id key carried: two groups made pairs whose after
    was one run, and the later group's pair overwrote the earlier one."""
    from assay.eval.types import prompt_hash

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    arms = (("arm-a", "fp-one"), ("arm-b", "fp-two"))
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
        for run_id in ("first", "second"):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=cat.put_blob(b"{}"),
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            for arm_id, fingerprint in arms:
                store.add_arm(
                    EvalArm(run_id, arm_id, fingerprint, "fake", "1.0", None, None, "m1", "{}")
                )
            dropped = run_id == "second"
            for arm_id, _fingerprint in arms:
                planned = store.plan_trials(run_id, [(arm_id, name, 0) for name in TASKS])
                for trial in planned:
                    store.finish_trial(
                        trial.trial_id,
                        word["passed"]
                        if (not dropped and trial.task_id in TASKS[:9])
                        or (dropped and trial.task_id in TASKS[:2])
                        else word["failed"],
                    )
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
        report = _drift(cat_dir, tmp_path)
    said = {(one.run_id, one.arm_id): one for one in report.alerts}
    assert ("second", "arm-a") in said and said[("second", "arm-a")].baseline_id == "first"
    assert ("second", "arm-b") in said and said[("second", "arm-b")].baseline_id == "first"


def test_the_pages_read_a_run_the_reading_of_it_alone_says(tmp_path: Path) -> None:
    """One walk of the store, each run its own report: the report the walk holds for a
    run is the report a reading of the run alone says — the same alerts, the same
    notes, the same adjusted numbers the panel shows."""
    from assay.eval.drift import drift_alerts, drift_alerts_by_run

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        _arm_run(store, cat, _cfg(tmp_path), "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, _cfg(tmp_path), "run-2", "arm-a", ["passed"] * 2 + ["failed"] * 8)
    alone = drift_alerts(
        EvalStore(FileCatalog(cat_dir)), _cfg(tmp_path), ["run-2"], catalog=FileCatalog(cat_dir)
    )
    by_run = drift_alerts_by_run(
        EvalStore(FileCatalog(cat_dir)), _cfg(tmp_path), catalog=FileCatalog(cat_dir)
    )
    assert by_run["run-2"].alerts == alone.alerts
    assert by_run["run-2"].notes == alone.notes
    # a run that measures nothing — it stands first in its chain, and holds no bound
    # alert — has no report of its own to hold
    assert "run-1" not in by_run


def test_the_walk_holds_each_runs_notes_apart(tmp_path: Path) -> None:
    """One walk of a store whose chain measures three runs, each noted that it holds no
    finished task in common with the run before it: the report the walk holds for a run
    carries that run's note and no other run's, the same notes a reading of the run
    alone says, and `assay eval report RUN` says the run's own note under its no-alert
    word. Kills assay.eval.drift.x_drift_alerts_by_run__mutmut_23@6a3c9f5c, which gives
    each run every other run's notes. The pages say nothing of notes — a run with no
    alert holds no panel — and both pages here hold none."""
    import io as io_module

    from assay.eval.drift import drift_alerts, drift_alerts_by_run
    from assay.eval.run import run_report

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", [])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", [])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-4", "arm-a", ["passed"] * 10)
    by_run = drift_alerts_by_run(
        EvalStore(FileCatalog(cat_dir)), _cfg(tmp_path), catalog=FileCatalog(cat_dir)
    )
    for run_id, baseline in (("run-2", "run-1"), ("run-3", "run-2"), ("run-4", "run-3")):
        alone = drift_alerts(
            EvalStore(FileCatalog(cat_dir)),
            _cfg(tmp_path),
            [run_id],
            catalog=FileCatalog(cat_dir),
        )
        assert by_run[run_id].notes == alone.notes
        assert len(by_run[run_id].notes) == 1
        assert f"with {baseline}," in by_run[run_id].notes[0].said
        assert by_run[run_id].alerts == ()
    # the report says the run's own note, and no other run's
    held = io_module.StringIO()
    run_report(
        _cfg(tmp_path), "run-2", stream=held, catalog_factory=lambda _p: FileCatalog(cat_dir)
    )
    said = held.getvalue()
    assert "run-2:arm-a holds no finished task in common with run-1" in said
    assert "with run-2," not in said
    # and the page of either noted run holds no panel: it says nothing of notes
