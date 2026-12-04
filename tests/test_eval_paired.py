"""Acceptance tests for EV11b: paired-test statistical functions."""

from __future__ import annotations

import pytest

from assay.eval.paired import (
    holm,
    mcnemar_exact,
    mde,
    paired_bootstrap_ci,
    power,
    sign_flip_test,
)
from assay.eval.stats import StatsError


def test_mcnemar_exact_values() -> None:
    assert round(mcnemar_exact(10, 2), 4) == 0.0386
    assert mcnemar_exact(5, 5) == 1.0
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(3, 0) == pytest.approx(0.25)
    with pytest.raises(StatsError):
        mcnemar_exact(-1, 2)


def test_sign_flip_test_exact_and_monte_carlo() -> None:
    assert sign_flip_test([0.0, 0.0, 0.0]) == 1.0
    # 5 positive non-zero values: exact enumeration 2 / 2^5 = 2/32 = 0.0625 regardless of seed
    p_exact_1 = sign_flip_test([0.5, 0.5, 0.5, 0.5, 0.5], draws=10, seed=1)
    p_exact_2 = sign_flip_test([0.5, 0.5, 0.5, 0.5, 0.5], draws=10, seed=99)
    assert p_exact_1 == pytest.approx(0.0625)
    assert p_exact_2 == pytest.approx(0.0625)

    # >16 non-zero differences: seeded Monte Carlo
    many = [0.2 if i % 3 else -0.1 for i in range(20)]
    mc1 = sign_flip_test(many, draws=2000, seed=7)
    mc2 = sign_flip_test(many, draws=2000, seed=7)
    assert mc1 == mc2
    assert 0.0 < mc1 <= 1.0


def test_paired_bootstrap_ci_constant_vectors() -> None:
    assert paired_bootstrap_ci([0.0, 0.0, 0.0, 0.0], resamples=500, seed=11) == (0.0, 0.0)
    assert paired_bootstrap_ci([1.0, 1.0, 1.0, 1.0], resamples=500, seed=11) == (1.0, 1.0)
    with pytest.raises(StatsError):
        paired_bootstrap_ci([])


def test_power_and_mde_match_exact_mcnemar_table() -> None:
    assert abs(power(n=60, q=0.2, gap=0.15) - 0.71) <= 0.01
    assert abs(power(n=60, q=0.3, gap=0.20) - 0.80) <= 0.01

    # MDE grows as discordance q grows and shrinks as n grows
    assert mde(60, 0.4) > mde(60, 0.2)
    assert mde(120, 0.3) < mde(60, 0.3)


def test_holm_adjustment_properties() -> None:
    raw = [0.04, 0.01, 0.20, 0.03]
    adj = holm(raw)
    assert len(adj) == len(raw)
    assert all(a >= r for a, r in zip(adj, raw, strict=True))
    assert all(0.0 <= a <= 1.0 for a in adj)
    # Preserves order: smallest raw -> smallest adjusted
    assert adj[1] <= adj[3] <= adj[0] <= adj[2]
    assert adj == pytest.approx((0.09, 0.04, 0.20, 0.09))
    assert holm([0.8, 0.9]) == (1.0, 1.0)
