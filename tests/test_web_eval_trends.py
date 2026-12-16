"""A cohort's runs over time, by model or by harness: the series ``assay.eval.metrics.trends``
assembles, the timeline ``assay.web.charts.timeline`` draws of them, and the trends page that
holds both — its form, what it refuses, and what it reads.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site
from test_web_eval_compare_page import THIRD
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    make_run,
    make_trial,
    site,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.metrics import BY_HARNESS, BY_MODEL, trends
from assay.eval.store import EvalStore
from assay.types import Outcome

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
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "still-1", {ARM_A: {}}, **first)
        _wave(clock, store, catalog, configs, "still-2", {ARM_A: second.pop("arm", {})}, **second)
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
