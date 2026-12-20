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
) -> None:
    """A finished run of one arm, its trials finished in the order of ``outcomes``: each
    a word of passed, failed, infra or grader. The run is stamped when the clock stands."""
    from assay.eval.types import prompt_hash

    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}"),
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
    # newer run of the other task set, which stands in no group of run-2's.
    assert ("run-2") in said
    assert said["run-2"].baseline_id == "run-1"
    assert said["run-2"].direction == "better"
    assert said["run-2"].p == pytest.approx(2 / 128)


def test_superseded_runs_and_baselines_are_nobody_in_a_group(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = _cfg(tmp_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 8 + ["failed"] * 2)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", ["passed"] * 10)
        store.supersede("run-2", reason="recorded twice", by="run-3")
        held = _drift(cat_dir, tmp_path)
    # run-2 was set aside: it stands in no group, so run-3 reads against run-1.
    for one in held.alerts + held.notes:
        if one.run_id == "run-3":
            assert one.baseline_id == "run-1"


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
    assert alert.baseline_id == "run-1"
    assert alert.p == pytest.approx(504 / 15504)
    assert alert.direction == "rise"
    assert alert.share == pytest.approx(0.5)
    assert alert.baseline_share == pytest.approx(0.0)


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
