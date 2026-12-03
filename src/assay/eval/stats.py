"""Pure per-arm statistics: task scores, pass@1, Wilson CI, cluster bootstrap CI (EV11a)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol


class StatsError(ValueError):
    """Raised on empty or invalid inputs to statistics functions."""


class TrialLike(Protocol):
    task_id: str
    status: str
    outcome: str | None


def task_scores(trials: Sequence[TrialLike]) -> dict[str, float]:
    raise NotImplementedError


def dropped_tasks(trials: Sequence[TrialLike]) -> tuple[str, ...]:
    raise NotImplementedError


def pass_at_1(scores: Mapping[str, float] | Sequence[float]) -> float:
    raise NotImplementedError


def wilson(x: int, n: int) -> tuple[float, float]:
    raise NotImplementedError


def cluster_bootstrap_ci(
    scores: Mapping[str, float] | Sequence[float],
    resamples: int = 10000,
    seed: int = 11,
) -> tuple[float, float]:
    raise NotImplementedError
