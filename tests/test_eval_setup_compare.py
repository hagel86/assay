"""What `assay eval compare` and the report say of a run's setup. Two arms are ranked against
each other only where their runs' setup is the same: a pair whose runs differ in it is
unmatched, and the reason names setup with what each run holds. A run recorded before runs
recorded their setup ran blind, as a run that recorded none did, and pairs with one where none
of its trials kept a setup command; where one did, which command ran is not recorded, and no
run's setup is read as the same as its. The report says the setup a run recorded, says of a run
that recorded none that none is recorded, and says for each arm how long its setup commands
took and what they left out of the patch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_eval_run import _seed_env
from test_eval_setup_run import _TRIALS, _config, _passes, _run

from assay.catalog.store import FileCatalog
from assay.eval import setup
from assay.eval.compare import UNMATCHED, compare, render_json, render_text
from assay.eval.metrics import cohorts, task_flips
from assay.eval.report import build_report
from assay.eval.report import render_json as report_json
from assay.eval.report import render_text as report_text
from assay.eval.store import EvalArm, EvalStore, SetupRecord
from assay.eval.tasks import select_tasks
from assay.eval.trees import TreeCache
from assay.eval.types import EvalConfig

_A = "sha256:" + "a" * 64
_B = "sha256:" + "b" * 64
_SAME = "sha256:" + "c" * 64
_OTHER = "sha256:" + "d" * 64
_SAME_SETUP = "  setup: 4.00s total  per trial 1.00s  n=4"
_LEFT_OUT = "  setup left out of the patch: deps"


def _finished(store: EvalStore, run_id: str, *, setup_hash: str | None) -> None:
    """A finished run of one arm with one passed trial, recording ``setup_hash`` where one is
    given. Its task-set and prompt hashes are every such run's."""
    what: dict[str, Any] = {"status": "finished"}
    if setup_hash is not None:
        what["setup_hash"] = setup_hash
    store.create_run(
        run_id=run_id,
        config_hash=_SAME,
        config_blob="{}",
        task_set_hash=_SAME,
        prompt_hash=_SAME,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
        **what,
    )
    store.add_arm(EvalArm(run_id, "a", _SAME, "fake", "1.0", None, None, "m", "{}"))
    (trial,) = store.plan_trials(run_id, [("a", "t1", 0)])
    store.finish_trial(trial.trial_id, "passed", agent_wall_seconds=1.0)


def _pair(tmp_path: Path, one: str | None, two: str | None) -> Any:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "one", setup_hash=one)
        _finished(store, "two", setup_hash=two)
        (pair,) = compare(store, "one:a", "two:a").comparisons
    return pair


_PAIRS = [
    pytest.param(_A, _A, True, id="the-same-setup"),
    pytest.param("none", "none", True, id="none-and-none"),
    pytest.param(None, "none", True, id="unrecorded-and-none"),
    pytest.param(_A, "none", False, id="a-setup-and-none"),
    pytest.param(_A, _B, False, id="two-setups"),
    pytest.param(None, _A, False, id="unrecorded-and-a-setup"),
]


@pytest.mark.parametrize(("one", "two", "ranked"), _PAIRS)
def test_two_arms_are_ranked_together_only_where_their_runs_setup_is_the_same(
    tmp_path: Path, one: str | None, two: str | None, ranked: bool
) -> None:
    pair = _pair(tmp_path, one, two)

    assert (pair.verdict != UNMATCHED) is ranked
    assert (pair.unmatched_reason is None) is ranked
    assert (pair.n_tasks > 0) is ranked


@pytest.mark.parametrize(
    ("one", "two", "reason"),
    [
        pytest.param(_A, _B, f"setup hashes differ: {_A} in one, {_B} in two", id="two-setups"),
        pytest.param(
            _A, "none", f"setup hashes differ: {_A} in one, none in two", id="a-setup-and-none"
        ),
        pytest.param(
            None,
            _A,
            f"setup hashes differ: not recorded in one, {_A} in two",
            id="unrecorded-and-a-setup",
        ),
    ],
)
def test_the_reason_of_an_unmatched_pair_names_setup_with_what_each_run_holds(
    tmp_path: Path, one: str | None, two: str | None, reason: str
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "one", setup_hash=one)
        _finished(store, "two", setup_hash=two)
        result = compare(store, "one:a", "two:a")

    (pair,) = result.comparisons
    assert pair.unmatched_reason == reason
    assert f"  verdict: unmatched ({reason})" in render_text(result).splitlines()
    assert json.loads(render_json(result))["comparisons"][0]["unmatched_reason"] == reason


def test_a_pair_unmatched_for_setup_says_nothing_of_the_tasks_or_the_prompt(tmp_path: Path) -> None:
    # The tasks and the prompts are the same: setup alone is what keeps them apart.
    said = _pair(tmp_path, _A, _B).unmatched_reason

    assert said is not None and said.startswith("setup hashes differ: ")
    assert "task-set" not in said and "prompt" not in said


def test_where_the_setup_differs_and_so_does_the_prompt_each_is_named(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "one", setup_hash=_A)
        _finished(store, "two", setup_hash=_B)
        with cat.transaction() as conn:
            conn.execute("UPDATE eval_runs SET prompt_hash = ? WHERE run_id = 'two'", (_OTHER,))
        (pair,) = compare(store, "one:a", "two:a").comparisons

    said = pair.unmatched_reason
    assert said is not None
    assert said.split("; ") == [
        f"prompt-template hashes differ: {_SAME} in one, {_OTHER} in two",
        f"setup hashes differ: {_A} in one, {_B} in two",
    ]


def _kept(store: EvalStore, run_id: str) -> None:
    """Keep a setup command's record for the run's one trial: the trial ran one, for a second."""
    (trial,) = store.trials(run_id)
    store.note_setup(SetupRecord(trial.trial_id, 1.0, ("deps",)))


def test_two_runs_that_ran_the_same_setup_and_kept_it_are_ranked_together(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        for run_id in ("one", "two"):
            _finished(store, run_id, setup_hash=_A)
            _kept(store, run_id)
        (pair,) = compare(store, "one:a", "two:a").comparisons

    assert pair.unmatched_reason is None and pair.n_tasks == 1


def test_a_run_that_ran_a_setup_command_and_recorded_no_hash_pairs_with_no_run(
    tmp_path: Path,
) -> None:
    # Made where a trial's setup was kept and a run's was not: that a command ran is known and
    # which is not, so no other run's setup is read as the same as its.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        for run_id in ("ran", "also"):
            _finished(store, run_id, setup_hash=None)
            _kept(store, run_id)
        _finished(store, "none", setup_hash="none")
        _finished(store, "named", setup_hash=_A)

        def pair(one: str, two: str) -> Any:
            return compare(store, f"{one}:a", f"{two}:a").comparisons[0]

        said = [
            (pair(one, two).unmatched_reason, pair(one, two).verdict, pair(one, two).n_tasks)
            for one, two in (("ran", "none"), ("ran", "also"), ("none", "ran"), ("named", "ran"))
        ]
        # The task page reads a pair by the same rule.
        flips = task_flips(store, "none:a", "ran:a")

    # Said of each such run that a command ran whose hash is not recorded, and not only that
    # nothing is recorded: a run that recorded none and ran none pairs with `none`.
    unrecorded = "an unrecorded setup command"
    assert said == [
        (f"setup hashes differ: {unrecorded} in ran, none in none", UNMATCHED, 0),
        (f"setup hashes differ: {unrecorded} in ran, {unrecorded} in also", UNMATCHED, 0),
        (f"setup hashes differ: none in none, {unrecorded} in ran", UNMATCHED, 0),
        (f"setup hashes differ: {_A} in named, {unrecorded} in ran", UNMATCHED, 0),
    ]
    assert flips.unmatched_reason == f"setup hashes differ: none in none, {unrecorded} in ran"


def test_runs_whose_setup_commands_nobody_recorded_are_not_said_to_differ_in_their_setups(
    tmp_path: Path,
) -> None:
    # Whether two runs ran under one setup is not known where a run of them ran a command
    # whose hash it did not record, and the command's line says so: of one such run against
    # another, against a run that recorded a command and against one that recorded none. Two
    # that recorded their setups are said to have run under different ones.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        for run_id in ("ran", "also"):
            _finished(store, run_id, setup_hash=None)
            _kept(store, run_id)
        _finished(store, "named", setup_hash=_A)
        _finished(store, "blind", setup_hash="none")
        lines = [
            render_text(compare(store, f"{one}:a", f"{two}:a")).splitlines()[2:]
            for one, two in (
                ("ran", "also"),
                ("ran", "named"),
                ("blind", "ran"),
                ("blind", "named"),
            )
        ]

    not_known = "  The two arms are not known to have run under the same setup, so they are not"
    assert lines == [
        [not_known + " ranked."],
        [not_known + " ranked."],
        [not_known + " ranked."],
        ["  The two arms ran under different setups, so they are not ranked."],
    ]


def test_two_arms_of_one_run_are_ranked_together_whatever_the_run_recorded_of_its_setup(
    tmp_path: Path,
) -> None:
    # Two arms of one run ran under one setup, whatever the run recorded of it: ranked
    # together, by the comparison and by the task page, where a trial of the run kept a
    # command whose hash the run did not.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "ran", setup_hash=None)
        _kept(store, "ran")
        store.add_arm(EvalArm("ran", "b", _SAME, "fake", "1.0", None, None, "m2", "{}"))
        (second,) = store.plan_trials("ran", [("b", "t1", 0)])
        store.finish_trial(second.trial_id, "passed", agent_wall_seconds=2.0)
        (pair,) = compare(store, "ran:a", "ran:b").comparisons
        flips = task_flips(store, "ran:a", "ran:b")
        grouped = cohorts(store, "ran:a", "ran:b")

    assert (pair.verdict, pair.unmatched_reason, pair.n_tasks) == ("tie", None, 1)
    assert (flips.unmatched_reason, len(flips.both_perfect)) == (None, 1)
    assert len(grouped) == 1


# --- the report ---------------------------------------------------------------------------------


def _tasks(cfg: EvalConfig) -> list[Any]:
    with FileCatalog(cfg.catalog_path()) as cat:
        return list(select_tasks(cat, cfg).tasks)


def _reported(cfg: EvalConfig, trees: TreeCache, *, setup: bool) -> tuple[Any, str, dict[str, Any]]:
    """The report of a run of ``cfg`` over the trees of the environment it was seeded with,
    as it is built, as text and as JSON."""
    out = _run(cfg, trees, _passes(_TRIALS, setup=setup))
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        report = build_report(EvalStore(cat), out.run_id)
    return report, report_text(report), json.loads(report_json(report))


def _lines(text: str, start: str) -> list[str]:
    return [one for one in text.splitlines() if one.startswith(start)]


def test_the_report_says_the_setup_a_run_recorded_and_each_arm_s_setup_time(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    named = _config(plain, "src1")

    report, text, as_json = _reported(named, trees, setup=True)

    held = setup.hash_of(named, _tasks(named))
    assert report.setup_hash == held
    assert f"setup_hash: {held}" in text.splitlines()
    assert as_json["setup_hash"] == held
    # Each arm: four trials, each with a setup command that took a second and made `deps`.
    assert _lines(text, "  setup:") == [_SAME_SETUP, _SAME_SETUP]
    assert _lines(text, "  setup left out of the patch:") == [_LEFT_OUT, _LEFT_OUT]
    for arm in as_json["arms"]:
        assert (arm["setup_seconds_total"], arm["setup_trials"], arm["setup_mean_seconds"]) == (
            4.0,
            4,
            1.0,
        )
        assert arm["setup_held"] == ["deps"]


def test_the_report_says_none_where_a_run_recorded_none(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)

    report, text, as_json = _reported(plain, trees, setup=False)

    assert report.setup_hash == "none"
    assert "setup_hash: none" in text.splitlines()
    assert _lines(text, "  setup:") == ["  setup: none", "  setup: none"]
    assert as_json["setup_hash"] == "none"
    assert all(arm["setup_seconds_total"] is None for arm in as_json["arms"])
    assert not _lines(text, "  setup left out of the patch:")


def test_the_report_says_of_a_run_that_recorded_no_setup_that_none_is_recorded(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "old", setup_hash=None)
        report = build_report(store, "old")
        text = report_text(report)
        as_json = json.loads(report_json(report))

    assert report.setup_hash is None
    assert "setup_hash: not recorded" in text.splitlines()
    assert _lines(text, "  setup:") == ["  setup: not recorded"]
    assert as_json["setup_hash"] is None


def test_where_a_run_had_a_setup_and_an_arm_kept_none_of_one_the_report_says_so(
    tmp_path: Path,
) -> None:
    # The arm's trials ended before their copy of the tree was made: nothing is kept of any
    # setup for them, and that is said rather than a time made up.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _finished(store, "one", setup_hash=_A)
        report = build_report(store, "one")
        text = report_text(report)
        as_json = json.loads(report_json(report))

    assert _lines(text, "  setup:") == ["  setup: none kept"]
    assert (as_json["arms"][0]["setup_seconds_total"], as_json["arms"][0]["setup_trials"]) == (
        None,
        0,
    )
