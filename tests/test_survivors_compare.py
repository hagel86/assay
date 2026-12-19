"""The survivors the mutation gate named in `src/assay/eval/compare.py`, closed one by one.

The arm reference cuts at the last colon and refuses an arm with no run or no arm id; an
interval that reaches zero without crossing it is a tie; a finished run with an unfinished
trial is flagged once in the banner; the blocks of two pairs are separated by one blank
line; an unmatched pair carries zeros and, per arm, whether its run was set aside; a task
one arm planned and never finished is named as dropped from both; the refusal of two arms
with nothing valid in both says what each side dropped; the interval and the p-value come
at the counts the config holds and the seed the run stored; the JSON carries every field
under its name, pretty printed at two spaces; and the correlation of two tasks is computed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from assay.catalog.store import FileCatalog
from assay.eval.compare import (
    BETTER,
    UNMATCHED,
    ArmRef,
    Comparison,
    ComparisonSet,
    EmptyComparisonError,
    compare,
    decide_verdict,
    render_json,
    render_text,
)
from assay.eval.config import parse_eval_config
from assay.eval.paired import paired_bootstrap_ci, sign_flip_test
from assay.eval.store import EvalArm, EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
_OTHER_HASH = "sha256:" + "b" * 64
_P, _F, _X = Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.INFRA_ERROR
_AT = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
_WHY = "replaced by the rerun"
_HEAD = "compare: run:arm-a (a) vs run:arm-b (b)"
_NOTE = "note: the interval describes these tasks (one to three repositories), not all code."


def _pair(**what: Any) -> Comparison:
    """A comparison of two arms of one run over ten tasks: b passes half and a three in
    ten, a gap the sample can tell, with every statistic given. ``what`` holds what is
    otherwise."""
    said: dict[str, Any] = dict(
        a=ArmRef("run", "arm-a"),
        b=ArmRef("run", "arm-b"),
        verdict=BETTER,
        better=ArmRef("run", "arm-b"),
        unmatched_reason=None,
        n_tasks=10,
        dropped_a=(),
        dropped_b=(),
        pass_at_1_a=0.3,
        pass_at_1_b=0.5,
        a_pass_b_fail=2,
        b_pass_a_fail=4,
        both_pass=3,
        both_fail=1,
        discordance=0.6,
        correlation=0.25,
        delta=0.2,
        ci=(0.02, 0.38),
        test="exact_mcnemar",
        p_raw=0.125,
        p_adjusted=0.125,
        mde=0.15,
        status_a="finished",
        status_b="finished",
        valid_a=10,
        planned_a=10,
        valid_b=10,
        planned_b=10,
        unfinished_a=0,
        unfinished_b=0,
        incomplete=False,
    )
    said.update(what)
    return Comparison(**said)


# --- the store the comparisons come out of --------------------------------------------------------


def _doc(cat_dir: Path, stats: dict[str, int] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(cat_dir.parent / "work"),
        "epochs": 1,
        "budget": {"max_trials": 500, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/a"]}},
        "arms": [{"id": "a", "harness": "fake", "model": "m-a"}],
    }
    if stats is not None:
        doc["stats"] = stats
    return doc


def _plan(store: EvalStore, run_id: str, arm_id: str, tasks: list[Any]) -> None:
    """Give ``arm_id`` one trial per entry of ``tasks``, finished as each entry says:
    an outcome for one trial, ``None`` to leave the trial pending, or a list with one
    outcome per epoch."""
    items: list[tuple[str, str, int]] = []
    outcomes: list[Outcome | None] = []
    for index, task in enumerate(tasks):
        # Outcome is a str enum, so it is a Sequence too: ask for the outcome first.
        per_epoch = [task] if isinstance(task, Outcome) or task is None else list(task)
        for epoch, outcome in enumerate(per_epoch):
            items.append((arm_id, f"t{index}", epoch))
            outcomes.append(outcome)
    for trial, outcome in zip(store.plan_trials(run_id, items), outcomes, strict=True):
        if outcome is not None:
            store.finish_trial(trial.trial_id, outcome, agent_wall_seconds=5.0)


def _create(store: EvalStore, run_id: str, arms: dict[str, list[Any]], **what: Any) -> None:
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob="{}",
        task_set_hash=what.get("task_set_hash", _HASH),
        prompt_hash=what.get("prompt_hash", _HASH),
        seed=what.get("seed", 11),
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for arm_id, tasks in arms.items():
        store.add_arm(
            EvalArm(run_id, arm_id, _HASH, "fake", "1.0", None, None, f"m-{arm_id}", "{}")
        )
        _plan(store, run_id, arm_id, tasks)
    store.set_run_status(run_id, what.get("status", "finished"))


def _seed(tmp_path: Path, runs: dict[str, tuple[dict[str, list[Any]], dict[str, Any]]]) -> Path:
    """A catalog holding one run per entry of ``runs``; returns its directory. The entry's
    arms give each arm its trials over tasks ``t0``, ``t1``, ... in order; the entry's
    what (``status``, ``task_set_hash``, ``prompt_hash``, ``seed``) applies to the run."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        for run_id, (arms, what) in runs.items():
            _create(store, run_id, arms, **what)
    return cat_dir


def _mark(cat_dir: Path, *run_ids: str) -> None:
    """Set each run aside, as `supersede` asks: a reason, and a time to say."""
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        for run_id in run_ids:
            store.supersede(run_id, reason=_WHY, at=_AT)


def _compare(
    cat_dir: Path,
    *refs: str,
    include_superseded: bool = False,
    stats: dict[str, int] | None = None,
) -> tuple[Comparison, ...]:
    config: EvalConfig | None = None if stats is None else parse_eval_config(_doc(cat_dir, stats))
    with FileCatalog(cat_dir) as cat:
        result = compare(
            EvalStore(cat),
            *refs,
            catalog=cat,
            config=config,
            include_superseded=include_superseded,
        )
    return result.comparisons


# --- the arm reference ----------------------------------------------------------------------------


def test_an_arm_reference_cuts_at_the_last_colon() -> None:
    """A run id may hold colons: the last one separates it from the arm.

    Kills assay.eval.compare.xǁArmRefǁparse__mutmut_3 (rpartition read as partition: the
    first colon would cut the run id in two).
    """
    assert ArmRef.parse("night:x:arm-a") == ArmRef("night:x", "arm-a")


def test_an_arm_without_a_run_or_without_an_arm_id_is_refused() -> None:
    """Kills assay.eval.compare.xǁArmRefǁparse__mutmut_5 and
    assay.eval.compare.xǁArmRefǁparse__mutmut_6 (the refusal's or-chain regrouped: an
    empty run id or an empty arm id would be taken as an arm)."""
    with pytest.raises(ValueError, match="RUN:ARM"):
        ArmRef.parse(":arm-a")
    with pytest.raises(ValueError, match="RUN:ARM"):
        ArmRef.parse("run-1:")
    with pytest.raises(ValueError, match="RUN:ARM"):
        ArmRef.parse("no-colon")


# --- the verdict ----------------------------------------------------------------------------------


def test_an_interval_that_reaches_zero_without_crossing_it_is_a_tie() -> None:
    """An interval that touches zero includes it, and 8.4 calls that a tie.

    Kills assay.eval.compare.x_decide_verdict__mutmut_8 (ci[0] > 0 read as >= 0) and
    assay.eval.compare.x_decide_verdict__mutmut_11 (ci[1] < 0 read as <= 0).
    """
    assert decide_verdict(0.05, (0.0, 0.1), 0.01, 0.001) == ("tie", None)
    assert decide_verdict(-0.05, (-0.1, 0.0), 0.01, 0.001) == ("tie", None)


# --- what a pair says of how far its run got ------------------------------------------------------


def test_a_finished_run_with_an_unfinished_trial_is_flagged_once_in_the_banner(
    tmp_path: Path,
) -> None:
    """``a`` got through everything, ``b`` left one trial pending.

    Kills assay.eval.compare.x__unfinished__mutmut_2 (an unfinished trial counted twice),
    assay.eval.compare.x__incomplete_runs__mutmut_6 (the banner entry built as ``None``)
    and assay.eval.compare.x__incomplete_runs__mutmut_7 (the skip of a complete arm read
    as a break, so ``b`` is never examined after ``a``).
    """
    cat_dir = _seed(tmp_path, {"run-1": ({"a": [_P], "b": [_F, None]}, {})})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.unfinished_a == 0
    assert cmp.unfinished_b == 1
    assert render_text(ComparisonSet((cmp,))).splitlines()[0] == (
        "BANNER: INCOMPLETE (run run-1, status finished, 1 trial(s) unfinished)"
    )


# --- the rendering --------------------------------------------------------------------------------


_BLOCK = [
    _HEAD,
    "  tasks valid in both: 10",
    "  dropped from a (0): none",
    "  dropped from b (0): none",
    "  pass@1 on the 10 tasks valid in both: a=30.0%  b=50.0%",
    "  b (a passed, b failed)=2  c (b passed, a failed)=4  both passed=3  both failed=1"
    "  discordance=60.0%",
    "  correlation of the per-task scores: 0.25",
    "  delta = mean(s_b - s_a) = +20.0 points  paired bootstrap 95% CI [+2.0, +38.0] points",
    "  p = 0.125 (exact_mcnemar; Holm-adjusted over 2 comparisons, raw 0.125)",
    "  MDE 15.0 points (the gap this run detects with 80% power)",
    "  verdict: better (b: run:arm-b)",
]


def test_two_pairs_are_separated_by_one_blank_line() -> None:
    """Kills assay.eval.compare.x_render_text__mutmut_14 (the blank line between two
    blocks and before the note read as "XXXX")."""
    lines = render_text(ComparisonSet((_pair(), _pair()))).splitlines()
    assert lines == _BLOCK + [""] + _BLOCK + ["", _NOTE]


def test_the_json_is_pretty_printed_at_two_spaces() -> None:
    """Kills assay.eval.compare.x_render_json__mutmut_2 and
    assay.eval.compare.x_render_json__mutmut_4 (the indent read as none) and
    assay.eval.compare.x_render_json__mutmut_8 (read as three)."""
    lines = render_json(ComparisonSet((_pair(),))).splitlines()
    assert lines[0] == "{"
    assert lines[1] == '  "comparisons": ['
    assert lines[2] == "    {"
    assert lines[3] == '      "a": "run:arm-a",'


def test_the_json_carries_every_field_under_its_name() -> None:
    """Kills assay.eval.compare.x__json_pair__mutmut_49 and
    assay.eval.compare.x__json_pair__mutmut_50 (the correlation carried under another
    name)."""
    carried = json.loads(render_json(ComparisonSet((_pair(),))))["comparisons"][0]
    assert carried == {
        "a": "run:arm-a",
        "b": "run:arm-b",
        "verdict": "better",
        "better": "run:arm-b",
        "unmatched_reason": None,
        "n_tasks": 10,
        "dropped_a": [],
        "dropped_b": [],
        "status_a": "finished",
        "status_b": "finished",
        "coverage_a": [10, 10],
        "coverage_b": [10, 10],
        "incomplete": False,
        "pass_at_1_a": 0.3,
        "pass_at_1_b": 0.5,
        "a_pass_b_fail": 2,
        "b_pass_a_fail": 4,
        "both_pass": 3,
        "both_fail": 1,
        "discordance": 0.6,
        "correlation": 0.25,
        "delta": 0.2,
        "ci": [0.02, 0.38],
        "test": "exact_mcnemar",
        "p_raw": 0.125,
        "p_adjusted": 0.125,
        "mde": 0.15,
        "superseded_a": False,
        "superseded_b": False,
        "note": None,
    }


# --- an unmatched pair ----------------------------------------------------------------------------


def test_an_unmatched_pair_carries_zeros_and_no_mark(tmp_path: Path) -> None:
    """An unmatched pair carries no statistics: its four table cells are zero and neither
    arm's run was set aside.

    Kills assay.eval.compare.x__pair__mutmut_14, assay.eval.compare.x__pair__mutmut_15,
    assay.eval.compare.x__pair__mutmut_16 and assay.eval.compare.x__pair__mutmut_17 (a
    zero read as ``None``), assay.eval.compare.x__pair__mutmut_46,
    assay.eval.compare.x__pair__mutmut_47, assay.eval.compare.x__pair__mutmut_48 and
    assay.eval.compare.x__pair__mutmut_49 (a zero read as one), and
    assay.eval.compare.x__pair__mutmut_18 and assay.eval.compare.x__pair__mutmut_19 (a
    mark read as ``None``)."""
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": ({"a": [_P]}, {}),
            "run-2": ({"b": [_P]}, {"task_set_hash": _OTHER_HASH}),
        },
    )
    (cmp,) = _compare(cat_dir, "run-1:a", "run-2:b")
    assert cmp.verdict == UNMATCHED
    assert (cmp.a_pass_b_fail, cmp.b_pass_a_fail, cmp.both_pass, cmp.both_fail) == (0, 0, 0, 0)
    assert cmp.superseded_a is False
    assert cmp.superseded_b is False


def test_an_unmatched_pair_says_which_of_its_runs_were_set_aside(tmp_path: Path) -> None:
    """Both runs are set aside, and the pair cannot be ranked: each arm says its run was.

    Kills assay.eval.compare.x__pair__mutmut_42 and assay.eval.compare.x__pair__mutmut_43
    (the mark read from no run of an unmatched pair)."""
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": ({"a": [_P]}, {}),
            "run-2": ({"b": [_P]}, {"task_set_hash": _OTHER_HASH}),
        },
    )
    _mark(cat_dir, "run-1", "run-2")
    (cmp,) = _compare(cat_dir, "run-1:a", "run-2:b", include_superseded=True)
    assert cmp.verdict == UNMATCHED
    assert cmp.superseded_a is True
    assert cmp.superseded_b is True


def test_a_ranked_pair_of_two_set_aside_runs_marks_both_its_arms(tmp_path: Path) -> None:
    """Both runs are set aside, and the pair is ranked: both arms say so there too.

    Kills assay.eval.compare.x__pair__mutmut_208 (the second arm's mark dropped from a
    pair that carries statistics)."""
    cat_dir = _seed(tmp_path, {"run-1": ({"a": [_P]}, {}), "run-2": ({"a": [_F]}, {})})
    _mark(cat_dir, "run-1", "run-2")
    (cmp,) = _compare(cat_dir, "run-1:a", "run-2:a", include_superseded=True)
    assert cmp.verdict == "tie"
    assert cmp.superseded_a is True
    assert cmp.superseded_b is True


# --- what was dropped, and the refusal that names it ----------------------------------------------


def test_a_task_one_arm_dropped_is_named_as_dropped_from_both(tmp_path: Path) -> None:
    """``a`` planned t1 and never finished it, ``b`` never planned it: neither scored it,
    and the comparison names it as dropped from both.

    Kills assay.eval.compare.x__pair__mutmut_55 (the dropped tasks of the two arms
    intersected instead of unioned)."""
    cat_dir = _seed(tmp_path, {"run-1": ({"a": [_P, None], "b": [_P]}, {})})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.dropped_a == ("t1",)
    assert cmp.dropped_b == ("t1",)


def test_no_task_valid_in_both_names_what_each_side_dropped(tmp_path: Path) -> None:
    """Both arms' every trial is invalid, two tasks each: the refusal lists both tasks of
    both sides.

    Kills assay.eval.compare.x__pair__mutmut_77 and assay.eval.compare.x__pair__mutmut_82
    (the lists joined on "XX, XX")."""
    cat_dir = _seed(tmp_path, {"run-1": ({"a": [_X, None], "b": [_X, None]}, {})})
    with pytest.raises(EmptyComparisonError) as refused:
        _compare(cat_dir, "run-1:a", "run-1:b")
    assert str(refused.value) == (
        "run-1:a and run-1:b have no task valid in both (dropped from a: t0, t1; from b: t0, t1)"
    )


def test_no_task_valid_in_both_says_none_for_a_side_that_dropped_nothing(
    tmp_path: Path,
) -> None:
    """One arm scored its task, the other has none valid: the refusal says "none" for the
    side that dropped nothing, on either side of the semicolon.

    Kills assay.eval.compare.x__pair__mutmut_78 and assay.eval.compare.x__pair__mutmut_79
    (the "none" of the first side) and assay.eval.compare.x__pair__mutmut_83 and
    assay.eval.compare.x__pair__mutmut_84 (the "none" of the second)."""
    a_none = _seed(tmp_path / "one", {"run-1": ({"a": [_P], "b": [_X]}, {})})
    with pytest.raises(EmptyComparisonError) as refused:
        _compare(a_none, "run-1:a", "run-1:b")
    assert str(refused.value) == (
        "run-1:a and run-1:b have no task valid in both (dropped from a: none; from b: t0)"
    )

    b_none = _seed(tmp_path / "two", {"run-1": ({"a": [_X], "b": [_P]}, {})})
    with pytest.raises(EmptyComparisonError) as refused:
        _compare(b_none, "run-1:a", "run-1:b")
    assert str(refused.value) == (
        "run-1:a and run-1:b have no task valid in both (dropped from a: t0; from b: none)"
    )


# --- the seed and the counts a pair is read by ----------------------------------------------------


def test_the_interval_and_the_p_value_come_at_the_config_s_counts_and_the_run_s_seed(
    tmp_path: Path,
) -> None:
    """Twenty tasks at two epochs, eighteen of them discordant, so the p-value is
    sampled and not exact; the config at hand holds fifty resamples and a hundred
    permutations, the run's seed is 7.

    Kills assay.eval.compare.x__pair__mutmut_98 (the interval taken at the bootstrap's
    default seed, not the run's) and assay.eval.compare.x__pair__mutmut_151 (the p-value
    at the sign-flip test's default draw count)."""
    stats = {"bootstrap": 50, "permutations": 100}
    half, both, neither = [_P, _F], [_P, _P], [_F, _F]
    arms = {
        "a": [half] * 10 + [both] * 8 + [both, neither],
        "b": [both] * 10 + [half] * 8 + [both, neither],
    }
    cat_dir = _seed(tmp_path, {"run-1": (arms, {"seed": 7})})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b", stats=stats)
    a_scores = (
        {f"t{i}": 0.5 for i in range(10)} | {f"t{i}": 1.0 for i in range(10, 19)} | {"t19": 0.0}
    )
    b_scores = (
        {f"t{i}": 1.0 for i in range(10)}
        | {f"t{i}": 0.5 for i in range(10, 18)}
        | {"t18": 1.0}
        | {"t19": 0.0}
    )
    d = [b_scores[task] - a_scores[task] for task in sorted(a_scores)]
    assert len([one for one in d if one != 0.0]) == 18
    assert cmp.test == "sign-flip permutation"
    assert cmp.ci == paired_bootstrap_ci(d, resamples=50, seed=7)
    assert cmp.p_raw == sign_flip_test(d, draws=100, seed=7)


# --- the correlation ------------------------------------------------------------------------------


def test_the_correlation_of_two_tasks_is_computed(tmp_path: Path) -> None:
    """Two tasks whose arms disagree on both: Pearson's r of the per-task scores is -1.

    Kills assay.eval.compare.x__correlation__mutmut_2 and
    assay.eval.compare.x__correlation__mutmut_3 (two pairs refused as too few; r is
    defined from two up)."""
    cat_dir = _seed(tmp_path, {"run-1": ({"a": [_P, _F], "b": [_F, _P]}, {})})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.correlation == pytest.approx(-1.0)
