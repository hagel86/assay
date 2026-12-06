"""Pure paired comparison statistics: McNemar, bootstrap, sign-flip, Holm, power, MDE (EV11b)."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

from assay.eval.stats import StatsError, cluster_bootstrap_ci

_EXACT_SIGN_FLIP_LIMIT = 16


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact binomial McNemar p-value for discordant pair counts ``b`` and ``c``."""
    if b < 0 or c < 0:
        raise StatsError(f"discordant counts must be >= 0, got b={b}, c={c}")
    n = b + c
    if n == 0 or b == c:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1))
    return min(1.0, math.ldexp(tail, 1 - n))


def paired_bootstrap_ci(
    d: Sequence[float],
    resamples: int = 10000,
    seed: int = 11,
) -> tuple[float, float]:
    """95% percentile paired bootstrap interval over per-task differences ``d_i``."""
    return cluster_bootstrap_ci(d, resamples=resamples, seed=seed)


def sign_flip_test(
    d: Sequence[float],
    draws: int = 20000,
    seed: int = 11,
) -> float:
    """Two-sided paired sign-flip permutation test (exact for <=16 non-zero diffs)."""
    if not d:
        raise StatsError("cannot run sign_flip_test on an empty difference vector")
    if draws < 1:
        raise StatsError("draws must be >= 1")
    nz = [float(x) for x in d if x != 0.0]
    if not nz:
        return 1.0
    obs = abs(sum(nz))
    tol = 1e-12
    if len(nz) <= _EXACT_SIGN_FLIP_LIMIT:
        sums = [0.0]
        for x in nz:
            sums = [s + x for s in sums] + [s - x for s in sums]
        ge = sum(1 for s in sums if abs(s) >= obs - tol)
        return ge / len(sums)

    rng = random.Random(seed)
    ge = 0
    for _ in range(draws):
        total = 0.0
        for x in nz:
            total += x if rng.getrandbits(1) else -x
        if abs(total) >= obs - tol:
            ge += 1
    return (ge + 1) / (draws + 1)


def holm(pvalues: Sequence[float]) -> tuple[float, ...]:
    """Holm-Bonferroni step-down adjusted p-values, preserving input order and capped at 1."""
    m = len(pvalues)
    if m == 0:
        return ()
    for p in pvalues:
        if math.isnan(p) or p < 0.0 or p > 1.0:
            raise StatsError(f"p-value must be in [0, 1], got {p!r}")
    order = sorted(range(m), key=lambda i: pvalues[i])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, idx in enumerate(order):
        val = min(1.0, max(running_max, pvalues[idx] * (m - rank)))
        running_max = val
        adjusted[idx] = val
    return tuple(adjusted)


def _binom_pmf(n: int, k: int, p: float) -> float:
    if p == 0.0:
        return 1.0 if k == 0 else 0.0
    if p == 1.0:
        return 1.0 if k == n else 0.0
    log_p = (
        math.lgamma(n + 1)
        - math.lgamma(k + 1)
        - math.lgamma(n - k + 1)
        + k * math.log(p)
        + (n - k) * math.log(1.0 - p)
    )
    return math.exp(log_p)


def power(n: int, q: float, gap: float, *, alpha: float = 0.05) -> float:
    """Exact two-sided McNemar power for ``n`` paired tasks, discordance ``q``, and true ``gap``."""
    if n <= 0:
        raise StatsError(f"n must be > 0, got {n}")
    if not (0.0 <= q <= 1.0):
        raise StatsError(f"discordance q must be in [0, 1], got {q}")
    if gap < 0.0 or gap > q + 1e-12:
        raise StatsError(f"gap must be in [0, q], got gap={gap}, q={q}")
    if q == 0.0:
        return 0.0
    theta = min(1.0, max(0.0, 0.5 + gap / (2.0 * q)))

    total_power = 0.0
    for d in range(1, n + 1):
        p_d = _binom_pmf(n, d, q)
        if p_d < 1e-15:
            continue
        # Find the largest tail index k_max where mcnemar_exact(k, d - k) <= alpha.
        k_max = -1
        for k in range(d // 2 + 1):
            if mcnemar_exact(k, d - k) <= alpha:
                k_max = k
            else:
                break
        if k_max < 0:
            continue
        cond = 0.0
        for c in range(k_max + 1):
            cond += _binom_pmf(d, c, theta)
            if d - c != c:
                cond += _binom_pmf(d, d - c, theta)
        total_power = max(total_power, p_d * cond)
    return min(1.0, total_power)


def mde(n: int, q: float, *, target_power: float = 0.80, alpha: float = 0.05) -> float:
    """Smallest gap in [0, q] detected with at least ``target_power`` under exact McNemar."""
    if n <= 0:
        raise StatsError(f"n must be > 0, got {n}")
    if not (0.0 < q <= 1.0):
        raise StatsError(f"discordance q must be in (0, 1], got {q}")
    if not (0.0 < target_power < 1.0):
        raise StatsError(f"target_power must be in (0, 1), got {target_power}")
    if power(n, q, q, alpha=alpha) < target_power:
        return q
    lo, hi = 0.0, q
    for _ in range(40):
        mid = (lo + hi) / 2.0
        if power(n, q, mid, alpha=alpha) >= target_power:
            hi = mid
        else:
            lo = mid
    return hi
