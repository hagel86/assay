"""What the drift pages read from the arguments they are handed: the config at hand sets
the broken-share bound the list of runs and a run's Alerts panel hold the pages to, the
panel asks for the run's own group by id so no other group's candidates join its family,
and what the panel renders keeps the whole sentence and encodes the baseline's own id in
its link — a space before the colon stays, and a slash becomes %2F.

The mutants each test kills are named in its docstring, as the gate spells them.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace as dc_replace
from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW
from test_web_app import TOKEN, TOKEN_ENV, Site, build, served
from test_web_eval_pages import ARM_A, CATALOG, make_run, make_trial, review_app, write_eval_config
from test_web_eval_pages import site as site

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome


@pytest.fixture
def half(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog ``site`` is over, its eval config holding an exclusion
    bound of one half: what the pages read at hand when they read the config."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    loose = dc_replace(eval_config, stats=dc_replace(eval_config.stats, max_excluded_share=0.5))
    with served(review_app(tmp_path, loose)) as running:
        yield running


def test_the_pages_hold_the_bound_the_config_at_hand_sets(half: Site, tmp_path: Path) -> None:
    """A run holding three of its ten trials broken stands under the bound the config at
    hand sets — a half — and so badges nowhere and panels nothing; handed None the pages
    would read the tenth the default allows and the run would hold both. Kills
    assay.web.eval_pages.x_runs_page__mutmut_3, assay.web.eval_pages.x_answer__mutmut_12,
    assay.web.eval_pages.x__run_page__mutmut_59, assay.web.eval_drift.x_drift_ids__mutmut_2
    and assay.web.eval_drift.x_alerts_panel__mutmut_3, which hand None in the config's
    place."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    names = [f"github:acme/slack:{number}" for number in range(10)]
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        make_run(store, cat, config, "slack", (ARM_A,), status="finished")
        for number, name in enumerate(names):
            make_trial(
                store,
                "slack",
                ARM_A,
                name,
                Outcome.INFRA_ERROR if number < 3 else Outcome.PASSED,
            )
    page = half.get("/eval/").text
    assert "badge-drift" not in page
    run_page = half.get("/eval/run/slack").text
    assert '<h2 id="alerts">Alerts</h2>' not in run_page


def test_the_panel_of_a_run_reads_its_group_alone(site: Site, tmp_path: Path) -> None:
    """A run whose rise is an alert while its group alone is read — a family of one
    candidate, its adjusted p 0.0325 — holds no such alert once the whole store is read:
    the other group's rise of the same shape joins the family, Holm reads both at 0.065
    and the alert falls to a note the panel does not say. Kills
    assay.web.eval_drift.x_alerts_panel__mutmut_4 and
    assay.web.eval_drift.x_alerts_panel__mutmut_8, which drop the run's id and read all
    the groups instead of its own."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    torn = "sha256:" + "f" * 64  # the group whose rise alerts while it is read alone
    step = "sha256:" + "9" * 64  # the group whose rise joins the family
    names = [f"github:acme/family:{number}" for number in range(10)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "hush-1", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for name in names:
            make_trial(store, "hush-1", ARM_A, name, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "hush-2", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for number, name in enumerate(names):
            make_trial(
                store,
                "hush-2",
                ARM_A,
                name,
                Outcome.INFRA_ERROR if number < 5 else Outcome.PASSED,
            )
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "step-1", (ARM_A,), status="finished", task_set=step, prompt=step
        )
        for name in names:
            make_trial(store, "step-1", ARM_A, name, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "step-2", (ARM_A,), status="finished", task_set=step, prompt=step
        )
        for number, name in enumerate(names):
            make_trial(
                store,
                "step-2",
                ARM_A,
                # the same torn shape: its own rise joins the family Holm reads whole
                name,
                Outcome.INFRA_ERROR if number < 5 else Outcome.PASSED,
            )
    page = site.get("/eval/run/hush-2").text
    assert (
        '<th scope="row">infra_failure_drift</th>'
        '<td><a href="/eval/run/hush-1">hush-1</a></td>' in page
    )
    assert "adjusted p 0.0325" in page


def test_the_panel_encodes_the_slash_of_the_baseline_its_link_holds(
    site: Site, tmp_path: Path
) -> None:
    """A rise read against a baseline whose id holds a slash: the link's href holds the
    id percent-encoded whole, slash and all, where the encoder's own default would keep
    the slash raw. Kills assay.web.eval_drift.x_alerts_panel__mutmut_30, which drops the
    ``safe`` that keeps nothing."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    torn = "sha256:" + "b" * 64  # a task set of the pair's own
    names = [f"github:acme/slash:{number}" for number in range(10)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store,
            cat,
            config,
            "odd/one",
            (ARM_A,),
            status="finished",
            task_set=torn,
            prompt=torn,
        )
        for name in names:
            make_trial(store, "odd/one", ARM_A, name, Outcome.PASSED)
    clock.advance(timedelta(hours=1))
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "torn", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for number, name in enumerate(names):
            make_trial(
                store,
                "torn",
                ARM_A,
                name,
                Outcome.INFRA_ERROR if number < 5 else Outcome.PASSED,
            )
    page = site.get("/eval/run/torn").text
    assert '<a href="/eval/run/odd%2Fone">odd/one</a>' in page


def test_the_panel_keeps_the_space_before_the_colon_of_what_was_said(
    site: Site, tmp_path: Path
) -> None:
    """A run whose id begins with a space: what the alert said holds a space before the
    colon of the numbers, and the cut that takes the kind away takes only its own colon
    and the one space after it, so the id's space stays in the cell. Kills
    assay.web.eval_drift.x_alerts_panel__mutmut_17, which cuts at the first whitespace
    of any kind and takes the id's space with it."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    names = [f"github:acme/gap:{number}" for number in range(10)]
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        make_run(store, cat, config, " gap", (ARM_A,), status="finished")
        for number, name in enumerate(names):
            make_trial(
                store,
                " gap",
                ARM_A,
                name,
                Outcome.INFRA_ERROR if number < 5 else Outcome.PASSED,
            )
    page = site.get("/eval/run/%20gap").text
    assert (
        "<td> gap:arm-a holds 50% of its trials broken, over the 10% the config allows</td>" in page
    )
