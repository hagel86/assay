"""What the eval commands' reports do not carry, read off an arm's trials by the reports' own
rules: the agent time and the tokens of the finished trials."""

from __future__ import annotations

from typing import Any

import pytest

from assay.eval.metrics import Counted, Timed, timed, tokens
from assay.eval.store import EvalTrial


def _trial(number: int, outcome: str | None = "passed", **kept: Any) -> EvalTrial:
    """A finished trial of arm ``a`` that ended in ``outcome``, holding what ``kept`` says; its
    status may be given among ``kept`` to make a trial that is not finished."""
    return EvalTrial(
        f"t{number}", "r", "a", f"x{number}", 0, kept.pop("status", "done"), outcome, **kept
    )


def test_timed_gives_each_mean_over_the_finished_trials_that_hold_a_value() -> None:
    """The agent time of an arm's trials: the mean over the finished trials that hold a value —
    an excluded outcome among them, as its report counts it — and the mean over those of them
    that passed; each counted beside the finished and the passed."""
    trials = [
        _trial(1, agent_wall_seconds=10.0),
        _trial(2, agent_wall_seconds=30.0),
        _trial(3, "infra_error", agent_wall_seconds=50.0),
        _trial(4, agent_wall_seconds=None),
        _trial(5, status="running", agent_wall_seconds=70.0),
        _trial(6, None, agent_wall_seconds=70.0),
    ]

    found = timed(trials)

    assert found == Timed(finished=4, n=3, all_mean=30.0, passed=3, p=2, passing_mean=20.0)


def test_a_mean_that_does_not_divide_whole_keeps_its_fraction() -> None:
    """A mean is a mean and not a count: three times of 10, 10 and 20 seconds make thirteen and
    a third, and five tokens over three trials make one and two thirds."""
    trials = [
        _trial(1, agent_wall_seconds=10.0, input_tokens=1, output_tokens=1),
        _trial(2, agent_wall_seconds=10.0, input_tokens=2, output_tokens=2),
        _trial(3, agent_wall_seconds=20.0, input_tokens=2, output_tokens=2),
    ]

    found, spent = timed(trials), tokens(trials)

    assert (found.all_mean, found.passing_mean) == (40 / 3, 40 / 3)
    assert (spent.mean_input, spent.mean_output) == (5 / 3, 5 / 3)


def test_timed_passing_mean_is_none_where_no_passing_trial_holds_a_value() -> None:
    found = timed([_trial(1, "failed_tests", agent_wall_seconds=10.0), _trial(2)])

    assert found == Timed(finished=2, n=1, all_mean=10.0, passed=1, p=0, passing_mean=None)


@pytest.mark.parametrize(
    ("trials", "finished", "passed"),
    [
        ([], 0, 0),
        ([_trial(1)], 1, 1),
        ([_trial(1, status="running", agent_wall_seconds=1.0)], 0, 0),
        ([_trial(1, None, agent_wall_seconds=1.0)], 0, 0),
    ],
    ids=["none", "no value", "unfinished", "no outcome"],
)
def test_timed_measures_nothing_where_no_finished_trial_holds_a_value(
    trials: list[EvalTrial], finished: int, passed: int
) -> None:
    found = timed(trials)

    assert found == Timed(
        finished=finished, n=0, all_mean=None, passed=passed, p=0, passing_mean=None
    )


def test_a_time_of_zero_is_a_measurement() -> None:
    found = timed([_trial(1, agent_wall_seconds=0.0)])

    assert found.n == 1 and found.all_mean == 0.0 and found.passing_mean == 0.0


def test_tokens_give_each_mean_over_the_measured_finished_trials() -> None:
    """A trial is measured where it is finished and holds both an input and an output count;
    the mean input and the mean output are over the measured trials, which are counted beside
    the finished."""
    trials = [
        _trial(1, input_tokens=100, output_tokens=40),
        _trial(2, "failed_tests", input_tokens=300, output_tokens=20),
        _trial(3, input_tokens=999),
        _trial(4, status="running", input_tokens=50, output_tokens=50),
        _trial(5, None, input_tokens=50, output_tokens=50),
    ]

    found = tokens(trials)

    assert found == Counted(finished=3, n=2, mean_input=200.0, mean_output=30.0)


@pytest.mark.parametrize(
    ("trials", "finished"),
    [
        ([], 0),
        ([_trial(1)], 1),
        ([_trial(1, input_tokens=5)], 1),
        ([_trial(1, output_tokens=5)], 1),
        ([_trial(1, status="running", input_tokens=5, output_tokens=5)], 0),
    ],
    ids=["none", "no count", "input only", "output only", "unfinished"],
)
def test_tokens_measure_nothing_where_no_finished_trial_is_measured(
    trials: list[EvalTrial], finished: int
) -> None:
    found = tokens(trials)

    assert found == Counted(finished=finished, n=0, mean_input=None, mean_output=None)


def test_a_count_of_zero_tokens_is_a_measurement() -> None:
    found = tokens([_trial(1, input_tokens=0, output_tokens=0)])

    assert found == Counted(finished=1, n=1, mean_input=0.0, mean_output=0.0)
