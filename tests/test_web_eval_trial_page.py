"""A trial's page of the eval runs, to the letter.

Where `test_web_eval_pages` drives every eval page, these tests hold one page's own
behaviour exactly: its title and the way back to the run, the headings and order of what
the run kept, the run and arm a link encodes, the not-found pages on the way to it, and
the arm a comparison names as the better one.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from test_edit_statement import TASK_ID
from test_web_app import TOKEN, TOKEN_ENV, Site, build, served
from test_web_eval_pages import (
    AGENT_ERROR,
    ARM_A,
    ARM_B,
    CATALOG,
    RUN,
    _block,
    _cells,
    eval_runs,
    make_run,
    make_trial,
    reported,
    review_app,
    trial_path,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog of ``test_web_app``, serving the eval runs stored in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / CATALOG, eval_config)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def _said_path(run: str, arm: str, task: str, epoch: str) -> str:
    """A trial's path whose parts are spelled as this test needs them."""
    quoted = (quote(one, safe="") for one in (run, arm, task))
    return f"/eval/run/{next(quoted)}/trial/{next(quoted)}/{next(quoted)}/{epoch}"


def test_a_trial_s_page_is_titled_with_the_trial_and_links_back_to_its_run(site: Site) -> None:
    heading = f"Trial {ARM_A} of {TASK_ID} at epoch 0"

    page = site.get(trial_path())

    assert page.status == 200
    assert f"<title>assay review – {heading}</title>" in page.text, page.text[:400]
    assert (
        '<a href="/">Review</a>\n<a href="/eval/">Evals</a>\n'
        '<a href="/eval/compare">Compare</a>\n<a href="/eval/trends">Trends</a>\n</nav>\n'
        '<main id="main" tabindex="-1">\n'
        f'<a href="/eval/run/{RUN}">{RUN}</a>\n<h1>{heading}</h1>'
    ) in page.text, page.text[:600]
    assert f'<dt>Run</dt><dd><a href="/eval/run/{RUN}">{RUN}</a></dd>' in page.text


def test_what_the_run_kept_is_headed_patch_grade_log_and_transcript_in_that_order(
    site: Site,
) -> None:
    page = site.get(trial_path()).text

    assert '<h2>Patch</h2>\n<pre id="patch">' in page, page[:600]
    assert '</pre>\n<h2>Grade log</h2>\n<pre id="grade-log">' in page, page[:900]
    assert '</pre>\n<h2>Transcript</h2>\n<pre id="transcript">' in page, page[:1200]


def test_the_agent_log_of_a_trial_that_is_no_infra_error_is_headed_agent_log(
    site: Site, tmp_path: Path
) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "logged-2026-12-10", (ARM_A,))
        make_trial(
            store,
            "logged-2026-12-10",
            ARM_A,
            TASK_ID,
            Outcome.FAILED_TESTS,
            agent_log_ref=catalog.put_blob(AGENT_ERROR.encode("utf-8")),
        )

    page = site.get(trial_path("logged-2026-12-10")).text

    assert '<h2>Agent log</h2>\n<pre id="agent-log">' in page, page[:600]
    assert _block(page, "agent-log") == AGENT_ERROR, _block(page, "agent-log")


def test_an_agent_log_that_cannot_be_read_is_said_so(site: Site, tmp_path: Path) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "torn-agent-2026-12-10", (ARM_A,))
        make_trial(
            store,
            "torn-agent-2026-12-10",
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_log_ref="sha256:" + "0" * 64,
        )

    page = site.get(trial_path("torn-agent-2026-12-10")).text

    assert "<p>The agent log stored for this trial cannot be read.</p>" in page, page[:900]


def test_a_trial_s_links_encode_the_run_the_arm_and_the_task(site: Site, tmp_path: Path) -> None:
    run_id, arm_id = "slip/2026-12-10", "sl/arm"
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, run_id, (arm_id,))
        make_trial(store, run_id, arm_id, TASK_ID, Outcome.PASSED)
    href = (
        f"/eval/run/{quote(run_id, safe='')}/trial/{quote(arm_id, safe='')}"
        f"/{quote(TASK_ID, safe='')}/0"
    )

    run_page = site.get(f"/eval/run/{quote(run_id, safe='')}")
    trial_page = site.get(trial_path(run_id, arm_id, TASK_ID))

    assert run_page.status == 200 and trial_page.status == 200
    assert f'<a href="{href}">{TASK_ID}</a>' in run_page.text, run_page.text[:900]
    assert (
        f'</nav>\n<main id="main" tabindex="-1">\n'
        f'<a href="/eval/run/{quote(run_id, safe="")}">{run_id}</a>\n<h1>'
    ) in trial_page.text
    assert f'<dt>Run</dt><dd><a href="/eval/run/{quote(run_id, safe="")}">{run_id}</a></dd>' in (
        trial_page.text
    )


def test_a_trial_s_not_found_pages_are_titled_not_found(site: Site) -> None:
    for path in (
        _said_path(RUN, ARM_A, TASK_ID, "x"),
        _said_path("no-such-run", ARM_A, TASK_ID, "0"),
        _said_path(RUN, "no-such-arm", TASK_ID, "0"),
    ):
        reply = site.get(path)

        assert reply.status == 404, path
        assert "<h1>Not found</h1>" in reply.text, path
        assert "<title>assay review – Not found</title>" in reply.text, path


def test_a_pair_with_a_winner_names_the_arm_that_is_better(site: Site, tmp_path: Path) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "sweep-2026-12-06", (ARM_A, ARM_B), status="finished")
        for number in range(8):
            task = f"github:acme/sweep:{number}"
            make_trial(store, "sweep-2026-12-06", ARM_A, task, Outcome.PASSED)
            make_trial(store, "sweep-2026-12-06", ARM_B, task, Outcome.FAILED_TESTS)
    chosen = [f"sweep-2026-12-06:{ARM_A}", f"sweep-2026-12-06:{ARM_B}"]
    query = "&".join("arm=" + quote(one, safe="") for one in chosen)

    page = site.get("/eval/compare?" + query)
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    (pair,) = json.loads(printed)["comparisons"]

    assert pair["better"] is not None, printed
    assert pair["verdict"] in ("better", "better_but_underpowered"), printed
    (row,) = _cells(page.text, "<h2>Pairs</h2>")
    assert row[3] == pair["better"] == "sweep-2026-12-06:arm-a", (row[3], pair["better"])
    assert row[2] == pair["verdict"], (row[2], pair["verdict"])
