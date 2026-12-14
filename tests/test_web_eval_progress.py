"""How far each eval run got, as the runs table and the run page show it: a progress bar of
the trials that finished over all the trials planned, beside the words that say the same —
and those words name the bar, as a label names what it is for.

The numbers are the store's own, read from ``RunStatus``: a trial counts as finished when
its status is ``done``, whatever it ended in — passed, failed, errored, or excluded from a
report.
"""

from __future__ import annotations

from pathlib import Path

from test_edit_statement import TASK_ID
from test_web_app import OTHER, Site
from test_web_app import site as site  # the fixture: pytest resolves it from this module
from test_web_eval_pages import ARM_A, CATALOG, RUN, make_run, make_trial

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome

NIGHT = "5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; 1 pending"


def bar(done: int, planned: int, words: str) -> str:
    """A run's progress as a page holds it: the bar, then the words that name it."""
    return f'<label><progress value="{done}" max="{planned}"></progress> {words}</label>'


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

    page = site.get("/eval/").text

    # a trial that errored finished; a run with nothing planned is 0 over 0
    for run_id, status, done, planned, words in (
        ("empty-run", "finished", 0, 0, "0 trials"),
        ("partial-run", "running", 1, 2, "2 trials: 1 passed; 1 pending"),
        ("errored-run", "finished", 3, 3, "3 trials: 1 grader_error, 1 infra_error, 1 passed"),
    ):
        row = (
            f'<tr><td><a href="/eval/run/{run_id}">{run_id}</a></td><td>{status}</td>'
            f"<td>arm-a (m1)</td><td>{bar(done, planned, words)}</td></tr>"
        )
        assert row in page, page[:900]
