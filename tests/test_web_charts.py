"""The charts the review app draws: SVG written by the server, a pure function of what it is
given, with every word of text escaped and nothing inline that the content security policy
forbids."""

from __future__ import annotations

import html
import random
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_web_every_page import forbidden

from assay.web import charts
from assay.web.pages import Pen

T = Pen(())
TWO = [  # one arm at 0.0, one at 1.0, each with an interval of a tenth wide, over enough tasks
    charts.Point("arm-a", 0.0, 0.0, 0.1, 10),
    charts.Point("arm-b", 1.0, 0.9, 1.0, 12),
]
NINE = [charts.Point(f"arm-{n}", n / 10, n / 10, n / 10, 3) for n in range(1, 10)]
BARS = [  # one arm at 12.5 s over all its trials and 14.0 s over its passing ones, one lower
    charts.Bar("arm-a", 12.5, 14.0),
    charts.Bar("arm-b", 5.0, 5.5),
]


def svg_of(out: str, kind: str = "wide") -> tuple[ET.Element, str]:
    """The chart's ``kind`` drawing as a tree, and the markup it was read from."""
    found = re.findall(rf'<svg [^>]*chart-{kind}"[^>]*>.*?</svg>', out, re.S)
    assert len(found) == 1, out[:300]
    return ET.fromstring(found[0]), found[0]


def tagged(root: ET.Element, klass: str) -> list[ET.Element]:
    """The elements of ``root`` whose class is ``klass``."""
    return [one for one in root.iter() if klass in (one.get("class") or "").split()]


def attr(element: ET.Element, name: str) -> str:
    """An attribute the chart wrote on ``element``; one it left out fails the test."""
    value = element.get(name)
    assert value is not None, (name, name in element.attrib, element.tag)
    return value


def text_of(element: ET.Element) -> str:
    """The text the chart wrote in ``element``."""
    assert element.text is not None, element.tag
    return element.text


def by_id(root: ET.Element, id: str) -> ET.Element:
    """The element of ``root`` named by ``id``."""
    found = root.find(f".//*[@id='{id}']")
    assert found is not None, id
    return found


def read(markup: str, name: str) -> str:
    """The value of attribute ``name`` on a chart's opening tag."""
    found = re.search(rf'{name}="([^"]*)"', markup[: markup.index(">")])
    assert found is not None, (name, markup[:80])
    return found[1]


def smallest_text_px(markup: str) -> float:
    """How tall a chart's text is in a 360px window: its ``font-size`` times 360 over the width
    of its ``viewBox``, read off its opening tag. A 400px window holds about that much."""
    _, _, width, _ = (float(one) for one in read(markup, "viewBox").split())
    return float(read(markup, "font-size")) * 360 / width


def test_dot_whisker_is_an_labelled_image() -> None:
    """A chart is one image to a reader: named by its title and told by its description. The
    wide drawing and the narrow one are each an image of their own, each named by its own."""
    out = charts.dot_whisker(TWO, T)

    assert out.startswith('<svg role="img" aria-labelledby="p-title p-desc" ')
    assert '<title id="p-title">Pass rate per arm</title>' in out
    assert '<desc id="p-desc">' in out
    narrow, _ = svg_of(out, "narrow")
    assert narrow.get("aria-labelledby") == "p-narrow-title p-narrow-desc"
    assert text_of(by_id(narrow, "p-narrow-title")) == "Pass rate per arm"
    assert text_of(by_id(narrow, "p-narrow-desc")) == text_of(by_id(svg_of(out)[0], "p-desc"))


def test_chart_text_is_escaped() -> None:
    """An arm's name is written as text, escaped: markup in it is shown and never read. So is
    every other word a chart is given."""
    out = charts.dot_whisker([charts.Point("<b>x", 0.5, 0.4, 0.6, 3)], T, note="<b>y")

    assert "&lt;b&gt;x" in out
    assert "&lt;b&gt;y" in out
    assert "<b>" not in out


def test_chart_truncates_before_it_escapes() -> None:
    """A long name is cut while it is still raw text, to 16 characters with a mark where it was
    cut, so no character reference is cut in half."""
    out = charts.dot_whisker([charts.Point("<b>" + "y" * 40, 0.5, 0.4, 0.6, 3)], T)

    for kind in ("wide", "narrow"):
        root, _ = svg_of(out, kind)
        (label,) = [text_of(one) for one in tagged(root, "chart-label")]
        assert html.unescape(label) == "<b>" + "y" * 12 + "…", (kind, label)
    # the whole name is said where there is room for it: in the summary and in the table
    assert "&lt;b&gt;" + "y" * 40 + " has the highest pass rate" in out


def test_chart_has_no_style_attribute_or_style_element() -> None:
    out = charts.dot_whisker([*TWO, charts.Point("arm-c", 0.5, 0.4, 0.6, 12, hollow=True)], T)

    assert out.count("<svg ") == 2 and "<legend>" not in out
    assert forbidden(out) == []


def test_dot_whisker_plots_each_point_at_its_value() -> None:
    """A point stands at its value: on the wide drawing the value runs up the page, so an arm
    at 0.0 sits lower than one at 1.0; on the narrow one it runs across, so 1.0 sits further
    right. Each ends where its axis ends, and its value is written beside it."""
    wide, _ = svg_of(charts.dot_whisker(TWO, T))
    narrow, _ = svg_of(charts.dot_whisker(TWO, T), "narrow")

    bottom, top = (float(attr(one, "cy")) for one in tagged(wide, "point"))
    assert bottom > top
    assert (bottom, top) == (192.0, 14.0)
    left, right = (float(attr(one, "cx")) for one in tagged(narrow, "point"))
    assert left < right
    assert (left, right) == (120.0, 344.0)
    assert [text_of(one) for one in tagged(wide, "chart-value")] == ["0.0%", "100.0%"]
    assert [text_of(one) for one in tagged(narrow, "chart-value")] == ["0.0%", "100.0%"]


def test_whisker_is_drawn_for_a_degenerate_interval() -> None:
    """One task, or scores that are all equal, give an interval that is one point wide: its
    whisker is still drawn, as a line of no length with the cap that makes it seen."""
    wide, _ = svg_of(charts.dot_whisker([charts.Point("arm-a", 0.5, 0.5, 0.5, 1)], T))

    (line,) = tagged(wide, "whisker")
    assert (attr(line, "y1"), attr(line, "y2")) == ("103", "103")
    assert [(attr(one, "y1"), attr(one, "y2")) for one in tagged(wide, "cap")] == [
        ("103", "103")
    ] * 2
    (point,) = tagged(wide, "point")
    assert attr(point, "cy") == "103"


def test_dot_whisker_writes_one_chart_and_its_summary() -> None:
    """The whole of a two-arm chart: where each mark stands, in the colour of its series, and
    the one line of summary under the drawing."""
    assert charts.dot_whisker(TWO, T) == (  # noqa: E501 — a chart is written on lines of its own
        '<svg role="img" aria-labelledby="p-title p-desc" class="chart chart-wide" '
        'viewBox="0 0 420 250" width="100%" font-size="13">\n'
        '<title id="p-title">Pass rate per arm</title>\n'
        '<desc id="p-desc">arm-b has the highest pass rate, 100.0%.</desc>\n'
        '<line class="grid" x1="44" y1="192" x2="408" y2="192"/>\n'
        '<text class="tick" x="38" y="196" text-anchor="end">0%</text>\n'
        '<line class="grid" x1="44" y1="147.5" x2="408" y2="147.5"/>\n'
        '<text class="tick" x="38" y="151.5" text-anchor="end">25%</text>\n'
        '<line class="grid" x1="44" y1="103" x2="408" y2="103"/>\n'
        '<text class="tick" x="38" y="107" text-anchor="end">50%</text>\n'
        '<line class="grid" x1="44" y1="58.5" x2="408" y2="58.5"/>\n'
        '<text class="tick" x="38" y="62.5" text-anchor="end">75%</text>\n'
        '<line class="grid" x1="44" y1="14" x2="408" y2="14"/>\n'
        '<text class="tick" x="38" y="18" text-anchor="end">100%</text>\n'
        '<line class="whisker series-1" x1="135" y1="174.2" x2="135" y2="192"/>\n'
        '<line class="cap series-1" x1="129" y1="174.2" x2="141" y2="174.2"/>\n'
        '<line class="cap series-1" x1="129" y1="192" x2="141" y2="192"/>\n'
        '<circle class="point series-1" cx="135" cy="192" r="4.5"/>\n'
        '<text class="chart-value" x="135" y="166.2" text-anchor="middle">0.0%</text>\n'
        '<text class="chart-label" x="135" y="204" text-anchor="end" '
        'transform="rotate(-45 135 204)">arm-a</text>\n'
        '<line class="whisker series-2" x1="317" y1="14" x2="317" y2="31.8"/>\n'
        '<line class="cap series-2" x1="311" y1="14" x2="323" y2="14"/>\n'
        '<line class="cap series-2" x1="311" y1="31.8" x2="323" y2="31.8"/>\n'
        '<circle class="point series-2" cx="317" cy="14" r="4.5"/>\n'
        '<text class="chart-value" x="317" y="47.8" text-anchor="middle">100.0%</text>\n'
        '<text class="chart-label" x="317" y="204" text-anchor="end" '
        'transform="rotate(-45 317 204)">arm-b</text>\n'
        "</svg>\n"
        '<svg role="img" aria-labelledby="p-narrow-title p-narrow-desc" '
        'class="chart chart-narrow" viewBox="0 0 360 102" width="100%" font-size="12">\n'
        '<title id="p-narrow-title">Pass rate per arm</title>\n'
        '<desc id="p-narrow-desc">arm-b has the highest pass rate, 100.0%.</desc>\n'
        '<line class="grid" x1="120" y1="16" x2="120" y2="76"/>\n'
        '<text class="tick" x="120" y="96" text-anchor="middle">0%</text>\n'
        '<line class="grid" x1="176" y1="16" x2="176" y2="76"/>\n'
        '<text class="tick" x="176" y="96" text-anchor="middle">25%</text>\n'
        '<line class="grid" x1="232" y1="16" x2="232" y2="76"/>\n'
        '<text class="tick" x="232" y="96" text-anchor="middle">50%</text>\n'
        '<line class="grid" x1="288" y1="16" x2="288" y2="76"/>\n'
        '<text class="tick" x="288" y="96" text-anchor="middle">75%</text>\n'
        '<line class="grid" x1="344" y1="16" x2="344" y2="76"/>\n'
        '<text class="tick" x="344" y="96" text-anchor="middle">100%</text>\n'
        '<text class="chart-label" x="8" y="31" dominant-baseline="middle">arm-a</text>\n'
        '<line class="whisker series-1" x1="120" y1="31" x2="142.4" y2="31"/>\n'
        '<line class="cap series-1" x1="120" y1="26" x2="120" y2="36"/>\n'
        '<line class="cap series-1" x1="142.4" y1="26" x2="142.4" y2="36"/>\n'
        '<circle class="point series-1" cx="120" cy="31" r="4.5"/>\n'
        '<text class="chart-value" x="143" y="23" text-anchor="middle">0.0%</text>\n'
        '<text class="chart-label" x="8" y="61" dominant-baseline="middle">arm-b</text>\n'
        '<line class="whisker series-2" x1="321.6" y1="61" x2="344" y2="61"/>\n'
        '<line class="cap series-2" x1="321.6" y1="56" x2="321.6" y2="66"/>\n'
        '<line class="cap series-2" x1="344" y1="56" x2="344" y2="66"/>\n'
        '<circle class="point series-2" cx="344" cy="61" r="4.5"/>\n'
        '<text class="chart-value" x="321" y="53" text-anchor="middle">100.0%</text>\n'
        "</svg>\n"
        '<p class="summary">arm-b has the highest pass rate, 100.0%.</p>\n'
    )


def test_a_hollow_point_is_drawn_hollow_and_named_in_a_legend() -> None:
    """A point that is not reliable is hollow, and the chart says what a hollow point is: a
    legend names each kind of mark, as a colour alone tells nothing."""
    out = charts.dot_whisker([charts.Point("arm-a", 0.5, 0.4, 0.6, 12, hollow=True)], T)

    wide, _ = svg_of(out)
    assert [attr(one, "class") for one in tagged(wide, "point-hollow")] == ["point-hollow series-1"]
    assert not tagged(wide, "point")
    assert (
        out.count(
            '<ul class="legend">\n'
            '<li><span class="swatch swatch-1"></span> pass@1</li>\n'
            '<li><span class="swatch swatch-hollow swatch-1"></span> unreliable</li>\n'
            "</ul>\n"
        )
        == 1
    )


def test_a_chart_of_filled_points_alone_needs_no_legend() -> None:
    out = charts.dot_whisker(TWO, T)

    assert out.count("<svg ") == 2
    assert '<ul class="legend">' not in out


def test_a_small_sample_is_said_under_ten_tasks() -> None:
    """With fewer than ten tasks under any point the chart says so, whatever its width; at ten
    it says nothing."""
    few = charts.dot_whisker([charts.Point("arm-a", 0.5, 0.4, 0.6, 9)], T)

    assert few.count('<p class="flag">Small sample: fewer than 10 tasks.</p>\n') == 1
    assert '<p class="flag">Small sample' not in charts.dot_whisker(TWO, T)


def test_with_no_point_to_draw_the_chart_says_so_and_draws_nothing() -> None:
    assert charts.dot_whisker([], T) == '<p class="summary">No points to plot.</p>\n'


def test_the_summary_is_the_description_and_takes_a_note() -> None:
    """The description a reader is told is the line under the drawing, word for word; a note
    on how the numbers were taken is part of both."""
    out = charts.dot_whisker(TWO, T, note="dots are each arm's own")

    assert out.count("dots are each arm&#x27;s own") == 3  # two descriptions and the summary
    (summary,) = re.findall(r'<p class="summary">(.*?)</p>', out, re.S)
    for kind in ("wide", "narrow"):
        _, markup = svg_of(out, kind)
        (desc,) = re.findall(r"<desc[^>]*>(.*?)</desc>", markup, re.S)
        assert desc == summary
    assert summary.endswith("100.0%. dots are each arm&#x27;s own")


def test_where_arms_tie_for_the_highest_rate_the_summary_names_each_of_them() -> None:
    """One arm ahead is named as the one with the highest rate; where two or more share the
    highest rate each is named and the line says they share it, so none of them is read as
    the one ahead."""
    tied = [
        charts.dot_whisker(
            [
                charts.Point("arm-a", 0.5, 0.4, 0.6, 12),
                charts.Point("arm-b", 0.5, 0.3, 0.7, 12),
            ],
            T,
        ),
        charts.dot_whisker(
            [
                charts.Point("arm-a", 1.0, 1.0, 1.0, 12),
                charts.Point("arm-b", 1.0, 1.0, 1.0, 12),
                charts.Point("arm-c", 0.0, 0.0, 0.0, 12),
                charts.Point("arm-d", 1.0, 1.0, 1.0, 12),
            ],
            T,
        ),
    ]

    assert tied[0].count("arm-a and arm-b share the highest pass rate, 50.0%.") == 3
    assert tied[1].count("arm-a, arm-b and arm-d share the highest pass rate, 100.0%.") == 3


def test_a_series_takes_its_colour_from_the_first_four_in_order_and_round() -> None:
    six = [charts.Point(f"arm-{n}", n / 10, n / 10, n / 10, 12) for n in range(1, 7)]

    wide, _ = svg_of(charts.dot_whisker(six, T))

    assert [attr(one, "class") for one in tagged(wide, "point")] == [
        f"point series-{n}" for n in (1, 2, 3, 4, 1, 2)
    ]


def test_a_name_is_cut_to_sixteen_characters_and_shorter_where_arms_are_crowded() -> None:
    """On the wide drawing the names stand under their points, turned to fit; from five arms on
    each has less room, and a name is cut shorter there. The narrow drawing has a column of
    its own for names and holds all sixteen characters."""
    named = [charts.Point(f"arm-number-{n:02d}", 0.5, 0.4, 0.6, 12) for n in range(1, 6)]

    four, _ = svg_of(charts.dot_whisker(named[:4], T))
    five, _ = svg_of(charts.dot_whisker(named, T))
    narrow, _ = svg_of(charts.dot_whisker(named, T), "narrow")

    assert [text_of(one) for one in tagged(four, "chart-label")] == [one.label for one in named[:4]]
    assert [text_of(one) for one in tagged(five, "chart-label")] == ["arm-numbe…"] * 5
    assert [text_of(one) for one in tagged(narrow, "chart-label")] == [one.label for one in named]


def test_a_value_is_written_under_its_whisker_once_the_whisker_reaches_95() -> None:
    """Over the whisker is where a value goes, until the whisker's top end comes too near the top
    of the plot for it: from 95% up it is written under the whisker instead."""
    just_under = svg_of(charts.dot_whisker([charts.Point("arm-a", 0.9, 0.85, 0.94, 12)], T))[0]
    at_the_line = svg_of(charts.dot_whisker([charts.Point("arm-b", 0.9, 0.85, 0.95, 12)], T))[0]

    assert attr(tagged(just_under, "chart-value")[0], "y") == "16.68"  # over the top end
    assert attr(tagged(at_the_line, "chart-value")[0], "y") == "56.7"  # under the bottom end


def _box(element: ET.Element, size: float) -> tuple[float, float, float, float]:
    """Where the text of ``element`` stands, read widely: each of its characters 0.62 of the
    type's size across — wider than any of ``100.0%`` is in a common face — and its line 0.75
    of it tall over its baseline. Left, top, right and bottom."""
    x, y = float(attr(element, "x")), float(attr(element, "y"))
    half = len(text_of(element)) * 0.62 * size / 2
    anchor = element.get("text-anchor")
    left = x - half if anchor == "middle" else x - 2 * half if anchor == "end" else x
    return left, y - 0.75 * size, left + 2 * half, y


def test_a_value_goes_over_its_point_where_its_whisker_runs_the_whole_plot() -> None:
    """Under the whisker is where a value goes once the whisker reaches 95%, so long as the
    whisker's bottom end leaves room there: below a tenth it runs the whole plot and neither
    end has room. The value then goes over the point, on its own column; where the point is
    itself near the top, under it."""
    under = svg_of(charts.dot_whisker([charts.Point("arm-a", 0.5, 0.1, 1.0, 12)], T))[0]
    over = svg_of(charts.dot_whisker([charts.Point("arm-b", 0.5, 0.09, 1.0, 12)], T))[0]
    near_top = svg_of(charts.dot_whisker([charts.Point("arm-c", 0.96, 0.05, 1.0, 12)], T))[0]
    at_the_line = svg_of(charts.dot_whisker([charts.Point("arm-d", 0.95, 0.05, 1.0, 12)], T))[0]

    (value,) = tagged(under, "chart-value")
    assert (attr(value, "x"), attr(value, "y"), attr(value, "text-anchor")) == (
        "226",
        "190.2",
        "middle",
    )
    (value,) = tagged(over, "chart-value")
    assert (attr(value, "x"), attr(value, "y"), attr(value, "text-anchor")) == (
        "226",
        "95",
        "middle",
    )
    (value,) = tagged(near_top, "chart-value")
    assert (attr(value, "x"), attr(value, "y"), attr(value, "text-anchor")) == (
        "226",
        "38.12",
        "middle",
    )
    (value,) = tagged(at_the_line, "chart-value")
    assert (attr(value, "y")) == "39.9"  # 95% itself is near the top: under the point


def test_on_the_wide_drawing_no_value_leaves_the_plot_or_reaches_another_arm_s_marks() -> None:
    """Nine arms, every interval running the whole plot and every rate the same: the most a
    wide drawing is asked to hold. Each value stands over its own column's point, inside the
    plot, clear of every other column's whisker, caps and point."""
    crowded = [charts.Point(f"arm-{n}", 0.5, 0.0, 1.0, 2) for n in range(9)]
    wide, _ = svg_of(charts.dot_whisker(crowded, T))

    columns = [float(attr(one, "cx")) for one in tagged(wide, "point")]
    assert columns[-1] > 380  # the last column stands this near the plot's right edge
    for value, own in zip(tagged(wide, "chart-value"), columns, strict=True):
        left, _, right, _ = _box(value, 13)
        assert 44 <= left and right <= 408
        for other in columns:
            if other != own:
                assert right < other - 6 or left > other + 6, (own, other, left, right)


def test_on_the_narrow_drawing_a_value_stands_over_its_row() -> None:
    """The narrow drawing gives its names a column of their own and its plot the rest. A value
    stands over its row, on its point; where the point is at an end of the plot it is kept
    inside the plot, beside the point, rather than over a name or off the drawing."""
    middle = svg_of(charts.dot_whisker([charts.Point("arm-a", 0.7, 0.65, 0.74, 12)], T), "narrow")[
        0
    ]
    ends = svg_of(
        charts.dot_whisker(
            [
                charts.Point("arm-b", 0.0, 0.0, 0.5, 12),
                charts.Point("arm-c", 1.0, 0.5, 1.0, 12),
            ],
            T,
        ),
        "narrow",
    )[0]

    (value,) = tagged(middle, "chart-value")
    assert (attr(value, "x"), attr(value, "y"), attr(value, "text-anchor")) == (
        "276.8",
        "23",
        "middle",
    )
    first, last = tagged(ends, "chart-value")
    assert (attr(first, "x"), attr(first, "y")) == ("143", "23")
    assert (attr(last, "x"), attr(last, "y")) == ("321", "53")


def test_on_the_narrow_drawing_no_value_stands_over_a_name_or_off_the_plot() -> None:
    """A name keeps sixteen characters in the column left of the plot, and a point may stand
    at either end of the plot with its interval over the whole of it: wherever the value goes
    it stays inside the plot, over its own row and clear of its caps."""
    anywhere = [
        charts.Point("abcdefghijklmnop", value, 0.0, 1.0, 2)
        for value in (0.0, 0.03, 0.2, 0.5, 0.97, 1.0)
    ]
    narrow, _ = svg_of(charts.dot_whisker(anywhere, T), "narrow")

    values = tagged(narrow, "chart-value")
    assert [one.get("text-anchor") for one in values] == ["middle"] * 6
    for number, value in enumerate(values):
        left, top, right, bottom = _box(value, 12)
        row = 31 + 30 * number  # where each row's whisker stands
        assert 120 <= left and right <= 344
        assert row - 25 <= top and bottom <= row - 5


def test_a_name_of_sixteen_characters_is_whole_and_the_seventeenth_is_cut() -> None:
    """The cut falls on a name longer than sixteen characters and on no shorter one."""
    sixteen = charts.dot_whisker([charts.Point("a" * 16, 0.5, 0.4, 0.6, 12)], T)
    seventeen = charts.dot_whisker([charts.Point("a" * 17, 0.5, 0.4, 0.6, 12)], T)

    assert [text_of(one) for one in tagged(svg_of(seventeen, "narrow")[0], "chart-label")] == [
        "a" * 15 + "…"
    ]
    assert [text_of(one) for one in tagged(svg_of(sixteen, "narrow")[0], "chart-label")] == [
        "a" * 16
    ]


def test_no_chart_text_renders_under_11px_in_a_360px_window() -> None:
    """The smallest a chart is drawn is the width of a 400px window's content, about 360px;
    the text of both of its drawings is at least 11px tall there, with one arm or with nine."""
    for points in (TWO, NINE):
        out = charts.dot_whisker(points, T)

        for kind in ("wide", "narrow"):
            _, markup = svg_of(out, kind)
            assert smallest_text_px(markup) >= 11, (kind, points[0].label)


@pytest.mark.parametrize(
    "markup",
    [
        '<svg viewBox="0 0 720 250" font-size="12"></svg>',  # 6px when scaled to 360
        '<svg viewBox="0 0 360 250" font-size="10"></svg>',  # under the floor unscaled
    ],
)
def test_the_eleven_pixel_reading_refuses_a_chart_under_it(markup: str) -> None:
    assert smallest_text_px(markup) < 11


def test_the_eleven_pixel_reading_reads_a_chart_at_the_floor() -> None:
    assert smallest_text_px('<svg viewBox="0 0 360 250" font-size="11"></svg>') == 11
    assert smallest_text_px('<svg viewBox="0 0 720 250" font-size="22"></svg>') == 11


# --- two bars per arm -----------------------------------------------------------------------


def _seconds(value: float) -> str:
    return f"{value:.1f} s"


def _bars(bars: list[charts.Bar]) -> str:
    """A bar chart with the words a compare page's time section gives it."""
    return charts.bars(
        bars,
        T,
        legend=("All finished trials", "Passing trials"),
        said=_seconds,
        title="Agent time per trial",
        empty="No arm measured its agent time.",
    )


def test_bars_draw_two_bars_per_arm_and_name_their_two_series() -> None:
    """The whole of a two-arm bar chart: a solid bar and a hatched one per arm, each with its
    value over it — the hatched one's a line above, so the two never touch — the scale behind
    them, the arms named under them and the two series named in a legend; and the same drawn
    narrow, a row of two bars per arm."""
    assert _bars(BARS) == (  # noqa: E501 — a chart is written on lines of its own
        '<svg role="img" aria-labelledby="p-title p-desc" class="chart chart-wide" '
        'viewBox="0 0 420 250" width="100%" font-size="13">\n'
        '<title id="p-title">Agent time per trial</title>\n'
        '<desc id="p-desc">All finished trials: arm-a 12.5 s, arm-b 5.0 s. '
        "Passing trials: arm-a 14.0 s, arm-b 5.5 s.</desc>\n"
        '<line class="grid" x1="56.36" y1="192" x2="408" y2="192"/>\n'
        '<text class="tick" x="50.36" y="196" text-anchor="end">0.0 s</text>\n'
        '<line class="grid" x1="56.36" y1="147.5" x2="408" y2="147.5"/>\n'
        '<text class="tick" x="50.36" y="151.5" text-anchor="end">5.0 s</text>\n'
        '<line class="grid" x1="56.36" y1="103" x2="408" y2="103"/>\n'
        '<text class="tick" x="50.36" y="107" text-anchor="end">10.0 s</text>\n'
        '<line class="grid" x1="56.36" y1="58.5" x2="408" y2="58.5"/>\n'
        '<text class="tick" x="50.36" y="62.5" text-anchor="end">15.0 s</text>\n'
        '<line class="grid" x1="56.36" y1="14" x2="408" y2="14"/>\n'
        '<text class="tick" x="50.36" y="18" text-anchor="end">20.0 s</text>\n'
        '<rect class="bar bar-solid" x="112.27" y="80.75" width="30" height="111.25"/>\n'
        '<text class="chart-value" x="127.27" y="74.75" text-anchor="middle">12.5 s</text>\n'
        '<rect class="bar bar-hatch" x="146.27" y="67.4" width="30" height="124.6"/>\n'
        '<text class="chart-value" x="161.27" y="45.4" text-anchor="middle">14.0 s</text>\n'
        '<text class="chart-label" x="144.27" y="204" text-anchor="end" '
        'transform="rotate(-45 144.27 204)">arm-a</text>\n'
        '<rect class="bar bar-solid" x="288.09" y="147.5" width="30" height="44.5"/>\n'
        '<text class="chart-value" x="303.09" y="141.5" text-anchor="middle">5.0 s</text>\n'
        '<rect class="bar bar-hatch" x="322.09" y="143.05" width="30" height="48.95"/>\n'
        '<text class="chart-value" x="337.09" y="121.05" text-anchor="middle">5.5 s</text>\n'
        '<text class="chart-label" x="320.09" y="204" text-anchor="end" '
        'transform="rotate(-45 320.09 204)">arm-b</text>\n'
        "</svg>\n"
        '<svg role="img" aria-labelledby="p-narrow-title p-narrow-desc" '
        'class="chart chart-narrow" viewBox="0 0 360 214" width="100%" font-size="12">\n'
        '<title id="p-narrow-title">Agent time per trial</title>\n'
        '<desc id="p-narrow-desc">All finished trials: arm-a 12.5 s, arm-b 5.0 s. '
        "Passing trials: arm-a 14.0 s, arm-b 5.5 s.</desc>\n"
        '<line class="grid" x1="120" y1="16" x2="120" y2="188"/>\n'
        '<text class="tick" x="120" y="208" text-anchor="middle">0.0 s</text>\n'
        '<line class="grid" x1="176" y1="16" x2="176" y2="188"/>\n'
        '<text class="tick" x="176" y="208" text-anchor="middle">5.0 s</text>\n'
        '<line class="grid" x1="232" y1="16" x2="232" y2="188"/>\n'
        '<text class="tick" x="232" y="208" text-anchor="middle">10.0 s</text>\n'
        '<line class="grid" x1="288" y1="16" x2="288" y2="188"/>\n'
        '<text class="tick" x="288" y="208" text-anchor="middle">15.0 s</text>\n'
        '<line class="grid" x1="344" y1="16" x2="344" y2="188"/>\n'
        '<text class="tick" x="337.68" y="208" text-anchor="middle">20.0 s</text>\n'
        '<text class="chart-label" x="8" y="28">arm-a</text>\n'
        '<text class="chart-value" x="260" y="46" text-anchor="middle">12.5 s</text>\n'
        '<rect class="bar bar-solid" x="120" y="52" width="140" height="12"/>\n'
        '<text class="chart-value" x="276.8" y="80" text-anchor="middle">14.0 s</text>\n'
        '<rect class="bar bar-hatch" x="120" y="86" width="156.8" height="12"/>\n'
        '<text class="chart-label" x="8" y="114">arm-b</text>\n'
        '<text class="chart-value" x="176" y="132" text-anchor="middle">5.0 s</text>\n'
        '<rect class="bar bar-solid" x="120" y="138" width="56" height="12"/>\n'
        '<text class="chart-value" x="181.6" y="166" text-anchor="middle">5.5 s</text>\n'
        '<rect class="bar bar-hatch" x="120" y="172" width="61.6" height="12"/>\n'
        "</svg>\n"
        '<ul class="legend">\n'
        '<li><span class="swatch swatch-solid"></span> All finished trials</li>\n'
        '<li><span class="swatch swatch-hatch"></span> Passing trials</li>\n'
        "</ul>\n"
        '<p class="summary">All finished trials: arm-a 12.5 s, arm-b 5.0 s. '
        "Passing trials: arm-a 14.0 s, arm-b 5.5 s.</p>\n"
    )


def test_a_bar_chart_names_its_series_as_the_page_escapes_them() -> None:
    """The legend's words and the arm's name are the page's raw text, escaped on the way out,
    like every other word a chart is given."""
    out = charts.bars(
        [charts.Bar("<b>arm</b>", 1.0, None)],
        T,
        legend=("<i>all</i>", "pass & <u>done</u>"),
        said=_seconds,
        title="Time <s>here</s>",
        empty="Nothing <em>measured</em>.",
    )

    assert "&lt;i&gt;all&lt;/i&gt;" in out and "&lt;u&gt;done&lt;/u&gt;" in out
    assert "&lt;b&gt;arm&lt;/b&gt; 1.0 s" in out
    assert '<title id="p-title">Time &lt;s&gt;here&lt;/s&gt;</title>' in out
    assert "pass &amp; &lt;u&gt;done&lt;/u&gt;: &lt;b&gt;arm&lt;/b&gt; not measured." in out
    assert "<b>" not in out and "<i>" not in out and "<u>" not in out


def test_with_no_arm_measured_a_bar_chart_says_so_and_draws_nothing() -> None:
    out = charts.bars(
        [charts.Bar("arm-a", None, None), charts.Bar("arm-b", None, None)],
        T,
        legend=("All finished trials", "Passing trials"),
        said=_seconds,
        title="Agent time per trial",
        empty="No arm measured its agent time.",
    )

    assert out == '<p class="summary">No arm measured its agent time.</p>\n'


def test_a_series_an_arm_did_not_measure_draws_no_bar_and_says_so() -> None:
    """Where an arm measured one series and not the other, it has one bar; where its value
    would stand it says not measured, and each drawing's description says the same."""
    half = [charts.Bar("arm-a", 12.5, None), charts.Bar("arm-b", None, 7.0)]
    wide, _ = svg_of(_bars(half))
    narrow, _ = svg_of(_bars(half), "narrow")

    assert [attr(one, "class") for one in tagged(wide, "bar")] == ["bar bar-solid", "bar bar-hatch"]
    assert [attr(one, "class") for one in tagged(narrow, "bar")] == [
        "bar bar-solid",
        "bar bar-hatch",
    ]
    for drawing in (wide, narrow):
        assert [text_of(one) for one in tagged(drawing, "chart-value")] == [
            "12.5 s",
            "not measured",
            "not measured",
            "7.0 s",
        ]
        (desc,) = [one for one in drawing if one.tag.endswith("desc")]
        assert text_of(desc) == (
            "All finished trials: arm-a 12.5 s, arm-b not measured. "
            "Passing trials: arm-a not measured, arm-b 7.0 s."
        )
    # on the narrow drawing a value that was not measured stands at the plot's left edge, on
    # its own series' row
    assert [(attr(one, "x"), attr(one, "y")) for one in tagged(narrow, "chart-value")] == [
        ("260", "46"),
        ("120", "80"),
        ("120", "132"),
        ("198.4", "166"),
    ]


def test_an_arm_whose_figures_are_a_lower_bound_has_at_least_before_each_of_them() -> None:
    """An arm whose figures are a lower bound has "≥" before each of them: over its bars on
    both drawings, and in the description and the line under the chart. Another arm's values
    and the scale's marks are bare, and an arm that measured nothing is not said to be at
    least anything."""
    out = charts.bars(
        [
            charts.Bar("arm-a", 14.0, 14.0, lower_bound=True),
            charts.Bar("arm-b", 2.5, None),
            charts.Bar("arm-c", None, None),
        ],
        T,
        legend=("Mean", "Median"),
        said=lambda value: f"{value:g}",
        title="Tool calls per trial",
        empty="No arm's tool calls were counted.",
    )
    told = (
        "Mean: arm-a ≥ 14, arm-b 2.5, arm-c not measured. "
        "Median: arm-a ≥ 14, arm-b not measured, arm-c not measured."
    )

    (summary,) = re.findall(r'<p class="summary">(.*?)</p>', out, re.S)
    assert html.unescape(summary) == told
    for kind, values in (
        ("wide", ["≥ 14", "≥ 14", "2.5", "not measured", "not measured"]),
        ("narrow", ["≥ 14", "≥ 14", "2.5", "not measured", "not measured", "not measured"]),
    ):
        root, markup = svg_of(out, kind)
        (desc,) = re.findall(r"<desc[^>]*>(.*?)</desc>", markup, re.S)
        assert html.unescape(desc) == told
        assert [text_of(one) for one in tagged(root, "chart-value")] == values
        assert [text_of(one) for one in tagged(root, "tick")] == ["0", "5", "10", "15", "20"]


def test_where_an_arm_measured_neither_series_the_wide_drawing_says_so_once() -> None:
    """On the wide drawing an arm that measured neither series has one not measured, over the
    middle of its column, and never past the ends of the plot; the narrow drawing keeps one
    for each series, each on its own row."""
    none = [charts.Bar("arm-a", 12.5, 14.0), charts.Bar("arm-b", None, None)]
    last = "arm-7"
    seven = [charts.Bar(f"arm-{n}", 10.0, 11.0) for n in range(1, 7)]
    seven.append(charts.Bar(last, None, None))

    wide, _ = svg_of(_bars(none))
    assert [
        (text_of(one), attr(one, "x"), attr(one, "y")) for one in tagged(wide, "chart-value")
    ] == [
        ("12.5 s", "127.27", "74.75"),
        ("14.0 s", "161.27", "45.4"),
        ("not measured", "320.09", "186"),
    ]
    narrow, _ = svg_of(_bars(none), "narrow")
    assert [
        (text_of(one), attr(one, "x"), attr(one, "y")) for one in tagged(narrow, "chart-value")
    ][-2:] == [("not measured", "120", "132"), ("not measured", "120", "166")]
    # the last of seven columns: the words stay inside the plot, over their own column
    edge, _ = svg_of(_bars(seven))
    (said,) = [one for one in tagged(edge, "chart-value") if text_of(one) == "not measured"]
    assert (attr(said, "x"), attr(said, "y")) == ("359.64", "186")
    left = 56.36  # where the plot starts: after its widest tick's words, "25.0 s"
    half = 0.62 * 13 * len("not measured") / 2
    assert left + (408 - left) / 7 * 6.5 - half <= 359.64 <= left + (408 - left) / 7 * 6.5
    assert 359.64 + 0.62 * 13 * len("not measured") / 2 <= 408
    # the first of seven: kept inside the plot on the left as on the right
    first, _ = svg_of(_bars([seven[-1], *seven[:-1]]))
    (said,) = [one for one in tagged(first, "chart-value") if text_of(one) == "not measured"]
    assert (attr(said, "x"), attr(said, "y")) == ("104.72", "186")
    assert 104.72 - 0.62 * 13 * len("not measured") / 2 >= left
    # from eight arms on, where every value is turned to read along its bar, still once: the
    # other arms keep both of theirs
    eight = [charts.Bar(f"arm-{n}", 10.0, 11.0) for n in range(1, 8)]
    eight.append(charts.Bar("arm-8", None, None))
    turned, _ = svg_of(_bars(eight))
    values = tagged(turned, "chart-value")
    assert len(values) == 15
    (said,) = [one for one in values if text_of(one) == "not measured"]
    assert attr(said, "transform").startswith("rotate(-90 ")


def _tokens(bars: list[charts.Bar]) -> str:
    """A bar chart with the words a compare page's tokens section gives it."""
    return charts.bars(
        bars,
        T,
        legend=("Mean input", "Mean output"),
        said=_counted,
        title="Tokens per trial",
        empty="No arm measured its tokens.",
    )


def _counted(value: float) -> str:
    """A mean of token counts as the page writes it: a whole number, its thousands set off."""
    return f"{value:,.0f}"


def test_a_scale_whose_marks_would_read_alike_is_doubled_until_they_read_apart() -> None:
    """A mean of tokens is written a whole number, and where the top of the scale is under five
    two of its five marks read alike: an arm that measured only zeroes has three marks reading
    0 and two reading 1. The top is then doubled until each reads apart, on both drawings, and
    the bars keep their proportion to it. Where ``said`` writes every value alike the top is
    doubled three times and no more, that the drawing ends."""
    for kind in ("wide", "narrow"):
        zero, _ = svg_of(_tokens([charts.Bar("arm-a", 0.0, 0.0)]), kind)
        assert [text_of(one) for one in tagged(zero, "tick")] == ["0", "1", "2", "3", "4"]
        small, _ = svg_of(_tokens([charts.Bar("arm-a", 2.0, 1.0)]), kind)
        assert [text_of(one) for one in tagged(small, "tick")] == ["0", "1", "2", "4", "5"]
    wide, _ = svg_of(_tokens([charts.Bar("arm-a", 2.0, 1.0)]))
    assert [attr(one, "height") for one in tagged(wide, "bar")] == ["71.2", "35.6"]
    # a time is written to its tenth, so a scale of one reads apart at once and stands
    seconds, _ = svg_of(_bars([charts.Bar("arm-a", 0.0, 0.0)]))
    assert [text_of(one) for one in tagged(seconds, "tick")] == [
        "0.0 s",
        "0.2 s",
        "0.5 s",
        "0.8 s",
        "1.0 s",
    ]
    alike = charts.bars(
        [charts.Bar("arm-a", 1.0, 0.5)],
        T,
        legend=("first", "second"),
        said=lambda value: "x",
        title="Alike",
        empty="none",
    )
    wide, _ = svg_of(alike)
    assert [text_of(one) for one in tagged(wide, "tick")] == ["x"] * 5
    assert [attr(one, "height") for one in tagged(wide, "bar")] == ["11.125", "5.5625"]


def test_a_time_chart_of_tenths_reads_its_marks_apart() -> None:
    """A scale fine enough for tenths of a second is doubled where its marks would read alike:
    over a tallest bar of 0.1 s the round scale is 0.2 s, whose middle marks 0.05 and 0.15 both
    read 0.1 s, so it is 0.4 s, where the five read apart on both drawings."""
    for kind in ("wide", "narrow"):
        drawing, _ = svg_of(_bars([charts.Bar("arm-a", 0.1, 0.05)]), kind)
        assert [text_of(one) for one in tagged(drawing, "tick")] == [
            "0.0 s",
            "0.1 s",
            "0.2 s",
            "0.3 s",
            "0.4 s",
        ]


def test_where_arms_are_crowded_each_bar_takes_half_its_column_less_the_gap() -> None:
    """With seven arms a column is 50 wide, and each of its two bars 23 with the 4 between them
    kept; with two, a bar keeps its 30."""
    seven = [charts.Bar(f"arm-{n}", 10.0 + n, 9.0 + n) for n in range(1, 8)]
    wide, _ = svg_of(_bars(seven))
    two, _ = svg_of(_bars(BARS))

    assert [(attr(one, "x"), attr(one, "width")) for one in tagged(wide, "bar")][:2] == [
        ("56.36", "23.1171"),
        ("83.4771", "23.1171"),
    ]
    assert {attr(one, "width") for one in tagged(wide, "bar")} == {"23.1171"}
    assert {attr(one, "width") for one in tagged(two, "bar")} == {"30"}


def test_the_two_upright_values_of_an_arm_never_stand_within_a_line_of_each_other() -> None:
    """Where the two bars of an arm are near enough in height for their values to touch, the
    value of the taller bar stands a line higher still, and the other stays over its bar; so,
    while a value stands upright — under eight arms — for any two values, the two of an arm
    are a line apart at least, and neither leaves the plot. From eight arms on the values are
    turned, and the two stand as their bars do, apart or not."""
    taller = svg_of(_bars([charts.Bar("arm-a", 20.0, 19.0)]))[0]
    lower = svg_of(_bars([charts.Bar("arm-a", 19.0, 20.0)]))[0]

    def lines(root: ET.Element) -> list[tuple[str, str]]:
        return [(text_of(one), attr(one, "y")) for one in tagged(root, "chart-value")]

    assert lines(taller) == [("20.0 s", "27.6"), ("19.0 s", "50.72")]
    assert lines(lower) == [("19.0 s", "50.72"), ("20.0 s", "27.6")]
    # of two bars of one height, the second series' value is the one that stands higher
    alike = svg_of(_bars([charts.Bar("arm-a", 20.0, 20.0)]))[0]
    assert lines(alike) == [("20.0 s", "43.6"), ("20.0 s", "27.6")]
    # far apart, neither moves; and a line apart to the last bit is a line apart
    apart = svg_of(_bars([charts.Bar("arm-a", 20.0, 2.0)]))[0]
    assert lines(apart) == [("20.0 s", "43.6"), ("2.0 s", "171.76")]
    # a line apart to the last bit is a line apart: on a scale of 0.4 s, 0.1 s over 0.064 s
    a_line = svg_of(_bars([charts.Bar("arm-a", 0.1, 0.06404494382022471)]))[0]
    assert lines(a_line) == [("0.1 s", "141.5"), ("0.1 s", "157.5")]
    # and a hair under it: the taller stands a line higher still
    under = svg_of(_bars([charts.Bar("arm-a", 0.1, 0.06404494382022571)]))[0]
    assert lines(under) == [("0.1 s", "125.5"), ("0.1 s", "157.5")]

    for first in (0.5, 1, 3, 5, 9, 12, 19, 20, 30, 48):
        for second in (0.5, 2, 4, 9, 13.5, 18, 21, 33, 47):
            wide, _ = svg_of(_bars([charts.Bar("arm-a", first, second)]))
            (one, two) = [float(attr(each, "y")) for each in tagged(wide, "chart-value")]
            assert 14 <= one <= 186 and 14 <= two <= 186, (first, second, one, two)
            assert abs(one - two) >= 16, (first, second, one, two)


def test_where_arms_are_crowded_a_value_is_turned_up_and_a_name_cut_shorter() -> None:
    """Under eight arms a value stands upright over its bar; from eight arms on it is turned up
    to read along the bar, and from five arms on each name is cut to ten characters.
    A turned value needs the more room over it: the scale gives the tallest bar a third, where
    an upright value asks an eighth; it reads up from the top of its bar, a little inside the
    plot's edge; and the two of an arm stand as their bars do, apart or not."""
    nine = [charts.Bar(f"arm-number-{n:02d}", 12.0 + n, 11.0 + n) for n in range(1, 10)]
    seven = [charts.Bar(f"arm-number-{n:02d}", 12.0 + n, 11.0 + n) for n in range(1, 8)]
    eight = nine[:8]

    upright, _ = svg_of(_bars(seven))
    turned, _ = svg_of(_bars(eight))
    assert all("transform" not in one.attrib for one in tagged(upright, "chart-value"))
    assert [text_of(one) for one in tagged(upright, "tick")] == [
        "0.0 s",
        "6.2 s",
        "12.5 s",
        "18.8 s",
        "25.0 s",
    ]  # the tallest bar 18: an eighth over it is 20.16, so the scale is 25
    assert all(
        attr(one, "transform").startswith("rotate(-90 ") for one in tagged(turned, "chart-value")
    )
    assert [text_of(one) for one in tagged(turned, "tick")] == [
        "0.0 s",
        "12.5 s",
        "25.0 s",
        "37.5 s",
        "50.0 s",
    ]  # the tallest bar 20: a third over it is 26, so the scale is 50
    assert [
        (text_of(one), attr(one, "x"), attr(one, "y"), attr(one, "transform"))
        for one in tagged(turned, "chart-value")[:2]
    ] == [
        ("13.0 s", "70.8488", "139.72", "rotate(-90 70.8488 139.72)"),
        ("12.0 s", "94.8263", "143.28", "rotate(-90 94.8263 143.28)"),
    ]
    assert [text_of(one) for one in tagged(svg_of(_bars(nine))[0], "chart-label")] == [
        "arm-numbe…"
    ] * 9
    # a third over the tallest bar, exactly: the tallest 15 is 19.5 with it, so the scale is 20
    fifteen = [charts.Bar("arm-1", 15.0, 9.0)] + [
        charts.Bar(f"arm-{n}", 10.0, 9.0) for n in range(2, 9)
    ]
    assert [text_of(one) for one in tagged(svg_of(_bars(fifteen))[0], "tick")] == [
        "0.0 s",
        "5.0 s",
        "10.0 s",
        "15.0 s",
        "20.0 s",
    ]
    # a turned value reads up from the top of its bar and stays inside the plot
    for value in tagged(turned, "chart-value"):
        (x, y) = (
            float(one)
            for one in attr(value, "transform")
            .removeprefix("rotate(-90 ")
            .removesuffix(")")
            .split()
        )
        assert 56.36 <= x <= 408 and y >= 14  # inside the plot, which starts after its ticks


@pytest.mark.parametrize(
    ("count", "wide_said"),
    [
        (2, ["arm-0123456789a…", "arm-0123456789ab"]),
        (4, ["arm-0123456789a…", "arm-0123456789ab", "arm-c", "arm-d"]),
        (5, ["arm-01234…", "arm-01234…", "arm-c", "arm-d", "arm-e"]),
    ],
)
def test_a_name_keeps_sixteen_characters_to_the_fourth_arm_and_ten_from_the_fifth(
    count: int, wide_said: list[str]
) -> None:
    """On the wide drawing a name of seventeen characters is cut at sixteen to the fourth arm
    and at ten from the fifth on, and one of sixteen is whole; the narrow drawing has a row to
    an arm and keeps sixteen however many the arms."""
    names = ["arm-0123456789abc", "arm-0123456789ab", "arm-c", "arm-d", "arm-e"][:count]
    arms = [charts.Bar(name, 10.0 + number, 9.0) for number, name in enumerate(names)]
    wide, _ = svg_of(_bars(arms))
    narrow, _ = svg_of(_bars(arms), "narrow")

    assert [text_of(one) for one in tagged(wide, "chart-label")] == wide_said
    assert [text_of(one) for one in tagged(narrow, "chart-label")] == [
        "arm-0123456789a…",
        *names[1:],
    ]


def test_on_the_narrow_drawing_a_row_holds_an_arm_s_name_and_a_value_and_a_bar_per_series() -> None:
    """The narrow drawing whole, for two arms of which one measured one series: its name cut
    at sixteen, the scale's ticks under the plot, each value a line over its bar's top and the
    bar running from the plot's left edge to the value."""
    tall = [charts.Bar("arm-0123456789abc", 20.0, 10.0), charts.Bar("arm-b", 5.0, None)]

    assert svg_of(_bars(tall), "narrow")[1] == (  # noqa: E501 — a chart is written on lines of its own
        '<svg role="img" aria-labelledby="p-narrow-title p-narrow-desc" '
        'class="chart chart-narrow" viewBox="0 0 360 214" width="100%" font-size="12">\n'
        '<title id="p-narrow-title">Agent time per trial</title>\n'
        '<desc id="p-narrow-desc">All finished trials: arm-0123456789abc 20.0 s, arm-b 5.0 s. '
        "Passing trials: arm-0123456789abc 10.0 s, arm-b not measured.</desc>\n"
        '<line class="grid" x1="120" y1="16" x2="120" y2="188"/>\n'
        '<text class="tick" x="120" y="208" text-anchor="middle">0.0 s</text>\n'
        '<line class="grid" x1="176" y1="16" x2="176" y2="188"/>\n'
        '<text class="tick" x="176" y="208" text-anchor="middle">6.2 s</text>\n'
        '<line class="grid" x1="232" y1="16" x2="232" y2="188"/>\n'
        '<text class="tick" x="232" y="208" text-anchor="middle">12.5 s</text>\n'
        '<line class="grid" x1="288" y1="16" x2="288" y2="188"/>\n'
        '<text class="tick" x="288" y="208" text-anchor="middle">18.8 s</text>\n'
        '<line class="grid" x1="344" y1="16" x2="344" y2="188"/>\n'
        '<text class="tick" x="337.68" y="208" text-anchor="middle">25.0 s</text>\n'
        '<text class="chart-label" x="8" y="28">arm-0123456789a…</text>\n'
        '<text class="chart-value" x="299.2" y="46" text-anchor="middle">20.0 s</text>\n'
        '<rect class="bar bar-solid" x="120" y="52" width="179.2" height="12"/>\n'
        '<text class="chart-value" x="209.6" y="80" text-anchor="middle">10.0 s</text>\n'
        '<rect class="bar bar-hatch" x="120" y="86" width="89.6" height="12"/>\n'
        '<text class="chart-label" x="8" y="114">arm-b</text>\n'
        '<text class="chart-value" x="164.8" y="132" text-anchor="middle">5.0 s</text>\n'
        '<rect class="bar bar-solid" x="120" y="138" width="44.8" height="12"/>\n'
        '<text class="chart-value" x="120" y="166">not measured</text>\n'
        "</svg>"
    )


def test_the_scale_is_the_smallest_round_number_over_the_tallest_bar_s_headroom() -> None:
    """The scale is the smallest one, two, two and a half, five or ten times a power of ten
    that stands over the tallest bar's headroom; where the headroom is such a number exactly,
    that is the scale, and not the next one up."""
    exact = 17.857142857142854  # an eighth over it is 20, to the last bit

    def ticks(top: float) -> list[str]:
        wide, _ = svg_of(_bars([charts.Bar("arm-a", top, top)]))
        return [text_of(one) for one in tagged(wide, "tick")]

    assert ticks(exact) == ["0.0 s", "5.0 s", "10.0 s", "15.0 s", "20.0 s"]
    assert ticks(17.86) == ["0.0 s", "6.2 s", "12.5 s", "18.8 s", "25.0 s"]


def test_a_zero_is_drawn_as_no_bar_and_written_as_zero() -> None:
    wide, _ = svg_of(_bars([charts.Bar("arm-a", 0.0, 0.0)]))

    assert [(attr(one, "y"), attr(one, "height")) for one in tagged(wide, "bar")] == [
        ("192", "0"),
        ("192", "0"),
    ]
    assert [text_of(one) for one in tagged(wide, "chart-value")] == ["0.0 s", "0.0 s"]
    assert [text_of(one) for one in tagged(wide, "tick")] == [  # nothing to reach over: one
        "0.0 s",
        "0.2 s",
        "0.5 s",
        "0.8 s",
        "1.0 s",
    ]


def test_no_bar_text_renders_under_11px_in_a_360px_window() -> None:
    for markup in re.findall(r"<svg [^>]*>.*?</svg>", _bars(BARS), re.S):
        assert smallest_text_px(markup) >= 11


# --- cost against pass rate, a scatter ------------------------------------------------------------

SPOTS = [  # one arm at 0.2 USD and every task passed, one at 0.6 USD and half with a wide interval
    charts.Spot("arm-a", 0.2, 1.0, 0.4, 1.0),
    charts.Spot("arm-b", 0.6, 0.5, 0.1, 0.9),
]


def _dollars(value: float) -> str:
    return f"{value:.4f}"


def _scatter(spots: list[charts.Spot]) -> str:
    """A scatter of cost against pass rate, with the words a compare page's cost section
    gives it."""
    return charts.scatter(spots, T, id="cost-rate", x_said=_dollars, title="Cost against pass rate")


def test_scatter_plots_higher_cost_further_right_and_names_each_point() -> None:
    """The whole of a scatter plot: the scale of pass rate up the plot and of cost across it,
    a marker per arm where its cost and its rate meet with the whisker of its interval through
    it, and its name beside it; the same drawn narrow, a square plot with no names; and a
    summary line saying of each arm what it cost and its rate."""
    assert _scatter(SPOTS) == (  # noqa: E501 — a chart is written on lines of its own
        '<svg role="img" aria-labelledby="cost-rate-title cost-rate-desc" class="chart chart-wide" '
        'viewBox="0 0 420 250" width="100%" font-size="13">\n'
        '<title id="cost-rate-title">Cost against pass rate</title>\n'
        '<desc id="cost-rate-desc">arm-a 0.2000 at 100.0%; arm-b 0.6000 at 50.0%.</desc>\n'
        '<line class="grid" x1="56" y1="192" x2="408" y2="192"/>\n'
        '<text class="tick" x="38" y="196" text-anchor="end">0%</text>\n'
        '<line class="grid" x1="56" y1="147.5" x2="408" y2="147.5"/>\n'
        '<text class="tick" x="38" y="151.5" text-anchor="end">25%</text>\n'
        '<line class="grid" x1="56" y1="103" x2="408" y2="103"/>\n'
        '<text class="tick" x="38" y="107" text-anchor="end">50%</text>\n'
        '<line class="grid" x1="56" y1="58.5" x2="408" y2="58.5"/>\n'
        '<text class="tick" x="38" y="62.5" text-anchor="end">75%</text>\n'
        '<line class="grid" x1="56" y1="14" x2="408" y2="14"/>\n'
        '<text class="tick" x="38" y="18" text-anchor="end">100%</text>\n'
        '<text class="tick" x="56" y="210" text-anchor="middle">0.0000</text>\n'
        '<text class="tick" x="232" y="210" text-anchor="middle">0.5000</text>\n'
        '<text class="tick" x="395.82" y="210" text-anchor="middle">1.0000</text>\n'
        '<line class="whisker series-1" x1="126.4" y1="14" x2="126.4" y2="120.8"/>\n'
        '<line class="cap series-1" x1="120.4" y1="14" x2="132.4" y2="14"/>\n'
        '<line class="cap series-1" x1="120.4" y1="120.8" x2="132.4" y2="120.8"/>\n'
        '<circle class="point series-1" cx="126.4" cy="14" r="4.5"/>\n'
        '<text class="chart-label" x="134.4" y="18" text-anchor="start">arm-a</text>\n'
        '<line class="whisker series-2" x1="267.2" y1="31.8" x2="267.2" y2="174.2"/>\n'
        '<line class="cap series-2" x1="261.2" y1="31.8" x2="273.2" y2="31.8"/>\n'
        '<line class="cap series-2" x1="261.2" y1="174.2" x2="273.2" y2="174.2"/>\n'
        '<circle class="point series-2" cx="267.2" cy="103" r="4.5"/>\n'
        '<text class="chart-label" x="275.2" y="107" text-anchor="start">arm-b</text>\n'
        "</svg>\n"
        '<svg role="img" aria-labelledby="cost-rate-narrow-title cost-rate-narrow-desc" '
        'class="chart chart-narrow" viewBox="0 0 360 300" width="100%" font-size="12">\n'
        '<title id="cost-rate-narrow-title">Cost against pass rate</title>\n'
        '<desc id="cost-rate-narrow-desc">arm-a 0.2000 at 100.0%; arm-b 0.6000 at 50.0%.</desc>\n'
        '<line class="grid" x1="64" y1="250" x2="344" y2="250"/>\n'
        '<text class="tick" x="50" y="254" text-anchor="end">0%</text>\n'
        '<line class="grid" x1="64" y1="191.5" x2="344" y2="191.5"/>\n'
        '<text class="tick" x="50" y="195.5" text-anchor="end">25%</text>\n'
        '<line class="grid" x1="64" y1="133" x2="344" y2="133"/>\n'
        '<text class="tick" x="50" y="137" text-anchor="end">50%</text>\n'
        '<line class="grid" x1="64" y1="74.5" x2="344" y2="74.5"/>\n'
        '<text class="tick" x="50" y="78.5" text-anchor="end">75%</text>\n'
        '<line class="grid" x1="64" y1="16" x2="344" y2="16"/>\n'
        '<text class="tick" x="50" y="20" text-anchor="end">100%</text>\n'
        '<text class="tick" x="64" y="270" text-anchor="middle">0.0000</text>\n'
        '<text class="tick" x="204" y="270" text-anchor="middle">0.5000</text>\n'
        '<text class="tick" x="337.68" y="270" text-anchor="middle">1.0000</text>\n'
        '<line class="whisker series-1" x1="120" y1="16" x2="120" y2="156.4"/>\n'
        '<line class="cap series-1" x1="114" y1="16" x2="126" y2="16"/>\n'
        '<line class="cap series-1" x1="114" y1="156.4" x2="126" y2="156.4"/>\n'
        '<circle class="point series-1" cx="120" cy="16" r="4.5"/>\n'
        '<line class="whisker series-2" x1="232" y1="39.4" x2="232" y2="226.6"/>\n'
        '<line class="cap series-2" x1="226" y1="39.4" x2="238" y2="39.4"/>\n'
        '<line class="cap series-2" x1="226" y1="226.6" x2="238" y2="226.6"/>\n'
        '<circle class="point series-2" cx="232" cy="133" r="4.5"/>\n'
        "</svg>\n"
        '<p class="summary">arm-a 0.2000 at 100.0%; arm-b 0.6000 at 50.0%.</p>\n'
    )


def test_a_scatter_name_that_would_leave_the_plot_is_written_to_the_left_of_its_point() -> None:
    """A name is written to the right of its point so long as it stays inside the plot, and to
    the left of it, ending there, where it would not."""
    far = svg_of(_scatter([charts.Spot("arm-costly-beyond-measure", 0.8, 0.5, 0.4, 0.6)]))[0]
    near = svg_of(_scatter([charts.Spot("arm-costly-beyond-measure", 0.05, 0.5, 0.4, 0.6)]))[0]

    (point,) = tagged(far, "point")
    assert (attr(point, "cx"), attr(point, "cy")) == ("337.6", "103")  # 0.8 over a scale of 1
    (name,) = tagged(far, "chart-label")
    assert (attr(name, "x"), attr(name, "y"), attr(name, "text-anchor")) == (
        "329.6",
        "107",
        "end",
    )
    assert 329.6 - 0.62 * 13 * len("arm-costly-beyond-…") >= 56
    (name,) = tagged(near, "chart-label")
    assert (attr(name, "x"), attr(name, "text-anchor")) == ("240", "start")  # 0.05 over 0.1


def test_a_scatter_with_no_spot_says_so_and_draws_nothing() -> None:
    assert _scatter([]) == '<p class="summary">No points to plot.</p>\n'


def test_a_scatter_s_words_are_escaped_and_its_names_cut_at_sixteen() -> None:
    """The plot's words are the page's raw text, escaped on the way out; a name is cut to
    sixteen characters before it is escaped."""
    out = charts.scatter(
        [charts.Spot("<b>arm</b>-longer-than-sixteen", 0.2, 1.0, 0.4, 1.0)],
        T,
        x_said=lambda value: f"{value} <i>usd</i>",
        title="Cost <s>against</s> pass rate",
    )

    assert "&lt;b&gt;arm&lt;/b&gt;-long…" in out
    assert "<b>" not in out and "<i>" not in out and "<s>" not in out
    assert '<title id="s-title">Cost &lt;s&gt;against&lt;/s&gt; pass rate</title>' in out
    assert "0.2 &lt;i&gt;usd&lt;/i&gt; at 100.0%." in out


def test_no_scatter_text_renders_under_11px_in_a_360px_window() -> None:
    for markup in re.findall(r"<svg [^>]*>.*?</svg>", _scatter(SPOTS), re.S):
        assert smallest_text_px(markup) >= 11


def test_a_scatter_name_whose_end_falls_exactly_on_the_plot_s_edge_stays_on_the_right() -> None:
    """A name stays to the right of its point so long as its end is no further than the plot's
    right edge — exactly on it included; a hair past, it goes to the left."""
    edge = 0.8284375  # on a scale of 1: a name of thirteen characters ends on the edge
    on = svg_of(_scatter([charts.Spot("arm-012345678", edge, 0.5, 0.4, 0.6)]))[0]
    past = svg_of(_scatter([charts.Spot("arm-012345678", 0.8284376, 0.5, 0.4, 0.6)]))[0]

    assert attr(tagged(on, "chart-label")[0], "text-anchor") == "start"
    assert attr(tagged(past, "chart-label")[0], "text-anchor") == "end"


def _cost_ticks(root: ET.Element) -> dict[str, str]:
    """The ticks of a scatter drawing's scale of cost, by what they say."""
    return {text_of(one): attr(one, "x") for one in tagged(root, "tick") if "." in text_of(one)}


def test_a_scatter_tick_that_would_leave_the_view_stays_inside_it() -> None:
    """The last tick of the scale of cost stands at the plot's right edge on both drawings,
    where a value of six characters would be cut off by the edge of the view: on each it is kept
    inside, to the width of half the value at that drawing's type."""
    wide, _ = svg_of(_scatter(SPOTS))
    narrow, _ = svg_of(_scatter(SPOTS), "narrow")
    costs = _cost_ticks
    assert costs(wide) == {"0.0000": "56", "0.5000": "232", "1.0000": "395.82"}
    assert costs(narrow) == {"0.0000": "64", "0.5000": "204", "1.0000": "337.68"}
    assert 395.82 + 0.62 * 13 * len("1.0000") / 2 <= 420
    assert 337.68 + 0.62 * 12 * len("1.0000") / 2 <= 360


def test_on_the_narrow_drawing_a_tick_that_would_leave_the_view_stays_inside_it() -> None:
    """The last tick of the narrow drawing stands at the plot's right edge, where a value of
    six characters would be cut off by the edge of the view: it is kept inside, to the width
    of half the value."""
    narrow, _ = svg_of(_bars([charts.Bar("arm-a", 44.0, 44.0)]), "narrow")  # a scale of 50

    said = {text_of(one): attr(one, "x") for one in tagged(narrow, "tick")}
    assert said == {
        "0.0 s": "120",
        "12.5 s": "176",
        "25.0 s": "232",
        "37.5 s": "288",
        "50.0 s": "337.68",
    }
    assert 337.68 + 0.62 * 12 * len("50.0 s") / 2 <= 360


def test_the_plot_stands_far_enough_from_the_left_for_its_widest_tick() -> None:
    """A tick's words end a gap before the plot's left edge. Where the widest of them would not
    fit between there and the view's left edge — six characters, as a cost in dollars to four
    decimals is — the plot starts further right for them, and nothing of it is cut off; the view
    is as wide as ever, so its type is as tall. Where they fit, the plot stands where it does."""
    dollars = lambda value: f"{value:.4f}"  # noqa: E731 — the words a compare page's cost section gives
    cost = charts.bars(
        [charts.Bar("arm-a", 0.1933, 0.1933)],
        T,
        legend=("All finished trials", "Passing trials"),
        said=dollars,
        title="Cost per trial",
        empty="No arm's harness reported a cost.",
    )
    wide, markup = svg_of(cost)
    assert attr(wide, "viewBox") == "0 0 420 250"
    assert smallest_text_px(markup) >= 11
    (edge,) = {attr(one, "x1") for one in tagged(wide, "grid")}
    for tick in tagged(wide, "tick"):
        end, words = float(attr(tick, "x")), text_of(tick)
        assert end - 0.62 * 13 * len(words) >= 2 - 1e-9, (words, end)  # inside the view
        assert float(edge) - end >= 4, (words, edge)  # a gap before the plot
    first = attr(tagged(wide, "bar")[0], "x")
    assert float(first) >= float(edge)  # the bars stand in the plot

    counted = lambda value: f"{value:.0f}"  # noqa: E731 — four characters at the most
    plain = svg_of(
        charts.bars(
            [charts.Bar("arm-a", 12.0, 14.0)],
            T,
            legend=("All finished trials", "Passing trials"),
            said=counted,
            title="Tokens per trial",
            empty="No arm measured its tokens.",
        )
    )[0]
    assert {attr(one, "x1") for one in tagged(plain, "grid")} == {"44"}
    assert {attr(one, "x") for one in tagged(plain, "tick")} == {"38"}


# --- a timeline --------------------------------------------------------------------------------

DAY = 86_400.0  # a day, in the seconds a timeline is given its times in
START = datetime(2026, 12, 1, tzinfo=UTC).timestamp()  # when a timeline's first run was made
MARK = '<svg class="swatch-mark" viewBox="-6 -6 12 12" width="12" height="12" aria-hidden="true">'


def _dated(when: float) -> str:
    """A time's date as the trends page writes it on a timeline's scale."""
    return datetime.fromtimestamp(when, UTC).date().isoformat()


def _timed(when: float) -> str:
    """A time's time of day as the trends page writes it on a timeline's scale."""
    return datetime.fromtimestamp(when, UTC).strftime("%H:%M")


def _step(
    when: float,
    rate: float | None,
    low: float | None = None,
    high: float | None = None,
    **given: Any,
) -> charts.Step:
    """A point at ``when`` with its rate and an interval as wide as need be."""
    if rate is None:
        low = high = 0.0
    else:
        low = rate - 0.1 if low is None else low
        high = rate + 0.1 if high is None else high
    return charts.Step(at=when, rate=rate, low=low, high=high, **given)


RISEN = charts.Track(  # three runs a day apart, each better than the last
    "m1",
    (
        _step(START, 0.5, low=0.4, high=0.6),
        _step(START + DAY, 0.75),
        _step(START + 2 * DAY, 1.0, low=0.9, high=1.0),
    ),
)
BROKEN = charts.Track(  # as long again: its second point unreliable, its third of a new version
    "m2",
    (
        _step(START, 0.25),
        _step(START + DAY, 0.25, hollow=True),
        _step(START + 2 * DAY, 0.5, joined=False),
    ),
)
TIMELINES = (RISEN, BROKEN)


def _timeline(tracks: Any = TIMELINES, **given: Any) -> str:
    return charts.timeline(tracks, T, dated=_dated, timed=_timed, **given)


def _time_marks(root: ET.Element) -> list[tuple[str, str]]:
    """The marks of time under ``root``'s plot, each by its words and where it stands."""
    return [
        (text_of(one), attr(one, "x"))
        for one in tagged(root, "tick")
        if not text_of(one).endswith("%")
    ]


def _at(mark: ET.Element) -> tuple[str, str]:
    """Where a mark stands on a drawing: its translate."""
    x, y = attr(mark, "transform").removeprefix("translate(").removesuffix(")").split()
    return x, y


def test_timeline_plots_each_series_points_by_time_and_rate_and_joins_them() -> None:
    """Each point stands at its run's time across the plot and its rate up it; a line joins
    each point of a series to the one before it, and none where the two are not to be joined;
    the interval of each runs through it. The first point of a series has no line before it."""
    wide, _ = svg_of(_timeline())

    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "103"),
        ("232", "58.5"),
        ("408", "14"),
        ("56", "147.5"),
        ("232", "147.5"),
        ("408", "103"),
    ]
    assert [
        (one.get("x1"), one.get("y1"), one.get("x2"), one.get("y2"))
        for one in tagged(wide, "trend")
    ] == [
        ("56", "103", "232", "58.5"),
        ("232", "58.5", "408", "14"),
        ("56", "147.5", "232", "147.5"),
    ]
    assert [(one.get("y1"), one.get("y2")) for one in tagged(wide, "whisker")] == [
        ("85.2", "120.8"),
        ("40.7", "76.3"),
        ("14", "31.8"),
        ("129.7", "165.3"),
        ("129.7", "165.3"),
        ("85.2", "120.8"),
    ]


def test_a_timeline_s_lines_intervals_and_caps_take_their_series_colour() -> None:
    """A series' line, the whisker of each of its points and the caps of that whisker take the
    series' colour, as its marks do."""
    wide, _ = svg_of(_timeline())

    assert [attr(one, "class") for one in tagged(wide, "trend")] == [
        "trend series-1",
        "trend series-1",
        "trend series-2",
    ]
    assert [attr(one, "class") for one in tagged(wide, "whisker")] == ["whisker series-1"] * 3 + [
        "whisker series-2"
    ] * 3
    assert [attr(one, "class") for one in tagged(wide, "cap")] == ["cap series-1"] * 6 + [
        "cap series-2"
    ] * 6


def test_a_timeline_s_caps_reach_as_far_either_side_of_their_whisker() -> None:
    """Each end of a point's interval is capped by a line reaching six points either side of
    the point."""
    wide, _ = svg_of(_timeline())

    assert [
        (one.get("x1"), one.get("y1"), one.get("x2"), one.get("y2")) for one in tagged(wide, "cap")
    ] == [
        ("50", "85.2", "62", "85.2"),
        ("50", "120.8", "62", "120.8"),
        ("226", "40.7", "238", "40.7"),
        ("226", "76.3", "238", "76.3"),
        ("402", "14", "414", "14"),
        ("402", "31.8", "414", "31.8"),
        ("50", "129.7", "62", "129.7"),
        ("50", "165.3", "62", "165.3"),
        ("226", "129.7", "238", "129.7"),
        ("226", "165.3", "238", "165.3"),
        ("402", "85.2", "414", "85.2"),
        ("402", "120.8", "414", "120.8"),
    ]


@pytest.mark.parametrize(
    ("kind", "plot", "before"), [("wide", ("56", "408"), "50"), ("narrow", ("40", "344"), "34")]
)
def test_a_timeline_s_scale_stands_its_words_beside_their_grid_lines(
    kind: str, plot: tuple[str, str], before: str
) -> None:
    """Up the left of the plot a grid line lies across it at each of the five rates, its words
    ending six points before the plot's left edge and a little under its line; under the plot a
    grid line stands from its top to its bottom at each mark of time, whose words stand a
    little under it; on either drawing."""
    root, _ = svg_of(_timeline(), kind)
    lines = tagged(root, "grid")
    said = tagged(root, "tick")

    assert [
        (one.get("x1"), one.get("y1"), one.get("x2"))
        for one in lines
        if one.get("y1") == one.get("y2")
    ] == [(plot[0], y, plot[1]) for y in ("192", "147.5", "103", "58.5", "14")]
    assert [(text_of(one), one.get("x"), one.get("y")) for one in said if "%" in text_of(one)] == [
        ("0%", before, "196"),
        ("25%", before, "151.5"),
        ("50%", before, "107"),
        ("75%", before, "62.5"),
        ("100%", before, "18"),
    ]
    marks = _time_marks(root)
    assert [
        (one.get("x1"), one.get("y1"), one.get("y2"))
        for one in lines
        if one.get("y1") != one.get("y2")
    ] == [(x, "14", "192") for _, x in marks[:3]] + [(plot[1], "14", "192")]
    assert [(text_of(one), one.get("y")) for one in said if "%" not in text_of(one)] == [
        (words, "208") for words, _ in marks
    ]


def test_timeline_gives_each_series_its_own_shape_and_colour() -> None:
    """One shape and one colour per series, the eight there are in order: a circle, a square, a
    triangle, a diamond, a plus, a cross, a down-pointing triangle and a star — the plus and
    the cross drawn in line — and a ninth takes the first again."""
    tracks = [charts.Track(f"s{number}", (_step(START, 0.5),)) for number in range(1, 10)]
    marks = tagged(svg_of(_timeline(tuple(tracks)))[0], "mark")
    classes = [attr(one, "class").split() for one in marks]

    assert [[one for one in mine if one.startswith("series-")][0] for mine in classes] == [
        f"series-{number}" for number in (1, 2, 3, 4, 5, 6, 7, 8, 1)
    ]
    assert [mine[1] for mine in classes] == [
        "mark-circle",
        "mark-square",
        "mark-triangle",
        "mark-diamond",
        "mark-plus",
        "mark-cross",
        "mark-down",
        "mark-star",
        "mark-circle",
    ]
    assert ["mark-line" in mine for mine in classes] == [
        False,
        False,
        False,
        False,
        True,
        True,
        False,
        False,
        False,
    ]
    assert [one.tag for one in marks] == [
        "circle",
        "rect",
        "polygon",
        "polygon",
        "path",
        "path",
        "polygon",
        "polygon",
        "circle",
    ]


def test_timeline_draws_an_incomplete_or_unreliable_point_hollow() -> None:
    """A point that is incomplete or unreliable is drawn hollow — the page's colour inside its
    series' — and is not dropped; the legend names the hollow mark."""
    wide, _ = svg_of(_timeline())

    hollow = [one for one in tagged(wide, "mark") if "point-hollow" in attr(one, "class").split()]
    assert [_at(one) for one in hollow] == [("232", "147.5")]
    # drawn as the series of that point is, the second: a hollow square
    assert (
        f'{MARK}<rect class="mark mark-square point-hollow series-2" x="-4" y="-4" '
        'width="8" height="8"/></svg> incomplete or unreliable</li>\n' in _timeline()
    )


def test_the_legend_s_hollow_mark_is_drawn_as_its_series_is() -> None:
    """The hollow mark of the legend takes the shape and the colour of the first series that
    has a hollow point: a plus drawn in stroke alone where that series is the fifth, dashed
    as a hollow mark in stroke alone is. Where no series has one — a hollow step with no rate
    being no point — there is no hollow entry."""
    fifth = charts.Track("m5", (_step(START, 0.5, hollow=True),))
    four = tuple(charts.Track(f"m{number}", (_step(START, 0.5),)) for number in range(1, 5))
    undrawn = charts.Track("m1", (_step(START, None, hollow=True), _step(START + DAY, 0.5)))

    assert (
        f'{MARK}<path class="mark mark-plus point-hollow series-5 mark-line" '
        'd="M-5 0H5M0 -5V5"/></svg> incomplete or unreliable</li>\n' in _timeline((*four, fifth))
    )
    assert "point-hollow" not in _timeline(four)
    assert "point-hollow" not in _timeline((undrawn,))


def test_timeline_writes_four_marks_of_time_under_the_plot_on_either_drawing() -> None:
    """The scale of time is written under the plot: four marks across it on either drawing, from
    the first run's instant to the last's, each a date and each kept inside the view; a mark
    that falls on the day of the one before it is written by its time of day, so that no two
    read alike; a single instant is written once, under its point."""
    wide, _ = svg_of(_timeline())
    narrow, _ = svg_of(_timeline(), "narrow")

    assert _time_marks(wide) == [
        ("2026-12-01", "56"),
        ("16:00", "173.333"),
        ("2026-12-02", "290.667"),
        ("2026-12-03", "379.7"),
    ]
    assert _time_marks(narrow) == [
        ("2026-12-01", "40"),
        ("16:00", "141.333"),
        ("2026-12-02", "242.667"),
        ("2026-12-03", "322.8"),
    ]
    one_day = charts.Track("m1", (_step(START, 0.5),))
    assert _time_marks(svg_of(_timeline((one_day,)))[0]) == [("2026-12-01", "232")]
    assert [_at(one) for one in tagged(svg_of(_timeline((one_day,)))[0], "mark")] == [
        ("232", "103")
    ]


def test_a_cohort_made_in_one_day_is_written_by_its_date_once_and_by_its_times() -> None:
    """Where every mark falls on one day, the first is written by the date and each after it by
    its time of day."""
    hour = 3_600.0
    same_day = charts.Track("m1", (_step(START + 3 * hour, 0.5), _step(START + 9 * hour, 0.75)))
    wide, _ = svg_of(_timeline((same_day,)))

    assert _time_marks(wide) == [
        ("2026-12-01", "56"),
        ("05:00", "173.333"),
        ("07:00", "290.667"),
        ("09:00", "399.85"),
    ]


def test_timeline_is_a_named_image_on_both_drawings_and_its_desc_equals_its_summary() -> None:
    """The timeline is one image to a reader on each drawing, named "Pass rate over time" and
    told by a description that says what the line under it says: each series and its rates."""
    out = _timeline()
    told = "m1: 50.0%, 75.0%, 100.0%. m2: 25.0%, 25.0%, 50.0%."

    assert f'<p class="summary">{told}</p>\n' in out
    for kind in ("wide", "narrow"):
        root, markup = svg_of(out, kind)
        named = "t-title" if kind == "wide" else "t-narrow-title"
        assert text_of(by_id(root, named)) == "Pass rate over time"
        assert text_of(by_id(root, attr(root, "aria-labelledby").split()[1])) == told
        assert smallest_text_px(markup) >= 11


def test_timeline_has_a_legend_naming_each_series_and_the_hollow_mark() -> None:
    """A legend names each series with a mark of its own shape and colour, and then the hollow
    mark by what it stands for."""
    found = re.findall(
        r'<li><svg class="swatch-mark"[^>]*>(<[^>]+>).*?</svg> (.*?)</li>', _timeline()
    )

    assert found == [
        ('<circle class="mark mark-circle series-1" cx="0" cy="0" r="4"/>', "m1"),
        (
            '<rect class="mark mark-square series-2" x="-4" y="-4" width="8" height="8"/>',
            "m2",
        ),
        (
            '<rect class="mark mark-square point-hollow series-2" x="-4" y="-4" width="8" '
            'height="8"/>',
            "incomplete or unreliable",
        ),
    ]


def test_a_timeline_holds_no_words_outside_its_own_elements() -> None:
    """Nothing is written in a timeline but what its own elements hold: its title, its
    description, the words of its scale and its notes, the names of its legend and the lines
    under it; no stray text within a drawing, nor between a drawing and the legend, which is a
    list."""
    root = ET.fromstring(f"<root>{_timeline()}</root>")
    held = {"text", "title", "desc", "p"}  # the elements words are written in
    strays = [
        (one.tag, where, words.strip())
        for one in root.iter()
        for where, words in (("inside", one.text), ("after", one.tail))
        if words
        and words.strip()
        and not (one.tag in held and where == "inside")
        and not (one.get("class") == "swatch-mark" and where == "after")
    ]

    assert [one.get("class") for one in root.iter("ul")] == ["legend"]
    assert strays == []


def test_a_point_with_no_rate_is_not_plotted_and_the_summary_says_so() -> None:
    """A point whose arm has no valid trial is in no drawing and in the summary as no valid
    trials; its neighbours are joined as they would be without it."""
    bare = charts.Track(
        "m3",
        (_step(START, 0.5), _step(START + DAY, None), _step(START + 2 * DAY, 0.75)),
    )
    out = _timeline((bare,))
    wide, _ = svg_of(out)

    assert [_at(one) for one in tagged(wide, "mark")] == [("56", "103"), ("408", "58.5")]
    assert [(one.get("x1"), one.get("x2")) for one in tagged(wide, "trend")] == [("56", "408")]
    assert '<p class="summary">m3: 50.0%, no valid trials, 75.0%.</p>\n' in out


def test_timeline_writes_a_note_by_its_point_and_escapes_every_word() -> None:
    """A point's note, as the version of its harness, is written small above it; a series' name
    is written in the legend and in the summary as text, markup in it shown and never read, and
    cut to sixteen characters in the legend."""
    told = charts.Track("<b>m9</b>" + "x" * 20, (_step(START, 0.5, note="1.0 <b>"),))
    out = _timeline((told,))
    wide, _ = svg_of(out)

    (note,) = tagged(wide, "chart-note")
    assert (text_of(note), attr(note, "x"), attr(note, "y")) == ("1.0 <b>", "232", "90")
    assert ">1.0 &lt;b&gt;</text>" in svg_of(out)[1], "the note is escaped as it is written"
    legend = re.findall(r'<li><svg class="swatch-mark".*?</svg> (.*?)</li>', out)
    assert legend == ["&lt;b&gt;m9&lt;/b&gt;xxxxxx…"]  # nine characters of markup and six of name
    assert "&lt;b&gt;m9&lt;/b&gt;" + "x" * 20 + ": 50.0%." in out
    assert out.count("<b>") == 0, "no markup of a name is read"


def test_a_note_is_kept_inside_the_plot_and_under_its_top() -> None:
    """A long note by a point at either end of the plot is moved in, so that none of it is cut
    off by the view's edge or stands over the scale's words; a short one by a point at the
    plot's edge is moved in too; and a note by a point at the very top is written just under
    the top, over its point, rather than beyond it."""
    long = "claude_code 2.0 → 2.1"
    noted = charts.Track(
        "m1",
        (_step(START, 1.0, low=0.9, high=1.0, note=long), _step(START + 2 * DAY, 0.5, note=long)),
    )
    out = _timeline((noted,))
    wide, _ = svg_of(out)
    narrow, _ = svg_of(out, "narrow")

    assert [(attr(one, "x"), attr(one, "y")) for one in tagged(wide, "chart-note")] == [
        ("140.63", "10"),  # its left edge on the plot's: 56 and half of its twenty-one characters
        ("323.37", "90"),
    ]
    assert [(attr(one, "x"), attr(one, "y")) for one in tagged(narrow, "chart-note")] == [
        ("118.12", "10"),
        ("265.88", "90"),
    ]
    short = charts.Track("m1", (_step(START, 0.75, note="1.0"), _step(START + 2 * DAY, 0.75)))
    out = _timeline((short,))
    assert [attr(one, "x") for one in tagged(svg_of(out)[0], "chart-note")] == ["68.09"]
    assert [attr(one, "x") for one in tagged(svg_of(out, "narrow")[0], "chart-note")] == ["51.16"]


def test_timeline_notes_a_small_sample_where_any_point_stands_on_fewer_than_ten_tasks() -> None:
    """Where any point stands on fewer than ten tasks the chart says so under its legend, as the
    other charts do; where every point stands on ten or more, it says nothing."""
    few = (charts.Track("m1", (_step(START, 0.5, n=4), _step(START + DAY, 0.75, n=12))),)

    # the note stands between the legend and the line under the chart, and nothing else does:
    # where no point is a small sample the legend is followed by that line at once
    told = "</ul>\n"
    assert (
        _timeline(few).index(told)
        < _timeline(few).index(f'<p class="flag">{charts.SMALL}</p>\n')
        < _timeline(few).index('<p class="summary">')
    )
    assert _timeline().endswith(
        '</ul>\n<p class="summary">m1: 50.0%, 75.0%, 100.0%. m2: 25.0%, 25.0%, 50.0%.</p>\n'
    ), "nothing stands between the legend and the line"


# --- a colour by its key -------------------------------------------------------------------------


def _series_of(root: ET.Element, klass: str) -> list[str]:
    """The series class of each element of ``klass`` under ``root``, in the order drawn."""
    return [
        one
        for mark in tagged(root, klass)
        for one in attr(mark, "class").split()
        if one.startswith("series-")
    ]


def _falling_on(number: int, count: int) -> list[str]:
    """``count`` keys, in the order of their text, that each fall on colour ``number`` when
    they are alone."""
    found = []
    for n in range(400):
        key = f"model-{number}-{n}"
        if charts.colours([key]) == {key: number}:
            found.append(key)
    assert len(found) >= count, f"keys enough fall on colour {number}"
    return sorted(found)[:count]


def test_a_key_falls_on_one_colour_of_the_palette_and_always_on_that_one() -> None:
    """Where a key falls is a digest of its characters: the same wherever it is named, and
    from one running of the app to the next. These are where four names fall."""
    assert charts.colours(["m1"]) == {"m1": 3}
    assert charts.colours(["m2"]) == {"m2": 2}
    assert charts.colours(["fake"]) == {"fake": 6}
    assert charts.colours(["scripted"]) == {"scripted": 5}


def test_keys_on_one_colour_are_told_apart_and_a_key_alone_on_its_colour_keeps_it() -> None:
    """Keys that fall on one colour — opus, sonnet and claude_code all do — are told apart:
    the first as text is sorted keeps the colour, and each other takes the first colour of the
    palette that no key on the chart falls on. A key that is alone on its colour keeps it,
    whatever other keys are drawn with it."""
    assert charts.colours(["sonnet", "opus"]) == {"opus": 2, "sonnet": 1}
    assert charts.colours(["opus", "sonnet", "claude_code"]) == {
        "claude_code": 2,
        "opus": 1,
        "sonnet": 3,
    }
    assert charts.colours(["sonnet", "opus", "scripted"]) == {
        "opus": 2,
        "scripted": 5,
        "sonnet": 1,
    }
    # a colour another key falls on is not gone to, though it would be the first one free
    (on_one,) = _falling_on(1, 1)
    assert charts.colours(["sonnet", "opus", on_one]) == {on_one: 1, "opus": 2, "sonnet": 3}


@settings(max_examples=300)
@given(
    keys=st.lists(st.text(min_size=1, max_size=12), min_size=1, max_size=10, unique=True),
    seed=st.integers(),
)
def test_colours_are_the_same_in_any_order_and_no_key_is_moved_that_shares_its_colour_with_none(
    keys: list[str], seed: int
) -> None:
    """Laws of a chart's colours, apart from the code. Each key's colour is the same whatever
    the order it is named in; it is one of the eight; where eight keys or fewer are named no
    two share one; and a key that is alone on its colour keeps it whatever other keys are
    named with it. Kills the mutants of ``colours`` that do not sort the keys sharing a
    colour, that move a key which shares its colour with none, and that give one colour to
    two keys while the palette has one free."""
    alone = {key: charts.colours([key])[key] for key in keys}
    jumbled = list(keys)
    random.Random(seed).shuffle(jumbled)

    found = charts.colours(keys)

    assert found == charts.colours(jumbled)
    assert set(found.values()) <= set(range(1, 9))
    if len(keys) <= 8:
        assert len(set(found.values())) == len(keys)
    for key, number in alone.items():
        if list(alone.values()).count(number) == 1:
            assert found[key] == number, key


def test_where_no_colour_of_the_palette_is_free_two_keys_share_one() -> None:
    """With a key on every colour of the palette and two on one of them, the palette has no
    colour to tell the two apart by: the second shares the first's, and every key has one."""
    every = [key for number in range(1, 9) for key in _falling_on(number, 1)]
    (other,) = _falling_on(4, 2)[1:]
    assert other not in every

    found = charts.colours([*every, other])

    assert len(found) == 9
    assert (found[other], found[_falling_on(4, 1)[0]]) == (4, 4)
    assert set(found.values()) == set(range(1, 9))


def test_a_point_with_a_key_takes_its_colour_from_it_whatever_its_place() -> None:
    """A point given a key is drawn in the colour of that key, on both drawings, wherever it
    stands among the points; one given none keeps the colour of its place."""
    keyed = [
        charts.Point("arm-a", 0.0, 0.0, 0.1, 10, key="m2"),
        charts.Point("arm-b", 1.0, 0.9, 1.0, 12, key="m1"),
    ]
    bare = [charts.Point("arm-a", 0.0, 0.0, 0.1, 10), charts.Point("arm-b", 1.0, 0.9, 1.0, 12)]

    for kind in ("wide", "narrow"):
        assert _series_of(svg_of(charts.dot_whisker(keyed, T), kind)[0], "point") == [
            "series-2",
            "series-3",
        ]
        assert _series_of(svg_of(charts.dot_whisker(keyed[::-1], T), kind)[0], "point") == [
            "series-3",
            "series-2",
        ]
        assert _series_of(svg_of(charts.dot_whisker(bare, T), kind)[0], "point") == [
            "series-1",
            "series-2",
        ]
    # its whisker and its caps take its colour, as its mark does
    wide, _ = svg_of(charts.dot_whisker(keyed, T))
    assert _series_of(wide, "whisker") == ["series-2", "series-3"]
    assert _series_of(wide, "cap") == ["series-2"] * 2 + ["series-3"] * 2


def test_a_scatter_s_spot_with_a_key_takes_its_colour_from_it_whatever_its_place() -> None:
    keyed = [
        charts.Spot("arm-a", 0.2, 1.0, 0.4, 1.0, key="m2"),
        charts.Spot("arm-b", 0.6, 0.5, 0.1, 0.9, key="m1"),
    ]

    for kind in ("wide", "narrow"):
        assert _series_of(svg_of(_scatter(keyed), kind)[0], "point") == [
            "series-2",
            "series-3",
        ]
        assert _series_of(svg_of(_scatter(keyed[::-1]), kind)[0], "point") == [
            "series-3",
            "series-2",
        ]
    assert _series_of(svg_of(_scatter(SPOTS))[0], "point") == ["series-1", "series-2"]


def test_a_timeline_s_series_with_a_key_takes_its_shape_and_its_colour_from_it() -> None:
    """A series given a key takes its shape and its colour from it — the shape that goes with
    that colour — wherever it stands among the series: in its marks, its lines, its interval
    and the legend. One given no key keeps those of its place."""
    keyed = (
        charts.Track("m1", (_step(START, 0.5), _step(START + DAY, 0.75)), key="m1"),
        charts.Track("m2", (_step(START, 0.25), _step(START + DAY, 0.5)), key="m2"),
    )
    colour = {"m1": "series-3", "m2": "series-2"}
    mark = {"m1": "mark mark-triangle series-3", "m2": "mark mark-square series-2"}

    for tracks in (keyed, keyed[::-1]):
        wide, _ = svg_of(_timeline(tracks))
        keys = [one.name for one in tracks]  # each series is keyed by its name
        # each series has two points: a mark and an interval for each, a cap at each end, and
        # one line between them
        assert [attr(one, "class") for one in tagged(wide, "mark")] == [
            mark[key] for key in keys for _ in (0, 1)
        ]
        assert _series_of(wide, "trend") == [colour[key] for key in keys]
        assert _series_of(wide, "whisker") == [colour[key] for key in keys for _ in (0, 1)]
        assert _series_of(wide, "cap") == [colour[key] for key in keys for _ in range(4)]
    found = re.findall(
        r'<li><svg class="swatch-mark"[^>]*>(<[^>]+>).*?</svg> (.*?)</li>', _timeline(keyed)
    )
    assert found == [
        ('<polygon class="mark mark-triangle series-3" points="0,-5 4.8,3.5 -4.8,3.5"/>', "m1"),
        ('<rect class="mark mark-square series-2" x="-4" y="-4" width="8" height="8"/>', "m2"),
    ]


def test_the_last_colours_of_the_palette_are_gone_to_as_any_other() -> None:
    """A key moved off its colour takes the first colour of the palette no key falls on, the
    eighth as any other: with a key on each of the first six colours and two more on one of
    them, the two moved take the seventh and the eighth."""
    six = [_falling_on(number, 1)[0] for number in range(1, 7)]
    moved = _falling_on(4, 3)[1:]
    kept = _falling_on(4, 1)[0]

    assert charts.colours([*moved, *six]) == {
        **dict(zip(six, range(1, 7), strict=True)),
        moved[0]: 7,
        moved[1]: 8,
    }
    assert kept == six[3]
