"""A ratio as a percentage, for the reports."""

from __future__ import annotations


def percent(part: int, whole: int) -> float:
    """``part`` of ``whole`` as a percentage, from 0 to 100."""
    return 100.0 * part / whole
