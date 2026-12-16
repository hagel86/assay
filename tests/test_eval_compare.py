"""Acceptance tests for EV13 (1 of 2): the same-task paired comparison itself."""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from assay.catalog.store import FileCatalog
from assay.eval.compare import (
    UNMATCHED,
    ArmRef,
    Comparison,
    EmptyComparisonError,
    compare,
    decide_verdict,
)
from assay.eval.config import parse_eval_config
from assay.eval.metrics import (
    ScoredTask,
    Side,
    TaskFlips,
    cohorts,
    task_flips,
)
from assay.eval.paired import mde, sign_flip_test
from assay.eval.stats import task_scores
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.eval.types import EvalConfig
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
_OTHER_HASH = "sha256:" + "b" * 64
_P, _F, _X = Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.INFRA_ERROR

# One run of sixty tasks whose arms pair off into the cells of the verdict table.
# ``zero`` fails every task. Against it ``clear`` passes forty, a gap of 66.7 points;
# ``small`` passes six, raw p = 0.03125 for a 10-point gap no larger than the MDE;
# ``three`` passes three; ``six`` passes six, two to ``two``'s two. ``one`` against
# ``seven`` disagree on eight tasks, one to seven: p = 0.070 with an interval that
# clears zero. ``two`` against ``six`` disagree two to six, and the interval reaches
# zero. ``two`` against ``ten`` disagree two to ten: p = 0.039 for a 13.3-point gap,
# under the 16.2 points the run could have detected.
_SIXTY = {
    "zero": [_F] * 60,
    "clear": [_P] * 40 + [_F] * 20,
    "small": [_P] * 6 + [_F] * 54,
    "three": [_P] * 3 + [_F] * 57,
    "one": [_P] + [_F] * 59,
    "seven": [_F] + [_P] * 7 + [_F] * 52,
    "two": [_P] * 2 + [_F] * 58,
    "six": [_F] * 2 + [_P] * 6 + [_F] * 52,
    "ten": [_F] * 2 + [_P] * 10 + [_F] * 48,
}

_Tasks = Sequence[Outcome | None] | Sequence[Sequence[Outcome | None]]
_Arms = Mapping[str, _Tasks]
_Runs = Mapping[str, _Arms | tuple[_Arms, Mapping[str, Any]]]


def _doc(cat_dir: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(cat_dir.parent / "work"),
        "epochs": 1,
        "budget": {"max_trials": 500, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/a"]}},
        "arms": [{"id": "a", "harness": "fake", "model": "m-a"}],
    }


def _cfg(cat_dir: Path) -> EvalConfig:
    return parse_eval_config(_doc(cat_dir))


def _plan(store: EvalStore, run_id: str, arm_id: str, tasks: _Tasks) -> None:
    """Give ``arm_id`` one trial per entry of ``tasks``, finished as each entry says."""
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


def _create(store: EvalStore, run_id: str, arms: _Arms, **options: Any) -> None:
    what: dict[str, Any] = {
        "status": "finished",
        "task_set_hash": _HASH,
        "prompt_hash": _HASH,
        **options,
    }
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob="{}",
        task_set_hash=what["task_set_hash"],
        prompt_hash=what["prompt_hash"],
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for arm_id, tasks in arms.items():
        store.add_arm(
            EvalArm(run_id, arm_id, _HASH, "fake", "1.0", None, None, f"m-{arm_id}", "{}")
        )
        _plan(store, run_id, arm_id, tasks)
    store.set_run_status(run_id, what["status"])


def _seed(tmp_path: Path, runs: _Runs, **run_options: Any) -> Path:
    """A catalog holding one run per entry of ``runs``; returns its directory.

    ``runs[run][arm]`` gives that arm its trials over tasks ``t0``, ``t1``, ... in
    order: an outcome for one trial, ``None`` to leave the trial pending, or a list
    with one outcome per epoch. ``run_options`` (``status``, ``task_set_hash``,
    ``prompt_hash``) apply to every run; an entry that is a tuple carries its own.
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        for run_id, entry in runs.items():
            if isinstance(entry, tuple):
                arms, options = entry
            else:
                arms, options = entry, run_options
            _create(store, run_id, arms, **options)
    return cat_dir


def _compare(cat_dir: Path, *refs: str) -> tuple[Comparison, ...]:
    with FileCatalog(cat_dir) as cat:
        result = compare(EvalStore(cat), *refs, catalog=cat, config=_cfg(cat_dir))
    return result.comparisons


def test_an_arm_reference_is_a_run_and_an_arm_split_at_the_last_colon() -> None:
    assert ArmRef.parse("run-1:arm-a") == ArmRef("run-1", "arm-a")
    assert str(ArmRef("run-1", "arm-a")) == "run-1:arm-a"
    with pytest.raises(ValueError, match="RUN:ARM"):
        ArmRef.parse("run-1arm-a")


def test_counts_and_difference_match_a_fixture_on_the_tasks_valid_in_both_arms(
    tmp_path: Path,
) -> None:
    # a has no valid trial for t5 (INFRA_ERROR) or t6 (never planned); b drops none.
    # On t0..t4, a passes t0, t1 and t4; b passes t0 and t3.
    cat_dir = _seed(
        tmp_path,
        {"run-1": {"a": [_P, _P, _F, _F, _P, _X], "b": [_P, _F, _F, _P, _F, _P, _F]}},
    )
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.n_tasks == 5
    assert cmp.dropped_a == ("t5", "t6")
    assert cmp.dropped_b == ()
    assert (cmp.a_pass_b_fail, cmp.b_pass_a_fail) == (2, 1)
    assert (cmp.both_pass, cmp.both_fail) == (1, 1)
    assert cmp.discordance == pytest.approx(0.6)
    assert cmp.correlation == pytest.approx(-1 / 6)
    assert cmp.delta == pytest.approx(-0.2)
    assert cmp.pass_at_1_a == pytest.approx(0.6)
    assert cmp.pass_at_1_b == pytest.approx(0.4)
    assert cmp.test == "exact McNemar"
    assert cmp.p_adjusted == 1.0
    assert cmp.ci == pytest.approx((-0.8, 0.4))
    assert cmp.mde == pytest.approx(0.6)
    assert cmp.verdict == "tie"
    assert cmp.better is None
    assert cmp.incomplete is False


@pytest.mark.parametrize(
    ("delta", "ci", "p_adjusted", "mde", "expected"),
    [
        (0.10, (-0.02, 0.22), 0.001, 0.13, "tie"),  # the interval includes 0
        (0.02, (0.01, 0.03), 0.001, 0.015, "tie"),  # a clear gap under 3 points
        (0.10, (0.03, 0.18), 0.070, 0.13, "tie"),  # a clear interval with p >= 0.05
        (0.667, (0.55, 0.78), 0.0, 0.30, "better"),
        (0.133, (0.03, 0.23), 0.039, 0.162, "better_but_underpowered"),
        (0.100, (0.05, 0.15), 0.001, 0.100, "better_but_underpowered"),
        (-0.667, (-0.78, -0.55), 0.0, 0.30, "better"),
    ],
)
def test_verdict_needs_a_clear_significant_gap_the_run_could_have_detected(
    delta: float,
    ci: tuple[float, float],
    p_adjusted: float,
    mde: float,
    expected: str,
) -> None:
    verdict, better = decide_verdict(delta, ci, p_adjusted, mde)
    assert verdict == expected
    assert better == (None if expected == "tie" else "b" if delta > 0 else "a")


def test_a_gap_of_three_points_is_a_gap_and_one_just_under_it_is_not() -> None:
    # 7.3 says at least three percentage points: the line itself counts.
    assert decide_verdict(0.03, (0.01, 0.05), 0.01, 0.001) == ("better", "b")
    assert decide_verdict(-0.03, (-0.05, -0.01), 0.01, 0.001) == ("better", "a")
    assert decide_verdict(0.0299, (0.01, 0.05), 0.01, 0.001) == ("tie", None)


def test_a_p_value_of_0_05_is_not_under_0_05() -> None:
    # 7.3 says a p-value under 0.05: 0.05 itself is a tie, and just under it is not.
    assert decide_verdict(0.10, (0.03, 0.18), 0.05, 0.03) == ("tie", None)
    assert decide_verdict(0.10, (0.03, 0.18), 0.0499, 0.03) == ("better", "b")


def test_two_arms_that_agree_on_every_task_are_a_tie_with_a_number_for_the_mde(
    tmp_path: Path,
) -> None:
    # No task is discordant. There is nothing to detect with, and still an MDE to
    # report: the one a single discordant task would have given.
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, _P, _F, _F], "b": [_P, _P, _F, _F]}})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.discordance == 0.0
    assert cmp.delta == 0.0
    assert cmp.mde is not None and math.isfinite(cmp.mde)
    assert cmp.mde == pytest.approx(mde(4, 1.0 / 4))
    assert (cmp.verdict, cmp.better) == ("tie", None)


def test_a_significant_gap_is_better_only_when_the_run_could_have_detected_it(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _SIXTY})
    (clear,) = _compare(cat_dir, "run-1:zero", "run-1:clear")
    assert clear.delta == pytest.approx(40 / 60)
    assert clear.ci is not None and clear.ci[0] > 0.0
    assert clear.p_adjusted == pytest.approx(0.0, abs=1e-9)
    assert clear.mde == pytest.approx(0.302, abs=0.001)
    assert (clear.verdict, clear.better) == ("better", ArmRef("run-1", "clear"))

    (reversed_,) = _compare(cat_dir, "run-1:clear", "run-1:zero")
    assert reversed_.delta == pytest.approx(-40 / 60)
    assert (reversed_.verdict, reversed_.better) == ("better", ArmRef("run-1", "clear"))

    (small,) = _compare(cat_dir, "run-1:two", "run-1:ten")
    assert small.delta == pytest.approx(8 / 60)
    assert small.ci is not None and small.ci[0] > 0.0
    assert small.p_adjusted == pytest.approx(0.039, abs=0.001)
    assert small.mde == pytest.approx(0.162, abs=0.001)
    assert small.delta is not None and small.mde is not None
    assert small.mde > abs(small.delta)
    assert (small.verdict, small.better) == ("better_but_underpowered", ArmRef("run-1", "ten"))


def test_a_gap_that_is_not_significant_is_a_tie(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _SIXTY})
    (by_p,) = _compare(cat_dir, "run-1:one", "run-1:seven")
    assert by_p.ci is not None and by_p.ci[0] > 0.0
    assert by_p.p_adjusted == pytest.approx(0.0703125)
    assert (by_p.verdict, by_p.better) == ("tie", None)

    (by_interval,) = _compare(cat_dir, "run-1:two", "run-1:six")
    assert by_interval.ci is not None and by_interval.ci[0] < 0.0 < by_interval.ci[1]
    assert (by_interval.verdict, by_interval.better) == ("tie", None)


def test_a_tie_the_run_could_not_have_detected_has_an_mde_above_the_gap(tmp_path: Path) -> None:
    # two against six: a 6.7-point gap, significant in no test, under a 13.1-point MDE.
    cat_dir = _seed(tmp_path, {"run-1": _SIXTY})
    (cmp,) = _compare(cat_dir, "run-1:two", "run-1:six")
    assert cmp.discordance == pytest.approx(8 / 60)
    assert cmp.delta == pytest.approx(4 / 60)
    assert cmp.delta is not None and cmp.mde is not None
    assert cmp.mde == pytest.approx(0.131, abs=0.001)
    assert cmp.mde > abs(cmp.delta)
    assert cmp.verdict == "tie"


def test_arms_of_different_task_sets_or_prompts_are_unmatched_and_not_ranked(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": {"a": [_P, _P, _F]},
            "run-2": {"b": [_P, _F, _F]},
            "other-tasks": ({"a": [_P, _P, _F]}, {"task_set_hash": _OTHER_HASH}),
            "other-prompt": ({"a": [_P, _P, _F]}, {"prompt_hash": _OTHER_HASH}),
        },
    )
    (same,) = _compare(cat_dir, "run-1:a", "run-2:b")
    assert same.n_tasks == 3
    assert same.delta == pytest.approx(-1 / 3)

    cases = (
        ("other-tasks", "task-set hashes differ"),
        ("other-prompt", "prompt-template hashes differ"),
    )
    for other, reason in cases:
        (unmatched,) = _compare(cat_dir, "run-1:a", f"{other}:a")
        assert unmatched.verdict == UNMATCHED
        # the reason names the field that differs and what each run holds of it
        assert unmatched.unmatched_reason == f"{reason}: {_HASH} in run-1, {_OTHER_HASH} in {other}"
        assert unmatched.better is None
        assert unmatched.n_tasks == 0
        assert unmatched.delta is None
        assert unmatched.ci is None
        assert unmatched.p_adjusted is None
        assert unmatched.mde is None


def test_an_unmatched_pair_takes_no_place_in_the_holm_family(tmp_path: Path) -> None:
    cat_dir = _seed(
        tmp_path,
        {"run-1": _SIXTY, "other": ({"x": [_F] * 60}, {"task_set_hash": _OTHER_HASH})},
    )
    zero_three, zero_x, three_x = _compare(cat_dir, "run-1:zero", "run-1:three", "other:x")
    assert (zero_three.verdict, zero_x.verdict, three_x.verdict) == ("tie", UNMATCHED, UNMATCHED)
    # Alone the pair would be adjusted as one of three; it is one of one that could be.
    assert zero_three.p_adjusted == zero_three.p_raw == pytest.approx(0.25)
    assert zero_x.p_adjusted is None


def test_three_arms_are_compared_pairwise_with_holm_adjusted_p_values(tmp_path: Path) -> None:
    # Raw p: zero/three 0.25, zero/small 0.03125, three/small 0.25. Holm scales the
    # smallest by three and the others by two and one, then holds them monotone.
    cat_dir = _seed(tmp_path, {"run-1": _SIXTY})
    zero_three, zero_small, three_small = _compare(
        cat_dir, "run-1:zero", "run-1:three", "run-1:small"
    )
    pairs = (zero_three, zero_small, three_small)
    assert [(c.a.arm_id, c.b.arm_id) for c in pairs] == [
        ("zero", "three"),
        ("zero", "small"),
        ("three", "small"),
    ]
    assert [c.p_raw for c in pairs] == pytest.approx([0.25, 0.03125, 0.25])
    assert [c.p_adjusted for c in pairs] == pytest.approx([0.5, 0.09375, 0.5])
    for cmp in pairs:
        assert cmp.p_raw is not None and cmp.p_adjusted is not None
        assert cmp.p_raw <= cmp.p_adjusted <= 1.0
    assert zero_small.verdict == "tie"

    (alone,) = _compare(cat_dir, "run-1:zero", "run-1:small")
    assert alone.p_adjusted == alone.p_raw == pytest.approx(0.03125)
    assert alone.verdict == "better_but_underpowered"


def test_an_interrupted_run_is_compared_on_what_is_valid_and_flagged_incomplete(
    tmp_path: Path,
) -> None:
    # b's t2 is still pending and its t3 an INFRA_ERROR: neither is valid.
    cat_dir = _seed(
        tmp_path,
        {"run-1": ({"a": [_P, _F, _P, _F], "b": [_F, _F, None, _X]}, {"status": "interrupted"})},
    )
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.incomplete is True
    assert cmp.status_a == cmp.status_b == "interrupted"
    assert cmp.n_tasks == 2
    assert cmp.dropped_a == ()
    assert cmp.dropped_b == ("t2", "t3")
    assert cmp.delta == pytest.approx(-0.5)
    assert (cmp.valid_a, cmp.planned_a) == (4, 4)
    assert (cmp.valid_b, cmp.planned_b) == (2, 4)


def test_a_finished_run_with_an_unfinished_trial_is_incomplete_too(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, _P], "b": [None, _F]}})
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    assert cmp.incomplete is True
    assert cmp.status_a == cmp.status_b == "finished"
    assert cmp.n_tasks == 1
    assert cmp.dropped_b == ("t0",)
    assert (cmp.valid_b, cmp.planned_b) == (1, 2)


def test_fractional_scores_use_the_sign_flip_test(tmp_path: Path) -> None:
    # a scores a third on t0..t2 and two thirds on t3; b the other way round.
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": {
                "a": [[_P, _F, _F]] * 3 + [[_P, _P, _F]],
                "b": [[_P, _P, _F]] * 3 + [[_P, _F, _F]],
            }
        },
    )
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")
    d = [1 / 3, 1 / 3, 1 / 3, -1 / 3]
    assert cmp.delta == pytest.approx(1 / 6)
    assert cmp.discordance == pytest.approx(1.0)
    assert cmp.test == "sign-flip permutation"
    # Ten of the sixteen sign patterns reach a sum at least as far from zero.
    assert cmp.p_adjusted == pytest.approx(0.625)
    assert cmp.p_adjusted == pytest.approx(sign_flip_test(d, draws=20000, seed=11))
    assert cmp.mde == pytest.approx((1.959964 + 0.841621) * statistics.pstdev(d) / math.sqrt(4))
    assert cmp.verdict == "tie"


def test_compare_names_an_unknown_run_or_arm(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P], "b": [_F]}})
    with FileCatalog(cat_dir) as cat, pytest.raises(EvalStoreError, match="unknown run"):
        compare(EvalStore(cat), "nope:a", "run-1:b")
    with FileCatalog(cat_dir) as cat, pytest.raises(EvalStoreError, match="no arm 'nobody'"):
        compare(EvalStore(cat), "run-1:nobody", "run-1:b")
    with FileCatalog(cat_dir) as cat, pytest.raises(ValueError, match="two arms"):
        compare(EvalStore(cat), "run-1:a")


def test_no_task_valid_in_both_arms_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, _X], "b": [_X, _F]}})
    with FileCatalog(cat_dir) as cat:
        with pytest.raises(EmptyComparisonError, match="no task valid in both"):
            compare(EvalStore(cat), "run-1:a", "run-1:b", catalog=cat)


# --- where two arms disagree, task by task --------------------------------------------------------

_FLIPPED: dict[str, list[Any]] = {  # one epoch and three; t6, t7, t8 valid on one side alone
    "a": [_P, _F, _P, _F, [_P, _P, _F], [_P, _F], _X, _F, _P],
    "b": [_F, _P, _P, _F, [_P, _F, _F], [_F, _P], _P, None],
}


_OPENED: dict[str, list[Any]] = {  # one epoch and two; t2 is the second arm's alone
    "a": [_P, [_F, _P]],
    "b": [[_P, _F], _F, _F],
}


def _flips(cat_dir: Path, a: str, b: str) -> TaskFlips:
    with FileCatalog(cat_dir) as cat:
        return task_flips(EvalStore(cat), a, b)


def _tasks(group: Sequence[ScoredTask]) -> tuple[str, ...]:
    return tuple(one.task for one in group)


def test_task_flips_puts_each_common_task_in_one_of_five_groups(tmp_path: Path) -> None:
    # t4 is 2/3 against 1/3 and t5 is 1/2 against 1/2: a score is read as a fraction of the
    # valid trials of a task, not as pass or fail.
    cat_dir = _seed(tmp_path, {"run-1": _FLIPPED})
    flips = _flips(cat_dir, "run-1:a", "run-1:b")
    (cmp,) = _compare(cat_dir, "run-1:a", "run-1:b")

    common = {f"t{number}" for number in range(6)}
    assert _tasks(flips.a_higher) == ("t0", "t4")
    assert _tasks(flips.b_higher) == ("t1",)
    assert _tasks(flips.both_perfect) == ("t2",)
    assert _tasks(flips.both_zero) == ("t3",)
    assert _tasks(flips.same_between) == ("t5",)
    five = (flips.a_higher, flips.b_higher, flips.both_perfect, flips.both_zero, flips.same_between)
    assert sum(len(group) for group in five) == cmp.n_tasks == 6
    assert {one.task for group in five for one in group} == common
    # a task one side has no valid trial of is dropped from that side, and named on the other
    assert [(one.task, one.a, one.b) for one in flips.dropped] == [
        ("t6", None, Side(1, 1)),
        ("t7", Side(0, 1), None),
        ("t8", Side(1, 1), None),
    ]
    assert flips.a == cmp.a and flips.b == cmp.b
    assert flips.unmatched_reason is None


def test_task_flips_leaves_a_grader_error_out_as_it_leaves_an_infra_error_out(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, _P], "b": [Outcome.GRADER_ERROR, _F]}})
    flips = _flips(cat_dir, "run-1:a", "run-1:b")

    assert _tasks(flips.a_higher) == ("t1",)
    assert [(one.task, one.a, one.b) for one in flips.dropped] == [("t0", Side(1, 1), None)]


def test_task_flips_reports_scores_as_count_over_epochs(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _FLIPPED})
    flips = _flips(cat_dir, "run-1:a", "run-1:b")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        scores = {arm: task_scores(store.trials("run-1", arm_id=arm)) for arm in ("a", "b")}

    assert len(flips.a_higher) == 2
    (fourth,) = flips.a_higher[1:]
    assert (fourth.a, fourth.b) == (Side(2, 3), Side(1, 3))
    assert (str(fourth.a), str(fourth.b)) == ("2/3", "1/3")
    (half,) = flips.same_between
    assert (str(half.a), str(half.b)) == ("1/2", "1/2")
    # what a side says is the score task_scores takes of the same trials
    for group in (
        flips.a_higher,
        flips.b_higher,
        flips.both_perfect,
        flips.both_zero,
        flips.same_between,
    ):
        for one in group:
            for side, arm in ((one.a, "a"), (one.b, "b")):
                assert side is not None
                assert side.passed / side.valid == scores[arm][one.task]


def test_task_flips_with_one_epoch_are_the_pass_fail_flips(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {arm: _SIXTY[arm] for arm in ("one", "seven")}})
    flips = _flips(cat_dir, "run-1:one", "run-1:seven")
    (cmp,) = _compare(cat_dir, "run-1:one", "run-1:seven")

    assert len(flips.a_higher) == cmp.a_pass_b_fail == 1
    assert len(flips.b_higher) == cmp.b_pass_a_fail == 7
    assert len(flips.both_zero) == cmp.both_fail == 52
    assert flips.both_perfect == flips.same_between == flips.dropped == ()


def test_task_flips_keeps_the_join_rule(tmp_path: Path) -> None:
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": ({"a": [_P, _F]}, {}),
            "run-2": ({"b": [_P, _P]}, {"task_set_hash": _OTHER_HASH}),
        },
    )
    flips = _flips(cat_dir, "run-1:a", "run-2:b")
    (cmp,) = _compare(cat_dir, "run-1:a", "run-2:b")

    assert flips.unmatched_reason == cmp.unmatched_reason
    assert flips.unmatched_reason is not None
    assert "task-set hashes differ" in flips.unmatched_reason
    assert (flips.a, flips.b) == (cmp.a, cmp.b) == (ArmRef("run-1", "a"), ArmRef("run-2", "b"))
    for group in (
        flips.a_higher,
        flips.b_higher,
        flips.both_perfect,
        flips.both_zero,
        flips.same_between,
        flips.dropped,
    ):
        assert group == ()


def test_a_task_neither_arm_has_a_valid_trial_of_is_in_no_group(tmp_path: Path) -> None:
    # t1 is pending on one arm and an infra error on the other: neither scored it, so it
    # says nothing of where they disagree, and it is not dropped from one side either.
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, None, _F, _F], "b": [_X, _X, None, _F]}})
    flips = _flips(cat_dir, "run-1:a", "run-1:b")

    assert flips.a_higher == flips.b_higher == flips.both_perfect == flips.same_between == ()
    assert _tasks(flips.both_zero) == ("t3",)
    assert [(one.task, one.a, one.b) for one in flips.dropped] == [
        ("t0", Side(1, 1), None),
        ("t2", Side(0, 1), None),
    ]
    assert "t1" not in {one.task for _, group in flips.groups for one in group}


def test_task_flips_takes_each_arm_as_its_reference_or_as_written(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _FLIPPED})
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        given = task_flips(store, ArmRef("run-1", "a"), ArmRef("run-1", "b"))
        written = task_flips(store, "run-1:a", "run-1:b")

    assert given == written
    assert given.groups


def test_task_flips_names_the_trial_a_link_to_a_task_opens(tmp_path: Path) -> None:
    # the first arm's trial of the task's lowest epoch, and the second arm's where the first
    # arm has none of the task at all
    cat_dir = _seed(tmp_path, {"run-1": _OPENED})
    flips = _flips(cat_dir, "run-1:a", "run-1:b")
    with FileCatalog(cat_dir) as cat:
        trials = {(t.arm_id, t.task_id): t for t in EvalStore(cat).trials("run-1") if t.epoch == 0}

    assert [(one.task, one.opened) for _, group in flips.groups for one in group] == [
        ("t0", trials[("a", "t0")]),
        ("t1", trials[("a", "t1")]),
        ("t2", trials[("b", "t2")]),
    ]


def test_task_flips_names_an_arm_that_is_none_as_compare_does(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P], "b": [_F]}})
    with pytest.raises(EvalStoreError, match="unknown run"):
        _flips(cat_dir, "nope:a", "run-1:b")
    with pytest.raises(EvalStoreError, match="no arm 'nobody'"):
        _flips(cat_dir, "run-1:nobody", "run-1:b")
    with pytest.raises(ValueError, match="RUN:ARM"):
        _flips(cat_dir, "a", "run-1:b")
    with pytest.raises(ValueError, match="two arms"):
        _flips(cat_dir, "run-1:a", "run-1:a")


# --- the cohorts of the arms chosen ---------------------------------------------------------------


def test_cohorts_groups_the_arms_by_their_runs_task_set_and_prompt(tmp_path: Path) -> None:
    # the groups come in the order of the first arm in each, and a group's arms as named
    cat_dir = _seed(
        tmp_path,
        {
            "same-1": {"a": [_P, _F], "b": [_F]},
            "same-2": {"x": [_P, _F]},
            "other": ({"y": [_P]}, {"task_set_hash": _OTHER_HASH}),
        },
    )
    with FileCatalog(cat_dir) as cat:
        groups = cohorts(EvalStore(cat), "same-2:x", "other:y", "same-1:b", "same-1:a")

    assert [
        (one.task_set_hash, one.prompt_hash, [str(member.ref) for member in one.members])
        for one in groups
    ] == [
        (_HASH, _HASH, ["same-2:x", "same-1:b", "same-1:a"]),
        (_OTHER_HASH, _HASH, ["other:y"]),
    ]
    first = groups[0]
    assert [(one.run.run_id, one.arm.model) for one in first.members] == [
        ("same-2", "m-x"),
        ("same-1", "m-b"),
        ("same-1", "m-a"),
    ]
    # the tasks planned among a group's arms, each counted once whatever its epochs
    assert [one.n_tasks for one in groups] == [2, 1]


def test_cohorts_names_an_arm_that_is_none_as_compare_does(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P]}})
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        assert cohorts(store, ArmRef("run-1", "a")) == cohorts(store, "run-1:a")
        with pytest.raises(EvalStoreError, match="unknown run: 'run-2'"):
            cohorts(store, "run-1:a", "run-2:b")
        with pytest.raises(ValueError, match="expected an arm as RUN:ARM, got 'a'"):
            cohorts(store, "run-1:a", "a")
