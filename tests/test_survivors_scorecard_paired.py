"""The survivors the gate named in the scorecard's paired rows, closed one by one.

Each paired row's sign-flip test reads its draws from the config the run stored, with the
config at hand standing in where the blob is silent, and runs at the run's own seed; the
suite's human cell reads the catalog for its tool calls and takes its interval at that
same seed; and the Holm family's index walks the rows in order, so each row's call is
taken on its own adjusted p-value. A catalog of forty tasks over five tiers, an arm that
passes exactly the tasks the person failed (and half a task more), and a seed picked so
the sign-flip test of the eighteen alpha differences lands on its luckiest draw of 101
put every wrong choice one row's call away from the one the real numbers give: the alpha
row says insufficient at the true draws, and tie under the default draws or another seed,
while the delta, epsilon and gamma rows sit so a mis-walked index flips one of them.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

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
from assay.eval.baseline import Entry, record_baseline
from assay.eval.report import Report, build_report, render_json
from assay.eval.store import EvalArm, EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
RUN = "stats-run"
SEED = 1821
RESAMPLES = 2
SUITE_ORDER = ("all", "alpha", "beta", "delta", "epsilon", "gamma")
# The call each suite's paired row carries at the true numbers (draws 101, seed 1821).
CALLS = {
    "all": "worse",
    "alpha": "insufficient",
    "beta": "worse",
    "delta": "tie",
    "epsilon": "tie",
    "gamma": "tie",
}


def _task_table() -> list[tuple[str, str, bool, bool, bool]]:
    """Every task as ``(task id, tier, person passed, arm passed, person's extra epoch
    failed)``. The person/arm difference by tier, person minus arm: alpha 13 points up
    and 5 down (18 tasks, the one vector long enough for the sign-flip test's Monte-Carlo
    form); beta 8 up; gamma 7 up and 1 down; delta half a point down and 1 down; epsilon
    half a point up three times and half a point down. The person holds each half-point
    task with a pass and a miss of its two epochs, so every score leaves 0.0/0.5/1.0 and
    the arm passes exactly the tasks the person failed whole."""
    rows: list[tuple[str, str, bool, bool, bool]] = []
    number = 900

    def add(tier: str, person: bool, arm: bool, extra: bool = False) -> None:
        nonlocal number
        rows.append((f"github:acme/repo:{number}", tier, person, arm, extra))
        number += 1

    for _ in range(13):
        add("alpha", True, False)
    for _ in range(5):
        add("alpha", False, True)
    for _ in range(8):
        add("beta", True, False)
    for _ in range(7):
        add("gamma", True, False)
    add("gamma", False, True)
    add("delta", True, True, extra=True)
    add("delta", False, True)
    for _ in range(3):
        add("epsilon", True, False, extra=True)
    add("epsilon", True, True, extra=True)
    return rows


TASKS = _task_table()


def _transcript() -> bytes:
    """A transcript of one tool call, as the events reader takes it."""
    return (json.dumps({"seq": 1, "kind": "tool_call", "text": "x"}) + "\n").encode("utf-8")


def _world(tmp_path: Path, *, blob: bytes, permutations: int) -> tuple[Path, str, Report]:
    """The catalog, the baseline's id and the report of the agent run: a catalog of the
    forty tasks and the eval config held to ``permutations`` permutations and two
    resamples, a human baseline over them (a pass and a miss on the half-point tasks),
    a transcript with one tool call kept for each of its trials, and the agent run
    ``stats-run`` seeded 1821 whose config blob is ``blob``. The report is built naming
    the baseline, so the scorecard pairs the run against it."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for name, tier, _person, _arm, _extra in TASKS:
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
                    difficulty=Difficulty("s", tier, 15, "estimated"),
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
                    "workdir": "/tmp/assay-survivors-paired-work",
                    "epochs": 1,
                    "stats": {"bootstrap": RESAMPLES, "permutations": permutations},
                    "budget": {"max_trials": 200, "max_wall_hours": 1},
                    "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                    "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
                }
            ),
            encoding="utf-8",
        )
        config = _cfg(tmp_path)
        from assay.eval.tasks import select_tasks, task_set_hash

        store = EvalStore(cat)
        entries = tuple(
            Entry(task_id=name, passed=person, active_seconds=60.0)
            for name, _tier, person, _arm, _extra in TASKS
        )
        baseline = record_baseline(
            store, cat, config, select_tasks(cat, config), entries, label="the person"
        )
        # The person's second epoch on the half-point tasks: a miss, so the score is a half.
        held = [name for name, _tier, person, _arm, extra in TASKS if extra and person]
        extra_trials = store.plan_trials(baseline, [("human", name, 1) for name in held])
        for trial in extra_trials:
            store.finish_trial(trial.trial_id, Outcome.FAILED_TESTS)
        for trial in store.trials(baseline):
            store.put_artifact(trial.trial_id, "transcript", _transcript())

        store.create_run(
            run_id=RUN,
            config_hash=HASH,
            config_blob=cat.put_blob(blob),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=HASH,
            seed=SEED,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm(RUN, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(RUN, [("arm-a", name, 0) for name, *_rest in TASKS])
        for trial, (_name, _tier, _person, arm, _extra) in zip(planned, TASKS, strict=True):
            store.finish_trial(trial.trial_id, Outcome.PASSED if arm else Outcome.FAILED_TESTS)
        store.set_run_status(RUN, "finished")
        report = build_report(store, RUN, catalog=cat, config=config, baseline=baseline)
    return cat_dir, baseline, report


def _cfg(tmp_path: Path) -> EvalConfig:
    from assay.eval.config import parse_eval_config

    return parse_eval_config(
        yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
    )


def _calls(report: Report) -> dict[str, str]:
    """The call of each suite's one paired row, by suite name."""
    carried = json.loads(render_json(report))
    suites = {one["suite"]: one for one in carried["scorecard"]["suites"]}
    return {name: suites[name]["paired"][0]["call"] for name in SUITE_ORDER}


def test_the_paired_call_reads_the_permutations_the_run_stored(tmp_path: Path) -> None:
    """The draws come from the config the run stored: the blob holds 101 permutations
    against a config at hand held to 700, and the run is seeded so its eighteen alpha
    differences sit at the luckiest draw of 101 — p of one 102nd, Holm-multiplied under
    the level, the alpha row insufficient. At the config's 700 draws, at the default
    twenty thousand, or at any other seed of the same 101 the p leaves the level and the
    row says tie, so the blob's guard and its two arguments, the seed and the draws of
    the sign-flip test, and the catalog handed the paired call are all pinned.
    Kills assay.eval.report.x__paired_of__mutmut_42 (the catalog guard read as never),
    _44 (the catalog dropped from the blob read), _45 (the blob reference dropped), _48
    (the guard inverted), _52 (the seed dropped from the test), _54 (the draws dropped),
    _55 (the seed dropped the other way) and assay.eval.report.x__scorecard__mutmut_94
    (the catalog handed the paired call dropped)."""
    _cat, _baseline, report = _world(
        tmp_path,
        blob=json.dumps({"stats": {"bootstrap": RESAMPLES, "permutations": 101}}).encode("utf-8"),
        permutations=700,
    )
    assert _calls(report) == CALLS


def test_the_paired_call_reads_the_config_where_the_blob_is_silent(tmp_path: Path) -> None:
    """The config at hand stands in where the blob says nothing of permutations: the run
    stores an empty blob, the config holds 101 permutations, and the same lucky seed puts
    the alpha row at insufficient — a tie where the config's own draws were not read.
    Kills assay.eval.report.x__paired_of__mutmut_39 (the config at hand read as None) and
    assay.eval.report.x__scorecard__mutmut_95 (the config handed the paired call
    dropped)."""
    _cat, _baseline, report = _world(tmp_path, blob=b"{}", permutations=101)
    assert _calls(report) == CALLS


def test_the_human_cell_reads_the_catalog_and_the_run_seed(tmp_path: Path) -> None:
    """The suite's human cell counts its tool calls off the transcripts the catalog
    holds — one call on each of the baseline's forty-five trials, forty-five counted —
    and takes its interval at the run's own seed and the stored two resamples, the
    interval the same scores give when the function is called with them by hand. Kills
    assay.eval.report.x__scorecard__mutmut_74 (the catalog handed the human cell
    dropped) and assay.eval.report.x__scorecard__mutmut_77 (the human cell's seed
    dropped, leaving the resampling to chance)."""
    from assay.eval.report import _valid_scores
    from assay.eval.stats import cluster_bootstrap_ci
    from assay.eval.store import EvalStore as ES

    cat_dir, baseline, report = _world(tmp_path, blob=b"{}", permutations=101)
    carried = json.loads(render_json(report))
    suite = {one["suite"]: one for one in carried["scorecard"]["suites"]}["all"]
    cells = {one["arm_id"]: one for one in suite["cells"]}
    assert cells["human"]["tool_calls"] == 45
    with FileCatalog(cat_dir) as cat:
        human_scores = _valid_scores(ES(cat).trials(baseline))
    assert cells["human"]["ci"] == list(
        cluster_bootstrap_ci(human_scores, resamples=RESAMPLES, seed=SEED)
    )
