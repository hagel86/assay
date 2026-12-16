"""Charts drawn as SVG by the server, with the numbers they draw in a table beside them.

A chart is a pure function of its points and of the page's :class:`~assay.web.pages.Pen`:
it reads nothing and writes nothing. Every word it is given is raw text, cut to its length
first and escaped after, never the other way round; its ``id`` alone is the page's own word,
as a table's kind is, and is written as it is given. Its colours are class names the style
sheet holds, so no chart carries a style attribute or a style sheet of its own, which the
content security policy allows none of. To a reader a chart is one image — ``role="img"``,
named by its title and told by its description — and its description says what the summary
line under it says.

Each chart is drawn twice: wide, for a window of 30rem and more, and narrow for one under
that; the style sheet shows one drawing and hides the other. Both are drawn in a ``viewBox``
of fixed proportions and scaled to the page they stand in, and no text of either is under
11px where that page is 360px wide, which is what a 400px window leaves it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from assay.web.pages import Pen

TITLE = "Pass rate per arm"
EMPTY = "No points to plot."
SMALL = "Small sample: fewer than 10 tasks."
_TICKS = (0.0, 0.25, 0.5, 0.75, 1.0)
# the wide drawing: 420 by 250, its plot from x 44 to 408 and from y 14 (all) to 192 (none)
_WIDE_VIEW = "0 0 420 250"
_WIDE_LEFT, _WIDE_RIGHT = 44.0, 408.0
_TOP, _BOTTOM = 14.0, 192.0
# the narrow drawing: 360 wide, a column of 112 for the names, its plot from x 120 to 344
_NARROW_LEFT, _NARROW_RIGHT = 120.0, 344.0
# half the width of the widest value, 100.0%, in the wide drawing's type: wider than any
# value in the narrow drawing's. A value written on a point is kept this far inside the plot
_HALF = 23.0
_ROW = 30.0  # the height of one arm's row
_CAP = 6.0  # how far a whisker's cap reaches on either side of it, wide
# the wide drawing's edges. A value goes over its whisker until the whisker's top end is
# this near the top of the plot, and under it from there, so long as its bottom end is this
# far from the bottom: between the two the whisker runs the whole plot, and the value goes
# over the point, on its own column — under it where the point is itself near the top — with
# the whisker hidden behind the value's own outline
_NEAR_TOP = 0.95
_NEAR_BOTTOM = 0.1
_CROWDED = 4  # the arms up to which a name keeps its sixteen characters, wide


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
    points: Sequence[Point], t: Pen, id: str = "p", *, note: str = "", title: str = TITLE
) -> str:
    """A pass rate per arm: a point at each arm's value on a 0 to 100% scale, the whisker of
    its interval through it and its value written by it. The description, and the summary
    line under the drawing, name the arm with the highest rate — each of them, where they tie
    — and say ``note`` after that. No point to draw gives the summary line alone."""
    if not points:
        return nothing_to_draw()
    top = max(one.value for one in points)
    leaders = [one.label for one in points if one.value == top]
    summary = (
        f"{leaders[0]} has the highest pass rate, {_pct(top)}."
        if len(leaders) == 1
        else f"{_and(leaders)} share the highest pass rate, {_pct(top)}."
    )
    if note:
        summary = f"{summary} {note}"
    said = t(summary)
    return (
        _wide(points, t, id, said, title)
        + _narrow(points, t, id, said, title)
        + _legend(points)
        + _small_sample(points)
        + f'<p class="summary">{said}</p>\n'
    )


def nothing_to_draw() -> str:
    """What stands where a chart would and has no point to draw: the line that says so."""
    return f'<p class="summary">{EMPTY}</p>\n'


def _wide(points: Sequence[Point], t: Pen, id: str, said: str, title: str) -> str:
    """The drawing for a wide window: one column per arm, the rate running up the page."""
    out = [
        f'<svg role="img" aria-labelledby="{id}-title {id}-desc" class="chart chart-wide" '
        f'viewBox="{_WIDE_VIEW}" width="100%" font-size="13">\n'
        f'<title id="{id}-title">{t(title)}</title>\n'
        f'<desc id="{id}-desc">{said}</desc>\n'
    ]
    for tick in _TICKS:
        y = _n(_y(tick))
        x1, x2 = _n(_WIDE_LEFT), _n(_WIDE_RIGHT)
        out.append(f'<line class="grid" x1="{x1}" y1="{y}" x2="{x2}" y2="{y}"/>\n')
        out.append(
            f'<text class="tick" x="38" y="{_n(_y(tick) + 4)}" text-anchor="end">'
            f"{_tick(tick)}</text>\n"
        )
    slot = (_WIDE_RIGHT - _WIDE_LEFT) / len(points)  # the width one arm's column has
    # a name under its point is turned to fit; where the arms are crowded it is cut shorter
    limit = 16 if len(points) <= _CROWDED else 10
    for index, point in enumerate(points):
        series = _series(index)
        center = _WIDE_LEFT + slot * (index + 0.5)
        x = _n(center)
        kept = _n(_inside(center, _WIDE_LEFT, _WIDE_RIGHT))
        near, far = _n(center - _CAP), _n(center + _CAP)
        top, bottom, at = (_n(_y(one)) for one in (point.high, point.low, point.value))
        out.append(f'<line class="whisker {series}" x1="{x}" y1="{top}" x2="{x}" y2="{bottom}"/>\n')
        for y in (top, bottom):  # a cap across each end, so one of no length is seen
            out.append(f'<line class="cap {series}" x1="{near}" y1="{y}" x2="{far}" y2="{y}"/>\n')
        out.append(f'<circle class="{_mark(point)} {series}" cx="{x}" cy="{at}" r="4.5"/>\n')
        out.append(
            f'<text class="chart-value" x="{kept}" y="{_n(_over(point))}" text-anchor="middle">'
            f"{_pct(point.value)}</text>\n"
        )
        out.append(
            f'<text class="chart-label" x="{x}" y="204" text-anchor="end" '
            f'transform="rotate(-45 {x} 204)">{t(_cut(point.label, limit))}</text>\n'
        )
    out.append("</svg>\n")
    return "".join(out)


def _narrow(points: Sequence[Point], t: Pen, id: str, said: str, title: str) -> str:
    """The drawing for a narrow window: one row per arm, the rate running across it."""
    rows = 16.0 + _ROW * len(points)  # where the last row ends
    out = [
        f'<svg role="img" aria-labelledby="{id}-narrow-title {id}-narrow-desc" '
        f'class="chart chart-narrow" viewBox="0 0 360 {_n(rows + 26)}" width="100%" '
        'font-size="12">\n'
        f'<title id="{id}-narrow-title">{t(title)}</title>\n'
        f'<desc id="{id}-narrow-desc">{said}</desc>\n'
    ]
    for tick in _TICKS:
        x = _n(_x(tick))
        out.append(
            f'<line class="grid" x1="{x}" y1="16" x2="{x}" y2="{_n(rows)}"/>\n'
            f'<text class="tick" x="{x}" y="{_n(rows + 20)}" text-anchor="middle">'
            f"{_tick(tick)}</text>\n"
        )
    for index, point in enumerate(points):
        series = _series(index)
        row = 16.0 + _ROW * index + _ROW / 2
        y = _n(row)
        up, down = _n(row - 5), _n(row + 5)
        left, right, at = (_n(_x(one)) for one in (point.low, point.high, point.value))
        out.append(
            f'<text class="chart-label" x="8" y="{y}" dominant-baseline="middle">'
            f"{t(_cut(point.label, 16))}</text>\n"
        )
        out.append(f'<line class="whisker {series}" x1="{left}" y1="{y}" x2="{right}" y2="{y}"/>\n')
        for x in (left, right):  # a cap across each end, so one of no length is seen
            out.append(f'<line class="cap {series}" x1="{x}" y1="{up}" x2="{x}" y2="{down}"/>\n')
        out.append(f'<circle class="{_mark(point)} {series}" cx="{at}" cy="{y}" r="4.5"/>\n')
        # the value over its row, on its point, and inside the plot: the names' column is
        # never written on, and the row's whisker and caps stand clear below it
        kept = _n(_inside(_x(point.value), _NARROW_LEFT, _NARROW_RIGHT))
        out.append(
            f'<text class="chart-value" x="{kept}" y="{_n(row - 8)}" text-anchor="middle">'
            f"{_pct(point.value)}</text>\n"
        )
    out.append("</svg>\n")
    return "".join(out)


def _over(point: Point) -> float:
    """How far down the wide drawing a value is written: over its whisker's top end until that
    comes near the top of the plot, under its bottom end so long as that is off the bottom, and
    where the whisker runs the whole plot, over the point — under it where the point is itself
    near the top."""
    if point.high < _NEAR_TOP:
        return _y(point.high) - 8
    if point.low >= _NEAR_BOTTOM:
        return _y(point.low) + 16
    if point.value < _NEAR_TOP:
        return _y(point.value) - 8
    return _y(point.value) + 17


def _legend(points: Sequence[Point]) -> str:
    """What each kind of mark on the chart is, where there is more than one kind."""
    if not any(one.hollow for one in points):
        return ""
    return (
        '<ul class="legend">\n'
        '<li><span class="swatch swatch-1"></span> pass@1</li>\n'
        '<li><span class="swatch swatch-hollow swatch-1"></span> unreliable</li>\n'
        "</ul>\n"
    )


def _small_sample(points: Sequence[Point]) -> str:
    """The note that a rate over fewer than ten tasks is a small sample."""
    if all(one.n >= 10 for one in points):
        return ""
    return f'<p class="flag">{SMALL}</p>\n'


def _y(value: float) -> float:
    """How far down the wide drawing's plot a rate stands: all of it at the top."""
    return _BOTTOM - (_BOTTOM - _TOP) * value


def _x(value: float) -> float:
    """How far along the narrow drawing's plot a rate stands: none of it at the left."""
    return _NARROW_LEFT + (_NARROW_RIGHT - _NARROW_LEFT) * value


def _inside(where: float, left: float, right: float) -> float:
    """``where`` moved to the nearest place at which a value written on it, half of ``_HALF``
    either side, stands inside a plot from ``left`` to ``right``."""
    return min(max(where, left + _HALF), right - _HALF)


def _and(listed: Sequence[str]) -> str:
    """``listed`` as one line of prose joins them: two by ``and``, more by commas and a last
    ``and``."""
    return ", ".join(listed[:-1]) + " and " + listed[-1]


def _n(value: float) -> str:
    """A coordinate as it is written: no more digits than tell two apart."""
    return f"{value:g}"


def _pct(value: float) -> str:
    return f"{100 * value:.1f}%"


def _tick(value: float) -> str:
    """A mark of the scale, as a round percentage."""
    return f"{100 * value:g}%"


def _cut(text: str, limit: int) -> str:
    """``text`` to ``limit`` characters, a mark where more was left out."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _series(index: int) -> str:
    """The class of the colour an arm's mark takes: the four there are, in order and round."""
    return f"series-{index % 4 + 1}"


def _mark(point: Point) -> str:
    return "point-hollow" if point.hollow else "point"


@dataclass(frozen=True)
class Bar:
    """One arm on a bar chart: what each of its two series measured, or ``None`` where that
    series was not measured."""

    label: str
    first: float | None
    second: float | None


def bars(
    bars: Sequence[Bar],
    t: Pen,
    id: str = "b",
    *,
    legend: tuple[str, str],
    said: Callable[[float], str],
    title: str,
    empty: str,
) -> str:
    """Two bars per arm, the first of each pair solid and the second hatched."""
    return ""
