"""Pure per-arm statistics: task scores, pass@1, Wilson CI, cluster bootstrap CI (EV11a)."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from typing import Protocol

from assay.types import Outcome

_Z_95 = 1.959963984540054
_EXCLUDED_OUTCOMES = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})


class StatsError(ValueError):
    """Raised on empty or invalid inputs to statistics functions."""


class TrialLike(Protocol):
    @property
    def task_id(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def outcome(self) -> str | None: ...


def _group_valid_scores(
    trials: Sequence[TrialLike], *, drop_outcomes: frozenset[str] = _EXCLUDED_OUTCOMES
) -> tuple[dict[str, float], tuple[str, ...]]:
    seen_tasks: set[str] = set()
    passed: dict[str, int] = {}
    valid: dict[str, int] = {}
    for trial in trials:
        seen_tasks.add(trial.task_id)
        if trial.status != "done" or trial.outcome is None or trial.outcome in drop_outcomes:
            continue
        valid[trial.task_id] = valid.get(trial.task_id, 0) + 1
        if trial.outcome == Outcome.PASSED.value:
            passed[trial.task_id] = passed.get(trial.task_id, 0) + 1
    scores = {tid: passed.get(tid, 0) / valid[tid] for tid in sorted(valid)}
    dropped = tuple(sorted(seen_tasks - set(valid)))
    return scores, dropped


def task_scores(trials: Sequence[TrialLike], *, drop_crashes: bool = False) -> dict[str, float]:
    """Per-task pass fraction ``s_i = c_i / k_i`` over valid completed trials."""
    excluded = (
        _EXCLUDED_OUTCOMES | frozenset({Outcome.HARNESS_CRASH.value})
        if drop_crashes
        else _EXCLUDED_OUTCOMES
    )
    scores, _ = _group_valid_scores(trials, drop_outcomes=excluded)
    return scores


def dropped_tasks(trials: Sequence[TrialLike]) -> tuple[str, ...]:
    """Tasks present in ``trials`` that have zero valid completed trials."""
    _, dropped = _group_valid_scores(trials)
    return dropped


def valid_trial_count(trials: Sequence[TrialLike]) -> int:
    """Trials that are finished and count toward a score (6.3): done, and not excluded."""
    return sum(
        1
        for t in trials
        if t.status == "done" and t.outcome is not None and t.outcome not in _EXCLUDED_OUTCOMES
    )


def _ordered_values(scores: Mapping[str, float] | Sequence[float]) -> list[float]:
    if isinstance(scores, Mapping):
        vals = [float(scores[k]) for k in sorted(scores)]
    else:
        vals = [float(v) for v in scores]
    if not vals:
        raise StatsError("cannot compute statistics on an empty score collection")
    return vals


def pass_at_1(scores: Mapping[str, float] | Sequence[float]) -> float:
    """Mean of per-task scores (never pooled across trials)."""
    vals = _ordered_values(scores)
    return sum(vals) / len(vals)


def wilson(x: int, n: int, *, z: float = _Z_95) -> tuple[float, float]:
    """Two-sided Wilson score 95% confidence interval for ``x`` passes in ``n`` tasks."""
    if n <= 0 or x < 0 or x > n:
        raise StatsError(f"invalid Wilson arguments: x={x}, n={n}")
    p = x / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    # At no passes the interval starts at 0, and at all of them it ends at 1. The clamps
    # are for that, but center and half are equal there in exact arithmetic, and their
    # difference is a rounding's worth off the bound: 2.8e-17 above 0 for n of 12.
    return (
        0.0 if x == 0 else max(0.0, center - half),
        1.0 if x == n else min(1.0, center + half),
    )


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def cluster_bootstrap_ci(
    scores: Mapping[str, float] | Sequence[float],
    resamples: int = 10000,
    seed: int = 11,
) -> tuple[float, float]:
    """Task-cluster 95% percentile bootstrap interval over per-task scores."""
    vals = _ordered_values(scores)
    if resamples < 1:
        raise StatsError("resamples must be >= 1")
    first = vals[0]
    if all(v == first for v in vals):
        return (first, first)
    rng = random.Random(seed)
    n = len(vals)
    means = sorted(sum(rng.choices(vals, k=n)) / n for _ in range(resamples))
    return (_quantile(means, 0.025), _quantile(means, 0.975))
