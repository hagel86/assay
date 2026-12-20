"""An arm that is unreliable on the trends page: left out of the timeline unless the page is
asked for it, and kept in the table, greyed.

An arm is unreliable when the share of its finished trials that were excluded — infra and
grader errors — is over the reliability limit. Such a point is to be left out of the timeline,
with no line running on through where it stood; ``?unreliable=1`` asks for it to be drawn
hollow, as every point of the kind was drawn before; and its row stays in the table under the
chart, greyed and saying it is not drawn.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from test_catalog_store import FakeClock
from test_edit_statement import TASK_ID
from test_web_app import Site, _declarations, _value, shown
from test_web_charts import _at, attr, svg_of, tagged
from test_web_eval_pages import ARM_A, ARM_B, _after, _text, digest, make_run, make_trial, site
from test_web_eval_trends import (
    AT_HAND,
    EXCLUDED,
    FAILED,
    FIRST,
    HARNESS,
    LONE,
    OTHER_HARNESS,
    OTHER_TASK,
    PASSED,
    TIDES,
    TREND,
    _rows,
    _shown,
    _tide,
    opened,
    tides,
)

from assay.eval.metrics import BY_MODEL
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site, tides)

ASKED = "unreliable"  # the query's name; 1 asks for the unreliable points to be drawn
UNSOUND = "ebb-4"  # a fourth run of the tides, its arm-a unreliable
CROWD = "crowd"  # a run of a cohort of its own, with a series of the page's for each of its arms
SPLIT = "split"  # a run of one cohort, its two arms on two harnesses
NOT_DRAWN = "not-drawn"  # the class of a table row whose point the timeline leaves out
GREYED = (
    f".trends tr.{NOT_DRAWN} > td",
    f".trends tr.{NOT_DRAWN} > th",
    f".trends tr.{NOT_DRAWN} a",
)
SOUND = (PASSED, FAILED)  # an arm that passes one of its two tasks: half, and reliable
WHOLE = (PASSED, PASSED)  # one that passes both
SHAKY = (EXCLUDED, PASSED)  # one whose other trial was an infra error: unreliable, at all
NONE_VALID = (EXCLUDED, FAILED)  # the same at none


def _unsound_run(tmp_path: Path) -> None:
    """A fourth run of the tides, a day after the third: arm-a is unreliable and arm-b passes
    one of two. Arm-a's harness is the version the third run's was, so nothing but its being
    unreliable keeps its point from the line of its series."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(store, catalog, configs, UNSOUND, SHAKY, SOUND, version="2.0")


def _lone(
    tmp_path: Path, *runs: tuple[str, tuple[Outcome, Outcome], tuple[Outcome, Outcome]]
) -> None:
    """A cohort of its own — the LONE task set and prompt — of two arms over two tasks: a
    finished run for each of the ``runs``, each its id and how the trials of its two arms ended,
    a day apart, under the site's own config."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        for run_id, first, second in runs:
            make_run(
                store,
                catalog,
                configs[AT_HAND],
                run_id,
                (ARM_A, ARM_B),
                status="finished",
                task_set=LONE,
                prompt=LONE,
            )
            for arm, outcomes in ((ARM_A, first), (ARM_B, second)):
                for task, outcome in zip((TASK_ID, OTHER_TASK), outcomes, strict=True):
                    make_trial(store, run_id, arm, task, outcome)
            clock.advance(timedelta(days=1))


def _crowd(tmp_path: Path, *ended: tuple[Outcome, Outcome]) -> None:
    """A cohort of its own — the LONE task set and prompt — of one finished run, ``CROWD``, with
    an arm for each of ``ended`` — the first on model m1, and so a series of the page's for
    each — over two tasks, its trials ended as its outcomes say; every arm of the harness the
    page fixes."""
    with opened(tmp_path, FakeClock(FIRST)) as (store, catalog, configs):
        arms = tuple(f"arm-{number}" for number in range(1, len(ended) + 1))
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            CROWD,
            arms,
            status="finished",
            task_set=LONE,
            prompt=LONE,
        )
        for arm, outcomes in zip(arms, ended, strict=True):
            for task, outcome in zip((TASK_ID, OTHER_TASK), outcomes, strict=True):
                make_trial(store, CROWD, arm, task, outcome)


def _split(tmp_path: Path) -> None:
    """A cohort of its own — the LONE task set and prompt — of one finished run, ``SPLIT``, of
    two arms on two harnesses: arm-a unreliable, on the harness the page fixes by default, and
    arm-b sound, on another."""
    with opened(tmp_path, FakeClock(FIRST)) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            SPLIT,
            (ARM_A, ARM_B),
            status="finished",
            task_set=LONE,
            prompt=LONE,
        )
        for arm, outcomes in ((ARM_A, SHAKY), (ARM_B, SOUND)):
            for task, outcome in zip((TASK_ID, OTHER_TASK), outcomes, strict=True):
                make_trial(store, SPLIT, arm, task, outcome)
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_arms SET harness = ? WHERE run_id = ? AND arm_id = ?",
                (OTHER_HARNESS, SPLIT, ARM_B),
            )


def _page(site: Site, query: dict[str, str], cohort: str = TREND) -> str:
    """The trends page of the ``cohort`` read by model with the harness fixed, with ``query``
    behind it; its text."""
    asked: dict[str, str] = {"cohort": f"{cohort}:{cohort}", "facet": BY_MODEL, "fixed": HARNESS}
    return site.get(f"{TIDES}?{urlencode({**asked, **query})}").text


_LEGEND = re.compile(r'<li><svg class="swatch-mark"[^>]*>(<[^>]+>).*?</svg> (.*?)</li>')


def _keyed(page: str) -> dict[str, str]:
    """Each series a timeline's legend names, by its name, with the tag of the mark it is
    named by: its shape and the class that gives it its colour. The legend's entry on the
    hollow mark is not a series."""
    return {name: tag for tag, name in _LEGEND.findall(page) if name != "incomplete or unreliable"}


def _lines(wide: Any) -> list[tuple[str, str, str, str]]:
    """Where each line of a timeline runs, from its point to the one before it."""
    return [
        (attr(one, "x1"), attr(one, "y1"), attr(one, "x2"), attr(one, "y2"))
        for one in tagged(wide, "trend")
    ]


def _lines_of_each_series(wide: Any) -> list[list[tuple[str, str, str, str]]]:
    """Where the lines of each series run, the series in the order the timeline draws them."""
    found: list[tuple[str, list[tuple[str, str, str, str]]]] = []
    for one in tagged(wide, "trend"):
        klass = attr(one, "class")
        if not found or found[-1][0] != klass:
            found.append((klass, []))
        found[-1][1].append((attr(one, "x1"), attr(one, "y1"), attr(one, "x2"), attr(one, "y2")))
    return [lines for _, lines in found]


def _hollow(wide: Any) -> list[tuple[str, str]]:
    """Where each hollow mark of a timeline stands."""
    return [
        _at(one) for one in tagged(wide, "mark") if "point-hollow" in attr(one, "class").split()
    ]


def _row(page: str, point: str) -> tuple[str, list[str]]:
    """The trends table's row of the ``point`` — a run and its arm, "run: arm": the tag its row
    opens with, and the text of each of its cells."""
    table = _after(page, "</thead>").partition("</table>")[0]
    rows = [
        (tag, [_text(cell) for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", body, re.S)])
        for tag, body in re.findall(r"(<tr[^>]*>)(.*?)</tr>", table, re.S)
    ]
    (found,) = [one for one in rows if len(one[1]) > 1 and one[1][4] == point]
    return found


def _note(page: str) -> str:
    """What a trends page holds between its Timeline heading and the chart's title."""
    return (
        _after(page, "<h2>Timeline</h2>\n").partition("<h3>")[0].removeprefix("<h2>Timeline</h2>\n")
    )


# --- the timeline -------------------------------------------------------------------------------


def test_an_unreliable_point_is_not_drawn_and_no_line_runs_through_where_it_stood(
    tides: Site, tmp_path: Path
) -> None:
    """Of four runs of the series the fourth's arm is unreliable: its point is not drawn, the
    line of its series stops at the third, and the other series is drawn through all four as it
    would be without it."""
    _unsound_run(tmp_path)

    wide, _ = svg_of(_shown(tides))

    # m1 is arm-a — all, half and none over the first three runs, and nothing where the fourth's
    # one valid task passed — and m2 is arm-b: half, none, all, half
    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("173.333", "103"),
        ("290.667", "192"),
        ("56", "103"),
        ("173.333", "192"),
        ("290.667", "14"),
        ("408", "103"),
    ]
    # m1's line stops at the third run, a version cut keeping it from the second: it would run
    # on to the fourth's point, were that drawn
    assert _lines(wide) == [
        ("56", "14", "173.333", "103"),
        ("56", "103", "173.333", "192"),
        ("173.333", "192", "290.667", "14"),
        ("290.667", "14", "408", "103"),
    ]


def test_no_line_joins_the_points_on_either_side_of_an_unreliable_one_left_out(
    site: Site, tmp_path: Path
) -> None:
    """Three runs of a series, the middle one's arm unreliable: the first and the third are
    drawn, and no line joins them across the second. Asked for, the middle point is drawn and
    the line runs through it."""
    _lone(tmp_path, ("sound-1", WHOLE, SOUND), ("unsound", SHAKY, SOUND), ("sound-2", WHOLE, SOUND))

    left_out, _ = svg_of(_page(site, {}, cohort=LONE))
    drawn, _ = svg_of(_page(site, {ASKED: "1"}, cohort=LONE))

    assert [_at(one) for one in tagged(left_out, "mark")] == [
        ("56", "14"),
        ("408", "14"),
        ("56", "103"),
        ("232", "103"),
        ("408", "103"),
    ]
    assert _lines(left_out) == [("56", "103", "232", "103"), ("232", "103", "408", "103")]
    assert _hollow(drawn) == [("232", "14")]
    assert _lines(drawn)[:2] == [("56", "14", "232", "14"), ("232", "14", "408", "14")]


def test_only_the_first_point_after_one_left_out_is_joined_to_nothing(
    site: Site, tmp_path: Path
) -> None:
    """Four runs of a series, the second's arm unreliable: the third is joined to nothing, and
    the fourth to the third — one point left out cuts the line once."""
    _lone(
        tmp_path,
        ("sound-1", WHOLE, SOUND),
        ("unsound", SHAKY, SOUND),
        ("sound-2", WHOLE, SOUND),
        ("sound-3", WHOLE, SOUND),
    )

    wide, _ = svg_of(_page(site, {}, cohort=LONE))

    m1, m2 = _lines_of_each_series(wide)
    assert m1 == [("290.667", "14", "408", "14")]
    assert m2 == [
        ("56", "103", "173.333", "103"),
        ("173.333", "103", "290.667", "103"),
        ("290.667", "103", "408", "103"),
    ]


def test_a_run_that_finished_no_trial_does_not_join_the_points_beside_one_left_out(
    site: Site, tmp_path: Path
) -> None:
    """A sound run, one whose arm is unreliable and is left out, one that finished no trial and
    so has no point, and a sound run: the last is joined to nothing. A run with no point of its
    own hides no cut, and does not heal one either."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        for run_id, outcomes in (
            ("sound-1", WHOLE),
            ("unsound", SHAKY),
            ("bare", None),
            ("sound-2", WHOLE),
        ):
            make_run(
                store,
                catalog,
                configs[AT_HAND],
                run_id,
                (ARM_A, ARM_B),
                status="finished",
                task_set=LONE,
                prompt=LONE,
            )
            if outcomes is None:  # a trial planned for each arm, none finished
                store.plan_trials(run_id, [(ARM_A, TASK_ID, 0), (ARM_B, TASK_ID, 0)])
            else:
                for arm, ended in ((ARM_A, outcomes), (ARM_B, SOUND)):
                    for task, outcome in zip((TASK_ID, OTHER_TASK), ended, strict=True):
                        make_trial(store, run_id, arm, task, outcome)
            clock.advance(timedelta(days=1))

    wide, _ = svg_of(_page(site, {}, cohort=LONE))

    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("408", "14"),
        ("56", "103"),
        ("173.333", "103"),  # the unreliable run's other arm, sound
        ("408", "103"),
    ]
    # one series draws lines and the other none: its two points are kept apart by the one left
    (drawn,) = _lines_of_each_series(wide)
    assert drawn == [
        ("56", "103", "173.333", "103"),
        ("173.333", "103", "408", "103"),
    ], "a run with no point joins its neighbours as before"


def test_an_unreliable_point_is_drawn_hollow_when_the_page_is_asked_for_it(
    tides: Site, tmp_path: Path
) -> None:
    """With ``unreliable=1`` the point is drawn hollow where it would stand, and the line of its
    series runs to it; the sound points are filled as before."""
    _unsound_run(tmp_path)

    wide, _ = svg_of(_page(tides, {ASKED: "1"}))

    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("173.333", "103"),
        ("290.667", "192"),
        ("408", "14"),
        ("56", "103"),
        ("173.333", "192"),
        ("290.667", "14"),
        ("408", "103"),
    ]
    assert _hollow(wide) == [("408", "14")]
    assert _lines(wide) == [
        ("56", "14", "173.333", "103"),
        ("290.667", "192", "408", "14"),
        ("56", "103", "173.333", "192"),
        ("173.333", "192", "290.667", "14"),
        ("290.667", "14", "408", "103"),
    ]


def test_where_every_point_is_unreliable_no_chart_stands_and_the_page_says_why(
    site: Site, tmp_path: Path
) -> None:
    """A cohort whose every point is unreliable: no chart stands and the page says that none is
    drawn; asked for, each point is drawn hollow."""
    _lone(
        tmp_path,
        ("unsound-1", SHAKY, NONE_VALID),
        ("unsound-2", SHAKY, NONE_VALID),
    )

    left_out = _page(site, {}, cohort=LONE)
    wide, _ = svg_of(_page(site, {ASKED: "1"}, cohort=LONE))

    assert "<svg" not in left_out
    assert (
        '<p class="summary">No point is drawn: every point the table holds is unreliable.</p>'
        in left_out
    )
    assert _hollow(wide) == [("56", "14"), ("408", "14"), ("56", "192"), ("408", "192")]
    assert len(tagged(wide, "mark")) == 4


def test_a_series_keeps_its_shape_and_colour_where_a_series_before_it_is_left_out(
    site: Site, tmp_path: Path
) -> None:
    """Four series, the second of one unreliable point. Left out, it is in no legend, and the
    third and the fourth are named by the shape and the colour that are their own: those they
    are named by asked for, with the second among them and in its own."""
    _crowd(tmp_path, SOUND, SHAKY, SOUND, SOUND)

    left_out = _keyed(_page(site, {}, cohort=LONE))
    asked = _keyed(_page(site, {ASKED: "1"}, cohort=LONE))

    assert sorted(left_out) == ["m1", "m3", "m4"], "the second is left out of the timeline"
    assert sorted(asked) == ["m1", "m2", "m3", "m4"]
    assert {name: asked[name] for name in left_out} == left_out
    assert len(set(asked.values())) == 4, "each series in a shape and a colour of its own"


def test_a_point_whose_run_is_not_finished_is_drawn_whatever_the_page_is_asked_for(
    tides: Site, tmp_path: Path
) -> None:
    """A point whose run is not finished is incomplete, and is not unreliable of that alone: the
    trials its arm finished here leave it reliable, and it is drawn hollow and joined as before,
    with the unreliable points asked for or without, and nothing is said of unreliable points
    where the cohort has none. Where the trials a run finished make its arm unreliable, its
    point is left out as any unreliable point is, its run finished or not."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(store, catalog, configs, "cut-short", SOUND, SOUND, version="2.0", status="running")

    for page in (_shown(tides), _page(tides, {ASKED: "1"})):
        wide, _ = svg_of(page)

        assert _hollow(wide) == [("408", "103"), ("408", "103")], "the unfinished run's two arms"
        joined = (("290.667", "192"), ("290.667", "14"))
        for lines, before in zip(_lines_of_each_series(wide), joined, strict=True):
            assert lines[-1] == (*before, "408", "103"), "the line runs to the unfinished run"
        assert "unreliable point" not in page


# --- the table ----------------------------------------------------------------------------------


def test_the_row_of_an_unreliable_point_stays_in_the_table_greyed_and_saying_so(
    tides: Site, tmp_path: Path
) -> None:
    """The point keeps its row: greyed, its marks saying it is unreliable and not drawn. Asked
    for, it is drawn and its row is as any other's."""
    _unsound_run(tmp_path)

    tag, cells = _row(_shown(tides), f"{UNSOUND}: {ARM_A}")

    assert tag == f'<tr class="{NOT_DRAWN}">'
    assert cells[4:7] == [f"{UNSOUND}: {ARM_A}", "1", "100.0%"]
    assert cells[-1] == "unreliable; drift alert; not drawn"
    assert _row(_shown(tides), f"{UNSOUND}: {ARM_B}")[0] == "<tr>", "a sound arm of the same run"
    assert _row(_shown(tides), "ebb-3: arm-a")[0] == "<tr>"
    tag, cells = _row(_page(tides, {ASKED: "1"}), f"{UNSOUND}: {ARM_A}")
    assert (tag, cells[-1]) == ("<tr>", "unreliable; drift alert")


def test_the_style_sheet_greys_the_row_of_a_point_that_is_not_drawn(tides: Site) -> None:
    """A row the timeline leaves out takes the muted colour in the style sheet: its cells and
    the link in it."""
    css = tides.get("/static/app.css").text

    for selector in GREYED:
        assert _value(_declarations(css, selector), "color") == "var(--muted)", selector


def test_a_series_heading_counts_every_point_of_the_series_drawn_or_not(
    tides: Site, tmp_path: Path
) -> None:
    """A series' heading in the table counts the points the series holds: four where one of its
    four is left out of the timeline, over the four rows under it."""
    _unsound_run(tmp_path)

    rows = _rows(_shown(tides))

    assert [one for one in rows if len(one) == 1] == [["m1 (4)"], ["m2 (4)"]]
    assert len([one for one in rows if len(one) > 1]) == 8, "four rows in each series"


# --- what the page says of it -------------------------------------------------------------------


def test_the_page_says_how_many_unreliable_points_are_not_drawn_and_how_to_ask_for_them(
    tides: Site, tmp_path: Path
) -> None:
    """Where points are left out, one note stands under the timeline's heading, before the
    chart's title: how many, and a link to the page that draws them, keeping the cohort, the
    facet and the fixed value."""
    _unsound_run(tmp_path)
    asked = {"cohort": f"{TREND}:{TREND}", "facet": BY_MODEL, "fixed": HARNESS, ASKED: "1"}

    page = _shown(tides)

    assert _note(page) == (
        '<p class="note">1 unreliable point is not drawn. '
        f'<a href="{shown(f"{TIDES}?{urlencode(asked)}")}">Draw unreliable points</a>.</p>\n'
    )
    assert tides.get(f"{TIDES}?{urlencode(asked)}").status == 200


def test_two_points_left_out_are_counted_as_two_and_a_cohort_with_none_is_said_nothing_of(
    site: Site, tides: Site, tmp_path: Path
) -> None:
    """Two unreliable points are two; a cohort with none has no note, with its points asked for
    or without."""
    _lone(
        tmp_path, ("unsound-1", SHAKY, SOUND), ("unsound-2", SHAKY, SOUND), ("sound", WHOLE, SOUND)
    )

    assert "2 unreliable points are not drawn." in _page(site, {}, cohort=LONE)
    assert "2 unreliable points are drawn hollow." in _page(site, {ASKED: "1"}, cohort=LONE)
    for page in (_shown(tides), _page(tides, {ASKED: "1"})):
        assert _note(page) == "" and "unreliable point" not in page


def test_asked_for_the_points_the_note_says_so_and_how_to_leave_them_out(
    tides: Site, tmp_path: Path
) -> None:
    """With the points drawn the note says how many are drawn hollow, and links to the page
    that leaves them out."""
    _unsound_run(tmp_path)
    plain = {"cohort": f"{TREND}:{TREND}", "facet": BY_MODEL, "fixed": HARNESS}

    page = _page(tides, {ASKED: "1"})

    assert _note(page) == (
        '<p class="note">1 unreliable point is drawn hollow. '
        f'<a href="{shown(f"{TIDES}?{urlencode(plain)}")}">Leave unreliable points out</a>.</p>\n'
    )


def _lone_read(fixed: str = HARNESS) -> dict[str, str]:
    """The query that reads the LONE cohort by model, with ``fixed`` held."""
    return {"cohort": f"{LONE}:{LONE}", "facet": BY_MODEL, "fixed": fixed}


def test_eight_series_with_an_unreliable_point_asked_for_are_drawn_and_said_to_be(
    site: Site, tmp_path: Path
) -> None:
    """Eight series, the eighth's point unreliable. Asked for, the chart stands with its eight
    series and the point hollow among them, and the note says so: it is nine series, not eight,
    that are too many to draw."""
    _crowd(tmp_path, *([SOUND] * 7 + [SHAKY]))

    page = _page(site, {ASKED: "1"}, cohort=LONE)
    wide, _ = svg_of(page)

    assert len(tagged(wide, "mark")) == 8
    assert len(_hollow(wide)) == 1
    assert "1 unreliable point is drawn hollow." in page
    assert "are too many to draw" not in page


def test_where_nine_series_are_too_many_for_a_chart_the_point_asked_for_is_said_to_be_kept(
    site: Site, tmp_path: Path
) -> None:
    """Nine series, the ninth of one unreliable point. Left out, the other eight are drawn and
    the note says the point is not drawn. Asked for, nine would be drawn and nine are too many:
    no chart stands, and the note says the point is not left out — not that it is drawn hollow
    — with its row as any other's."""
    _crowd(tmp_path, *([SOUND] * 8 + [SHAKY]))

    left_out = _page(site, {}, cohort=LONE)
    asked = _page(site, {ASKED: "1"}, cohort=LONE)

    assert len(tagged(svg_of(left_out)[0], "mark")) == 8
    assert "1 unreliable point is not drawn." in left_out
    assert "<svg" not in asked
    assert "9 series are too many to draw; the table holds every point." in asked
    assert _note(asked) == (
        '<p class="note">1 unreliable point is not left out. '
        f'<a href="{shown(f"{TIDES}?{urlencode(_lone_read())}")}">Leave unreliable points out'
        "</a>.</p>\n"
    )
    assert _row(asked, f"{CROWD}: arm-9")[0] == "<tr>"


def test_the_note_on_too_many_series_counts_the_series_the_table_holds(
    site: Site, tmp_path: Path
) -> None:
    """Ten series, the tenth of one unreliable point. Left out, nine could be drawn, and nine are
    too many: the note counts the ten series the table holds, as its ten headings do — ordered
    as the page orders them; asked for, the same ten."""
    _crowd(tmp_path, *([SOUND] * 9 + [SHAKY]))
    headings = [f"m{number} (1)" for number in range(1, 11)]

    for page in (_page(site, {}, cohort=LONE), _page(site, {ASKED: "1"}, cohort=LONE)):
        assert "<svg" not in page
        assert "10 series are too many to draw; the table holds every point." in page
        assert sorted(one[0] for one in _rows(page) if len(one) == 1) == sorted(headings)


def test_where_no_point_is_drawn_the_page_says_it_of_the_series_read_not_of_the_cohort(
    site: Site, tmp_path: Path
) -> None:
    """One run of two arms on two harnesses: arm-a unreliable, arm-b sound. Read by model with
    arm-a's harness fixed, no point is drawn and the page says so of the points the table holds;
    the cohort has a sound point all the same, drawn with arm-b's harness fixed."""
    _split(tmp_path)

    sound = site.get(f"{TIDES}?{urlencode(_lone_read(OTHER_HARNESS))}").text
    none = site.get(f"{TIDES}?{urlencode(_lone_read())}").text

    assert len(tagged(svg_of(sound)[0], "mark")) == 1
    assert "No point is drawn" not in sound
    assert "<svg" not in none
    assert (
        '<p class="summary">No point is drawn: every point the table holds is unreliable.</p>'
        in none
    )


def test_reading_either_page_writes_nothing(tides: Site, tmp_path: Path) -> None:
    """Reading the trends page — the unreliable points left out and asked for — leaves every
    byte of the catalog as it was."""
    _unsound_run(tmp_path)
    before = digest(tmp_path)

    left_out = tides.get(f"{TIDES}?cohort={TREND}:{TREND}")
    drawn = tides.get(f"{TIDES}?cohort={TREND}:{TREND}&{ASKED}=1")

    assert left_out.status == drawn.status == 200
    assert _at(tagged(svg_of(left_out.text)[0], "mark")[3]) == ("56", "103"), (
        "the fourth of m1 is left out"
    )
    assert _at(tagged(svg_of(drawn.text)[0], "mark")[3]) == ("408", "14"), "and asked for, drawn"
    assert digest(tmp_path) == before
