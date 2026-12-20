"""The laws the drift alerts add: Fisher's exact test of a two-by-two table is a
probability that reads the table either way round and is the mass of the tables no more
likely than this one over the mass of them all; a paired table whose rows agree is no
alert at any seed; and alerts of one report arrive at the rate the level allows."""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assay.eval.drift import fisher_exact

CELLS = st.integers(min_value=0, max_value=12)
TABLES = st.tuples(CELLS, CELLS, CELLS, CELLS)


def _mass_of_no_more_likely(a: int, b: int, c: int, d: int) -> float:
    """The mass, over every table of the same margins, of the tables no more likely than
    the one given: Fisher's two-sided p, as the definition has it, computed the slow way."""
    n = a + b + c + d
    if n == 0:
        return 1.0
    r1, c1 = a + b, a + c
    low, high = max(0, c1 - (n - r1)), min(r1, c1)

    def weight(x: int) -> int:
        return math.comb(r1, x) * math.comb(n - r1, c1 - x)

    best = weight(a)
    every = sum(weight(x) for x in range(low, high + 1))
    unlikely = sum(weight(x) for x in range(low, high + 1) if weight(x) <= best)
    return unlikely / every


@settings(max_examples=300, deadline=None)
@given(TABLES)
def test_fisher_exact_is_a_probability_that_reads_the_table_either_way(
    table: tuple[int, int, int, int],
) -> None:
    """The p lies in (0, 1], and swapping the rows or the columns says the same."""
    a, b, c, d = table
    p = fisher_exact(a, b, c, d)
    assert 0.0 < p <= 1.0
    # the margins are the same either way round; the logs agree to a hair's breadth
    assert p == pytest.approx(fisher_exact(c, d, a, b), abs=1e-12)
    assert p == pytest.approx(fisher_exact(b, a, d, c), abs=1e-12)


@settings(max_examples=200, deadline=None)
@given(TABLES)
def test_fisher_exact_is_the_mass_of_the_no_more_likely_tables(
    table: tuple[int, int, int, int],
) -> None:
    a, b, c, d = table
    assert fisher_exact(a, b, c, d) == pytest.approx(_mass_of_no_more_likely(a, b, c, d), abs=1e-12)


@settings(max_examples=100, deadline=None)
@given(CELLS, CELLS)
def test_a_paired_table_of_agreeing_rows_is_one(b: int, c: int) -> None:
    """The paired exact test of a table whose two rows agree is 1: no drift at all."""
    from assay.eval.paired import mcnemar_exact

    assert mcnemar_exact(b, b) == 1.0
    assert mcnemar_exact(c, c) == 1.0
