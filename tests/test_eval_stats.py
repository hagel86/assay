"""Acceptance tests for EV11a: per-arm statistics core."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from assay.eval.stats import (
    StatsError,
    cluster_bootstrap_ci,
    dropped_tasks,
    pass_at_1,
    task_scores,
    wilson,
)


@dataclass(frozen=True)
class _Row:
    task_id: str
    outcome: str | None
    status: str = "done"


def test_wilson_matches_reference_values() -> None:
    lo, hi = wilson(30, 60)
    assert round(lo, 3) == 0.377
    assert round(hi, 3) == 0.623

    lo0, hi0 = wilson(0, 10)
    assert lo0 == 0.0
    assert hi0 > 0.0

    with pytest.raises(StatsError):
        wilson(0, 0)
    with pytest.raises(StatsError):
        wilson(5, 3)


def test_wilson_is_centered_off_the_observed_share() -> None:
    # The Wilson interval is not the observed share plus and minus a margin. Its center
    # is pulled toward one half, by z^2 / (2n), which is what keeps it from collapsing to
    # a point at 0 or at 1: with 0 passes in 10 tasks it still runs up to 0.28, and with
    # 10 in 10 it starts at 0.72. The margin is the same either way, so a center of the
    # observed share alone would give 0.14 and 0.86, half the interval.
    assert wilson(0, 10) == pytest.approx((0.0, 0.27753), abs=1e-4)
    assert wilson(10, 10) == pytest.approx((0.72247, 1.0), abs=1e-4)


def test_task_scores_excludes_platform_errors_counts_invalid_zero_and_reports_dropped() -> None:
    trials = [
        _Row("t1", "passed"),
        _Row("t1", "failed_tests"),
        _Row("t1", "passed"),
        _Row("t2", "passed"),
        _Row("t2", "infra_error"),
        _Row("t2", "invalid"),
        _Row("t3", "infra_error"),
        _Row("t3", "grader_error"),
    ]
    scores = task_scores(trials)
    assert scores["t1"] == pytest.approx(2.0 / 3.0)
    assert scores["t2"] == pytest.approx(0.5)  # 1 passed, 1 invalid(=0), 1 infra(excluded)
    assert "t3" not in scores
    assert dropped_tasks(trials) == ("t3",)


def test_pass_at_1_averages_task_scores_not_pooled_trials() -> None:
    # t1 has 3 passing trials (score 1.0); t2 has 1 failing trial (score 0.0).
    # Mean of task scores = 0.5; pooled trial mean would be 3/4 = 0.75.
    trials = [
        _Row("t1", "passed"),
        _Row("t1", "passed"),
        _Row("t1", "passed"),
        _Row("t2", "failed_tests"),
    ]
    scores = task_scores(trials)
    assert pass_at_1(scores) == pytest.approx(0.5)


def test_cluster_bootstrap_deterministic_point_for_constant_and_widens_with_spread() -> None:
    assert cluster_bootstrap_ci([0.5, 0.5, 0.5, 0.5], resamples=500, seed=1) == (0.5, 0.5)

    tight = [0.45, 0.50, 0.55, 0.48, 0.52, 0.50, 0.49, 0.51]
    spread = [0.0, 0.05, 0.1, 0.25, 0.75, 0.85, 0.95, 1.0]
    lo1, hi1 = cluster_bootstrap_ci(tight, resamples=1000, seed=11)
    lo2, hi2 = cluster_bootstrap_ci(tight, resamples=1000, seed=11)
    lo_sp, hi_sp = cluster_bootstrap_ci(spread, resamples=1000, seed=11)
    lo_other, hi_other = cluster_bootstrap_ci(spread, resamples=1000, seed=99)

    assert (lo1, hi1) == (lo2, hi2)
    assert lo1 <= pass_at_1(tight) <= hi1
    assert (hi_sp - lo_sp) > (hi1 - lo1)
    assert (lo_sp, hi_sp) != (lo_other, hi_other)


def test_empty_inputs_raise_stats_error() -> None:
    with pytest.raises(StatsError):
        pass_at_1([])
    with pytest.raises(StatsError):
        pass_at_1({})
    with pytest.raises(StatsError):
        cluster_bootstrap_ci([])
