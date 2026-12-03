"""Pure paired comparison statistics: McNemar, paired bootstrap, sign-flip, Holm, power, MDE (EV11b)."""

from __future__ import annotations

from collections.abc import Sequence


def mcnemar_exact(b: int, c: int) -> float:
    raise NotImplementedError


def paired_bootstrap_ci(
    d: Sequence[float],
    resamples: int = 10000,
    seed: int = 11,
) -> tuple[float, float]:
    raise NotImplementedError


def sign_flip_test(
    d: Sequence[float],
    draws: int = 20000,
    seed: int = 11,
) -> float:
    raise NotImplementedError


def holm(pvalues: Sequence[float]) -> tuple[float, ...]:
    raise NotImplementedError


def power(n: int, q: float, gap: float, *, alpha: float = 0.05) -> float:
    raise NotImplementedError


def mde(n: int, q: float, *, target_power: float = 0.80, alpha: float = 0.05) -> float:
    raise NotImplementedError
