"""How far each eval run got, as the runs table and the run page show it: a progress bar of
the trials that finished over all the trials planned, beside the words that say the same —
and those words name the bar, as a label names what it is for.

The numbers are the store's own, read from ``RunStatus``: a trial counts as finished when
its status is ``done``, whatever it ended in — passed, failed, errored, or excluded from a
report.
"""

from __future__ import annotations

import html
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

from hypothesis import given, settings
from hypothesis import strategies as st
from test_edit_statement import TASK_ID
from test_web_app import OTHER, Site
from test_web_eval_pages import ARM_A, CATALOG, RUN, _made, make_run, make_trial
from test_web_eval_pages import site as site  # the fixture: pytest resolves it from this module
from test_web_every_page import forbidden

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore, RunStatus
from assay.types import Outcome
from assay.web.eval_pages import _how_far, _progress
from assay.web.pages import Pen

NIGHT = "5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; 1 pending"


def bar(done: int, planned: int, words: str) -> str:
    """A run's progress as a page holds it: the bar, then the words that name it."""
    bar = f'<progress value="{done}" max="{planned}"></progress>'
    return f'<label class="progress">{bar}{words}</label>'


def test_the_runs_table_shows_how_far_each_run_got_beside_the_words_that_say_it(
    site: Site,
) -> None:
    page = site.get("/eval/").text

    assert f"<td>{bar(4, 5, NIGHT)}</td>" in page, page[:900]
    assert f"<td>{bar(1, 1, '1 trial: 1 passed')}</td>" in page, page[:900]


def test_a_run_page_says_how_far_it_got(site: Site) -> None:
    page = site.get(f"/eval/run/{RUN}").text

    assert f"<dt>Trials</dt><dd>{bar(4, 5, NIGHT)}</dd>" in page, page[:900]


def test_an_empty_run_a_partial_one_and_one_whose_trials_errored_are_each_shown_as_they_are(
    site: Site, tmp_path: Path
) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "empty-run", (ARM_A,), status="finished")
        make_run(store, catalog, config, "partial-run", (ARM_A,))
        make_trial(store, "partial-run", ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, "partial-run", ARM_A, OTHER, None)
        make_run(store, catalog, config, "errored-run", (ARM_A,), status="finished")
        make_trial(store, "errored-run", ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(
            store,
            "errored-run",
            ARM_A,
            OTHER,
            Outcome.INFRA_ERROR,
            error_code="sandbox_unavailable",
        )
        make_trial(
            store, "errored-run", ARM_A, "github:acme/gone:1", Outcome.GRADER_ERROR, error_code="x"
        )
        made = {run.run_id: _made(run) for run in store.list_runs()}

    page = site.get("/eval/").text

    # a trial that errored finished; a run with nothing planned is 0 over 0. The errored
    # run holds two broken trials of its three — over the tenth the config allows — so
    # the drift reader alerts it and the list of runs badges its row.
    badge = '<span class="badge badge-drift">drift</span>'
    for run_id, status, done, planned, words, drifts in (
        ("empty-run", "finished", 0, 0, "0 trials", False),
        ("partial-run", "running", 1, 2, "2 trials: 1 passed; 1 pending", False),
        (
            "errored-run",
            "finished",
            3,
            3,
            "3 trials: 1 grader_error, 1 infra_error, 1 passed",
            True,
        ),
    ):
        row = (
            f'<tr><td><a href="/eval/run/{run_id}">{run_id}</a></td><td>{made[run_id]}</td>'
            f"<td>{status}</td>"
            f'<td><a href="/eval/compare?{urlencode({"arm": f"{run_id}:arm-a"})}">'
            f"arm-a (m1)</a>{' ' + badge if drifts else ''}</td>"
            f'<td class="num">{planned}</td><td>{bar(done, planned, words)}</td></tr>'
        )
        assert row in page, page[:900]


# --- the numbers, from RunStatus ---------------------------------------------------------

STATUSES = ("done", "pending", "running", "queued", "blocked")


def test_the_bar_is_the_finished_trials_over_every_planned_one_whatever_they_ended_in(
    site: Site,
) -> None:
    status = status_of(site)

    assert dict(status.by_status) == {"done": 4, "pending": 1}
    assert _progress(Pen(()), status) == bar(4, 5, NIGHT)
    # nothing planned is 0 over 0; a status other than done is planned and not finished
    assert _progress(Pen(()), replace(status, by_status={}, by_outcome={})) == bar(0, 0, "0 trials")
    waiting = replace(status, by_status={"done": 2, "running": 1, "queued": 3})
    assert _progress(Pen(()), waiting) == bar(
        2,
        6,
        "6 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; 3 queued, 1 running",
    )


def status_of(site: Site) -> RunStatus:
    """What the store says of the eval run ``RUN``, from the catalog the eval pages read."""
    config = site.app.eval_config
    assert config is not None, "the site has an eval config"
    with FileCatalog(config.catalog_path()) as catalog:
        return EvalStore(catalog).run_status(RUN)


def test_whatever_the_counts_the_bar_is_the_done_over_the_sum_and_never_past_its_max(
    site: Site,
) -> None:
    """Any counts at all: the bar's value is the trials whose status is done, its max the sum
    over every status, and the value never passes the max. The words beside it are the ones
    the run's trials were always read in."""
    run = status_of(site)

    @given(
        by_status=st.dictionaries(
            st.sampled_from(STATUSES), st.integers(min_value=0, max_value=1000), max_size=5
        )
    )
    @settings(max_examples=200)
    def law(by_status: dict[str, int]) -> None:
        status = replace(run, by_status=by_status)

        shown = _progress(Pen(()), status)

        done, planned = by_status.get("done", 0), sum(by_status.values())
        assert 0 <= done <= planned
        assert shown.count("<progress") == 1
        assert f'<progress value="{done}" max="{planned}"></progress>' in shown
        assert shown.endswith(f"</progress>{_how_far(status)}</label>")

    law()


HOSTILE_STATUS = '<img src=x onerror="alert(1)">'
HOSTILE_OUTCOME = '" onmouseover="alert(1)'


def test_a_status_or_outcome_no_enum_knows_is_shown_escaped_and_names_no_attribute(
    site: Site,
) -> None:
    """The words beside the bar are read out of the catalog, as whatever text a damaged one
    holds: they are escaped as every value a page shows is, and open nothing."""
    damaged = replace(
        status_of(site), by_status={HOSTILE_STATUS: 1, "done": 1}, by_outcome={HOSTILE_OUTCOME: 1}
    )

    shown = _progress(Pen(()), damaged)

    assert forbidden(shown) == [], forbidden(shown)
    words = "2 trials: 1 " + HOSTILE_OUTCOME + "; 1 " + HOSTILE_STATUS
    assert (
        '<label class="progress"><progress value="1" max="2"></progress>'
        + html.escape(words, quote=True)
        + "</label>"
        == shown
    ), shown
