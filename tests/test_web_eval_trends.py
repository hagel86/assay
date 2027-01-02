"""A cohort's runs over time, by model or by harness: the series ``assay.eval.metrics.trends``
assembles, the timeline ``assay.web.charts.timeline`` draws of them, and the trends page that
holds both — its form, what it refuses, and what it reads.
"""

from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import TOKEN, TOKEN_ENV, Site, build, served
from test_web_charts import _at, _time_marks, attr, by_id, svg_of, tagged, text_of
from test_web_eval_compare_page import THIRD, cap_note, caption, head_of
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    HASH,
    _after,
    _pct,
    _text,
    digest,
    make_run,
    make_trial,
    review_app,
    site,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.metrics import BY_HARNESS, BY_MODEL, trends
from assay.eval.report import build_report
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome
from assay.web import charts

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

TREND = "sha256:" + "c" * 64  # the task set and the prompt of the trend cohort, no other run's
FIRST = NOW - timedelta(days=9)  # when the cohort's first run was made
HARNESS = "fake"  # the harness every arm of the cohort runs but one
OTHER_HARNESS = "scripted"  # the one arm's, of another harness
AT_HAND = "at hand"  # a run made under the config the app is given
EMITTING = "emitting"  # a run made under the same, its harness of the claude_code adapter


def _wave(
    clock: FakeClock,
    store: EvalStore,
    catalog: FileCatalog,
    configs: dict[str, Any],
    run_id: str,
    arms: dict[str, dict[str, Any]],
    **given: Any,
) -> None:
    """A finished run of the trend cohort, made when ``clock`` stands, under the config
    ``configs[AT_HAND]`` or ``configs[EMITTING]`` (``under``), with an arm for each of
    ``arms`` — its id, and the fields it differs in — each with ``epochs`` trials of TASK_ID,
    passed (``passed`` names the outcome); then a day passes."""
    under = given.pop("under", AT_HAND)
    epochs = given.pop("epochs", 1)
    kind = given.pop("passed", Outcome.PASSED)
    made: dict[str, Any] = {"task_set": TREND, "prompt": TREND, "status": "finished"}
    made.update(given)
    make_run(store, catalog, configs[under], run_id, tuple(arms), **made)
    for arm_id, fields in arms.items():
        for epoch in range(epochs):
            make_trial(store, run_id, arm_id, TASK_ID, kind, epoch=epoch)
        if fields:
            with catalog.transaction() as conn:
                conn.execute(
                    "UPDATE eval_arms SET "
                    + ", ".join(f"{name} = ?" for name in fields)
                    + " WHERE run_id = ? AND arm_id = ?",
                    (*fields.values(), run_id, arm_id),
                )
    clock.advance(timedelta(days=1))


@contextmanager
def opened(
    tmp_path: Path, clock: FakeClock | None = None
) -> Iterator[tuple[EvalStore, FileCatalog, dict[str, Any]]]:
    """The site's catalog, its store and the two configs a run of the trend cohort is made
    under, with the catalog's clock standing where ``clock`` does."""
    at_hand = load_eval_config(tmp_path / "assay-eval.yaml")
    (script,) = at_hand.harnesses
    emitting = replace(at_hand, harnesses=(replace(script, adapter="claude_code"),))
    with FileCatalog(tmp_path / CATALOG, clock=clock or FakeClock(NOW)) as catalog:
        yield EvalStore(catalog), catalog, {AT_HAND: at_hand, EMITTING: emitting}


@pytest.fixture
def zone_ten_behind() -> Iterator[None]:
    """The process's local zone, ten hours behind UTC for the test — by its POSIX spelling,
    so that no zone database is asked for — and the machine's own zone put back afterwards.
    The C library is told of each change."""
    was = os.environ.get("TZ")
    os.environ["TZ"] = "HST10"
    time.tzset()
    yield
    if was is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = was
    time.tzset()


@pytest.fixture
def waves(site: Site, tmp_path: Path) -> Iterator[Site]:
    """``site``, with a cohort of its own: three finished runs a day apart — ``wave-1``,
    ``wave-2``, ``wave-3`` — each of arm-a on model m1 and arm-b on m2, both of ``HARNESS``;
    ``wave-2`` holds a third arm, of ``OTHER_HARNESS`` on m1; in ``wave-3`` arm-a's harness is
    a version on."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "wave-1", {ARM_A: {}, ARM_B: {}})
        _wave(
            clock,
            store,
            catalog,
            configs,
            "wave-2",
            {ARM_A: {}, ARM_B: {}, THIRD: {"harness": OTHER_HARNESS, "model": "m1"}},
        )
        _wave(
            clock, store, catalog, configs, "wave-3", {ARM_A: {"harness_version": "2.0"}, ARM_B: {}}
        )
    yield site


def named(found: Any) -> list[tuple[str, list[str]]]:
    """Each series by its name, with the run of each of its moments."""
    return [(one.name, [moment.run.run_id for moment in one.moments]) for one in found.series]


# --- the series ---------------------------------------------------------------------------------


def test_trends_groups_by_model_and_fixes_harness(waves: Site, tmp_path: Path) -> None:
    """By model, with a harness fixed: one series per model among the cohort's arms of that
    harness, each holding that model's arm from every run that has one, in the order the runs
    were made. An arm of another harness is in no series."""
    with opened(tmp_path) as (store, catalog, configs):
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    assert named(found) == [
        ("m1", ["wave-1", "wave-2", "wave-3"]),
        ("m2", ["wave-1", "wave-2", "wave-3"]),
    ]
    assert (found.facet, found.fixed) == (BY_MODEL, HARNESS)


def test_trends_groups_by_harness_and_fixes_model(waves: Site, tmp_path: Path) -> None:
    """By harness, with a model fixed: one series per harness among the cohort's arms of that
    model; a harness named in one run alone is a series of one."""
    with opened(tmp_path) as (store, catalog, configs):
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_HARNESS, "m1")

    assert named(found) == [(HARNESS, ["wave-1", "wave-2", "wave-3"]), (OTHER_HARNESS, ["wave-2"])]
    assert (found.facet, found.fixed) == (BY_HARNESS, "m1")


@pytest.mark.parametrize(
    ("said", "first", "second"),
    [
        ("harness version 1.0 → 2.0", {}, {"arm": {"harness_version": "2.0"}}),
        ("adapter claude_code → cli", {"under": EMITTING}, {}),
        ("params", {}, {"arm": {"params_json": '{"temperature": 0.5}'}}),
        ("budget", {}, {"budget_json": '{"max_trials": 5}'}),
        ("epochs 1 → 2", {}, {"epochs": 2}),
    ],
)
def test_trends_breaks_a_series_where_harness_version_adapter_params_budget_or_epochs_change(
    site: Site, tmp_path: Path, said: str, first: dict[str, Any], second: dict[str, Any]
) -> None:
    """Two consecutive points of one series are not joined where their harness version,
    adapter, params, budget or epochs differ, and the later one names the change, as "what:
    was → is"; where nothing of these differs they are joined and nothing is named."""
    # the parametrized dicts are read and never changed: pytest hands the same objects to
    # every run of the test in one process, as a mutation gate's clean run after its statistics
    changed = {name: value for name, value in second.items() if name != "arm"}
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "still-1", {ARM_A: {}}, **first)
        _wave(clock, store, catalog, configs, "still-2", {ARM_A: second.get("arm", {})}, **changed)
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    (series,) = found.series
    (one, two) = series.moments
    assert (one.differences, two.differences) == ((), tuple([said] if said else []))
    assert (one.joined, two.joined) == (True, said == "")


def test_trends_marks_budget_backend_or_version_changes_in_the_table(
    site: Site, tmp_path: Path
) -> None:
    """The later point's row names a change of budget, of sandbox backend or of assay version;
    a change of backend or version alone does not cut the series."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "still-1", {ARM_A: {}}, backend="docker")
        _wave(
            clock,
            store,
            catalog,
            configs,
            "still-2",
            {ARM_A: {}},
            backend="openshell",
            budget_json='{"max_trials": 5}',
        )
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_runs SET assay_version = '0.2.0' WHERE run_id = 'still-2'")
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    (later,) = found.series[0].moments[1:]
    assert later.differences == (
        "budget",
        "sandbox backend docker → openshell",
        "assay version 0.1.0 → 0.2.0",
    )
    assert later.joined is False, "a budget changed: cut"


def test_trends_marks_a_change_of_backend_or_version_alone_as_a_word_and_no_cut(
    site: Site, tmp_path: Path
) -> None:
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "still-1", {ARM_A: {}}, backend="docker")
        _wave(clock, store, catalog, configs, "still-2", {ARM_A: {}}, backend="openshell")
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    (later,) = found.series[0].moments[1:]
    assert later.differences == ("sandbox backend docker → openshell",)
    assert later.joined is True


def test_a_point_is_hollow_where_its_run_is_incomplete_or_its_arm_unreliable(
    site: Site, tmp_path: Path
) -> None:
    """A point whose run is not finished, or whose arm has a trial it planned and never
    finished, is incomplete; one whose arm is unreliable is marked so; each is hollow and
    none is dropped."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "cut-short", {ARM_A: {}}, status="running")
        _wave(clock, store, catalog, configs, "unfinished", {ARM_A: {}})
        store.plan_trials("unfinished", [(ARM_A, "github:acme/gone:7", 0)])
        clock.advance(timedelta(days=1))
        _wave(clock, store, catalog, configs, "unsound", {ARM_A: {}}, passed=Outcome.INFRA_ERROR)
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    (series,) = found.series
    cut, unfinished, unsound = series.moments
    assert (cut.incomplete, cut.hollow, cut.marks) == (True, True, ("incomplete",))
    assert (unfinished.incomplete, unfinished.hollow, unfinished.marks) == (
        True,
        True,
        ("incomplete",),
    )
    assert (unsound.incomplete, unsound.hollow, unsound.marks) == (False, True, ("unreliable",))


def test_a_run_with_no_finished_trial_keeps_a_row_and_draws_no_point(
    site: Site, tmp_path: Path
) -> None:
    """A run that has planned a trial and finished none has its arm in its series all the same:
    with no report, hollow, and said to have no finished trials."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "nothing-yet", {ARM_A: {}}, epochs=0)
        store.plan_trials("nothing-yet", [(ARM_A, TASK_ID, 0)])
        clock.advance(timedelta(days=1))
        _wave(clock, store, catalog, configs, "since", {ARM_A: {}})
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)

    (series,) = found.series
    bare, since = series.moments
    assert bare.run.run_id == "nothing-yet" and bare.report is None
    assert (bare.incomplete, bare.hollow, bare.marks) == (True, True, ("no finished trials",))
    assert since.report is not None and since.marks == ()
    # a change is named where both sides are known: not from no report to one, nor back
    assert (bare.differences, since.differences) == ((), ())


def test_a_change_of_epochs_is_named_and_cut_across_a_run_that_finished_no_trial(
    site: Site, tmp_path: Path
) -> None:
    """A run that finished no trial has no epochs of its own, and hides no change between
    the runs on either side of it: the two points around it are not joined, on the page as
    in the series, and the later one's row names the change."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "once", {ARM_A: {}}, epochs=1)
        _wave(clock, store, catalog, configs, "nothing-yet", {ARM_A: {}}, epochs=0)
        store.plan_trials("nothing-yet", [(ARM_A, TASK_ID, 0)])
        clock.advance(timedelta(days=1))
        _wave(clock, store, catalog, configs, "twice", {ARM_A: {}}, epochs=2)
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)
    reply = site.get(f"{TIDES}?cohort={TREND}:{TREND}")
    wide, _ = svg_of(reply.text)

    (once, bare, twice) = found.series[0].moments
    assert (bare.differences, twice.differences) == ((), ("epochs 1 → 2",))
    assert (once.joined, twice.joined) == (True, False)
    assert tagged(wide, "trend") == [], "no line joins the points on either side of the cut"
    assert [(row[4], row[-1]) for row in _points(reply.text)] == [
        ("once: arm-a", ""),
        ("nothing-yet: arm-a", "no finished trials"),
        ("twice: arm-a", "epochs 1 → 2"),
    ]


def test_a_change_of_adapter_is_named_and_cut_across_a_run_whose_config_cannot_be_read(
    site: Site, tmp_path: Path
) -> None:
    """A run whose stored config cannot be read has no adapter of its own, and hides no
    change between the runs on either side of it: its point is joined to the one before it,
    and not to the one after, whose row names the change."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "emitting", {ARM_A: {}}, under=EMITTING)
        _wave(clock, store, catalog, configs, "unreadable", {ARM_A: {}})
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_blob = ? WHERE run_id = 'unreadable'",
                ("neither-a-digest-nor-none",),
            )
        clock.advance(timedelta(days=1))
        _wave(clock, store, catalog, configs, "scripted", {ARM_A: {}})
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_MODEL, HARNESS)
    reply = site.get(f"{TIDES}?cohort={TREND}:{TREND}")
    wide, _ = svg_of(reply.text)

    emitting, unreadable, scripted = found.series[0].moments
    assert (emitting.adapter, unreadable.adapter, scripted.adapter) == (
        "claude_code",
        None,
        "cli",
    )
    assert (unreadable.differences, scripted.differences) == (
        (),
        ("adapter claude_code → cli",),
    )
    assert (unreadable.joined, scripted.joined) == (True, False)
    assert len(tagged(wide, "trend")) == 1, "the line before the unreadable run, and none after"
    assert [row[-1] for row in _points(reply.text)] == ["", "", "adapter claude_code → cli"]


def test_trends_reads_each_run_by_the_config_it_stored_and_by_the_one_at_hand(
    site: Site, tmp_path: Path
) -> None:
    """Whether an arm is unreliable is read as a run's page reads it: by the exclusion
    threshold of the config its run stored, and, where a run stored nothing usable, by the
    config at hand; after that by the default. Three runs of one series exclude a tenth of
    their trials: one made under a threshold of five percent, one that stored no config, and
    one that stored the default."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        at_hand = configs[AT_HAND]
        strict = replace(at_hand, stats=replace(at_hand.stats, max_excluded_share=0.05))
        under = {**configs, "strict": strict}
        for run_id in ("strict", "bare", "plain"):
            made_under = "strict" if run_id == "strict" else AT_HAND
            _wave(clock, store, catalog, under, run_id, {ARM_A: {}}, under=made_under, epochs=0)
            for epoch in range(20):
                kind = Outcome.INFRA_ERROR if epoch < 2 else Outcome.PASSED
                make_trial(store, run_id, ARM_A, TASK_ID, kind, epoch=epoch)
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = '' WHERE run_id = 'bare'")

        def marks(config: EvalConfig) -> list[list[str]]:
            (series,) = trends(store, catalog, config, (TREND, TREND), BY_MODEL, HARNESS).series
            return [list(moment.marks) for moment in series.moments]

        keen = replace(at_hand, stats=replace(at_hand.stats, max_excluded_share=0.05))
        assert marks(at_hand) == [["unreliable"], [], []]
        assert marks(keen) == [["unreliable"], ["unreliable"], []]


# --- the page ------------------------------------------------------------------------------------

TIDES = "/eval/trends"  # the trends page
OTHER_TASK = "github:acme/ledger:8"  # the cohort's second task
LONE = "sha256:" + "0123456789abcdef" * 4  # the task set and the prompt of a cohort of its own
PASSED, FAILED, EXCLUDED = Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.INFRA_ERROR


def _tide(
    store: EvalStore,
    catalog: FileCatalog,
    configs: dict[str, Any],
    run_id: str,
    first: tuple[Outcome, Outcome],
    second: tuple[Outcome, Outcome],
    version: str | None = None,
    **given: Any,
) -> None:
    """A finished run of the trend cohort of arm-a and arm-b over two tasks: ``first`` the
    outcomes of arm-a's trials and ``second`` arm-b's; arm-a's harness is of ``version`` where
    one is given."""
    make_run(
        store,
        catalog,
        configs[AT_HAND],
        run_id,
        (ARM_A, ARM_B),
        task_set=TREND,
        prompt=TREND,
        **{"status": "finished", **given},
    )
    for arm_id, outcomes in ((ARM_A, first), (ARM_B, second)):
        for task, outcome in zip((TASK_ID, OTHER_TASK), outcomes, strict=True):
            make_trial(store, run_id, arm_id, task, outcome)
    if version is not None:
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_arms SET harness_version = ? WHERE run_id = ? AND arm_id = ?",
                (version, run_id, ARM_A),
            )


@pytest.fixture
def tides(site: Site, tmp_path: Path) -> Iterator[Site]:
    """``site``, with a cohort of three finished runs a day apart — ``ebb-1``, ``ebb-2``,
    ``ebb-3`` — each of arm-a on model m1 and arm-b on m2, both of ``HARNESS``, over two tasks:
    arm-a passes both, one and none as the runs go by, and arm-b half, none and both; in
    ``ebb-3`` arm-a's harness is a version on."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _tide(store, catalog, configs, "ebb-1", (PASSED, PASSED), (PASSED, FAILED))
        clock.advance(timedelta(days=1))
        _tide(store, catalog, configs, "ebb-2", (PASSED, FAILED), (FAILED, FAILED))
        clock.advance(timedelta(days=1))
        _tide(store, catalog, configs, "ebb-3", (FAILED, FAILED), (PASSED, PASSED), version="2.0")
    yield site


def _shown(site: Site, facet: str = BY_MODEL, fixed: str = HARNESS, cohort: str = TREND) -> str:
    """The trends page of the runs whose task set and prompt hash to ``cohort``, read by
    ``facet`` with ``fixed`` held; its text."""
    return site.get(f"{TIDES}?cohort={cohort}:{cohort}&facet={facet}&fixed={fixed}").text


_OPTION = r'<option value="([^"]*)"( selected)?>([^<]*)</option>'


def _offered(page: str, name: str) -> list[tuple[str, bool, str]]:
    """What the select named ``name`` offers: each option's value, whether it is the one shown
    selected, and its words. An option carries no attribute but its value and, where it is
    that one, ``selected``, and nothing is written in the select but its options."""
    found = re.findall(rf'<select name="{name}"[^>]*>(.*?)</select>', page, re.S)
    assert len(found) == 1, f"the page has one select named {name}, and has {len(found)}"
    options = re.findall(_OPTION, found[0])
    rest = re.sub(_OPTION, "", found[0])
    assert len(options) == found[0].count("<option"), "an option as the form alone writes one"
    assert rest.strip() == "", f"something else stands in the select: {rest!r}"
    return [(value, chosen == " selected", words) for value, chosen, words in options]


def _options(page: str, name: str) -> list[tuple[str, str]]:
    """What the select named ``name`` offers: each option's value and its words."""
    return [(value, words) for value, _, words in _offered(page, name)]


def _selected(page: str, name: str) -> list[str]:
    """The values of the options the select named ``name`` shows selected."""
    return [value for value, chosen, _ in _offered(page, name) if chosen]


def _table(page: str) -> ET.Element:
    """The trends table as a tree."""
    (found,) = re.findall(r'<table class="trends">.*?</table>', page, re.S)
    return ET.fromstring(found)


def _rows(page: str) -> list[list[str]]:
    """The trends table's rows, each as the text of its cells; a series' own row as its name."""
    table = _after(page, "</thead>")
    table = table[: table.index("</table>")]
    return [
        [_text(one) for one in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
        for row in re.findall(r"<tr[^>]*>.*?</tr>", table, re.S)  # a greyed row opens with a class
    ]


def _points(page: str) -> list[list[str]]:
    """The trends table's rows that are a point's."""
    return [one for one in _rows(page) if len(one) > 1]


@pytest.mark.parametrize("path", [TIDES, f"{TIDES}?cohort={TREND}:{TREND}"])
@pytest.mark.parametrize("origin", ["same", ""])
def test_trends_is_get_only(waves: Site, path: str, origin: str) -> None:
    """A POST to the trends page, from the app's own origin or from none, is refused with 405
    and GET named as the one method it answers."""
    reply = waves.post(path, {"reviewer": "hana"}, origin=origin)

    assert reply.status == 405
    assert reply.headers.get("allow") == "GET"
    assert "These pages are read-only" in reply.text


@pytest.mark.parametrize("path", [TIDES, f"{TIDES}?cohort={TREND}:{TREND}"])
def test_a_refused_post_to_the_trends_page_marks_no_link_of_the_nav(waves: Site, path: str) -> None:
    """The page that refuses a POST is no page of the nav's: its nav holds the four links, as
    the trends page's does, and marks none of them — not Trends, though the post was made at
    that page's own path."""
    reply = waves.post(path, {"reviewer": "hana"})

    assert reply.status == 405
    (nav,) = re.findall(r"<nav .*?</nav>\n", reply.text, re.S)
    assert nav == (
        '<nav aria-label="Review app">\n<a href="/">Review</a>\n<a href="/eval/">Evals</a>\n'
        '<a href="/eval/compare">Compare</a>\n<a href="/eval/trends">Trends</a>\n</nav>\n'
    ), path


@pytest.mark.parametrize(
    "path",
    [TIDES, f"{TIDES}?cohort={TREND}:{TREND}", f"{TIDES}?cohort=none:none&facet=harness"],
)
def test_trends_writes_nothing(waves: Site, tmp_path: Path, path: str) -> None:
    """Reading the trends page — its form alone, a cohort's page and the page of a cohort that
    is none — leaves every byte of the catalog as it was."""
    before = digest(tmp_path)

    assert waves.get(path).status == 200

    assert digest(tmp_path) == before


def test_the_trends_page_offers_a_form_of_three_selects_and_nothing_else(tides: Site) -> None:
    """``/eval/trends`` with no cohort named is the form alone: a cohort to choose — each by its
    task set and prompt, and its runs counted, the oldest first — the facet to read it by, and
    the value to hold fixed, which asks for a cohort first. No chart and no table."""
    page = tides.get(TIDES)

    assert page.status == 200
    assert '</nav>\n<main id="main" tabindex="-1">\n<h1>Trends</h1>\n' in page.text  # no crumb
    assert '<form method="get" action="/eval/trends">' in page.text
    assert re.findall(r'<select name="([^"]+)">', page.text) == ["cohort", "facet", "fixed"]
    assert _options(page.text, "cohort") == [
        (f"{TREND}:{TREND}", "cccccccc / cccccccc, 3 runs"),
        (f"{HASH}:{HASH}", "aaaaaaaa / aaaaaaaa, 2 runs"),
    ]
    assert _options(page.text, "facet") == [("model", "by model"), ("harness", "by harness")]
    assert _options(page.text, "fixed") == [("", "a cohort first")]
    assert "<svg" not in page.text and "<table" not in page.text


@pytest.mark.parametrize("path", [TIDES, f"{TIDES}?cohort={TREND}:{TREND}"])
def test_the_trends_page_has_no_crumb(tides: Site, path: str) -> None:
    """The trends page has no crumb, with a cohort read or without one: the only page above it,
    the comparison of arms, is a destination of the nav, which the page carries. Its title opens
    ``main``, and nothing outside the nav leads to the compare page."""
    page = tides.get(path)

    assert page.status == 200
    assert page.text.count('</nav>\n<main id="main" tabindex="-1">\n<h1>Trends</h1>\n') == 1
    _, rest = page.text.split("</nav>\n", 1)
    assert "/eval/compare" not in rest and "Compare arms" not in rest


def test_a_cohort_alone_is_read_by_model_with_its_first_harness_fixed(tides: Site) -> None:
    """A cohort named and nothing else is read by model, the first of its harnesses held fixed;
    the fixed select offers each harness of the cohort, and the facet and the fixed value the
    page read are the options shown selected."""
    page = tides.get(f"{TIDES}?cohort={TREND}:{TREND}").text

    assert _options(page, "fixed") == [(HARNESS, HARNESS)]
    assert '<option value="model" selected>by model</option>' in page
    assert f'<option value="{HARNESS}" selected>{HARNESS}</option>' in page
    assert f'<option value="{TREND}:{TREND}" selected>' in page
    assert 'aria-labelledby="trends-title trends-desc"' in page


def _whiskers(tmp_path: Path, runs: tuple[str, ...] = ("ebb-1", "ebb-2", "ebb-3")) -> list[str]:
    """Where each point's interval stands up the wide drawing's plot — 14 at a rate of all,
    192 at none — as its run's report gives the interval: arm-a's points in time order, then
    arm-b's."""
    with opened(tmp_path) as (store, catalog, configs):
        arms = [
            one
            for arm_id in (ARM_A, ARM_B)
            for run_id in runs
            for one in build_report(
                store, run_id, catalog=catalog, config=configs[AT_HAND], costs={}
            ).arms
            if one.arm_id == arm_id
        ]
    said = []
    for arm in arms:
        assert arm.bootstrap_ci is not None
        said.append(f"{192 - 178 * arm.bootstrap_ci[1]:g} {192 - 178 * arm.bootstrap_ci[0]:g}")
    return said


def test_trends_by_model_draws_each_model_s_series_over_the_runs(
    tides: Site, tmp_path: Path
) -> None:
    """By model, with a harness fixed: one series per model, a point per run at the run's time
    across the plot and its pass@1 up it, its interval through it as its run's report gives it,
    joined to the point before it in its series where nothing of the two differs, and not where
    the harness is a version on; the scale of time under the plot from the first run to the
    last."""
    wide, _ = svg_of(_shown(tides))

    assert text_of(by_id(wide, "trends-title")) == "Pass rate over time"
    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("232", "103"),
        ("408", "192"),  # m1: all, half, none
        ("56", "103"),
        ("232", "192"),
        ("408", "14"),  # m2: half, none, all
    ]
    assert [
        (one.get("x1"), one.get("y1"), one.get("x2"), one.get("y2"))
        for one in tagged(wide, "trend")
    ] == [
        ("56", "14", "232", "103"),  # m1: joined to its second run, and cut before its third
        ("56", "103", "232", "192"),
        ("232", "192", "408", "14"),  # m2: joined all the way
    ]
    assert _time_marks(wide) == [
        ("2026-12-01", "56"),
        ("2026-12-02", "173.333"),
        ("17:00", "290.667"),
        ("2026-12-03", "379.7"),
    ]
    assert [(one.get("y1"), one.get("y2")) for one in tagged(wide, "whisker")] == [
        tuple(one.split()) for one in _whiskers(tmp_path)
    ]
    assert tagged(wide, "chart-note") == [], "no version is noted by model"
    assert re.findall(r'<li><svg class="swatch-mark".*?</svg> (.*?)</li>', _shown(tides)) == [
        "m1",
        "m2",
    ]


def test_the_scale_of_time_is_written_in_utc_whatever_the_machine_s_zone(
    tides: Site, zone_ten_behind: None
) -> None:
    """Each run is stamped in UTC, and the scale under the plot is written in UTC too: on a
    machine whose zone is ten hours behind, every mark would be another day or another hour
    were it read in that zone, and each says what it says in UTC."""
    assert datetime.fromtimestamp(0).hour == 14, "the machine's zone is ten hours behind"
    wide, _ = svg_of(_shown(tides))

    assert _time_marks(wide) == [
        ("2026-12-01", "56"),
        ("2026-12-02", "173.333"),
        ("17:00", "290.667"),
        ("2026-12-03", "379.7"),
    ]


def test_the_trends_table_holds_one_row_per_point_as_its_run_s_report_gives_it(
    tides: Site, tmp_path: Path
) -> None:
    """A table captioned as the chart is, one row per point under its series' name: when the
    run was made, the model, the harness and its version, the run and the arm as a link to the
    run's page, the tasks the rate stands on, the pass@1 and its interval as the run's report
    gives them, and what tells the point: the change from the point before it in its series.
    No cost and no tool-call figure stands on the page."""
    reply = tides.get(f"{TIDES}?cohort={TREND}:{TREND}")
    page = reply.text

    assert reply.status == 200
    assert caption(page, "trends") == "Pass rate over time"
    assert head_of(_after(page, '<table class="trends">')) == [
        "Created (UTC)",
        "Model",
        "Harness",
        "Harness version",
        "Run and arm",
        "Tasks n",
        "Pass@1",
        "CI",
        "Marks",
    ]
    with opened(tmp_path) as (store, catalog, configs):
        reported = {
            (run_id, arm_id): one
            for run_id in ("ebb-1", "ebb-2", "ebb-3")
            for one in build_report(
                store, run_id, catalog=catalog, config=configs[AT_HAND], costs={}
            ).arms
            if (arm_id := one.arm_id) in (ARM_A, ARM_B)
        }

        def ci(run_id: str, arm_id: str) -> str:
            bounds = reported[run_id, arm_id].bootstrap_ci
            assert bounds is not None
            said = f"[{_pct(bounds[0])}, {_pct(bounds[1])}]"
            return said + (" (degenerate)" if bounds[0] == bounds[1] else "")

    assert _rows(page) == [
        ["m1 (3)"],
        [
            "2026-12-01 09:00",
            "m1",
            HARNESS,
            "1.0",
            "ebb-1: arm-a",
            "2",
            "100.0%",
            ci("ebb-1", ARM_A),
            "",
        ],
        [
            "2026-12-02 09:00",
            "m1",
            HARNESS,
            "1.0",
            "ebb-2: arm-a",
            "2",
            "50.0%",
            ci("ebb-2", ARM_A),
            "",
        ],
        [
            "2026-12-03 09:00",
            "m1",
            HARNESS,
            "2.0",
            "ebb-3: arm-a",
            "2",
            "0.0%",
            ci("ebb-3", ARM_A),
            "harness version 1.0 → 2.0",
        ],
        ["m2 (3)"],
        [
            "2026-12-01 09:00",
            "m2",
            HARNESS,
            "1.0",
            "ebb-1: arm-b",
            "2",
            "50.0%",
            ci("ebb-1", ARM_B),
            "",
        ],
        [
            "2026-12-02 09:00",
            "m2",
            HARNESS,
            "1.0",
            "ebb-2: arm-b",
            "2",
            "0.0%",
            ci("ebb-2", ARM_B),
            "",
        ],
        [
            "2026-12-03 09:00",
            "m2",
            HARNESS,
            "1.0",
            "ebb-3: arm-b",
            "2",
            "100.0%",
            ci("ebb-3", ARM_B),
            "",
        ],
    ]
    assert '<a href="/eval/run/ebb-1">ebb-1: arm-a</a>' in page
    assert '<time datetime="2026-12-01T09:00:00+00:00">2026-12-01 09:00</time>' in page
    for absent in ("<h2>Cost</h2>", "<h2>Tool calls</h2>", "USD", "Tool calls per trial"):
        assert absent not in page, absent


def test_an_incomplete_or_unreliable_point_is_hollow_marked_and_not_dropped(
    tides: Site, tmp_path: Path
) -> None:
    """A point whose run is not finished is drawn hollow with the word in its row, and is not
    dropped: the series runs on through it. A point whose arm is unreliable is not dropped
    either — its row stays, greyed, with the word and that it is not drawn — but it is left out
    of the timeline, unless ``unreliable=1`` asks for it; asked for, it is drawn hollow as the
    incomplete one is."""
    clock = FakeClock(FIRST + timedelta(days=3))
    with opened(tmp_path, clock) as (store, catalog, configs):
        _tide(
            store,
            catalog,
            configs,
            "ebb-4",
            (PASSED, FAILED),
            (PASSED, PASSED),
            version="2.0",
            status="running",
        )
        clock.advance(timedelta(days=1))
        _tide(store, catalog, configs, "ebb-5", (EXCLUDED, PASSED), (PASSED, FAILED), version="2.0")
    page = _shown(tides)
    wide, _ = svg_of(page)
    marks = tagged(wide, "mark")

    # m1's first three points and ebb-4's, ebb-5's left out; then m2's five
    assert [_at(one) for one in marks] == [
        ("56", "14"),
        ("144", "103"),
        ("232", "192"),
        ("320", "103"),  # ebb-4: one of two passed
        ("56", "103"),
        ("144", "192"),
        ("232", "14"),
        ("320", "14"),
        ("408", "103"),
    ]
    hollow = [one for one in marks if "point-hollow" in attr(one, "class").split()]
    assert [_at(one) for one in hollow] == [("320", "103"), ("320", "14")]
    points = _points(page)
    assert [one[4] for one in points][:5] == [
        "ebb-1: arm-a",
        "ebb-2: arm-a",
        "ebb-3: arm-a",
        "ebb-4: arm-a",
        "ebb-5: arm-a",
    ]
    assert [one[-1] for one in points][:5] == [
        "",
        "",
        "harness version 1.0 → 2.0",
        "incomplete",
        "unreliable; drift alert; not drawn",
    ]
    assert [one[5:7] for one in points][3:5] == [["2", "50.0%"], ["1", "100.0%"]]
    # the unreliable point's row is greyed, and the incomplete one's is not
    for point, tag in (("ebb-4: arm-a", "<tr>"), ("ebb-5: arm-a", '<tr class="not-drawn">')):
        before = page.partition(f">{point}</a>")[0]
        assert re.findall(r"<tr[^>]*>", before)[-1] == tag, point
    asked = tides.get(
        f"{TIDES}?cohort={TREND}:{TREND}&facet={BY_MODEL}&fixed={HARNESS}&unreliable=1"
    )
    wide, _ = svg_of(asked.text)
    marks = tagged(wide, "mark")

    assert asked.status == 200
    assert [_at(one) for one in marks][:5] == [
        ("56", "14"),
        ("144", "103"),
        ("232", "192"),
        ("320", "103"),  # ebb-4: one of two passed
        ("408", "14"),  # ebb-5: the one valid task passed
    ]
    hollow = [one for one in marks if "point-hollow" in attr(one, "class").split()]
    assert [_at(one) for one in hollow] == [("320", "103"), ("408", "14"), ("320", "14")]
    assert [one[-1] for one in _points(asked.text)][4] == "unreliable; drift alert"


def test_a_run_with_no_finished_trial_keeps_its_row_and_draws_no_point(
    tides: Site, tmp_path: Path
) -> None:
    """An arm whose run finished no trial has its row — said to have no finished trials, with
    no rate and no interval — and no point; its neighbours are joined as they would be
    without it."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store, catalog, configs[AT_HAND], "ebb-4", (ARM_A, ARM_B), task_set=TREND, prompt=TREND
        )
        make_trial(store, "ebb-4", ARM_A, TASK_ID, None)
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_arms SET harness_version = '2.0' WHERE run_id = 'ebb-4'")
    page = _shown(tides)
    wide, _ = svg_of(page)

    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("232", "103"),
        ("408", "192"),
        ("56", "103"),
        ("232", "192"),
        ("408", "14"),
    ]
    (row,) = [one for one in _points(page) if one[4] == "ebb-4: arm-a"]
    # its tasks and its interval are not measured, as a missing value is written
    assert row[5:] == ["not measured", "no valid trials", "not measured", "no finished trials"]


def test_trends_links_quote_their_identifiers(tides: Site, tmp_path: Path) -> None:
    """A run's id holding an ampersand, a hash, a question mark, a quote, a slash and a space
    is one path segment in each link to its page, and a link opens that run's page."""
    late = 'ebb&late?"x"#1/ two'
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(store, catalog, configs, late, (PASSED, PASSED), (PASSED, FAILED))
    page = _shown(tides)
    href = f"/eval/run/{quote(late, safe='')}"

    found = re.findall(rf'<a href="({re.escape(href)})">(.*?)</a>', page)
    assert found and [_text(one) for _, one in found] == [f"{late}: arm-a", f"{late}: arm-b"]
    assert tides.get(href).status == 200


def test_a_point_with_no_valid_trial_is_in_no_drawing_and_in_the_table_as_no_valid_trials(
    tides: Site, tmp_path: Path
) -> None:
    """An arm whose every trial was excluded has a report with no valid task: no point is drawn
    for it and its row says it has no valid trial and no interval, and that it is unreliable;
    the series about it are drawn as they would be without it."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(
            store, catalog, configs, "ebb-4", (EXCLUDED, EXCLUDED), (PASSED, PASSED), version="2.0"
        )
    page = _shown(tides)
    wide, _ = svg_of(page)

    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("173.333", "103"),
        ("290.667", "192"),
        ("56", "103"),
        ("173.333", "192"),
        ("290.667", "14"),
        ("408", "14"),
    ]
    assert [
        (one.get("x1"), one.get("y1"), one.get("x2"), one.get("y2"))
        for one in tagged(wide, "trend")
    ] == [
        ("56", "14", "173.333", "103"),
        ("56", "103", "173.333", "192"),
        ("173.333", "192", "290.667", "14"),
        ("290.667", "14", "408", "14"),
    ]
    (row,) = [one for one in _points(page) if one[4] == "ebb-4: arm-a"]
    assert row[5:] == ["0", "no valid trials", "not measured", "unreliable; drift alert"]


def test_with_no_points_the_chart_and_the_table_are_absent_and_the_page_says_so(
    tides: Site,
) -> None:
    """A cohort that does not exist, or one read by a value no arm holds, is a page with the
    form and the words that there are no points to plot: no chart and no table. A value asked
    for that no arm holds stays among the options, shown selected."""
    unknown = "sha256:" + "0" * 64
    for asked in (
        f"{TIDES}?cohort={unknown}:{unknown}",
        f"{TIDES}?cohort=garbage",
        f"{TIDES}?cohort={TREND}:{TREND}&facet=model&fixed=gpt",
    ):
        page = tides.get(asked)

        assert page.status == 200
        assert "No points to plot." in page.text
        assert "<svg" not in page.text and "<table" not in page.text
    kept = tides.get(f"{TIDES}?cohort={TREND}:{TREND}&facet=model&fixed=gpt").text
    assert _options(kept, "fixed") == [(HARNESS, HARNESS), ("gpt", "gpt")]
    assert '<option value="gpt" selected>gpt</option>' in kept


def test_trends_by_harness_draws_one_series_per_harness_and_notes_each_point_s_version(
    waves: Site,
) -> None:
    """By harness, with a model fixed: one series per harness — one named in a single run is a
    series of one — and each point noted with its harness's version; a point is joined to the
    one before it where the version is the same, and not where it is a version on."""
    page = _shown(waves, BY_HARNESS, "m1")
    wide, _ = svg_of(page)

    assert re.findall(r'<li><svg class="swatch-mark".*?</svg> (.*?)</li>', page) == [
        HARNESS,
        OTHER_HARNESS,
    ]
    assert [text_of(one) for one in tagged(wide, "chart-note")] == ["1.0", "1.0", "2.0", "1.0"]
    assert [_at(one) for one in tagged(wide, "mark")] == [
        ("56", "14"),
        ("232", "14"),
        ("408", "14"),
        ("232", "14"),
    ]
    assert [(one.get("x1"), one.get("x2")) for one in tagged(wide, "trend")] == [("56", "232")]
    assert _rows(page) == [
        ["fake (3)"],
        [
            "2026-12-01 09:00",
            "m1",
            "fake",
            "1.0",
            "wave-1: arm-a",
            "1",
            "100.0%",
            "[100.0%, 100.0%] (degenerate)",
            "",
        ],
        [
            "2026-12-02 09:00",
            "m1",
            "fake",
            "1.0",
            "wave-2: arm-a",
            "1",
            "100.0%",
            "[100.0%, 100.0%] (degenerate)",
            "",
        ],
        [
            "2026-12-03 09:00",
            "m1",
            "fake",
            "2.0",
            "wave-3: arm-a",
            "1",
            "100.0%",
            "[100.0%, 100.0%] (degenerate)",
            "harness version 1.0 → 2.0",
        ],
        ["scripted (1)"],
        [
            "2026-12-02 09:00",
            "m1",
            "scripted",
            "1.0",
            f"wave-2: {THIRD}",
            "1",
            "100.0%",
            "[100.0%, 100.0%] (degenerate)",
            "",
        ],
    ]


def test_beyond_eight_series_the_chart_gives_way_to_the_table_and_a_note(
    tides: Site, tmp_path: Path
) -> None:
    """At most eight series are drawn; where there are more the chart gives way to a note that
    says how many there are, and the table holds every point."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "many",
            tuple(f"arm-{number}" for number in range(1, 10)),
            task_set=TREND,
            prompt=TREND,
            status="finished",
        )
        for number in range(1, 10):
            make_trial(store, "many", f"arm-{number}", TASK_ID, PASSED)
    page = _shown(tides)

    assert "<svg" not in page
    assert (
        '<p class="note">9 series are too many to draw; the table holds every point.</p>\n' in page
    )
    assert [one[0] for one in _rows(page) if len(one) == 1] == [
        "m1 (4)",
        "m2 (4)",
        *[f"m{number} (1)" for number in range(3, 10)],
    ]
    assert len(_points(page)) == 15


def test_the_cap_note_stands_over_the_trends_where_a_run_of_the_cohort_set_a_cap(
    tides: Site, tmp_path: Path
) -> None:
    """The note on the rule a per-trial token cap is counted by stands over the timeline where
    any run of the cohort set a cap, above its title, and nowhere where none did."""
    assert "token-cap rule" not in _shown(tides)
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(
            store,
            catalog,
            configs,
            "capped",
            (PASSED, PASSED),
            (PASSED, PASSED),
            version="2.0",
            budget_json='{"max_tokens_per_trial": 500}',
        )
    page = _shown(tides)

    assert (
        f'<p class="flag">{cap_note("capped")}</p>\n<h3>{charts.TIMELINE_TITLE}</h3>\n'
        '<svg role="img"'
    ) in page


def test_the_page_reads_the_config_a_run_stored_and_no_log(
    tides: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trends page reads what a run stored as its config, to tell its arms' adapters
    apart, and nothing else from the blobs: no trial's log, though one stands by."""
    read: list[str] = []
    get_blob = FileCatalog.get_blob

    def counting(self: FileCatalog, ref: str, *args: Any, **given: Any) -> bytes:
        read.append(ref)
        return get_blob(self, ref, *args, **given)

    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        log = catalog.put_blob(b'{"cost": 9.0}')
        trial = store.trials("ebb-1", arm_id=ARM_A)[0].trial_id
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_trials SET agent_log_ref = ? WHERE trial_id = ?", (log, trial)
            )
        configs_of = {
            run.config_blob
            for run in store.list_runs()
            if (run.task_set_hash, run.prompt_hash) == (TREND, TREND)
        }
    monkeypatch.setattr(FileCatalog, "get_blob", counting)
    page = tides.get(f"{TIDES}?cohort={TREND}:{TREND}")

    assert page.status == 200
    assert set(read) == configs_of, "only the runs' configs were read, and no log"


def test_a_series_name_is_escaped_wherever_the_page_writes_it(tides: Site, tmp_path: Path) -> None:
    """A model's name with markup in it is shown as text in the legend, in the line under the
    chart, in the chart's description and in the table, and never read as markup."""
    hostiles = '<b>&"m'
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(store, catalog, configs, "ebbing", (PASSED, PASSED), (PASSED, PASSED), version="2.0")
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_arms SET model = ? WHERE run_id = ? AND arm_id = ?",
                (hostiles, "ebbing", ARM_A),
            )
    page = _shown(tides)

    shown = "&lt;b&gt;&amp;&quot;m"
    assert hostiles not in page and "<b>" not in page
    assert re.findall(r'<li><svg class="swatch-mark".*?</svg> (.*?)</li>', page) == [
        "m1",
        "m2",
        shown,
    ]
    assert page.count(shown) >= 5, (
        "the legend, two descriptions, the line under the chart, the table"
    )
    (group,) = [one for one in _rows(page) if len(one) == 1 and one[0].startswith(hostiles)]
    assert group == [f"{hostiles} (1)"]
    (desc,) = [text_of(one) for one in svg_of(page)[0] if one.tag.endswith("desc")]
    assert f"{hostiles}: 100.0%." in desc


# --- what the page writes around its content ---------------------------------------------------


def test_the_trends_page_is_titled_trends(tides: Site) -> None:
    """The document's title names the page, with a cohort read and without."""
    assert "<title>assay review – Trends</title>" in tides.get(TIDES).text
    assert "<title>assay review – Trends</title>" in _shown(tides)


def test_each_select_shows_one_option_selected_and_no_option_carries_more(tides: Site) -> None:
    """With no cohort named, no cohort is selected, the first facet is and the fixed menu its
    one word. A cohort named is the option selected, read by model with its first harness
    fixed. Asked otherwise, the facet and the fixed value asked are the ones selected. An
    option carries no attribute but its value and, where it is that one, ``selected``."""
    alone = tides.get(TIDES).text
    named = tides.get(f"{TIDES}?cohort={TREND}:{TREND}").text
    asked = tides.get(f"{TIDES}?cohort={TREND}:{TREND}&facet=harness&fixed=m2").text

    assert [_selected(alone, name) for name in ("cohort", "facet", "fixed")] == [
        [],
        ["model"],
        [""],
    ]
    assert [_selected(named, name) for name in ("cohort", "facet", "fixed")] == [
        [f"{TREND}:{TREND}"],
        ["model"],
        [HARNESS],
    ]
    assert [_selected(asked, name) for name in ("cohort", "facet", "fixed")] == [
        [f"{TREND}:{TREND}"],
        ["harness"],
        ["m2"],
    ]


def test_the_fixed_menu_offers_the_facet_s_other_side(tides: Site) -> None:
    """By model the fixed menu offers the cohort's harnesses, each once; by harness, its
    models."""
    page = _shown(tides)

    assert [value for value, _ in _options(page, "fixed")] == [HARNESS]
    assert [value for value, _ in _options(_shown(tides, BY_HARNESS, "m1"), "fixed")] == [
        "m1",
        "m2",
    ]


def test_cohorts_are_offered_by_the_age_of_their_oldest_run_and_then_its_id(
    tides: Site, tmp_path: Path
) -> None:
    """The cohort menu offers the cohort whose first run is the oldest first, by that run and
    not by a later one; two whose first runs were made at one instant are offered by those
    runs' ids, and not by a later run's."""

    def made(run_id: str, cohort: str, days: float) -> None:
        with opened(tmp_path, FakeClock(FIRST + timedelta(days=days))) as (
            store,
            catalog,
            configs,
        ):
            make_run(
                store, catalog, configs[AT_HAND], run_id, (ARM_A,), task_set=cohort, prompt=cohort
            )

    d, b, p, q = ("sha256:" + letter * 64 for letter in "dbpq")  # neither of the site's own
    made("d-old", d, 0)  # as old as the tide's first run, and named before it
    made("d-new", d, 9)
    made("b-old", b, 4)
    made("b-new", b, 5)
    made("zeta-first", p, 12)
    made("alpha-second", p, 13)
    made("alpha-first", q, 12)
    made("zeta-second", q, 13)

    assert [value for value, _ in _options(tides.get(TIDES).text, "cohort")] == [
        f"{d}:{d}",
        f"{TREND}:{TREND}",
        f"{b}:{b}",
        f"{HASH}:{HASH}",
        f"{q}:{q}",
        f"{p}:{p}",
    ]


def test_a_hash_is_named_in_the_cohort_menu_by_its_first_eight_hex_digits(
    tides: Site, tmp_path: Path
) -> None:
    """A cohort is named in the menu by its task set and its prompt, each by the first eight
    of its hash's hex digits, and by its runs counted in words: one run is one."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "lone",
            (ARM_A,),
            task_set=LONE,
            prompt="sha256:" + "fedcba9876543210" * 4,
            status="finished",
        )

    (found,) = [one for one in _options(tides.get(TIDES).text, "cohort") if LONE in one[0]]
    assert found == (f"{LONE}:sha256:{'fedcba9876543210' * 4}", "01234567 / fedcba98, 1 run")


def test_a_cohort_of_one_run_is_one_point_under_its_date_and_one_row(
    tides: Site, tmp_path: Path
) -> None:
    """A cohort of one run is read like any other: its one point stands in the middle of the
    plot, the date written once under it, and its row is the table's alone."""
    when = FIRST + timedelta(days=3)
    with opened(tmp_path, FakeClock(when)) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "lone",
            (ARM_A,),
            task_set=LONE,
            prompt=LONE,
            status="finished",
        )
        make_trial(store, "lone", ARM_A, TASK_ID, PASSED)
    reply = tides.get(f"{TIDES}?cohort={LONE}:{LONE}")
    wide, _ = svg_of(reply.text)
    stamp = when.astimezone(UTC)
    made = stamp.strftime("%Y-%m-%d %H:%M")

    assert reply.status == 200
    assert [_at(one) for one in tagged(wide, "mark")] == [("232", "14")]
    assert _time_marks(wide) == [(stamp.date().isoformat(), "232")]
    assert _rows(reply.text) == [
        ["m1 (1)"],
        [
            made,
            "m1",
            HARNESS,
            "1.0",
            "lone: arm-a",
            "1",
            "100.0%",
            "[100.0%, 100.0%] (degenerate)",
            "",
        ],
    ]
    assert f'<time datetime="{stamp.isoformat()}">{made}</time>' in reply.text


def test_a_cohort_whose_runs_have_no_arm_yet_says_there_are_no_points(
    tides: Site, tmp_path: Path
) -> None:
    """A cohort of runs that have no arm yet is a cohort all the same: named, the page says
    there are no points to plot, and the fixed menu, having no value to hold, offers none."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(store, catalog, configs[AT_HAND], "armless", (), task_set=LONE, prompt=LONE)
    page = tides.get(f"{TIDES}?cohort={LONE}:{LONE}")

    assert page.status == 200
    assert "No points to plot." in page.text and "<svg" not in page.text
    (found,) = [one for one in _options(page.text, "cohort") if LONE in one[0]]
    assert found == (f"{LONE}:{LONE}", "01234567 / 01234567, 1 run")
    assert _options(page.text, "fixed") == []


def test_eight_series_are_drawn_and_only_beyond_them_does_the_chart_give_way(
    tides: Site, tmp_path: Path
) -> None:
    """Eight series are drawn, a shape and a colour each; only beyond eight does the chart
    give way to the table and a note."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "crowd",
            tuple(f"arm-{number}" for number in range(1, 9)),
            task_set=TREND,
            prompt=TREND,
            status="finished",
        )
        for number in range(1, 9):
            make_trial(store, "crowd", f"arm-{number}", TASK_ID, PASSED)
    page = _shown(tides)

    assert "are too many to draw" not in page
    assert re.findall(r'<li><svg class="swatch-mark".*?</svg> (.*?)</li>', page) == [
        f"m{number}" for number in range(1, 9)
    ]


def test_the_timeline_follows_the_form_and_nothing_follows_the_form_with_no_cohort_named(
    tides: Site, tmp_path: Path
) -> None:
    """A cohort's timeline follows the form at once, but for its section's heading and its own
    title; with no cohort named, nothing follows the form."""
    shown = _shown(tides)
    follows = f'</form>\n<h2>Timeline</h2>\n<h3>{charts.TIMELINE_TITLE}</h3>\n<svg role="img"'
    assert follows in shown, shown[-400:]
    assert "token-cap rule" not in shown
    assert "</form>\n\n</main>" in tides.get(TIDES).text, "nothing follows the form"


def test_the_timeline_stands_in_a_section_and_is_titled_by_a_heading_of_its_own(
    tides: Site, tmp_path: Path
) -> None:
    """A cohort's timeline stands in a section of its own, under a heading of the second level
    right after the form, and is titled by a heading of the third level right over it, with
    the words of its title; nothing stands above that title. Where there are more series than
    it draws, the section and the title still stand over the note and the table; where a
    cohort is none, the section stands over the words that there are no points and holds no
    title; with no cohort named, the page holds no such section."""
    title = f"<h3>{charts.TIMELINE_TITLE}</h3>\n"
    page = _shown(tides)

    assert page.count("<h2>Timeline</h2>\n") == 1, "the timeline's section"
    assert page.count(title) == 1, "the timeline's title, once"
    assert page.split("<h2>Timeline</h2>\n", 1)[0].endswith("</form>\n"), "after the form"
    over, chart = page.split("<h2>Timeline</h2>\n", 1)[1].split(title, 1)
    assert over == ""
    assert chart.startswith(
        '<svg role="img" aria-labelledby="trends-title trends-desc" class="chart '
    )
    unknown = "sha256:" + "0" * 64
    bare = tides.get(f"{TIDES}?cohort={unknown}:{unknown}").text

    assert bare.count("<h2>Timeline</h2>\n") == 1, bare[-300:]
    assert bare.split("<h2>Timeline</h2>\n", 1)[1].startswith(
        '<p class="note">No points to plot.</p>\n'
    )
    assert "<h3>" not in bare
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "many",
            tuple(f"arm-{number}" for number in range(1, 10)),
            task_set=TREND,
            prompt=TREND,
            status="finished",
        )
        for number in range(1, 10):
            make_trial(store, "many", f"arm-{number}", TASK_ID, PASSED)
    over, rest = _shown(tides).split("<h2>Timeline</h2>\n", 1)[1].split(title, 1)

    assert over == ""
    assert rest.startswith(
        '<p class="note">9 series are too many to draw; the table holds every point.</p>\n'
    )
    assert "<h2>Timeline</h2>" not in tides.get(TIDES).text, "no cohort named: no section"


def test_nothing_is_written_in_the_trends_table_outside_its_cells(tides: Site) -> None:
    """Between the table's groups and its rows nothing is written: each series' name and its
    rows, then the next series', each as the element's own words."""
    held = {"caption", "th", "td", "time", "a"}  # the leaves words are written in
    strays = [
        (one.tag, where, words.strip())
        for one in _table(_shown(tides)).iter()
        for where, words in (("inside", one.text), ("after", one.tail))
        if words and words.strip() and not (where == "inside" and one.tag in held and len(one) == 0)
    ]

    assert strays == []


def test_the_chart_notes_a_small_sample_where_a_point_stands_on_fewer_than_ten_tasks(
    tides: Site, tmp_path: Path
) -> None:
    """Where a point of the cohort stands on fewer than ten tasks the chart says so under its
    legend, as the other charts do; where every point stands on ten, it says nothing."""
    page = _shown(tides)
    assert f'</ul>\n<p class="flag">{charts.SMALL}</p>\n<p class="summary">' in page
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        make_run(
            store,
            catalog,
            configs[AT_HAND],
            "ten",
            (ARM_A,),
            task_set=LONE,
            prompt=LONE,
            status="finished",
        )
        for number in range(10):
            make_trial(store, "ten", ARM_A, f"github:acme/ledger:{number}", PASSED)
    page = tides.get(f"{TIDES}?cohort={LONE}:{LONE}").text

    assert "<svg" in page
    assert charts.SMALL not in page


def test_a_run_whose_id_holds_a_slash_and_a_space_is_linked_as_one_path_segment(
    tides: Site, tmp_path: Path
) -> None:
    """The run and arm cell links to the run's page, the run's id one path segment whatever
    it holds: a slash and a space are written as a browser asks for them."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(store, catalog, configs, "ebb/late one", (PASSED, PASSED), (PASSED, FAILED))
    page = _shown(tides)

    assert '<a href="/eval/run/ebb%2Flate%20one">ebb/late one: arm-a</a>' in page
    assert '<a href="/eval/run/ebb%2Flate%20one">ebb/late one: arm-b</a>' in page


def test_a_point_s_marks_cell_joins_what_tells_the_point_with_semicolons(
    tides: Site, tmp_path: Path
) -> None:
    """What tells a point — that its run is not finished, and each way it differs from the
    point before it in its series — stands in its row's last cell, one after another, a
    semicolon and a space between."""
    with opened(tmp_path, FakeClock(FIRST + timedelta(days=3))) as (store, catalog, configs):
        _tide(
            store,
            catalog,
            configs,
            "ebb-6",
            (PASSED, PASSED),
            (PASSED, FAILED),
            version="2.0",
            status="running",
            budget_json='{"max_tokens_per_trial": 500}',
            backend="openshell",
        )
    page = _shown(tides)

    said = {one[4]: one[-1] for one in _points(page)}
    assert [said[f"ebb-{number}: {arm}"] for number in (3, 6) for arm in (ARM_A, ARM_B)] == [
        "harness version 1.0 → 2.0",
        "",
        "incomplete; budget; sandbox backend docker → openshell",
        "incomplete; budget; sandbox backend docker → openshell",
    ]


def test_the_page_reads_a_run_that_stored_no_config_by_the_config_at_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run of the cohort that stored no config a report can read has its point judged by
    the config the app was given — its exclusion threshold of five percent, where the default
    is ten — and so marked unreliable: left out of the timeline, its row greyed and saying so,
    and drawn hollow where ``unreliable=1`` asks for it. By the default threshold it would be
    neither."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    path = write_eval_config(tmp_path)
    document: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["stats"]["max_excluded_share"] = 0.05
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    at_hand = load_eval_config(path)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(
            store, catalog, at_hand, "keen", (ARM_A,), status="finished", task_set=LONE, prompt=LONE
        )
        for epoch in range(20):
            kind = EXCLUDED if epoch < 2 else PASSED
            make_trial(store, "keen", ARM_A, TASK_ID, kind, epoch=epoch)
        nothing = catalog.put_blob(b"[]")
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = ? WHERE run_id = ?", (nothing, "keen"))
    with served(review_app(tmp_path, at_hand)) as running:
        reply = running.get(f"{TIDES}?cohort={LONE}:{LONE}")
        asked = running.get(f"{TIDES}?cohort={LONE}:{LONE}&unreliable=1")
    wide, _ = svg_of(asked.text)

    assert reply.status == 200
    assert [one[-1] for one in _points(reply.text)] == ["unreliable; drift alert; not drawn"]
    assert "<svg" not in reply.text, "the point is left out, and there is no other to draw"
    assert asked.status == 200
    assert [one[-1] for one in _points(asked.text)] == ["unreliable; drift alert"]
    assert ["point-hollow" in attr(one, "class").split() for one in tagged(wide, "mark")] == [True]


def test_the_runs_page_links_to_the_trends_page(site: Site) -> None:
    """Over its table of runs, the runs page links the trends page, right beside its link to
    the comparison of arms and after it."""
    assert (
        '<p><a href="/eval/compare">Compare arms</a></p>\n'
        '<p><a href="/eval/trends">Trends</a></p>\n' in site.get("/eval").text
    )


# --- the nav's link to the trends page -----------------------------------------------------------

_LINK = re.compile(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>\n')


def _nav_links(body: str) -> list[tuple[str, str, str]]:
    """The nav's links in order: where each goes, whether it is marked the current page, and
    its text."""
    (nav,) = re.findall(r"<nav[^>]*>(.*?)</nav>", body, re.S)
    return _LINK.findall(nav)


def test_the_nav_links_the_trends_page_after_compare_and_marks_it_on_that_page(waves: Site) -> None:
    """Where eval pages are served, the nav holds Review, Evals, Compare and then Trends, to
    /eval/trends. On the trends page that link alone is marked current, whatever its query;
    on any other page no link is marked but its own."""
    page = ' aria-current="page"'
    unmarked = [("/", "", "Review"), ("/eval/", "", "Evals"), ("/eval/compare", "", "Compare")]

    assert _nav_links(waves.get(TIDES).text) == unmarked + [("/eval/trends", page, "Trends")]
    assert _nav_links(
        waves.get(f"{TIDES}?cohort={TREND}:{TREND}&facet=harness").text
    ) == unmarked + [("/eval/trends", page, "Trends")]
    assert _nav_links(waves.get("/eval/").text) == [
        ("/", "", "Review"),
        ("/eval/", page, "Evals"),
        ("/eval/compare", "", "Compare"),
        ("/eval/trends", "", "Trends"),
    ]
    assert _nav_links(waves.get("/").text)[0] == ("/", page, "Review")


def test_without_an_eval_config_the_nav_holds_no_link_to_the_trends_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(tmp_path / CATALOG)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    with served(review_app(tmp_path, None)) as plain:
        body = plain.get("/").text

    assert "/eval/trends" not in body
    assert _nav_links(body) == [("/", ' aria-current="page"', "Review")]


# --- a version nobody recorded ----------------------------------------------------------------


UNKNOWN = "version unknown"
UNVERSIONED: tuple[tuple[str, dict[str, Any]], ...] = (  # four runs of one series
    ("known-1", {}),
    ("unknown-1", {"harness_version": ""}),
    ("unknown-2", {"harness_version": ""}),
    ("known-2", {}),
)


def _unversioned(tmp_path: Path) -> None:
    """Four finished runs of the trend cohort, one arm each: the first and the last on a
    harness of version 1.0, and the two between on one whose version nobody recorded."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        for run_id, fields in UNVERSIONED:
            _wave(clock, store, catalog, configs, run_id, {ARM_A: fields})


def test_a_point_whose_version_nobody_recorded_is_joined_to_no_point_and_names_the_change(
    site: Site, tmp_path: Path
) -> None:
    """A version nobody recorded is not a version two points can be alike in: a point whose
    version is unknown is joined neither to the point before it nor to the one after. The row
    of each point after the first names the change as it names any other, from a known version
    to an unknown one, between two unknown ones, and from an unknown one to a known one."""
    _unversioned(tmp_path)
    with opened(tmp_path) as (store, catalog, configs):
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_HARNESS, "m1")

    (series,) = found.series
    assert [one.run.run_id for one in series.moments] == [run_id for run_id, _ in UNVERSIONED]
    assert [(one.joined, one.differences) for one in series.moments] == [
        (True, ()),
        (False, ("harness version 1.0 → unknown",)),
        (False, ("harness version unknown",)),
        (False, ("harness version unknown → 1.0",)),
    ]


def test_two_points_on_one_recorded_version_are_joined_across_nothing_and_alike_as_before(
    site: Site, tmp_path: Path
) -> None:
    """Where every point knows its version the series is joined and cut as it was: alike
    versions are joined, and a change is named and cut."""
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "one", {ARM_A: {}})
        _wave(clock, store, catalog, configs, "two", {ARM_A: {}})
        _wave(clock, store, catalog, configs, "three", {ARM_A: {"harness_version": "2.0"}})
        _wave(clock, store, catalog, configs, "four", {ARM_A: {"harness_version": "2.0"}})
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_HARNESS, "m1")

    (series,) = found.series
    assert [(one.joined, one.differences) for one in series.moments] == [
        (True, ()),
        (True, ()),
        (False, ("harness version 1.0 → 2.0",)),
        (True, ()),
    ]


def test_the_trends_table_says_a_version_nobody_recorded_is_unknown(
    site: Site, tmp_path: Path
) -> None:
    """The table's column of harness versions says "version unknown" where none was recorded,
    the chart notes the point so by harness, and the marks name what tells each point from the
    one before it; no line is drawn across a point whose version is unknown, by model either."""
    _unversioned(tmp_path)
    for asked in (
        f"{TIDES}?cohort={TREND}:{TREND}&facet=harness&fixed=m1",
        f"{TIDES}?cohort={TREND}:{TREND}",
    ):
        page = site.get(asked)
        wide, _ = svg_of(page.text)

        assert page.status == 200
        assert [(one[3], one[-1]) for one in _points(page.text)] == [
            ("1.0", ""),
            (UNKNOWN, "harness version 1.0 → unknown"),
            (UNKNOWN, "harness version unknown"),
            ("1.0", "harness version unknown → 1.0"),
        ]
        assert tagged(wide, "trend") == [], "no line joins a point whose version is unknown"
    by_harness = site.get(f"{TIDES}?cohort={TREND}:{TREND}&facet=harness&fixed=m1").text
    assert [text_of(one) for one in tagged(svg_of(by_harness)[0], "chart-note")] == [
        "1.0",
        "unknown",
        "unknown",
        "1.0",
    ]


def test_the_baselines_note_names_the_held_facet_in_its_link(site: Site, tmp_path: Path) -> None:
    """A cohort that holds a baseline run, fetched without ``baselines=1``: the note's
    link to draw them keeps the facet the page holds — it does not say ``fixed=None``.
    Kills assay.web.eval_pages.x__trends_of__mutmut_144@1d322be5, whose mutant makes
    ``held`` None in that one link's query, so the drawn page loses the facet it held."""
    import json as json_module

    from assay.eval.store import EvalArm

    config = load_eval_config(tmp_path / "assay-eval.yaml")
    cohort = "sha256:" + "7" * 64
    names = [f"github:acme/drawn:{number}" for number in range(4)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store,
            cat,
            config,
            "with-1",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            make_trial(store, "with-1", ARM_A, name, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store,
            cat,
            config,
            "with-2",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            make_trial(store, "with-2", ARM_A, name, Outcome.FAILED_TESTS)
        store.create_run(
            run_id="with-base",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=cohort,
            prompt_hash=cohort,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json_module.dumps(
                {
                    "label": "a person",
                    "by": "hana",
                    "at": "2026-12-19T09:00:00+00:00",
                    "tasks": 4,
                    "passed": 4,
                }
            ),
        )
        store.add_arm(EvalArm("with-base", "human", HASH, "human", "", None, None, "human", "{}"))
    page = site.get(f"/eval/trends?cohort={cohort}:{cohort}&facet=model&fixed=fake").text
    assert "fixed=None" not in page
    assert "fixed=fake" in page
    assert "Draw the baselines</a>" in page
