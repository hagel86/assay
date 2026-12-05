"""A ratio as a percentage."""

from __future__ import annotations

from assay.eval.ratio import percent


def test_percent_of_nothing_is_nothing() -> None:
    assert percent(0, 4) == 0.0


def test_percent_is_the_part_of_the_whole_as_a_percentage() -> None:
    assert percent(1, 8) == 12.5
    assert percent(5, 8) == 62.5
