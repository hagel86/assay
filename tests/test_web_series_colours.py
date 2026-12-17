"""A series' colour follows the series, not its place on the page.

On the compare page, on a run's page and on the trends page a model has one colour — or,
where the arms charted are all of one model, a harness has — whatever order the arms are
chosen in and whatever other series are drawn with it: so long as it is alone on the colour it
falls on, the same on each page. Where two keys fall on one colour the first as text is sorted
keeps it and the other takes the first colour no key on that chart falls on, which is that
chart's colour and may be another's elsewhere.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import timedelta
from pathlib import Path

from test_catalog_store import FakeClock
from test_web_app import Site
from test_web_charts import attr, tagged, text_of
from test_web_eval_compare_page import PRICED, PRICED_ARMS, THIRD, priced
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    DAY,
    HASH,
    RUN,
    _after,
    _compare_path,
    paired,
    site,
)
from test_web_eval_run_pages import svgs
from test_web_eval_trends import FIRST, HARNESS, OTHER_HARNESS, _shown, _wave, opened, waves

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalArm, EvalStore

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired, priced, site, waves)

TIDES = "/eval/trends"
LONE = "sha256:" + "0123456789abcdef" * 4  # the task set and the prompt of a cohort of its own
TWINS = "twins"  # a run of two arms, on models that fall on one colour of the palette
OPUS, SONNET = "opus", "sonnet"  # the two models: each falls on colour 2
GPT = "gpt"  # an arm with no trial, on a model that falls on colour 1


def _series(mark: ET.Element) -> str:
    """The class of the series a mark is drawn in."""
    return next(one for one in attr(mark, "class").split() if one.startswith("series-"))


def _points(wide: ET.Element) -> list[ET.Element]:
    """The points of a wide drawing — filled or hollow — in the order drawn."""
    return [
        one
        for one in wide.iter()
        if {"point", "point-hollow"} & set((one.get("class") or "").split())
    ]


def _drawn(page: str, after: str) -> dict[str, str]:
    """Of each arm the first chart after ``after`` draws a point for: its name and the class
    of its series, as the wide drawing draws them."""
    wide, _ = svgs(_after(page, after))[0]
    assert "chart-wide" in attr(wide, "class").split()
    names = [text_of(one) for one in tagged(wide, "chart-label")]
    marks = _points(wide)
    assert len(marks) == len(names) > 0
    return dict(zip(names, map(_series, marks), strict=True))


def _legend(page: str) -> dict[str, str]:
    """A timeline's legend: each series' name and the class of the series its mark is drawn
    in."""
    return {
        name: re.findall(r"series-\d+", mark)[0]
        for mark, name in re.findall(
            r'<li><svg class="swatch-mark"[^>]*>(<[^>]+>).*?</svg> (.*?)</li>', page
        )
    }


def _twins(tmp_path: Path) -> None:
    """A finished run of the cohort ``LONE``, of two arms both on the harness ``HARNESS``: one
    on model ``OPUS``, the other on ``SONNET``, each with its one task passed."""
    clock = FakeClock(FIRST + timedelta(days=9))
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(
            clock,
            store,
            catalog,
            configs,
            TWINS,
            {ARM_A: {"model": OPUS}, ARM_B: {"model": SONNET}},
            task_set=LONE,
            prompt=LONE,
        )


# --- the same colour on each page ----------------------------------------------------------------


def test_a_model_keeps_one_colour_on_compare_whatever_order_the_arms_are_chosen_in(
    waves: Site,
) -> None:
    """A point's colour is its model's. Chosen first or second, beside one other arm or two,
    an arm of model m1 is drawn in the colour of m1 and an arm of m2 in that of m2; two arms
    of one model are drawn in one colour."""
    pair = [f"wave-1:{ARM_A}", f"wave-1:{ARM_B}"]
    three = [f"wave-2:{ARM_A}", f"wave-2:{ARM_B}", f"wave-2:{THIRD}"]
    drawn = [
        _drawn(waves.get(_compare_path(*chosen)).text, "<h2>Pass rate</h2>")
        for chosen in (pair, pair[::-1], three, three[::-1])
    ]

    assert drawn[0] == drawn[1] == {ARM_A: "series-3", ARM_B: "series-2"}
    assert drawn[2] == drawn[3] == {ARM_A: "series-3", ARM_B: "series-2", THIRD: "series-3"}


def test_a_model_has_the_same_colour_on_compare_and_on_trends(waves: Site) -> None:
    """The colour a model's point takes on the compare page is the colour of its series on the
    trends page read by model; the series' mark is the shape that goes with that colour."""
    compared = _drawn(
        waves.get(_compare_path(f"wave-2:{ARM_A}", f"wave-2:{ARM_B}")).text, "<h2>Pass rate</h2>"
    )
    trends = _shown(waves)

    assert compared == {ARM_A: "series-3", ARM_B: "series-2"}
    assert _legend(trends) == {"m1": compared[ARM_A], "m2": compared[ARM_B]}
    wide, _ = svgs(trends)[0]
    assert sorted(attr(one, "class") for one in tagged(wide, "mark")) == (
        ["mark mark-square series-2"] * 3 + ["mark mark-triangle series-3"] * 3
    )


def test_arms_of_one_model_are_coloured_by_their_harness_as_trends_does_by_harness(
    waves: Site,
) -> None:
    """Where every arm charted is of one model, a point's colour is its harness's: the colour
    the trends page gives that harness's series when it is read by harness, whatever the
    order of the arms."""
    drawn = [
        _drawn(waves.get(_compare_path(*chosen)).text, "<h2>Pass rate</h2>")
        for chosen in (
            [f"wave-2:{ARM_A}", f"wave-2:{THIRD}"],
            [f"wave-2:{THIRD}", f"wave-2:{ARM_A}"],
        )
    ]

    assert drawn[0] == drawn[1] == {ARM_A: "series-6", THIRD: "series-5"}
    assert _legend(_shown(waves, "harness", "m1")) == {
        HARNESS: "series-6",
        OTHER_HARNESS: "series-5",
    }


def test_a_run_s_page_and_the_compare_page_draw_an_arm_alike(site: Site) -> None:
    """An arm's point on its run's page takes the colour it takes where that arm is compared
    with another, whichever is chosen first: the two charts keep the same company, and m1 and
    m2 are each alone on its colour."""
    own = _drawn(site.get(f"/eval/run/{RUN}").text, "<h2>Pass rate</h2>")
    compared = [
        _drawn(site.get(_compare_path(*chosen)).text, "<h2>Pass rate</h2>")
        for chosen in ([f"{RUN}:{ARM_A}", f"{RUN}:{ARM_B}"], [f"{RUN}:{ARM_B}", f"{RUN}:{ARM_A}"])
    ]

    assert own == {ARM_A: "series-3", ARM_B: "series-2"}
    assert compared == [own, own]
    # a run of one arm: the models are all one, so its point takes its harness's colour
    assert _drawn(site.get(f"/eval/run/{DAY}").text, "<h2>Pass rate</h2>") == {ARM_A: "series-6"}


def test_the_scatter_draws_each_arm_in_the_colour_of_the_chart_above_it(priced: Site) -> None:
    """On a compare page the pass rate chart and the scatter of cost against pass rate are two
    charts of the same arms: an arm is the same colour in both."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text
    rates = _drawn(page, "<h2>Pass rate</h2>")

    assert rates == {ARM_A: "series-3", ARM_B: "series-2", THIRD: "series-6"}
    assert _drawn(page, "<h2>Cost against pass rate</h2>") == {
        ARM_A: rates[ARM_A],
        ARM_B: rates[ARM_B],
    }


def test_two_models_on_one_colour_of_the_palette_are_told_apart_on_every_page(
    waves: Site, tmp_path: Path
) -> None:
    """Two models that fall on one colour of the palette get a colour each: the first as text
    is sorted keeps it and the other takes the first colour no key on the chart falls on. The
    three charts of their cohort keep the same company, so they say the same of the two."""
    _twins(tmp_path)
    own = _drawn(waves.get(f"/eval/run/{TWINS}").text, "<h2>Pass rate</h2>")
    compared = _drawn(
        waves.get(_compare_path(f"{TWINS}:{ARM_B}", f"{TWINS}:{ARM_A}")).text,
        "<h2>Pass rate</h2>",
    )
    trends = waves.get(f"{TIDES}?cohort={LONE}:{LONE}").text

    assert own == compared == {ARM_A: "series-2", ARM_B: "series-1"}
    assert _legend(trends) == {OPUS: "series-2", SONNET: "series-1"}


def test_the_scatter_draws_each_arm_in_the_colour_the_chart_above_gives_it_where_two_keys_share_one(
    priced: Site, tmp_path: Path
) -> None:
    """Two of the arms charted fall on one colour of the palette — opus and sonnet — and the
    third on another, and has no cost to be scattered by. The arm the chart above moves off
    the colour it falls on is that same colour in the scatter, though the scatter draws no
    mark for the third."""
    with FileCatalog(tmp_path / CATALOG) as catalog, catalog.transaction() as conn:
        for arm, model in ((ARM_A, "opus"), (ARM_B, "sonnet"), (THIRD, "gpt-5")):
            conn.execute(
                "UPDATE eval_arms SET model = ? WHERE run_id = ? AND arm_id = ?",
                (model, PRICED, arm),
            )
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    # opus is first as text is sorted and keeps the colour; sonnet is moved to the first free
    assert _drawn(page, "<h2>Pass rate</h2>") == {
        ARM_A: "series-2",
        ARM_B: "series-3",
        THIRD: "series-1",
    }
    assert _drawn(page, "<h2>Cost against pass rate</h2>") == {ARM_A: "series-2", ARM_B: "series-3"}


def test_an_arm_charted_that_draws_no_point_still_tells_the_others_apart(
    priced: Site, tmp_path: Path
) -> None:
    """An arm charted with no trial has no point and no spot, and its key is named with the
    charts all the same: opus and sonnet are told apart from it as from arm-c, and each is one
    colour in the chart and in the scatter."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        with catalog.transaction() as conn:
            for arm, model in ((ARM_A, "opus"), (ARM_B, "sonnet")):
                conn.execute(
                    "UPDATE eval_arms SET model = ? WHERE run_id = ? AND arm_id = ?",
                    (model, PRICED, arm),
                )
        EvalStore(catalog).add_arm(
            EvalArm(PRICED, GPT, HASH, "fake", "1.0", None, None, "gpt-5", "{}")
        )
    page = priced.get(_compare_path(*PRICED_ARMS, f"{PRICED}:{GPT}")).text

    # gpt-5 falls on the first colour, where sonnet would be moved to without it
    assert _drawn(page, "<h2>Pass rate</h2>") == {
        ARM_A: "series-2",
        ARM_B: "series-3",
        THIRD: "series-6",
    }
    assert _drawn(page, "<h2>Cost against pass rate</h2>") == {ARM_A: "series-2", ARM_B: "series-3"}


def test_a_key_moved_off_its_colour_takes_the_colour_its_chart_gives_it(
    priced: Site, tmp_path: Path
) -> None:
    """Two keys that fall on one colour are told apart by the company they are in: the first as
    text is sorted keeps the colour, and the other takes the first colour no key on that chart
    falls on. So the other is not one colour between two charts that keep different company.
    Compared with opus alone, sonnet takes the first colour; with gpt-5 charted too, which falls
    on it, sonnet takes the third. A key alone on its colour is one colour on every chart."""
    with FileCatalog(tmp_path / CATALOG) as catalog, catalog.transaction() as conn:
        for arm, model in ((ARM_A, "opus"), (ARM_B, "sonnet"), (THIRD, "gpt-5")):
            conn.execute(
                "UPDATE eval_arms SET model = ? WHERE run_id = ? AND arm_id = ?",
                (model, PRICED, arm),
            )
    pair = _drawn(
        priced.get(_compare_path(f"{PRICED}:{ARM_A}", f"{PRICED}:{ARM_B}")).text,
        "<h2>Pass rate</h2>",
    )
    three = _drawn(priced.get(_compare_path(*PRICED_ARMS)).text, "<h2>Pass rate</h2>")

    assert pair == {ARM_A: "series-2", ARM_B: "series-1"}
    assert three == {ARM_A: "series-2", ARM_B: "series-3", THIRD: "series-1"}
    assert pair[ARM_A] == three[ARM_A], "opus is alone on the second colour in both"
