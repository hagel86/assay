"""What the eval run pages are titled and flagged, what a run without trials says, which config
a page's report is read by, and how the app hands its paths out and scrubs what it shows.

The existing eval page tests read a page's tables and blocks; these pin the frame around them:
the ``<title>`` and the ``<h1>`` of every eval answer, the run's flags, the config at hand
behind a report, and the review config's own credential on the eval pages.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, served, shown
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    HASH,
    RUN,
    _block,
    _terms,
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
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome

TORN = b"\xff\xfe <not text>"  # bytes that are no UTF-8 text, as a run may keep a patch
_INCOMPLETE = '<p class="flag">The run is incomplete.</p>\n'
_UNRELIABLE = '<p class="warning">The report is unreliable.</p>\n'


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog of ``test_web_app``, serving the eval runs stored in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / CATALOG, eval_config)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def make_run_without_stats(
    store: EvalStore,
    catalog: FileCatalog,
    run_id: str,
    arms: tuple[str, ...],
    *,
    status: str = "running",
) -> None:
    """A run as ``make_run`` makes one, whose stored config is an empty document: a report of
    it is read by the config the app was given, its own saying nothing of the statistics."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(b"{}"),
        task_set_hash=HASH,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for number, arm_id in enumerate(arms, start=1):
        store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, f"m{number}", "{}"))
    if status != "running":
        store.set_run_status(run_id, status)


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over a catalog whose one finished trial kept a patch that is no UTF-8 text and a
    grade log quoting the review config's own token: no page may show either raw."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, RUN, (ARM_A,), status="finished")
        make_trial(
            store,
            RUN,
            ARM_A,
            TASK_ID,
            Outcome.FAILED_TESTS,
            patch_ref=catalog.put_blob(TORN),
            grade_log_ref=catalog.put_blob(f"the token is {TOKEN} <script>x</script>\n".encode()),
        )
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


@pytest.fixture
def judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Site, Path]]:
    """The app over an eval config that holds the runs to an exclusion share of one half, and
    a run of it whose own stored config says nothing of the share: its report is read by the
    config the app was given."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    path = write_eval_config(tmp_path)
    document: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    stats: dict[str, Any] = document["stats"]
    stats["max_excluded_share"] = 0.5
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    eval_config = load_eval_config(path)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run_without_stats(store, catalog, RUN, (ARM_A,), status="finished")
        make_trial(store, RUN, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, RUN, ARM_A, OTHER, Outcome.INFRA_ERROR)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running, path


# --- what a page is titled, and the flags it holds ------------------------------------------------


def test_the_runs_page_is_titled_eval_runs(site: Site) -> None:
    page = site.get("/eval/")

    assert page.status == 200
    assert "<title>assay review – Eval runs</title>" in page.text
    assert "<h1>Eval runs</h1>" in page.text


def test_a_run_that_is_not_stored_is_said_not_found_with_its_name(site: Site) -> None:
    reply = site.get("/eval/run/no-such-run")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "No eval run is stored for no-such-run." in reply.text


def test_a_run_page_is_titled_after_its_run_and_holds_its_flags(site: Site) -> None:
    page = site.get(f"/eval/run/{RUN}")

    assert page.status == 200
    assert "<title>assay review – Run night-2026-12-09</title>" in page.text
    assert "<h1>Run night-2026-12-09</h1>" in page.text
    assert '<p class="flag">The run is incomplete.</p>' in page.text
    assert '<p class="warning">The report is unreliable.</p>' in page.text
    assert "XXXX" not in page.text, "the page holds text none of the page's templates sets"


def test_a_run_page_that_is_both_incomplete_and_unreliable_says_so_in_that_order(
    site: Site,
) -> None:
    page = site.get(f"/eval/run/{RUN}").text

    assert "</dl>\n" + _INCOMPLETE + _UNRELIABLE + "<h2>Arms</h2>" in page


@pytest.mark.parametrize(
    ("status", "outcome", "flags"),
    [
        ("finished", Outcome.PASSED, ""),
        ("running", Outcome.PASSED, _INCOMPLETE),
        ("finished", Outcome.INFRA_ERROR, _UNRELIABLE),
    ],
)
def test_a_run_page_says_of_a_run_exactly_what_is_wrong_with_it_and_nothing_else(
    site: Site, tmp_path: Path, status: str, outcome: Outcome, flags: str
) -> None:
    """A run of one trial, by what is wrong with it: nothing between its facts and its arms
    where it is finished and its trial counts; only that it is incomplete where it is not
    finished; only that its report is unreliable where its one trial was excluded."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "one-2026-12-10", (ARM_A,), status=status)
        make_trial(store, "one-2026-12-10", ARM_A, TASK_ID, outcome)
    page = site.get("/eval/run/one-2026-12-10").text

    assert "</dl>\n" + flags + "<h2>Arms</h2>" in page
    assert "XXXX" not in page, "the page holds text none of the page's templates sets"


def test_a_run_with_no_trial_says_so_instead_of_a_table(site: Site, tmp_path: Path) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        make_run(EvalStore(catalog), catalog, config, "empty-2026-12-10", (ARM_A,))
    page = site.get("/eval/run/empty-2026-12-10")

    assert page.status == 200
    assert "<title>assay review – Run empty-2026-12-10</title>" in page.text
    assert "<h1>Run empty-2026-12-10</h1>" in page.text
    assert "<h2>Trials</h2>\n<p>No trial is stored for this run.</p>" in page.text
    assert "<th>Epoch</th>" not in page.text


def test_a_run_whose_own_config_says_nothing_of_the_share_is_read_by_the_config_at_hand(
    judged: tuple[Site, Path],
) -> None:
    app, config_path = judged
    page = app.get(f"/eval/run/{RUN}")

    assert page.status == 200
    assert '<p class="warning">The report is unreliable.</p>' not in page.text
    assert ["Max excluded share", "50.0%"] in _terms(page.text)
    assert _block(page.text, "report-json") == reported(config_path, "report", RUN)


# --- how the app hands a path to its pages --------------------------------------------------------


def test_an_eval_page_answers_a_get_and_says_read_only_to_anything_else(site: Site) -> None:
    reply = site.post("/eval/", {"reviewer": "hana"})

    assert reply.status == 405
    assert reply.headers.get("allow") == "GET"
    assert "<title>assay review – Read-only</title>" in reply.text
    assert "<h1>Read-only</h1>" in reply.text
    assert "These pages are read-only: they answer a GET and nothing else." in reply.text


def test_without_an_eval_config_an_eval_page_is_said_not_found(tmp_path: Path) -> None:
    with served(review_app(tmp_path, None)) as plain:
        reply = plain.get("/eval/")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "No eval config was given: start the app with --eval-config FILE." in reply.text


def test_an_eval_catalog_that_cannot_be_read_is_said_not_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    evaled = tmp_path / "evaled"
    evaled.mkdir()
    (evaled / "catalog.sqlite").write_bytes(b"not a database" * 100)
    eval_config = load_eval_config(write_eval_config(tmp_path, catalog=evaled))
    with served(review_app(tmp_path, eval_config)) as broken:
        reply = broken.get("/eval/")

    assert reply.status == 500
    assert "<title>assay review – Not built</title>" in reply.text
    assert "<h1>Not built</h1>" in reply.text
    assert "The eval catalog could not be read: " in reply.text
    assert "file is not a database" in reply.text
    assert "Traceback" not in reply.text


# --- what a page decodes, and what it scrubs ------------------------------------------------------


def test_what_an_eval_page_holds_is_scrubbed_of_the_review_config_s_credential_too(
    kept: Site,
) -> None:
    page = kept.get(trial_path(RUN, ARM_A, TASK_ID))

    assert page.status == 200
    assert TOKEN not in page.text
    assert "the token is *** " in page.text
    assert shown("<script>x</script>") in page.text


def test_a_kept_patch_that_is_no_utf_8_text_is_shown_with_its_bytes_replaced(kept: Site) -> None:
    page = kept.get(trial_path(RUN, ARM_A, TASK_ID))

    assert page.status == 200
    assert _block(page.text, "patch") == TORN.decode("utf-8", "replace")
