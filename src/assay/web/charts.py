"""Charts drawn as SVG by the server. A point is written; no chart is yet."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from assay.web.pages import Pen


@dataclass(frozen=True)
class Point:
    """One arm on a rate chart: its pass@1, the interval it is known by and its tasks."""

    label: str
    value: float
    low: float
    high: float
    n: int
    hollow: bool = False


def dot_whisker(
    points: Sequence[Point], t: Pen, id: str = "p", *, note: str = "", title: str = ""
) -> str:
    """A stub: no chart yet."""
    return ""
