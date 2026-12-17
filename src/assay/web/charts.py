"""Charts drawn as SVG by the server, with the numbers they draw in a table beside them.

A chart is a pure function of its points and of the page's :class:`~assay.web.pages.Pen`:
it reads nothing and writes nothing. Every word it is given is raw text, cut to its length
first and escaped after, never the other way round; its ``id`` alone is the page's own word,
as a table's kind is, and is written as it is given. Its colours are class names the style
sheet holds, so no chart carries a style attribute or a style sheet of its own, which the
content security policy allows none of. A mark given a key takes its colour from the key, so
that a series is one colour on every page; one given no key takes it from its place. To a
reader a chart is one image — ``role="img"``, named by its title and told by its description
— and its description says what the summary line under it says.

Each chart is drawn twice: wide, for a window of 30rem and more, and narrow for one under
that; the style sheet shows one drawing and hides the other. Both are drawn in a ``viewBox``
of fixed proportions and scaled to the page they stand in, and no text of either is under
11px where that page is 360px wide, which is what a 400px window leaves it.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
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
    # What gives the point its colour: the same key, the same colour on every page. None, and
    # it takes the colour of its place.
    key: str | None = None


def dot_whisker(
    points: Sequence[Point],
    t: Pen,
    id: str = "p",
    *,
    note: str = "",
    title: str = TITLE,
    beside: Sequence[str] = (),
) -> str:
    """A pass rate per arm: a point at each arm's value on a 0 to 100% scale, the whisker of
    its interval through it and its value written by it. The description, and the summary
    line under the drawing, name the arm with the highest rate — each of them, where they tie
    — and say ``note`` after that. No point to draw gives the summary line alone. ``beside``
    names the keys of the marks another chart on the page draws and this one does not: a
    point's colour is told apart from them as from the other points', so that the charts of one
    page give one key one colour."""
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
    classes = _classes([one.key for one in points], _PLACES, beside)
    return (
        _wide(points, t, id, said, title, classes)
        + _narrow(points, t, id, said, title, classes)
        + _legend(points)
        + _small_sample(points)
        + f'<p class="summary">{said}</p>\n'
    )


def nothing_to_draw() -> str:
    """What stands where a chart would and has no point to draw: the line that says so."""
    return f'<p class="summary">{EMPTY}</p>\n'


def _wide(
    points: Sequence[Point], t: Pen, id: str, said: str, title: str, classes: Sequence[int]
) -> str:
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
        series = f"series-{classes[index]}"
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


def _narrow(
    points: Sequence[Point], t: Pen, id: str, said: str, title: str, classes: Sequence[int]
) -> str:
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
        series = f"series-{classes[index]}"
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


PALETTE = 8  # the colours the style sheet gives a chart's series, the classes series-1 to -8
_PLACES = 4  # the colours a mark given no key takes by its place, in order and round


def colours(keys: Sequence[str]) -> dict[str, int]:
    """The series class of each of the ``keys``: the colour of the palette its key falls on —
    the same on every page, in every process and whatever the order it is named in — so long
    as no other key falls on it. Where more do, the first of them as text is sorted keeps the
    colour and each other takes the first colour of the palette that no key falls on; where
    the palette has none left, it shares the one it falls on."""
    fallen = {key: _falls_on(key) for key in keys}
    on = Counter(fallen.values())
    free = [number for number in range(1, PALETTE + 1) if number not in on]
    kept: set[int] = set()
    classes: dict[str, int] = {}
    for number, key in sorted((number, key) for key, number in fallen.items()):
        if on[number] == 1 or number not in kept:
            kept.add(number)
            classes[key] = number
        else:
            classes[key] = free.pop(0) if free else number
    return classes


def _falls_on(key: str) -> int:
    """Where ``key`` falls in the palette: the number of its series class, a digest of its
    characters."""
    return hashlib.sha256(key.encode("utf-8")).digest()[0] % PALETTE + 1


def _classes(keys: Sequence[str | None], places: int, beside: Sequence[str] = ()) -> list[int]:
    """The series class of each mark: by its key where it has one — one colour to a key among
    the ``keys``, told apart from the keys in ``beside`` as from each other where the palette
    allows, so that two charts of one page give one key one colour — and by its place among
    the ``places`` where it has none."""
    by_key = colours([*beside, *(key for key in keys if key is not None)])
    return [
        by_key[key] if key is not None else index % places + 1 for index, key in enumerate(keys)
    ]


def _mark(point: Point) -> str:
    return "point-hollow" if point.hollow else "point"


_GAP = 4.0  # between the two bars of one arm, wide
_BAR = 30.0  # how wide a bar is where there is room for it
_TURNED_FROM = 8  # the arms from which a value is turned to read along its bar
_HEADROOM = 1.12  # how far the scale reaches over the tallest bar, for the value over it
_TURNED_HEADROOM = 1.3  # the same where the values are turned to read along the bars
_RAISES = 3  # how many times a scale's top may be doubled for its marks to read apart
_BLOCK = 86.0  # the height of one arm's row, narrow: its name, then a value and a bar, twice
_LINE = 16.0  # how far apart, at least, the two values of one arm stand, so they never touch
_WIDE_TYPE = 13  # the type's size on the wide drawing
_CHAR = 62  # how wide a character is, in hundredths of the type's size: wider than most, so
# a value kept inside the plot by it stays inside
_TICK_GAP = 6.0  # between a tick's words and the plot's left edge, wide
_TICK_ROOM = _TICK_GAP + 2  # what a tick's words take up before the plot: the gap, and two
_NICE = (1.0, 2.0, 2.5, 5.0, 10.0)


@dataclass(frozen=True)
class Bar:
    """One arm on a bar chart: what each of its two series measured, or ``None`` where that
    series was not measured; and whether its figures are a lower bound, in which case each is
    written with "≥" before it."""

    label: str
    first: float | None
    second: float | None
    lower_bound: bool = False


def bars(
    bars: Sequence[Bar],
    t: Pen,
    id: str = "p",
    *,
    legend: tuple[str, str],
    said: Callable[[float], str],
    title: str,
    empty: str,
) -> str:
    """Two bars per arm, the first of each pair solid and the second hatched, each with its
    value over it; ``legend`` names the two series and ``said`` writes a value, with "≥" before
    the values of an arm whose figures are a lower bound. The description, and the summary line
    under the drawing, list what each arm measured in each series, saying ``not measured``
    where it measured nothing. Where no arm measured anything ``empty`` stands alone, and
    nothing is drawn."""
    if all(one.first is None and one.second is None for one in bars):
        return f'<p class="summary">{t(empty)}</p>\n'
    summary = (
        f"{legend[0]}: {_listed(bars, said)}. {legend[1]}: {_listed(bars, said, second=True)}."
    )
    told = t(summary)
    # the top of the scale: an eighth over the tallest bar where the values stand upright, a
    # third where they are turned; each raised, where its marks would read alike, until they do
    tops = (_scale(bars, _HEADROOM, said), _scale(bars, _TURNED_HEADROOM, said))
    return (
        _bars_wide(bars, t, id, said, title, told, tops)
        + _bars_narrow(bars, t, id, said, title, told, tops[0])
        + _bars_legend(t, legend)
        + f'<p class="summary">{told}</p>\n'
    )


def _scale(bars: Sequence[Bar], headroom: float, said: Callable[[float], str]) -> float:
    """The top of a bar chart's scale: the round number that leaves ``headroom`` of the tallest
    bar over it. Its five marks are written by ``said``, and where two would read alike — a mean
    of tokens is a whole number, and under five three of the five read 0 or 1 — the top is
    doubled until each reads apart, and no more than three times: a ``said`` that writes every
    value alike is not served by a scale at all."""
    top = _nice(_tallest(bars) * headroom)
    for _ in range(_RAISES):
        if len({said(top * step) for step in _TICKS}) == len(_TICKS):
            break
        top = 2 * top
    return top


# the hatching the style sheet fills a hatched bar with, by its id; a page holds it once
HATCH = (
    '<svg class="hatch-defs" width="0" height="0" aria-hidden="true" focusable="false">\n'
    '<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" '
    'patternTransform="rotate(45)">\n'
    '<line class="hatch-line" x1="0" y1="0" x2="0" y2="6"/>\n'
    "</pattern></defs>\n"
    "</svg>\n"
)


def _listed(bars: Sequence[Bar], said: Callable[[float], str], *, second: bool = False) -> str:
    """Each arm's name and its value of the first series, or of the ``second``, written by
    ``said`` or as not measured."""
    return ", ".join(
        f"{one.label} {_value(said, one.second if second else one.first, one.lower_bound)}"
        for one in bars
    )


_NOT_MEASURED = "not measured"
_AT_LEAST = "≥ "  # before each figure of an arm whose figures are a lower bound


def _value(said: Callable[[float], str], value: float | None, lower_bound: bool) -> str:
    """A value as ``said`` writes it, with "≥" before it where the arm's figures are a lower
    bound; a series that was not measured says so — bare, as no figure stands — and is never a
    zero."""
    if value is None:
        return _NOT_MEASURED
    return _AT_LEAST + said(value) if lower_bound else said(value)


def _tallest(bars: Sequence[Bar]) -> float:
    """The greatest value any arm measured; a chart has one, as none is drawn where no arm
    measured."""
    measured = [value for one in bars for value in (one.first, one.second) if value is not None]
    return max(measured)


def _nice(least: float) -> float:
    """The smallest round number — one, two, two and a half, five or ten times a power of ten
    — that is at least ``least``, of whatever size: a tenth of a dollar as a thousand seconds.
    Where nothing is asked, one."""
    least = least or 1.0
    decade = 10.0 ** math.floor(math.log10(least))  # a power of ten no greater than it
    return next(step * decade for step in _NICE if step * decade >= least)


def _bars_wide(
    bars: Sequence[Bar],
    t: Pen,
    id: str,
    said: Callable[[float], str],
    title: str,
    told: str,
    scales: tuple[float, float],
) -> str:
    """The drawing for a wide window: a pair of bars standing on the bottom of the plot for each
    arm. A value stands upright over its bar while the arm's column has room for it, never
    past the ends of the plot, and where the two of an arm would be less than a line apart the
    value of the taller bar stands a line higher still; from eight arms on a value is turned to
    read along the bar. An arm that measured neither series is said so once, over the middle of
    its column. The plot starts far enough from the left for the ticks' widest words."""
    left = _plot_left([said(top * step) for top in scales for step in _TICKS])
    slot = (_WIDE_RIGHT - left) / len(bars)  # the width one arm's column has
    width = min(_BAR, (slot - _GAP) / 2)
    upright = len(bars) < _TURNED_FROM
    top = scales[0] if upright else scales[1]
    edge, words_at = _n(left), _n(left - _TICK_GAP)
    out = [
        f'<svg role="img" aria-labelledby="{id}-title {id}-desc" class="chart chart-wide" '
        f'viewBox="{_WIDE_VIEW}" width="100%" font-size="13">\n'
        f'<title id="{id}-title">{t(title)}</title>\n'
        f'<desc id="{id}-desc">{told}</desc>\n'
    ]
    for step in _TICKS:
        y = _n(_y(step))
        out.append(f'<line class="grid" x1="{edge}" y1="{y}" x2="408" y2="{y}"/>\n')
        out.append(
            f'<text class="tick" x="{words_at}" y="{_n(_y(step) + 4)}" text-anchor="end">'
            f"{t(said(top * step))}</text>\n"
        )
    limit = 16 if len(bars) <= _CROWDED else 10
    for index, one in enumerate(bars):
        center = left + slot * (index + 0.5)
        unmeasured = one.first is None and one.second is None
        values = (one.first, one.second)
        heights = [0.0 if value is None else (_BOTTOM - _TOP) * value / top for value in values]
        tops = [_BOTTOM - height - 6 for height in heights]  # each value's line, over its bar
        if upright and not unmeasured and abs(tops[0] - tops[1]) < _LINE:
            # the two would touch: the value of the taller bar stands a line higher still
            tops[0 if tops[0] < tops[1] else 1] -= _LINE
        for number, value in enumerate(values):
            if unmeasured and number == 1:  # the first series says it for the arm
                break
            kind = "bar-solid" if number == 0 else "bar-hatch"
            x = center - _GAP / 2 - width if number == 0 else center + _GAP / 2
            height = heights[number]
            if value is not None:
                out.append(
                    f'<rect class="bar {kind}" x="{_n(x)}" y="{_n(_BOTTOM - height)}" '
                    f'width="{_n(width)}" height="{_n(height)}"/>\n'
                )
            middle = center if unmeasured else x + width / 2
            words = _value(said, value, one.lower_bound)
            over = _n(tops[number])
            if upright:
                kept = _n(_kept(middle, words, left))
                place = f'x="{kept}" y="{over}" text-anchor="middle"'
            else:
                turned = _n(middle + 4.5)
                place = f'x="{turned}" y="{over}" transform="rotate(-90 {turned} {over})"'
            out.append(f'<text class="chart-value" {place}>{t(words)}</text>\n')
        column = _n(center)
        out.append(
            f'<text class="chart-label" x="{column}" y="204" text-anchor="end" '
            f'transform="rotate(-45 {column} 204)">{t(_cut(one.label, limit))}</text>\n'
        )
    out.append("</svg>\n")
    return "".join(out)


def _plot_left(ticks: Sequence[str]) -> float:
    """Where the wide drawing's plot starts: as far from the view's left edge as the widest of
    the ``ticks`` words needs — its width by the chart's own reckoning, and the room before the
    plot — where that is more than it always has, so that no tick's words are cut off."""
    widest = _WIDE_TYPE * max(len(one) for one in ticks) * _CHAR / 100
    return max(_WIDE_LEFT, widest + _TICK_ROOM)


def _kept(where: float, words: str, left: float) -> float:
    """``where`` moved, where it must be, for the ``words`` centred on it to stay inside the
    wide drawing's plot, which starts at ``left``."""
    half = _WIDE_TYPE * len(words) * _CHAR / 200
    return min(max(where, left + half), _WIDE_RIGHT - half)


def _within(where: float, words: str, font: int, width: float) -> float:
    """``where`` moved left, where it must be, for the ``words`` centred on it to stay inside a
    view ``width`` wide, at a type of ``font``."""
    half = font * len(words) * _CHAR / 200
    return min(where, width - half)


def _bars_narrow(
    bars: Sequence[Bar],
    t: Pen,
    id: str,
    said: Callable[[float], str],
    title: str,
    told: str,
    top: float,
) -> str:
    """The drawing for a narrow window: one row per arm, its name over a value and a bar for
    each series, the value kept inside the plot and the bar running along it."""
    rows = 16.0 + _BLOCK * len(bars)  # where the last row ends
    out = [
        f'<svg role="img" aria-labelledby="{id}-narrow-title {id}-narrow-desc" '
        f'class="chart chart-narrow" viewBox="0 0 360 {_n(rows + 26)}" width="100%" '
        'font-size="12">\n'
        f'<title id="{id}-narrow-title">{t(title)}</title>\n'
        f'<desc id="{id}-narrow-desc">{told}</desc>\n'
    ]
    for step in _TICKS:
        x = _n(_x(step))
        words = said(top * step)  # its tick kept inside the view where the value is a long one
        out.append(f'<line class="grid" x1="{x}" y1="16" x2="{x}" y2="{_n(rows)}"/>\n')
        out.append(
            f'<text class="tick" x="{_n(_within(_x(step), words, 12, 360.0))}" '
            f'y="{_n(rows + 20)}" '
            f'text-anchor="middle">{t(words)}</text>\n'
        )
    for index, one in enumerate(bars):
        base = 16.0 + _BLOCK * index
        out.append(
            f'<text class="chart-label" x="8" y="{_n(base + 12)}">{t(_cut(one.label, 16))}</text>\n'
        )
        for number, value in enumerate((one.first, one.second)):
            kind = "bar-solid" if number == 0 else "bar-hatch"
            over = _n(base + 30 + 34 * number)  # the value's line, over its bar's top
            if value is None:  # said at the plot's left edge; no bar runs for it
                out.append(
                    f'<text class="chart-value" x="120" y="{over}">{t(_NOT_MEASURED)}</text>\n'
                )
                continue
            reach = value / top
            kept = _n(_inside(_x(reach), _NARROW_LEFT, _NARROW_RIGHT))
            out.append(
                f'<text class="chart-value" x="{kept}" y="{over}" text-anchor="middle">'
                f"{t(_value(said, value, one.lower_bound))}</text>\n"
            )
            y = _n(base + 36 + 34 * number)
            out.append(
                f'<rect class="bar {kind}" x="120" y="{y}" '
                f'width="{_n(_x(reach) - _NARROW_LEFT)}" height="12"/>\n'
            )
    out.append("</svg>\n")
    return "".join(out)


def _bars_legend(t: Pen, legend: tuple[str, str]) -> str:
    """What each kind of bar is: the solid one and the hatched one, each with its series' name.
    A colour alone tells nothing, and the hatching is not to be read by its colour either."""
    return (
        '<ul class="legend">\n'
        f'<li><span class="swatch swatch-solid"></span> {t(legend[0])}</li>\n'
        f'<li><span class="swatch swatch-hatch"></span> {t(legend[1])}</li>\n'
        "</ul>\n"
    )


# where a scatter plot's plot stands: the wide drawing's from x 56, the cost written under it,
# and the narrow one a square with no names
_X_TICKS = (0.0, 0.5, 1.0)


@dataclass(frozen=True)
class Spot:
    """One arm on a scatter plot: what it cost per trial, and its pass rate with the interval
    it is known by."""

    label: str
    cost: float
    rate: float
    low: float
    high: float
    # As a point's: what gives the spot its colour, and None for the colour of its place.
    key: str | None = None


@dataclass(frozen=True)
class _Frame:
    """Where a drawing's plot stands — its left, right, top and bottom edges — with its view
    and how wide that view is, its type's size, whether it names its points, and where each of
    its two scales is written: that of the rate at ``rate_x``, that of the cost at ``cost_y``."""

    left: float
    right: float
    top: float
    bottom: float
    view: str
    width: float
    font: int
    named: bool
    rate_x: float
    cost_y: float


_WIDE_FRAME = _Frame(56.0, 408.0, _TOP, _BOTTOM, _WIDE_VIEW, 420.0, 13, True, 38.0, 210.0)
_SQUARE_FRAME = _Frame(64.0, 344.0, 16.0, 250.0, "0 0 360 300", 360.0, 12, False, 50.0, 270.0)


def scatter(
    spots: Sequence[Spot],
    t: Pen,
    id: str = "s",
    *,
    x_said: Callable[[float], str],
    title: str,
    beside: Sequence[str] = (),
) -> str:
    """Cost against pass rate: one marker per arm, what it cost per trial across the plot and
    its pass rate up it, with the whisker of its interval through it and its name beside it.
    The description, and the summary line under the drawing, say of each arm what it cost and
    its rate. No spot to draw gives the summary line alone. ``beside`` is as a pass rate
    chart's: the keys of the marks another chart on the page draws and this one does not."""
    if not spots:
        return nothing_to_draw()
    summary = "; ".join(f"{one.label} {x_said(one.cost)} at {_pct(one.rate)}" for one in spots)
    said = t(f"{summary}.")
    classes = _classes([one.key for one in spots], _PLACES, beside)
    return (
        _scatter(spots, t, x_said, said, title, _WIDE_FRAME, id, "wide", classes)
        + _scatter(spots, t, x_said, said, title, _SQUARE_FRAME, f"{id}-narrow", "narrow", classes)
        + f'<p class="summary">{said}</p>\n'
    )


def _scatter(
    spots: Sequence[Spot],
    t: Pen,
    x_said: Callable[[float], str],
    said: str,
    title: str,
    frame: _Frame,
    named: str,
    drawing: str,
    classes: Sequence[int],
) -> str:
    """One drawing of the scatter in the ``frame``: the scale of the rate up the plot and of
    the cost across it, each marked, and a marker per arm where its cost and its rate meet."""
    reach = _nice(max(one.cost for one in spots) * _HEADROOM)
    left, right = _n(frame.left), _n(frame.right)
    out = [
        f'<svg role="img" aria-labelledby="{named}-title {named}-desc" '
        f'class="chart chart-{drawing}" viewBox="{frame.view}" width="100%" '
        f'font-size="{frame.font}">\n'
        f'<title id="{named}-title">{t(title)}</title>\n'
        f'<desc id="{named}-desc">{said}</desc>\n'
    ]
    for tick in _TICKS:
        y = _n(_down(frame, tick))
        out.append(f'<line class="grid" x1="{left}" y1="{y}" x2="{right}" y2="{y}"/>\n')
        out.append(
            f'<text class="tick" x="{_n(frame.rate_x)}" y="{_n(_down(frame, tick) + 4)}" '
            f'text-anchor="end">{_tick(tick)}</text>\n'
        )
    for tick in _X_TICKS:
        where, words = _across(frame, reach, reach * tick), x_said(reach * tick)
        kept = _n(_within(where, words, frame.font, frame.width))  # inside the view
        out.append(
            f'<text class="tick" x="{kept}" y="{_n(frame.cost_y)}" text-anchor="middle">'
            f"{t(words)}</text>\n"
        )
    for index, one in enumerate(spots):
        series = f"series-{classes[index]}"
        where = _across(frame, reach, one.cost)
        x = _n(where)
        top, bottom, at = (_n(_down(frame, value)) for value in (one.high, one.low, one.rate))
        near, far = _n(where - _CAP), _n(where + _CAP)
        out.append(f'<line class="whisker {series}" x1="{x}" y1="{top}" x2="{x}" y2="{bottom}"/>\n')
        for y in (top, bottom):  # a cap across each end, so one of no length is seen
            out.append(f'<line class="cap {series}" x1="{near}" y1="{y}" x2="{far}" y2="{y}"/>\n')
        out.append(f'<circle class="point {series}" cx="{x}" cy="{at}" r="4.5"/>\n')
        if frame.named:  # the name on the point's line, as a line of text stands on its own
            out.append(
                _beside(frame, where, _n(_down(frame, one.rate) + 4), t(_cut(one.label, 16)))
            )
    out.append("</svg>\n")
    return "".join(out)


def _down(frame: _Frame, rate: float) -> float:
    """How far down the ``frame``'s plot a rate stands: all of it at the top."""
    return frame.bottom - (frame.bottom - frame.top) * rate


def _across(frame: _Frame, reach: float, cost: float) -> float:
    """How far along the ``frame``'s plot a cost stands on a scale from none to ``reach``."""
    return frame.left + (frame.right - frame.left) * cost / reach


def _beside(frame: _Frame, where: float, at: str, words: str) -> str:
    """A point's name at the height of its point: to the right of it so long as the name stays
    inside the plot, and to the left of it, ending there, where it would not."""
    room = frame.right - _WIDE_TYPE * len(words) * _CHAR / 200
    if where + 8 <= room:
        return (
            f'<text class="chart-label" x="{_n(where + 8)}" y="{at}" text-anchor="start">'
            f"{words}</text>\n"
        )
    return (
        f'<text class="chart-label" x="{_n(where - 8)}" y="{at}" text-anchor="end">{words}</text>\n'
    )


# --- a timeline --------------------------------------------------------------------------------

TIMELINE_TITLE = "Pass rate over time"


@dataclass(frozen=True)
class Step:
    """One arm of one run on a timeline: when the run was made, as seconds since the epoch;
    its pass@1 and interval; whether it is drawn hollow and joined to the step before it; and
    a small note to stand by it."""

    at: float
    rate: float | None
    low: float = 0.0  # the interval's low end, where the arm has one
    high: float = 0.0
    hollow: bool = False
    joined: bool = True
    note: str = ""
    n: int = 10  # the tasks its rate stands on


@dataclass(frozen=True)
class Track:
    """One series on a timeline: the steps of one facet's value, in time order, and the key
    that gives it its shape and its colour — None, and they are those of its place."""

    name: str
    steps: tuple[Step, ...]
    # What gives the series its shape and its colour, and None for those of its place.
    key: str | None = None


_SHAPES = (  # a series' mark by its number: its name, the tag drawn, and what places it
    ("circle", "circle", 'cx="0" cy="0" r="4"'),
    ("square", "rect", 'x="-4" y="-4" width="8" height="8"'),
    ("triangle", "polygon", 'points="0,-5 4.8,3.5 -4.8,3.5"'),
    ("diamond", "polygon", 'points="0,-5.5 5,0 0,5.5 -5,0"'),
    ("plus", "path", 'd="M-5 0H5M0 -5V5"'),
    ("cross", "path", 'd="M-4 -4L4 4M-4 4L4 -4"'),
    ("down", "polygon", 'points="-4.8,-3.5 4.8,-3.5 0,5"'),
    (
        "star",
        "polygon",
        "points="
        '"0,-5.5 1.6,-1.7 5.8,-1.7 2.4,0.9 3.6,4.8 0,2.4 -3.6,4.8 -2.4,0.9 -5.8,-1.7 -1.6,-1.7"',
    ),
)
_LINES = frozenset({"plus", "cross"})  # the marks drawn in stroke alone
_FOURTHS = (0.0, 1 / 3, 2 / 3, 1.0)  # where the four marks of time stand across a plot
HOLLOW = "incomplete or unreliable"  # what a timeline's legend calls a hollow mark
NO_RATE = "no valid trials"
_MARK = '<svg class="swatch-mark" viewBox="-6 -6 12 12" width="12" height="12" aria-hidden="true">'
_NOTE_ABOVE = 13.0  # how far above its point a note stands
_NOTE_TOP = 10.0  # where a note by a point at the very top is written instead, over it


@dataclass(frozen=True)
class _Time:
    """A timeline drawing: its view, its type, where its plot starts and ends across, and the
    kind the style sheet shows by a window's width."""

    view: str
    width: float
    font: int
    left: float
    right: float
    kind: str


_TIME_WIDE = _Time(_WIDE_VIEW, 420.0, _WIDE_TYPE, 56.0, 408.0, "wide")
_TIME_NARROW = _Time("0 0 360 250", 360.0, 12, 40.0, 344.0, "narrow")


def timeline(
    tracks: Sequence[Track],
    t: Pen,
    *,
    dated: Callable[[float], str],
    timed: Callable[[float], str],
    id: str = "t",
    title: str = TIMELINE_TITLE,
) -> str:
    """Each series' pass rate over the time its runs were made: a point per step at its time
    across the plot and its rate up it, the whisker of its interval through it, and a line from
    each point to the one before it in its series that it is joined to. A series has a shape
    and a colour of its own, the eight there are — by its key where it has one, and by its
    place where it has none — and is named in a legend by them; a hollow step is drawn hollow
    and the legend names that too. Time is written under the plot by four
    marks from the first step's instant to the last's, a date each, or the time of day where a
    mark falls on the day of the one before it. A step with no rate is not drawn and is said so
    in the description, which says what the line under the drawings says. Where no step is
    drawn, that line says so alone."""
    drawn = [one for track in tracks for one in track.steps if one.rate is not None]
    if not drawn:
        return nothing_to_draw()
    told = t(" ".join(f"{track.name}: {_rates(track)}." for track in tracks))
    between = (min(one.at for one in drawn), max(one.at for one in drawn))
    # the first series with a hollow point drawn, whose mark the legend's hollow entry takes
    hollow = next(
        (
            number
            for number, track in enumerate(tracks)
            if any(one.hollow for one in track.steps if one.rate is not None)
        ),
        None,
    )
    return (
        _time_drawing(tracks, t, id, told, title, dated, timed, between, _TIME_WIDE)
        + _time_drawing(tracks, t, id, told, title, dated, timed, between, _TIME_NARROW)
        + _time_legend(tracks, t, hollow)
        + _few_tasks(drawn)
        + f'<p class="summary">{told}</p>\n'
    )


def _rates(track: Track) -> str:
    """A series' rates in time order, no valid trials where a step has none."""
    return ", ".join(NO_RATE if one.rate is None else _pct(one.rate) for one in track.steps)


def _few_tasks(steps: Sequence[Step]) -> str:
    """The note that a rate over fewer than ten tasks is a small sample."""
    if all(one.n >= 10 for one in steps):
        return ""
    return f'<p class="flag">{SMALL}</p>\n'


def _time_drawing(
    tracks: Sequence[Track],
    t: Pen,
    id: str,
    told: str,
    title: str,
    dated: Callable[[float], str],
    timed: Callable[[float], str],
    between: tuple[float, float],
    frame: _Time,
) -> str:
    """One drawing of the timeline on ``frame``: the scale of rates up the left, the marks of
    time from ``between`` under the plot, and each series in its shape and colour — its lines
    first, that no line runs over a point of another series, then each point's interval, its
    mark and its note."""
    first, last = between
    named = id if frame.kind == "wide" else f"{id}-narrow"
    left, right, end = _n(frame.left), _n(frame.right), _n(_BOTTOM)
    out = [
        f'<svg role="img" aria-labelledby="{named}-title {named}-desc" '
        f'class="chart chart-{frame.kind}" '
        f'viewBox="{frame.view}" width="100%" font-size="{frame.font}">\n'
        f'<title id="{named}-title">{t(title)}</title>\n'
        f'<desc id="{named}-desc">{told}</desc>\n'
    ]
    for tick in _TICKS:
        y = _n(_y(tick))
        out.append(f'<line class="grid" x1="{left}" y1="{y}" x2="{right}" y2="{y}"/>\n')
        out.append(
            f'<text class="tick" x="{_n(frame.left - _TICK_GAP)}" y="{_n(_y(tick) + 4)}" '
            f'text-anchor="end">{_tick(tick)}</text>\n'
        )
    earlier: float | None = None  # the instant of the mark before this one
    classes = _classes([one.key for one in tracks], len(_SHAPES))
    for share in (0.5,) if first == last else _FOURTHS:
        x = frame.left + (frame.right - frame.left) * share
        when = first + (last - first) * share
        day = dated(when)
        words = day if earlier is None or dated(earlier) != day else timed(when)
        out.append(f'<line class="grid" x1="{_n(x)}" y1="{_n(_TOP)}" x2="{_n(x)}" y2="{end}"/>\n')
        out.append(
            f'<text class="tick" x="{_n(_within(x, words, frame.font, frame.width))}" '
            f'y="{_n(_BOTTOM + 16)}" text-anchor="middle">{t(words)}</text>\n'
        )
        earlier = when
    for index, track in enumerate(tracks):
        series = f"series-{classes[index]}"
        before: tuple[str, str] | None = None  # the point before this one in the series
        for step in track.steps:
            if step.rate is None:
                continue
            place = (_n(_along(step.at, between, frame)), _n(_y(step.rate)))
            if before is not None and step.joined:
                out.append(
                    f'<line class="trend {series}" x1="{before[0]}" y1="{before[1]}" '
                    f'x2="{place[0]}" y2="{place[1]}"/>\n'
                )
            before = place
    for index, track in enumerate(tracks):
        series = f"series-{classes[index]}"
        for step in track.steps:
            if step.rate is None:
                continue
            x = _along(step.at, between, frame)
            top, bottom = _n(_y(step.high)), _n(_y(step.low))
            near, far = _n(x - _CAP), _n(x + _CAP)
            out.append(
                f'<line class="whisker {series}" x1="{_n(x)}" y1="{top}" '
                f'x2="{_n(x)}" y2="{bottom}"/>\n'
            )
            for y in (top, bottom):
                out.append(
                    f'<line class="cap {series}" x1="{near}" y1="{y}" x2="{far}" y2="{y}"/>\n'
                )
            out.append(_shaped(classes[index], step.hollow, (x, _y(step.rate))) + "\n")
            if step.note:
                over = _n(max(_y(step.rate) - _NOTE_ABOVE, _NOTE_TOP))
                kept = _kept_in(x, step.note, frame, frame.left, frame.right)
                out.append(
                    f'<text class="chart-note" x="{_n(kept)}" '
                    f'y="{over}" text-anchor="middle">{t(step.note)}</text>\n'
                )
    out.append("</svg>\n")
    return "".join(out)


def _shaped(series: int, hollow: bool = False, at: tuple[float, float] | None = None) -> str:
    """The mark of the series class ``series`` — the shape that goes with its colour, the eighth
    shape with the eighth colour — hollow where ``hollow`` and filled where not, standing at
    ``at`` where one is given, and about the origin where none is, as in a legend."""
    name, tag, inside = _SHAPES[series - 1]
    classes = f"mark mark-{name} {'point-hollow ' if hollow else ''}series-{series}"
    if name in _LINES:
        classes += " mark-line"
    place = "" if at is None else f' transform="translate({_n(at[0])} {_n(at[1])})"'
    return f'<{tag} class="{classes}" {inside}{place}/>'


def _time_legend(tracks: Sequence[Track], t: Pen, hollow: int | None) -> str:
    """A legend naming each series by a mark of its shape and colour, and then the hollow mark
    where any step is drawn so: the mark of ``hollow``, the first series with one, drawn as it
    is on the plot — in its shape and its colour — and none where ``hollow`` is None."""
    out = ['<ul class="legend">\n']
    classes = _classes([one.key for one in tracks], len(_SHAPES))
    for index, track in enumerate(tracks):
        out.append(f"<li>{_MARK}{_shaped(classes[index])}</svg> {t(_cut(track.name, 16))}</li>\n")
    if hollow is not None:
        out.append(f"<li>{_MARK}{_shaped(classes[hollow], True)}</svg> {HOLLOW}</li>\n")
    out.append("</ul>\n")
    return "".join(out)


def _along(at: float, between: tuple[float, float], frame: _Time) -> float:
    """How far across ``frame``'s plot the instant ``at`` stands, the first of ``between`` at
    the plot's left and the last at its right; where the two are one, in the middle."""
    first, last = between
    share = (at - first) / (last - first) if last > first else 0.5
    return frame.left + (frame.right - frame.left) * share


def _kept_in(where: float, words: str, frame: _Time, left: float, right: float) -> float:
    """``where`` moved, where it must be, for the ``words`` centred on it to stand from ``left``
    to ``right``, at a type of ``frame.font``: a note keeps inside the plot, that it never
    stands on the scale's words or beyond the view."""
    half = frame.font * len(words) * _CHAR / 200
    return min(max(where, left + half), right - half)
