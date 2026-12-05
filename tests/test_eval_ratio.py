"""A ratio as a percentage."""

from __future__ import annotations

from assay.eval.ratio import percent


def test_percent_of_nothing_is_nothing() -> None:
    assert percent(0, 4) == 0.0
