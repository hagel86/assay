"""The scorecard of `assay eval report`: by suite — the whole set and each tier — one cell
per arm and one `Human` column where a baseline is named, the paired difference against the
human arm on the tasks both hold with its call, the ratio of the arm's working time to the
human's active time, and the same numbers as JSON."""

from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock

from assay import cli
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
from assay.eval.baseline import Entry
from assay.eval.compare import compare
from assay.eval.config import parse_eval_config
from assay.eval.report import build_report, render_json, render_text
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.eval.types import EvalConfig
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
EASY = "under_15_min"
HARD = "over_1_hr"
# task: (tier, opus passed?, sonnet passed?, human passed?, human active seconds)
TASKS: dict[str, tuple[str, bool, bool, bool | None, float | None]] = {
    "github:acme/repo:301": (EASY, True, True, True, 60.0),
    "github:acme/repo:302": (EASY, True, False, False, None),
    "github:acme/repo:303": (EASY, False, True, None, None),
    "github:acme/repo:304": (HARD, True, False, True, 120.0),
    "github:acme/repo:305": (HARD, False, True, None, None),
}
WALLS = {"opus": 30.0, "sonnet": 45.0}  # a flat wall time per arm, so medians are by hand


def read_results_text(text: str) -> tuple[Entry, ...]:
    """The results document as entries, through the reader the command uses: a temp file is
    made, for the reader reads a path."""
    from assay.eval.baseline import read_results

    with tempfile.TemporaryDirectory() as held:
        path = Path(held) / "results.json"
        path.write_text(text, encoding="utf-8")
        return read_results(path)


def _seed(tmp_path: Path) -> tuple[Path, str]:
    """A catalog holding the agent run of two arms over five tasks and the human baseline
    over three of them, with the eval config beside it; returns the catalog dir and the
    baseline run's id."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for name, (bucket, *_rest) in TASKS.items():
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
                    difficulty=Difficulty("s", bucket, 15, "estimated"),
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
        import yaml

        (tmp_path / "assay-eval.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "catalog": f"file://{cat_dir}",
                    "workdir": "/tmp/assay-scorecard-work",
                    "epochs": 1,
                    "stats": {"bootstrap": 50},
                    "budget": {"max_trials": 50, "max_wall_hours": 1},
                    "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                    "arms": [
                        {"id": "opus", "harness": "fake", "model": "m-big"},
                        {"id": "sonnet", "harness": "fake", "model": "m-small"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        config = parse_eval_config(
            yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
        )
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks, task_set_hash

        store = EvalStore(cat)
        store.create_run(
            run_id="agent-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        for arm_id, model in (("opus", "m-big"), ("sonnet", "m-small")):
            store.add_arm(
                EvalArm("agent-run", arm_id, HASH, "fake", "1.0", None, None, model, "{}")
            )
        for arm_id in ARMS_OF():
            for name, row in TASKS.items():
                (trial,) = store.plan_trials("agent-run", [(arm_id, name, 0)])
                passed = row[1] if arm_id == "opus" else row[2]
                store.finish_trial(
                    trial.trial_id, Outcome.PASSED if passed else Outcome.FAILED_TESTS
                )
        with cat.transaction() as c:
            for arm_id, wall in WALLS.items():
                c.execute(
                    "UPDATE eval_trials SET agent_wall_seconds = ? WHERE arm_id = ?", (wall, arm_id)
                )
        store.set_run_status("agent-run", "finished")

        entries = read_results_text(
            json.dumps(
                {
                    "results": [
                        {
                            "task_id": name,
                            "passed": bool(row[3]),
                            "active_seconds": row[4],
                        }
                        for name, row in TASKS.items()
                        if row[3] is not None
                    ]
                }
            )
        )
        baseline_run = record_baseline(
            store, cat, config, select_tasks(cat, config), entries, label="a person"
        )
    return cat_dir, baseline_run


def _seed_six(tmp_path: Path, *, human_passed: bool, count: int = 6) -> tuple[Path, str]:
    """A catalog of tasks and the eval config over it, with a human baseline that passed
    ``human_passed`` of all of them; returns the catalog dir and the baseline's id."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for number in range(count):
            name = f"github:acme/repo:{400 + number}"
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
                    difficulty=Difficulty("s", EASY, 15, "estimated"),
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
        import yaml

        (tmp_path / "assay-eval.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "catalog": f"file://{cat_dir}",
                    "workdir": "/tmp/assay-scorecard-work",
                    "epochs": 1,
                    "stats": {"bootstrap": 50},
                    "budget": {"max_trials": 200, "max_wall_hours": 1},
                    "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                    "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
                }
            ),
            encoding="utf-8",
        )
        config = parse_eval_config(
            yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
        )
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks

        store = EvalStore(cat)
        entries = read_results_text(
            json.dumps(
                {
                    "results": [
                        {
                            "task_id": f"github:acme/repo:{400 + number}",
                            "passed": human_passed,
                            "active_seconds": 60.0,
                        }
                        for number in range(count)
                    ]
                }
            )
        )
        baseline = record_baseline(
            store, cat, config, select_tasks(cat, config), entries, label="the person"
        )
    return cat_dir, baseline


def test_the_call_of_an_arm_that_sweeps_the_human_is_better_and_of_one_that_could_not(
    tmp_path: Path,
) -> None:
    """An arm that passes every task the human failed is better; an arm whose gap is real
    but wider than what its differences could have detected is insufficient."""
    cat_dir, _ = _seed_six(tmp_path, human_passed=False, count=8)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        tasks = [one.task_id for one in select_tasks(cat, config).tasks]
        store.create_run(
            run_id="call-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        for arm_id in ("great", "mixed"):
            store.add_arm(EvalArm("call-run", arm_id, HASH, "fake", "1.0", None, None, "m1", "{}"))
        for arm_id, task, epoch, passed in (
            [("great", name, 0, True) for name in tasks[:7]]
            + [("great", tasks[7], number, "regr") for number in range(2, 5)]
            + [("great", tasks[7], number, number < 2) for number in range(2)]
            + [("mixed", name, 0, True) for name in tasks[:3]]
            + [("mixed", name, number, False) for name in tasks[3:] for number in range(1, 20)]
            + [("mixed", name, 0, True) for name in tasks[3:]]
        ):
            (trial,) = store.plan_trials("call-run", [(arm_id, task, epoch)])
            outcome = (
                Outcome.PASSED
                if passed is True
                else (Outcome.REGRESSION if passed == "regr" else Outcome.FAILED_TESTS)
            )
            store.finish_trial(trial.trial_id, outcome)
        store.set_run_status("call-run", "finished")
        report = build_report(store, "call-run", catalog=cat, config=config)
    said = render_text(report)
    # The arm's row reads the mean, not a rounded count of tasks: 7.4 of 8 tasks is
    # 0.925, and "7 of 8" beside 92.5% would lie by half a task.
    assert "mean 0.925 of 1 over 8 tasks = 92.5%" in said
    carried = json.loads(render_json(report))
    paired = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["paired"]}
    # The arm's own cell is read as the scores were taken: seven tasks of 1 and one of
    # 2 of its 5 epochs, three of the misses regressions, so the rate is 7.4 of 8 and
    # the regressions are counted as they ran. The crash-adjusted rate of the mixed arm is 3.25
    # of 8, its crashes being none.
    cells = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["cells"]}
    assert cells["great"]["pass_rate"] == pytest.approx(7.4 / 8)
    assert cells["great"]["regressions"] == 3
    assert cells["mixed"]["crash_adjusted"] == pytest.approx(3.25 / 8)
    # great: d = -1 five times and -0.6 once, the exact sign-flip says p = 1/32 and the
    # gap of -0.93 is wider than what that spread could have detected: better. mixed:
    # d = -1 twice and -1/10 four times, p = 1/32 too, but the gap of -0.4 is narrower
    # than what differences of that spread could have detected: insufficient.
    assert paired["great"]["call"] == "better"
    assert paired["mixed"]["call"] == "insufficient"


def test_the_call_of_an_arm_the_human_sweeps_is_worse(tmp_path: Path) -> None:
    cat_dir, _ = _seed_six(tmp_path, human_passed=True, count=8)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        tasks = [one.task_id for one in select_tasks(cat, config).tasks]
        store.create_run(
            run_id="call-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("call-run", "awful", HASH, "fake", "1.0", None, None, "m1", "{}"))
        for name in tasks:
            (trial,) = store.plan_trials("call-run", [("awful", name, 0)])
            store.finish_trial(trial.trial_id, Outcome.FAILED_TESTS)
        store.set_run_status("call-run", "finished")
        report = build_report(store, "call-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    paired = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["paired"]}
    assert paired["awful"]["call"] == "worse"


def ARMS_OF() -> tuple[str, ...]:
    return ("opus", "sonnet")


def _cfg(tmp_path: Path) -> EvalConfig:
    import yaml

    return parse_eval_config(
        yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
    )


def test_the_scorecard_holds_the_hand_computed_numbers(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline
        )

    said = render_text(report)
    assert "Scorecard" in said
    # every suite is said with how many tasks it holds.
    assert "all (5 tasks)" in said
    assert "under_15_min (3 tasks)" in said
    assert "over_1_hr (2 tasks)" in said
    # the whole set: opus passes t0, t1 and t3 — 3 of 5; sonnet t0, t2 and t4 — 3 of 5;
    # the human passes t0 and t3 of the three it holds — 2 of 3
    assert "opus: pass 3 of 5" in said
    assert "sonnet: pass 3 of 5" in said
    assert "human: pass 2 of 3" in said
    # the tiers: easy t0..t2, hard t3..t4
    assert "opus: pass 2 of 3" in said  # easy
    assert "opus: pass 1 of 2" in said  # hard
    # the paired difference of opus against the human on the tasks both hold: the human
    # passes t0 and t3, opus passes all three, so mean(s_human - s_opus) = 1/3
    with FileCatalog(cat_dir) as cat:
        (comparison,) = [
            one
            for one in compare(
                EvalStore(cat),
                "agent-run:opus",
                f"{baseline}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
    assert comparison.delta is not None
    assert f"{comparison.delta * 100:+.1f} points" in said
    assert comparison.verdict in said


def test_the_scorecards_paired_difference_matches_the_comparison_verdict(
    tmp_path: Path,
) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline
        )
        (comparison,) = [
            one
            for one in compare(
                EvalStore(cat),
                "agent-run:opus",
                f"{baseline}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
    carried = json.loads(render_json(report))
    paired = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["paired"]}
    assert paired["opus"]["delta"] == comparison.delta
    assert comparison.ci is not None
    assert paired["opus"]["ci"] == list(comparison.ci)
    assert paired["opus"]["call"] == "tie"


def test_the_ratio_of_the_working_time_to_the_human_active_time(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline
        )
    said = render_text(report)
    # on the tasks both hold, opus works 30 a trial (median 30) and the human 60 and 120
    # (median 90): the ratio is 30/90; sonnet works 45: 45/90 = 0.5. On the easy tier the
    # human holds a time on one task only, and the missing one is no zero: 45/60 = 0.75.
    assert "; time ratio 0.3333" in said
    assert "; time ratio 0.5000" in said
    assert "; time ratio 0.7500" in said


def test_no_baseline_asked_for_prints_no_human_column(tmp_path: Path) -> None:
    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=False
        )
    said = render_text(report)
    assert "no baseline asked for" in said
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] is None
    assert all(one["arm_id"] != "human" for one in carried["scorecard"]["suites"][0]["cells"])


def test_no_paired_rows_is_no_family_and_no_error(tmp_path: Path) -> None:
    """A run with no baseline has no paired rows: the Holm family is empty, nothing
    raises, and the paired list is empty."""
    cat_dir, _ = _seed_many(tmp_path, count=4, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks, task_set_hash

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="solo-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("solo-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("solo-run", [("arm-a", name, 0) for name in names])
        for trial in planned:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("solo-run", "finished")
        report = build_report(store, "solo-run", catalog=cat, config=config, baseline=False)
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["suites"][0]["paired"] == []


def test_a_config_of_one_permutation_flips_the_call(tmp_path: Path) -> None:
    """A config held to one permutation and more than 16 non-zero differences: the
    sign-flip test runs its Monte-Carlo form with one draw, and the call flips from
    tie to a direction — the config is read, not a default."""
    import statistics

    from assay.eval.compare import BETTER, BETTER_BUT_UNDERPOWERED, TIE, decide_verdict
    from assay.eval.paired import sign_flip_test
    from assay.eval.report import _valid_scores

    cat_dir, baseline = _seed_many(tmp_path, count=24, human_passed=False)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        import yaml

        doc = yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
        doc["stats"]["permutations"] = 1
        (tmp_path / "assay-eval.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        config = parse_eval_config(
            yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
        )
        assert config.stats.permutations == 1
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        plan = []
        for number, name in enumerate(names):
            passed_of_three = number % 3
            for epoch in range(3):
                plan.append(
                    (
                        name,
                        epoch,
                        Outcome.PASSED if epoch < passed_of_three else Outcome.FAILED_TESTS,
                    )
                )
        _agent_with_epochs(cat_dir, tmp_path, run_id="perm-run", arm_id="arm-a", plan=plan, seed=33)
        report = build_report(store, "perm-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    suite = carried["scorecard"]["suites"][0]
    (row,) = suite["paired"]
    from assay.catalog.store import FileCatalog as FC
    from assay.eval.store import EvalStore as ES

    with FC(cat_dir) as cat:
        store = ES(cat)
        trials = store.trials("perm-run")
        human_trials = store.trials(baseline)
        scores = _valid_scores(trials)
        human_scores = _valid_scores(human_trials)
        common = sorted(set(scores) & set(human_scores))
        d = [human_scores[one] - scores[one] for one in common]
    assert len(d) > 16  # the Monte-Carlo path
    p_raw = sign_flip_test(d, draws=1, seed=33)
    mde_value = (1.959964 + 0.841621) * statistics.pstdev(d) / (len(d) ** 0.5)
    delta = sum(d) / len(d)
    verdict, _side = decide_verdict(delta, row["ci"], p_raw, mde_value)
    want_call = (
        "worse"
        if verdict == BETTER and _side == "b"
        else (
            "better"
            if verdict == BETTER
            else ("insufficient" if verdict == BETTER_BUT_UNDERPOWERED else TIE)
        )
    )
    assert row["call"] == want_call


def test_the_scorecards_call_is_holm_doubled_as_the_comparisons_are(
    tmp_path: Path,
) -> None:
    """Two arms sweep a human that failed all six: each raw p is 1/32, and Holm across
    the family of the two doubles it past the level — `assay eval compare` calls the
    pair a tie at the adjusted p, and so does the scorecard."""
    cat_dir, baseline = _seed_six(tmp_path, human_passed=False)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.compare import compare
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        tasks = [one.task_id for one in select_tasks(cat, config).tasks]
        store.create_run(
            run_id="call-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        for arm_id in ("arm-a", "arm-b"):
            store.add_arm(EvalArm("call-run", arm_id, HASH, "fake", "1.0", None, None, "m1", "{}"))
            planned = store.plan_trials("call-run", [(arm_id, name, 0) for name in tasks])
            for trial in planned:
                store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("call-run", "finished")

        held = compare(
            store,
            "call-run:arm-a",
            "call-run:arm-b",
            f"{baseline}:human",
            catalog=cat,
            config=config,
        ).comparisons
        (mine,) = [
            one
            for one in held
            if str(one.a) == "call-run:arm-a" and str(one.b) == f"{baseline}:human"
        ]
        assert mine.p_adjusted == pytest.approx(3 * 2 / 64)
        assert mine.verdict == "tie"

        report = build_report(store, "call-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    paired = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["paired"]}
    assert paired["arm-a"]["call"] == mine.verdict
    assert paired["arm-b"]["call"] == mine.verdict


def _seed_many(tmp_path: Path, *, count: int, human_passed: bool) -> tuple[Path, str]:
    """A catalog of ``count`` tasks and the eval config over it, with a human baseline
    that passed ``human_passed`` of all of them."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for number in range(count):
            name = f"github:acme/repo:{600 + number}"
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
        import yaml

        (tmp_path / "assay-eval.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "catalog": f"file://{cat_dir}",
                    "workdir": "/tmp/assay-scorecard-work",
                    "epochs": 1,
                    "stats": {"bootstrap": 137, "permutations": 700},
                    "budget": {"max_trials": 400, "max_wall_hours": 1},
                    "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                    "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
                }
            ),
            encoding="utf-8",
        )
        config = parse_eval_config(
            yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
        )
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks

        store = EvalStore(cat)
        entries = read_results_text(
            json.dumps(
                {
                    "results": [
                        {
                            "task_id": f"github:acme/repo:{600 + number}",
                            "passed": human_passed,
                            "active_seconds": 60.0,
                        }
                        for number in range(count)
                    ]
                }
            )
        )
        baseline = record_baseline(
            store, cat, config, select_tasks(cat, config), entries, label="the person"
        )
    return cat_dir, baseline


def _agent_with_epochs(
    cat_dir: Path,
    tmp_path: Path,
    *,
    run_id: str,
    arm_id: str,
    plan: list[tuple[str, int, Outcome]],
    seed: int,
    blob: bytes | None = None,
) -> None:
    """A finished run of one arm whose trials are the plan, in order."""
    from assay.eval.tasks import select_tasks, task_set_hash

    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        all_tasks = select_tasks(cat, config).tasks
        store.create_run(
            run_id=run_id,
            config_hash=HASH,
            config_blob=cat.put_blob(blob if blob is not None else b"{}"),
            task_set_hash=task_set_hash(all_tasks),
            prompt_hash=HASH,
            seed=seed,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, "m1", "{}"))
        ordered = [(arm_id, task, epoch) for task, epoch, _outcome in plan]
        planned = store.plan_trials(run_id, ordered)
        for trial, (_task, _epoch, outcome) in zip(planned, plan, strict=True):
            store.finish_trial(trial.trial_id, outcome)
        store.set_run_status(run_id, "finished")


def test_the_numbers_are_taken_at_the_run_seed_and_the_run_counts(tmp_path: Path) -> None:
    """A run seeded 33 held to 137 resamples and 700 permutations: every interval and
    call the scorecard prints is the one those numbers give — not the defaults a seed
    of 11 and twenty thousand draws would."""
    import statistics

    from assay.eval.compare import BETTER, BETTER_BUT_UNDERPOWERED, TIE, decide_verdict
    from assay.eval.paired import paired_bootstrap_ci, sign_flip_test
    from assay.eval.report import _valid_scores
    from assay.eval.stats import cluster_bootstrap_ci

    cat_dir, baseline = _seed_many(tmp_path, count=24, human_passed=False)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        plan = []
        for number, name in enumerate(names):
            passed_of_three = number % 3
            for epoch in range(3):
                plan.append(
                    (
                        name,
                        epoch,
                        Outcome.PASSED if epoch < passed_of_three else Outcome.FAILED_TESTS,
                    )
                )
        _agent_with_epochs(
            cat_dir, tmp_path, run_id="seeded-run", arm_id="arm-a", plan=plan, seed=33
        )
        report = build_report(store, "seeded-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    suite = carried["scorecard"]["suites"][0]
    cell = suite["cells"][0]
    from assay.eval.report import load_blob_config, stats_settings
    from assay.eval.store import EvalStore as ES

    with FileCatalog(cat_dir) as cat:
        store = ES(cat)
        run = store.get_run("seeded-run")
        assert run is not None and run.seed == 33
        trials = store.trials("seeded-run")
        scores = _valid_scores(trials)
        human_trials = store.trials(baseline)
        human_scores = _valid_scores(human_trials)
        common = sorted(set(scores) & set(human_scores))
        d = [human_scores[one] - scores[one] for one in common]
        blob = load_blob_config(cat, run.config_blob)
        stored = stats_settings(blob, config)

    want_cell_ci = cluster_bootstrap_ci(scores, resamples=stored.bootstrap, seed=33)
    assert cell["ci"] == list(want_cell_ci)
    (row,) = suite["paired"]
    want_ci = paired_bootstrap_ci(d, resamples=stored.bootstrap, seed=33)
    assert row["ci"] == list(want_ci)
    delta = sum(d) / len(d)
    p_raw = sign_flip_test(d, draws=stored.permutations, seed=33)
    mde_value = (1.959964 + 0.841621) * statistics.pstdev(d) / (len(d) ** 0.5)
    verdict, side = decide_verdict(delta, row["ci"], p_raw, mde_value)
    want_call = (
        "worse"
        if verdict == BETTER and side == "b"
        else (
            "better"
            if verdict == BETTER
            else ("insufficient" if verdict == BETTER_BUT_UNDERPOWERED else TIE)
        )
    )
    assert row["call"] == want_call


def test_the_numbers_follow_the_config_the_run_stored(tmp_path: Path) -> None:
    """The run's stored config holds stats of its own: bootstrap 30 and 300 permutations,
    against a config at hand held to 137 and 700 — the scorecard reads the run's, as a
    comparison reads the first arm's."""
    import statistics

    from assay.eval.compare import BETTER, BETTER_BUT_UNDERPOWERED, TIE, decide_verdict
    from assay.eval.paired import paired_bootstrap_ci, sign_flip_test
    from assay.eval.report import _valid_scores

    cat_dir, baseline = _seed_many(tmp_path, count=24, human_passed=False)
    blob = json.dumps({"stats": {"bootstrap": 30, "permutations": 300}}).encode("utf-8")
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        plan = []
        for number, name in enumerate(names):
            passed_of_three = number % 3
            for epoch in range(3):
                plan.append(
                    (
                        name,
                        epoch,
                        Outcome.PASSED if epoch < passed_of_three else Outcome.FAILED_TESTS,
                    )
                )
        _agent_with_epochs(
            cat_dir, tmp_path, run_id="stored-run", arm_id="arm-a", plan=plan, seed=33, blob=blob
        )
        report = build_report(store, "stored-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    suite = carried["scorecard"]["suites"][0]
    (row,) = suite["paired"]
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        run = store.get_run("stored-run")
        assert run is not None
        trials = store.trials("stored-run")
        human_trials = store.trials(baseline)
        scores = _valid_scores(trials)
        human_scores = _valid_scores(human_trials)
        common = sorted(set(scores) & set(human_scores))
        d = [human_scores[one] - scores[one] for one in common]
    assert row["ci"] == list(paired_bootstrap_ci(d, resamples=30, seed=33))
    delta = sum(d) / len(d)
    p_raw = sign_flip_test(d, draws=300, seed=33)
    mde_value = (1.959964 + 0.841621) * statistics.pstdev(d) / (len(d) ** 0.5)
    verdict, side = decide_verdict(delta, row["ci"], p_raw, mde_value)
    want_call = (
        "worse"
        if verdict == BETTER and side == "b"
        else (
            "better"
            if verdict == BETTER
            else ("insufficient" if verdict == BETTER_BUT_UNDERPOWERED else TIE)
        )
    )
    assert row["call"] == want_call


def test_a_harness_crash_is_no_zero_in_the_crash_adjusted_rate(tmp_path: Path) -> None:
    cat_dir, _ = _seed_many(tmp_path, count=4, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        plan = [
            (names[0], 0, Outcome.PASSED),
            (names[0], 1, Outcome.HARNESS_CRASH),
            (names[1], 0, Outcome.PASSED),
        ]
        _agent_with_epochs(
            cat_dir, tmp_path, run_id="crash-run", arm_id="arm-a", plan=plan, seed=11
        )
        report = build_report(store, "crash-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    cells = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["cells"]}
    # the crash is dropped, not scored a zero against the task it belongs to
    assert cells["arm-a"]["crash_adjusted"] == pytest.approx(1.0)


def test_a_trial_with_half_the_token_counts_is_counted_whole_or_not_at_all(
    tmp_path: Path,
) -> None:
    cat_dir, _ = _seed_many(tmp_path, count=4, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks, task_set_hash

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="tokens-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("tokens-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("tokens-run", [("arm-a", name, 0) for name in names[:3]])
        store.finish_trial(planned[0].trial_id, Outcome.PASSED, input_tokens=100, output_tokens=50)
        store.finish_trial(planned[1].trial_id, Outcome.PASSED, input_tokens=70, output_tokens=None)
        store.finish_trial(planned[2].trial_id, Outcome.PASSED, input_tokens=None, output_tokens=30)
        store.set_run_status("tokens-run", "finished")
        report = build_report(store, "tokens-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    cells = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["cells"]}
    # a trial that reported half the counts is not summed half-way: only the whole
    # count (100 in, 50 out) is summed
    assert cells["arm-a"]["tokens"] == 150


def test_a_tier_named_all_is_not_doubled_and_an_unlabelled_task_is_said_so(
    tmp_path: Path,
) -> None:
    cat_dir, _ = _seed_many(tmp_path, count=4, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        # one task re-tiered to the literal name of the whole set, one unlabelled
        for target, tier in ((names[0], "all"), (names[1], None)):
            held = cat.get_record(target)
            assert held is not None
            cat.upsert_unique_record(_retiered(held, tier))
        store.create_run(
            run_id="tier-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("tier-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("tier-run", [("arm-a", name, 0) for name in names])
        for trial in planned:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("tier-run", "finished")
        report = build_report(store, "tier-run", catalog=cat, config=config)
    said = render_text(report)
    assert said.count("all (") == 1
    assert "unlabelled (" in said


def _retiered(record: TaskRecord, tier: str | None) -> TaskRecord:
    """The task record with another tier: the human bucket named, or none."""
    from dataclasses import replace as dc_replace

    held = record.difficulty
    return dc_replace(
        record,
        difficulty=Difficulty(held.size, tier, held.human_minutes, held.human_origin),
    )


def test_a_task_the_tier_lookup_lacks_is_said_under_the_tier_unlabelled(
    tmp_path: Path,
) -> None:
    """A trial of a task the tier lookup does not hold — the store plans a trial of a
    task id the catalog never held — stands in the scorecard under the tier named
    exactly ``unlabelled``, as JSON and as text.

    Kills ``assay.eval.report.x__scorecard__mutmut_25`` and
    ``assay.eval.report.x__scorecard__mutmut_26``, which change the default the
    scorecard's tier gathering takes for a task the lookup lacks: every task a catalog
    holds is labelled by the lookup, so the default is read for no task it holds.
    """
    cat_dir, _ = _seed_many(tmp_path, count=2, human_passed=True)
    ghost = "github:acme/ghost:1"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks, task_set_hash

        assert cat.get_record(ghost) is None
        store.create_run(
            run_id="ghost-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("ghost-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("ghost-run", [("arm-a", ghost, 0)])
        for trial in planned:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("ghost-run", "finished")
        report = build_report(store, "ghost-run", catalog=cat, config=config, baseline=False)
    carried = json.loads(render_json(report))
    assert [one["suite"] for one in carried["scorecard"]["suites"]] == ["all", "unlabelled"]
    said = render_text(report)
    assert "\n  unlabelled (1 tasks)\n" in said


def test_a_cell_counts_only_the_done_trials_that_carry_an_outcome(
    tmp_path: Path,
) -> None:
    """One cell of the scorecard is built from finished trials alone: a trial that is
    not done yet carries an outcome, and a trial that is done and carries none, count
    for nothing — a cell over one done trial that passed holds n of 1 and a rate of
    1.0, whatever else the store held beside it.

    Kills ``assay.eval.report.x__cell_of__mutmut_2@b83d2697``, which joins the two
    clauses of the finished filter with "or", so that the not-done trial with an
    outcome and the done trial without one are counted (the rate falls to 2 of 3).
    """
    from assay.eval.report import _cell_of
    from assay.eval.store import EvalTrial

    cat_dir, _ = _seed_many(tmp_path, count=1, human_passed=True)
    task = "github:acme/repo:600"
    trials = (
        EvalTrial("t1", "cell-run", "arm-a", task, 0, "done", Outcome.PASSED.value),
        EvalTrial("t2", "cell-run", "arm-a", task, 1, "running", Outcome.PASSED.value),
        EvalTrial("t3", "cell-run", "arm-a", task, 2, "done", None),
    )
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        cell = _cell_of(
            "arm-a",
            trials,
            {},
            cat,
            EvalStore(cat),
            bootstrap=2,
            seed=11,
        )
    assert cell.n == 1
    assert cell.pass_rate == 1.0
    assert cell.crash_adjusted == 1.0


def test_the_report_builds_without_a_catalog_when_the_costs_come_by_hand(
    tmp_path: Path,
) -> None:
    cat_dir, baseline = _seed_many(tmp_path, count=4, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        from assay.eval.tasks import select_tasks, task_set_hash

        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="nocat-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("nocat-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("nocat-run", [("arm-a", name, 0) for name in names])
        for trial in planned:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("nocat-run", "finished")
        costs = {t.trial_id: 0.5 for t in planned}
        report = build_report(store, "nocat-run", catalog=None, config=config, costs=costs)
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] == baseline


def test_an_excluded_trial_is_left_out_of_the_valid_scores(tmp_path: Path) -> None:
    """A done trial whose outcome the config excludes is left out of the per-task
    scores: the task's valid score is the mean of what passed, not of every trial."""
    from assay.eval.report import _valid_scores
    from assay.eval.store import EvalArm, EvalStore
    from assay.eval.tasks import select_tasks, task_set_hash

    cat_dir, _ = _seed_many(tmp_path, count=2, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="vs-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(all_tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("vs-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "vs-run",
            [("arm-a", names[0], 0), ("arm-a", names[0], 1), ("arm-a", names[1], 0)],
        )
        # one task: one PASSED and one INFRA_ERROR — the valid score is 1.0 over one trial
        store.finish_trial(planned[0].trial_id, Outcome.PASSED)
        store.finish_trial(planned[1].trial_id, Outcome.INFRA_ERROR)
        store.finish_trial(planned[2].trial_id, Outcome.PASSED)
        scores = _valid_scores(store.trials("vs-run"))
        assert scores[names[0]] == pytest.approx(1.0)
        # the task holds one score, not two (the excluded trial is no zero)
        assert scores[names[1]] == pytest.approx(1.0)


def test_an_excluded_trial_before_a_valid_one_does_not_stop_the_list(
    tmp_path: Path,
) -> None:
    """The excluded trials come in store order: one before a valid one does not end
    the list — the task still holds its valid score."""
    from assay.eval.report import _valid_scores
    from assay.eval.store import EvalArm, EvalStore
    from assay.eval.tasks import select_tasks, task_set_hash

    cat_dir, _ = _seed_many(tmp_path, count=1, human_passed=True)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="order-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(all_tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("order-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "order-run",
            [("arm-a", names[0], 0), ("arm-a", names[0], 1), ("arm-a", names[0], 2)],
        )
        # store order: INFRA first, then PASSED, then FAILED
        store.finish_trial(planned[0].trial_id, Outcome.INFRA_ERROR)
        store.finish_trial(planned[1].trial_id, Outcome.PASSED)
        store.finish_trial(planned[2].trial_id, Outcome.FAILED_TESTS)
        scores = _valid_scores(store.trials("order-run"))
        # the valid score is the mean of the two non-excluded trials
        assert scores[names[0]] == pytest.approx(0.5)


def test_the_scorecards_json_keys_are_the_ones_it_has_always_carried(
    tmp_path: Path,
) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline
        )
    carried = json.loads(render_json(report))
    suite = carried["scorecard"]["suites"][0]
    assert sorted(suite) == ["cells", "n_tasks", "paired", "suite"]
    cell = suite["cells"][0]
    assert sorted(cell) == [
        "arm_id",
        "ci",
        "cost",
        "crash_adjusted",
        "median_working",
        "n",
        "pass_rate",
        "regressions",
        "tokens",
        "tool_calls",
    ]
    # The interval is the list the cell carried, not a stand-in for one.
    assert cell["ci"] is not None
    paired = suite["paired"][0]
    assert sorted(paired) == ["arm_id", "call", "ci", "delta", "ratio"]
    assert paired["ci"] is not None


def test_a_median_of_an_even_count_is_the_mean_of_the_middle_two() -> None:
    from assay.eval.report import _median

    assert _median((1.0, 2.0, 3.0, 4.0)) == 2.5
    assert _median((4.0, 1.0, 3.0, 2.0)) == 2.5
    assert _median((2.0, 4.0)) == 3.0
    assert _median((5.0,)) == 5.0


def test_a_time_of_zero_is_not_measured(tmp_path: Path) -> None:
    from assay.eval.report import time_ratio

    assert time_ratio(30.0, 0.0) == "NA"
    assert time_ratio(0.0, 30.0) == "NA"


def test_a_baseline_of_another_cohort_is_paired_unmatched(tmp_path: Path) -> None:
    """A baseline whose task set differs from the run's (it shares one task id) is not
    paired: the paired row says unmatched, as `assay eval compare` refuses the same
    pair."""
    from assay.eval.store import EvalArm, EvalStore
    from assay.eval.tasks import select_tasks, task_set_hash

    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(tmp_path)
        store = EvalStore(cat)
        all_tasks = select_tasks(cat, config).tasks
        names = [one.task_id for one in all_tasks]
        store.create_run(
            run_id="cross-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(all_tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("cross-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("cross-run", [("arm-a", name, 0) for name in names])
        for trial in planned:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("cross-run", "finished")
        # A baseline of another task set — recorded by hand with a different hash
        cross_baseline = "cross-baseline"
        store.create_run(
            run_id=cross_baseline,
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash="sha256:" + "c" * 64,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json.dumps(
                {
                    "label": "narrow",
                    "by": None,
                    "at": "2026-12-19T09:00:00+00:00",
                    "tasks": 1,
                    "passed": 1,
                }
            ),
        )
        store.add_arm(
            EvalArm(cross_baseline, "human", HASH, "human", "", None, None, "human", "{}")
        )
        (t,) = store.plan_trials(cross_baseline, [("human", names[0], 0)])
        store.finish_trial(t.trial_id, Outcome.PASSED)
        # The baseline's task_set_hash differs: only one task shared.
        with pytest.raises(EvalStoreError, match="another task set"):
            build_report(store, "cross-run", catalog=cat, config=config, baseline=cross_baseline)


def test_a_baseline_named_that_was_set_aside_is_refused(tmp_path: Path) -> None:
    from assay.eval.store import EvalStoreError

    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        store.supersede(baseline, reason="recorded twice", by="agent-run")
        with pytest.raises(EvalStoreError, match="set aside"):
            build_report(store, "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline)


def test_a_baseline_named_that_is_not_there_is_refused_saying_so(tmp_path: Path) -> None:
    from assay.eval.store import EvalStoreError

    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        with pytest.raises(EvalStoreError, match="no baseline run"):
            build_report(
                EvalStore(cat),
                "agent-run",
                catalog=cat,
                config=_cfg(tmp_path),
                baseline="no-such-run",
            )


def test_a_broken_trial_is_left_out_of_the_scores_and_does_not_stop_the_rest(
    tmp_path: Path,
) -> None:
    """A task whose trials include one the infra broke is scored on what passed of it —
    the broken trial is no zero — and a broken task does not stop the tasks behind it."""
    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        tasks = [one.task_id for one in select_tasks(cat, config).tasks]
        store.create_run(
            run_id="excl-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("excl-run", "arm-x", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "excl-run",
            [
                ("arm-x", tasks[0], 0),
                ("arm-x", tasks[0], 1),
                ("arm-x", tasks[1], 0),
                ("arm-x", tasks[2], 0),
            ],
        )
        store.finish_trial(planned[0].trial_id, Outcome.PASSED)
        store.finish_trial(planned[1].trial_id, Outcome.INFRA_ERROR)
        store.finish_trial(planned[2].trial_id, Outcome.PASSED)
        store.finish_trial(planned[3].trial_id, Outcome.GRADER_ERROR)
        store.set_run_status("excl-run", "finished")
        report = build_report(store, "excl-run", catalog=cat, config=config, baseline=False)
    carried = json.loads(render_json(report))
    cells = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["cells"]}
    # task-0 scored on its one valid trial of two, task-1 passed, task-2 broke and is
    # left out: two tasks of scores, each 1.0.
    assert cells["arm-x"]["pass_rate"] == pytest.approx(1.0)
    assert cells["arm-x"]["n"] == 2


def test_the_default_baseline_is_the_newest_of_the_same_task_set(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks

        entries = read_results_text(
            json.dumps({"results": [{"task_id": "github:acme/repo:301", "passed": False}]})
        )
        second = record_baseline(
            EvalStore(cat),
            cat,
            _cfg(tmp_path),
            select_tasks(cat, _cfg(tmp_path)),
            entries,
            label="another person",
        )
        report = build_report(EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path))
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] == second
    _ = baseline


def test_the_default_baseline_of_another_task_set_stands_not(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="other-cohort",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash="sha256:" + "b" * 64,
            prompt_hash="sha256:" + "c" * 64,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json.dumps(
                {
                    "label": "another cohort",
                    "by": None,
                    "at": "2026-12-19T09:00:00+00:00",
                    "tasks": 1,
                    "passed": 1,
                }
            ),
        )
        store.add_arm(
            EvalArm("other-cohort", "human", HASH, "human", "", None, None, "human", "{}")
        )
        report = build_report(store, "agent-run", catalog=cat, config=_cfg(tmp_path))
    carried = json.loads(render_json(report))
    # The newer baseline of another cohort is not the run's baseline: the task set is.
    assert carried["scorecard"]["baseline"] == baseline
    assert carried["scorecard"]["asked"] is True
    # Against that other cohort the pair is unmatched, and says the task set alone: the
    # human is given neither the prompt nor the setup, so nothing else is read across.
    with FileCatalog(cat_dir) as cat:
        from assay.eval.compare import compare

        store = EvalStore(cat)
        (cross,) = [
            one
            for one in compare(
                store, "agent-run:opus", "other-cohort:human", catalog=cat, config=_cfg(tmp_path)
            ).comparisons
        ]
        assert cross.unmatched_reason is not None
        assert cross.unmatched_reason.startswith("task-set hashes differ")
        assert "prompt-template" not in cross.unmatched_reason
        # Two baselines are not ranked against each other, and are said so.
        (people,) = [
            one
            for one in compare(
                store,
                f"{baseline}:human",
                "other-cohort:human",
                catalog=cat,
                config=_cfg(tmp_path),
            ).comparisons
        ]
        assert people.unmatched_reason == "two human arms are not ranked against each other"


def test_an_arm_of_a_run_that_is_not_there_is_said_before_anything_is_opened(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from assay.eval.run import run_compare

    cat_dir, _ = _seed(tmp_path)
    config = _cfg(tmp_path)
    assert run_compare(config, ["no-such-run:arm-a"]) == 1
    assert "compare needs two arms" in capsys.readouterr().err


def test_a_baseline_named_by_the_run_is_said_to_be_asked_for(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(
            EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path), baseline=baseline
        )
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] == baseline
    assert carried["scorecard"]["asked"] is True


def test_no_baseline_recorded_is_asked_for_and_said(tmp_path: Path) -> None:
    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        with cat.transaction() as conn:
            conn.execute("DELETE FROM eval_runs WHERE baseline_json IS NOT NULL")
        report = build_report(EvalStore(cat), "agent-run", catalog=cat, config=_cfg(tmp_path))
    said = render_text(report)
    assert "no baseline of the same task set is recorded" in said
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["asked"] is True


def test_a_set_aside_baseline_stands_down_and_an_older_one_is_read(
    tmp_path: Path,
) -> None:
    cat_dir, first = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from io import StringIO

        from assay.eval.baseline import record_baseline
        from assay.eval.run import run_compare
        from assay.eval.tasks import select_tasks

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        entries = read_results_text(
            json.dumps({"results": [{"task_id": "github:acme/repo:301", "passed": False}]})
        )
        second = record_baseline(
            store, cat, config, select_tasks(cat, config), entries, label="again"
        )
        store.supersede(second, reason="recorded twice", by="agent-run")
        report = build_report(store, "agent-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] == first
    # The comparison reads the same way: the standing baseline, not the set-aside one.
    held = StringIO()
    assert run_compare(config, ["agent-run:opus"], stream=held) == 0


def test_a_baseline_run_names_no_other_run_as_its_baseline(tmp_path: Path) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks

        entries = read_results_text(
            json.dumps({"results": [{"task_id": "github:acme/repo:301", "passed": False}]})
        )
        record_baseline(
            EvalStore(cat),
            cat,
            _cfg(tmp_path),
            select_tasks(cat, _cfg(tmp_path)),
            entries,
            label="another person",
        )
        report = build_report(EvalStore(cat), baseline, catalog=cat, config=_cfg(tmp_path))
    carried = json.loads(render_json(report))
    # A baseline's own scorecard compares nothing, so it names no run as its baseline.
    assert carried["scorecard"]["baseline"] is None
    assert all(one["paired"] == [] for one in carried["scorecard"]["suites"])


# --- what is no baseline to a reading -------------------------------------------------------------

_TOO_FEW = "assay: compare needs two arms or more (--a RUN:ARM --b RUN:ARM)\n"
_THEIRS = {
    "results": [
        {"task_id": name, "passed": bool(row[3])}
        for name, row in TASKS.items()
        if row[3] is not None
    ]
}


def _record_cut_short(
    store: EvalStore,
    cat: FileCatalog,
    config: EvalConfig,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: int,
) -> str:
    """Record a baseline of the three tasks the seed's person attempted, with the process
    dying before its ``before``-th trial is written; the id of the run it leaves, which is
    the store's newest."""
    from assay.eval.baseline import record_baseline
    from assay.eval.tasks import select_tasks

    finish = store.finish_trial
    written: list[str] = []

    def dying(trial_id: str, *args: Any, **kept: Any) -> Any:
        written.append(trial_id)
        if len(written) == before:
            raise KeyboardInterrupt("the process dies mid-record")
        return finish(trial_id, *args, **kept)

    monkeypatch.setattr(store, "finish_trial", dying)
    with pytest.raises(KeyboardInterrupt):
        record_baseline(
            store,
            cat,
            config,
            select_tasks(cat, config),
            read_results_text(json.dumps(_THEIRS)),
            label="cut short",
        )
    monkeypatch.setattr(store, "finish_trial", finish)
    # The store lists the newest run first; this one was made after the seed's, and its
    # recording stopped where the process did.
    (newest, *older) = store.list_runs()
    assert newest.created_at > max(one.created_at for one in older)
    assert len(written) == before
    return newest.run_id


def _a_record_on_a_run_of_no_arm(
    store: EvalStore, cat: FileCatalog, run_id: str, task_set: str
) -> None:
    """A finished run that carries a baseline's record and holds no arm at all: a row a
    host can write by hand, and what a recording left between its first write and its
    second while the first wrote the run ``finished``."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=cat.put_blob(b"{}"),
        task_set_hash=task_set,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend="human",
        budget_json="{}",
        assay_version="0.1.0",
        status="finished",
        baseline_json=json.dumps(
            {"label": "a person", "by": None, "at": NOW.isoformat(), "tasks": 3, "passed": 2}
        ),
    )


def _human_cells(carried: dict[str, Any]) -> list[dict[str, Any]]:
    """The scorecard's cells of the human column, over its suites."""
    return [
        cell
        for suite in carried["scorecard"]["suites"]
        for cell in suite["cells"]
        if cell["arm_id"] == "human"
    ]


def _the_commands_say_no_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], config: EvalConfig
) -> None:
    """`assay eval report` of the agent run names no baseline, in its text and in its JSON,
    and `assay eval compare` of one arm is refused as it is with none standing."""
    the_config = str(tmp_path / "assay-eval.yaml")
    assert cli.main(["eval", "report", "agent-run", "--config", the_config]) == 0
    assert "no baseline of the same task set is recorded" in capsys.readouterr().out
    assert cli.main(["eval", "report", "agent-run", "--config", the_config, "--json"]) == 0
    carried = json.loads(capsys.readouterr().out)
    assert (carried["scorecard"]["baseline"], carried["scorecard"]["asked"]) == (None, True)
    assert _human_cells(carried) == []
    assert cli.main(["eval", "compare", "--config", the_config, "--a", "agent-run:opus"]) == 1
    said = capsys.readouterr()
    assert (said.out, said.err) == ("", _TOO_FEW)


def test_a_baseline_whose_recording_was_cut_short_stands_down_and_an_older_one_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording the process left is the store's newest run, and no baseline: a report
    of the agent run scores its arms against the older baseline that finished, as it does
    against an older one beside a set-aside one. A comparison of one arm pairs with that
    older baseline's arm, and not with a person who attempted a third of the tasks."""
    cat_dir, first = _seed(tmp_path)
    config = _cfg(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        _record_cut_short(store, cat, config, monkeypatch, before=2)
        report = build_report(store, "agent-run", catalog=cat, config=config)
        from assay.eval.run import run_compare

        held = StringIO()
        assert run_compare(config, ["agent-run:opus"], stream=held) == 0
    carried = json.loads(render_json(report))
    assert carried["scorecard"]["baseline"] == first
    assert carried["scorecard"]["asked"] is True
    assert held.getvalue().startswith(f"compare: agent-run:opus (a) vs {first}:human (b)")


def test_where_only_a_cut_short_recording_stands_a_report_and_a_comparison_read_no_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the baseline that finished set aside, a cut-short recording is the only run
    carrying a record. The agent run's report then names no baseline and prints no human
    column, and one arm is too few for a comparison, as where no baseline was ever
    recorded."""
    cat_dir, first = _seed(tmp_path)
    config = _cfg(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        store.supersede(first, reason="recorded again", at=NOW)
        cut = _record_cut_short(store, cat, config, monkeypatch, before=2)
        report = build_report(store, "agent-run", catalog=cat, config=config)
    assert cut != first
    assert "no baseline of the same task set is recorded" in render_text(report)
    carried = json.loads(render_json(report))
    assert (carried["scorecard"]["baseline"], carried["scorecard"]["asked"]) == (None, True)
    assert _human_cells(carried) == []
    _the_commands_say_no_baseline(tmp_path, capsys, config)


def test_a_cut_short_recording_whose_arm_is_named_is_refused_as_a_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Named as the baseline to read, a run whose recording was cut short is refused in a
    line saying why, and nothing is scored against it: its record counts every task the
    file named, and not the trials that were written."""
    cat_dir, _ = _seed(tmp_path)
    config = _cfg(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        cut = _record_cut_short(store, cat, config, monkeypatch, before=2)
        with pytest.raises(EvalStoreError) as raised:
            build_report(store, "agent-run", catalog=cat, config=config, baseline=cut)
    refused = f"run {cut!r} did not finish, so it is not read as a baseline"
    assert str(raised.value) == refused
    the_config = str(tmp_path / "assay-eval.yaml")
    assert cli.main(["eval", "report", "agent-run", "--config", the_config, "--baseline", cut]) == 1
    assert capsys.readouterr().err == f"assay: {refused}\n"


def test_a_record_on_a_run_that_holds_no_human_arm_is_no_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record and the arm are read together. A run that carries the record and holds
    no arm, finished though it is, is refused where it is named, stands in no report and
    breaks no comparison of two agent arms."""
    cat_dir, first = _seed(tmp_path)
    config = _cfg(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        store.supersede(first, reason="recorded again", at=NOW)
        agent = store.get_run("agent-run")
        assert agent is not None
        _a_record_on_a_run_of_no_arm(store, cat, "armless", agent.task_set_hash)
        with pytest.raises(EvalStoreError) as raised:
            build_report(store, "agent-run", catalog=cat, config=config, baseline="armless")
        report = build_report(store, "agent-run", catalog=cat, config=config)
        from assay.eval.run import run_compare

        held = StringIO()
        assert run_compare(config, ["agent-run:opus", "agent-run:sonnet"], stream=held) == 0
    assert str(raised.value) == "run 'armless' has no arm 'human', so it is not read as a baseline"
    carried = json.loads(render_json(report))
    assert (carried["scorecard"]["baseline"], carried["scorecard"]["asked"]) == (None, True)
    assert _human_cells(carried) == []
    assert capsys.readouterr().err == ""
    # the two arms named and no third: one pair, and the human's arm is not of it
    assert held.getvalue().count("compare: ") == 1
    assert held.getvalue().startswith("compare: agent-run:opus (a) vs agent-run:sonnet (b)")
    assert ":human" not in held.getvalue()
    _the_commands_say_no_baseline(tmp_path, capsys, config)


def test_the_call_of_fractional_scores_is_the_test_compare_runs(tmp_path: Path) -> None:
    cat_dir, _ = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        from assay.eval.baseline import record_baseline
        from assay.eval.tasks import select_tasks, task_set_hash

        config = _cfg(tmp_path)
        store = EvalStore(cat)
        tasks = select_tasks(cat, config).tasks
        held = [one.task_id for one in tasks][:4]
        store.create_run(
            run_id="frac-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("frac-run", "arm-f", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials("frac-run", [("arm-f", name, 0) for name in held])
        planned += store.plan_trials("frac-run", [("arm-f", name, 1) for name in held])
        planned += store.plan_trials("frac-run", [("arm-f", name, 2) for name in held])
        # The arm passes the first of its three epochs on every task: every score a third.
        for number, trial in enumerate(planned):
            store.finish_trial(
                trial.trial_id, Outcome.PASSED if number % 3 == 0 else Outcome.FAILED_TESTS
            )
        store.set_run_status("frac-run", "finished")
        entries = read_results_text(
            json.dumps({"results": [{"task_id": name, "passed": False} for name in held]})
        )
        record_baseline(store, cat, config, select_tasks(cat, config), entries, label="the person")
        report = build_report(store, "frac-run", catalog=cat, config=config)
    carried = json.loads(render_json(report))
    paired = {one["arm_id"]: one for one in carried["scorecard"]["suites"][0]["paired"]}
    # d is -1/3 on every common task: compare's sign-flip test says p = 1/8, so the gap
    # is not a better of the fabricated p = 0 but a tie, as `assay eval compare` calls it.
    assert paired["arm-f"]["delta"] == pytest.approx(-1.0 / 3.0)
    assert paired["arm-f"]["call"] == "tie"


def test_a_run_that_is_a_baseline_prints_its_own_column_and_no_comparison(
    tmp_path: Path,
) -> None:
    cat_dir, baseline = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        report = build_report(EvalStore(cat), baseline, catalog=cat, config=_cfg(tmp_path))
    said = render_text(report)
    assert "human: pass" in said
    assert "vs human" not in said
    carried = json.loads(render_json(report))
    assert all(one["paired"] == [] for one in carried["scorecard"]["suites"])


def test_the_report_command_hands_run_report_the_baseline_wish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from assay.eval import run as eval_run

    seen: dict[str, object] = {}

    def fake_run_report(
        config: EvalConfig, run_id: str, *, as_json: bool = False, baseline: object = None
    ) -> int:
        seen["run_id"] = run_id
        seen["baseline"] = baseline
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_report", fake_run_report)
    config = tmp_path / "assay-eval.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog": "file:///tmp/assay-report-flag-cat",
                "workdir": "/tmp/assay-report-flag-work",
                "epochs": 1,
                "budget": {"max_trials": 20, "max_wall_hours": 1},
                "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(["eval", "report", "run-1", "--config", str(config), "--baseline", "the-baseline"])
        == 0
    )
    assert seen == {"run_id": "run-1", "baseline": "the-baseline", "as_json": False}, seen
    seen.clear()
    assert cli.main(["eval", "report", "run-1", "--config", str(config), "--no-baseline"]) == 0
    assert seen == {"run_id": "run-1", "baseline": False, "as_json": False}, seen
    seen.clear()
    assert cli.main(["eval", "report", "run-1", "--config", str(config)]) == 0
    assert seen == {"run_id": "run-1", "baseline": None, "as_json": False}, seen


def _a_human_run_of_no_record(
    store: EvalStore, cat: FileCatalog, run_id: str, task_set: str
) -> None:
    """A finished run on the ``human`` backend of one arm, the person's, over ``task_set``,
    that carries no record: results nobody entered as a baseline."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=cat.put_blob(b"{}"),
        task_set_hash=task_set,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend="human",
        budget_json="{}",
        assay_version="0.1.0",
    )
    store.add_arm(EvalArm(run_id, "human", HASH, "human", "", None, None, "human", "{}"))
    (trial,) = store.plan_trials(run_id, [("human", "github:acme/repo:301", 0)])
    store.finish_trial(trial.trial_id, Outcome.PASSED, agent_wall_seconds=60.0)
    store.set_run_status(run_id, "finished")


def test_a_run_of_the_human_arm_that_carries_no_record_is_no_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record and the arm are read together, the other way round: a finished run of the
    human arm that carries no record is no baseline. It is refused where it is named, as any
    run without the record is, and stands in no report and in no comparison."""
    cat_dir, first = _seed(tmp_path)
    config = _cfg(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        store = EvalStore(cat)
        store.supersede(first, reason="recorded again", at=NOW)
        agent = store.get_run("agent-run")
        assert agent is not None
        _a_human_run_of_no_record(store, cat, "unrecorded", agent.task_set_hash)
        with pytest.raises(EvalStoreError) as raised:
            build_report(store, "agent-run", catalog=cat, config=config, baseline="unrecorded")
        report = build_report(store, "agent-run", catalog=cat, config=config)
    assert str(raised.value) == "run 'unrecorded' is no baseline run"
    carried = json.loads(render_json(report))
    assert (carried["scorecard"]["baseline"], carried["scorecard"]["asked"]) == (None, True)
    assert _human_cells(carried) == []
    _the_commands_say_no_baseline(tmp_path, capsys, config)
