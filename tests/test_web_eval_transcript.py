"""What a trial's page holds: its transcript, what the agent printed, and how it is said.

The transcript is rendered as ``assay eval replay`` prints it, a cut says so, a missing or
unreadable log is said under its section's own name, and the page opens with the way back.
The tests serve the same app ``test_web_eval_pages`` serves and, where a piece is a
behaviour on its own, exercise it directly.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from test_edit_statement import TASK_ID
from test_web_app import TOKEN, TOKEN_ENV, Site, build, item, served, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    EVENTS,
    NO_RECORD,
    RUN,
    STDOUT,
    _block,
    _compare_path,
    eval_runs,
    make_run,
    make_trial,
    replayed,
    reported,
    review_app,
    trial_path,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.replay import store_transcript, transcript_lines
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig, ReplaySpec, StatsSpec
from assay.types import Outcome
from assay.web.eval_pages import _as_printed, _head
from assay.web.pages import Pen


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog of ``test_web_eval_pages``, serving the eval runs in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / CATALOG, eval_config)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


SIX = tuple(f"six-{number}" for number in range(1, 7))  # arm-a passes all but the fifth


def _two_arm_run(store: EvalStore, catalog: FileCatalog, config: EvalConfig, run_id: str) -> None:
    """A finished run of two arms over six tasks, whose per-task differences are five ones
    and a zero: enough for an interval that tells resample counts apart."""
    make_run(store, catalog, config, run_id, (ARM_A, ARM_B), status="finished")
    for number, task in enumerate(SIX, start=1):
        passed = Outcome.FAILED_TESTS if number == 5 else Outcome.PASSED
        make_trial(store, run_id, ARM_A, task, passed)
        make_trial(store, run_id, ARM_B, task, Outcome.FAILED_TESTS)


# --- what a script is answered with --------------------------------------------------------------


def test_the_runs_page_answers_eval_without_the_trailing_slash(site: Site) -> None:
    """``/eval`` is the runs page itself, not a refusal: both spellings name it."""
    reply = site.get("/eval")

    assert reply.status == 200
    assert "<h1>Runs</h1>" in reply.text
    assert '<a href="/eval/compare">Compare arms</a>' in reply.text
    assert "No such page." not in reply.text


def test_an_eval_path_that_is_no_page_is_refused_under_the_name_not_found(site: Site) -> None:
    """A path that is no eval page is a 404 titled Not found, saying there is no such page."""
    reply = site.get("/eval/nothing")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>\n<p>No such page.</p>" in reply.text


def test_a_trial_path_with_an_empty_run_segment_names_no_page(site: Site) -> None:
    """``/eval/run//trial/…`` carries no run, so it is no page at all, not a trial's."""
    reply = site.get("/eval/run//trial/arm-a/x/0")

    assert reply.status == 404
    assert "<h1>Not found</h1>\n<p>No such page.</p>" in reply.text
    assert "No such trial" not in reply.text


# --- the way back, and where a page's numbers come from ------------------------------------------


def test_a_run_page_s_head_names_the_run_and_the_way_back(site: Site) -> None:
    """A run page opens with the way back, its name as it was asked for, and links to its
    trials and the statements they were planned against."""
    page = site.get(f"/eval/run/{RUN}")

    assert page.status == 200
    assert (
        '<a href="/">Review</a>\n'
        '<a href="/eval/">Evals</a>\n'
        '<a href="/eval/compare">Compare</a>\n'
        '<a href="/eval/trends">Trends</a>\n'
        '</nav>\n<main id="main" tabindex="-1">\n'
        '<a href="/eval/compare">Compare arms</a>\n'
        f"<h1>Run {RUN}</h1>\n"
    ) in page.text
    assert trial_path(RUN, ARM_A, TASK_ID) in page.text
    assert f"{item(TASK_ID)}/statement/" in page.text


def test_a_trial_page_s_head_links_back_to_its_run(site: Site) -> None:
    """A trial page's crumbs end in its run, and its title says which trial it is."""
    page = site.get(trial_path(RUN, ARM_A, TASK_ID))

    assert page.status == 200
    assert (
        '<a href="/">Review</a>\n'
        '<a href="/eval/">Evals</a>\n'
        '<a href="/eval/compare">Compare</a>\n'
        '<a href="/eval/trends">Trends</a>\n'
        '</nav>\n<main id="main" tabindex="-1">\n'
        f'<a href="/eval/run/{RUN}">{RUN}</a>\n'
        f"<h1>Trial {ARM_A} of {TASK_ID} at epoch 0</h1>\n"
    ) in page.text


def test_a_compare_page_reads_the_resamples_a_run_stored(site: Site, tmp_path: Path) -> None:
    """A run is read by the stats its stored config holds: one that stored seven bootstrap
    resamples is compared with seven, not with the config at hand's fifty."""
    config_path = tmp_path / "assay-eval.yaml"
    stored = replace(load_eval_config(config_path), stats=StatsSpec(seed=11, bootstrap=7))
    chosen = ("narrow-e:arm-a", "narrow-e:arm-b")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        _two_arm_run(EvalStore(catalog), catalog, stored, "narrow-e")
    page = site.get(_compare_path(*chosen))

    assert page.status == 200
    assert _block(page.text, "compare-json") == reported(config_path, "compare", *chosen)


def test_a_run_that_stored_no_config_is_judged_by_the_config_at_hand(
    site: Site, tmp_path: Path
) -> None:
    """A run whose stored config holds nothing usable is read by the config at hand, not by
    the default: fifty bootstrap resamples here, on its run page and in a comparison."""
    config_path = tmp_path / "assay-eval.yaml"
    chosen = ("rough-f:arm-a", "rough-f:arm-b")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        _two_arm_run(EvalStore(catalog), catalog, load_eval_config(config_path), "rough-f")
        nothing_usable = catalog.put_blob(b"{}")
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_blob = ? WHERE run_id = ?", (nothing_usable, "rough-f")
            )
    compared = site.get(_compare_path(*chosen))
    run = site.get("/eval/run/rough-f")

    assert compared.status == 200
    assert _block(compared.text, "compare-json") == reported(config_path, "compare", *chosen)
    assert run.status == 200
    assert _block(run.text, "report-json") == reported(config_path, "report", "rough-f")


# --- what a trial kept none of, or cannot read ---------------------------------------------------


def test_what_a_trial_kept_none_of_is_said_under_the_thing_s_name(site: Site) -> None:
    """Each section of a trial's page is titled with what it holds, none of them a bare
    ``None``."""
    pending = site.get(trial_path(RUN, ARM_A, NO_RECORD)).text
    grader = site.get(trial_path(RUN, ARM_B, TASK_ID)).text

    for said in (
        "<h2>Patch</h2>\n<p>No patch is stored for this trial.</p>",
        "<h2>Grade log</h2>\n<p>No grade log is stored for this trial.</p>",
        "<h2>Transcript</h2>\n<p>No transcript is stored for this trial.</p>",
    ):
        assert said in pending, said
    assert "<h2>Patch</h2>\n<p>No patch is stored for this trial.</p>" in grader
    assert ('<h2>The grader\'s error</h2>\n<pre id="grade-log">') in grader


def test_a_kept_text_that_cannot_be_read_is_said_under_the_thing_s_name(
    site: Site, tmp_path: Path
) -> None:
    """A blob that is gone is said so under its section's own title, not a traceback."""
    nowhere = "sha256:" + "0" * 64
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, load_eval_config(tmp_path / "assay-eval.yaml"), "torn-a", (ARM_A,))
        make_trial(
            store,
            "torn-a",
            ARM_A,
            TASK_ID,
            Outcome.FAILED_TESTS,
            patch_ref=nowhere,
            grade_log_ref=nowhere,
        )
    page = site.get(trial_path("torn-a", ARM_A, TASK_ID)).text

    patch = "<h2>Patch</h2>\n<p>The patch stored for this trial cannot be read.</p>"
    grade = "<h2>Grade log</h2>\n<p>The grade log stored for this trial cannot be read.</p>"
    assert patch in page
    assert grade in page


def test_a_transcript_that_cannot_be_read_is_said_under_its_name(
    site: Site, tmp_path: Path
) -> None:
    """A transcript that is no event list, and a stream whose blob is gone, are each said
    so, the stream under its own name."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, load_eval_config(tmp_path / "assay-eval.yaml"), "torn-b", (ARM_A,))
        torn = make_trial(store, "torn-b", ARM_A, TASK_ID, Outcome.PASSED)
        store.put_artifact(torn.trial_id, "transcript", b"this line is no event\n")
        store.put_artifact(torn.trial_id, "agent_stderr", b"kept once\n")
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_artifacts SET blob_ref = ? WHERE trial_id = ? AND kind = ?",
                ("sha256:" + "0" * 64, torn.trial_id, "agent_stderr"),
            )
    page = site.get(trial_path("torn-b", ARM_A, TASK_ID)).text

    unreadable = "<h2>Transcript</h2>\n<p>The transcript stored for this trial cannot be read.</p>"
    assert unreadable in page
    assert "<h3>Standard error</h3>\n<p>What was printed cannot be read.</p>" in page


# --- the transcript, and what the agent printed --------------------------------------------------


def test_what_the_agent_printed_is_shown_stream_by_stream_in_kept_order(
    site: Site, tmp_path: Path
) -> None:
    """Each stream is shown under its own name, the stderr first (the kinds sort so), and
    nothing stands between two blocks."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(
            store, catalog, load_eval_config(tmp_path / "assay-eval.yaml"), "quiet-c", (ARM_A,)
        )
        quiet = make_trial(store, "quiet-c", ARM_A, TASK_ID, Outcome.PASSED)
        store_transcript(
            store,
            quiet.trial_id,
            outcome=Outcome.PASSED,
            stdout=STDOUT,
            stderr="a warning\n",
            replay=ReplaySpec(),
        )
    page = site.get(trial_path("quiet-c", ARM_A, TASK_ID))

    assert page.status == 200
    assert (
        "<h3>Standard error</h3>\n"
        '<pre id="stderr">a warning\n</pre>\n'
        "<h3>Standard output</h3>\n"
        f'<pre id="stdout">{shown(STDOUT)}</pre>\n'
    ) in page.text


def test_a_transcript_of_a_trial_that_kept_no_patch_says_the_patch_is_none(
    site: Site, tmp_path: Path
) -> None:
    """The transcript is rendered as ``assay eval replay`` prints it, under its own name,
    and a trial that kept no patch says so at its foot."""
    config_path = tmp_path / "assay-eval.yaml"
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, load_eval_config(config_path), "bare-d", (ARM_A,))
        bare = make_trial(store, "bare-d", ARM_A, TASK_ID, Outcome.PASSED)
        store_transcript(
            store,
            bare.trial_id,
            outcome=Outcome.PASSED,
            stdout=STDOUT,
            stderr="",
            replay=ReplaySpec(),
            events=EVENTS,
        )
    page = site.get(trial_path("bare-d", ARM_A, TASK_ID))

    assert page.status == 200
    assert '<h2>Transcript</h2>\n<pre id="transcript">' in page.text
    printed = replayed(config_path, "bare-d", TASK_ID, ARM_A)
    assert "patch: none" in printed
    assert _block(page.text, "transcript") == printed


def test_a_transcript_that_was_cut_says_so_where_replay_says_it(site: Site, tmp_path: Path) -> None:
    """A transcript cut to the cap is rendered with the notice a cut carries, exactly as
    ``assay eval replay`` prints it."""
    config_path = tmp_path / "assay-eval.yaml"
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, load_eval_config(config_path), "cut-e", (ARM_A,))
        cut = make_trial(store, "cut-e", ARM_A, TASK_ID, Outcome.PASSED)
        store.put_artifact(
            cut.trial_id, "transcript", b"".join(transcript_lines(EVENTS)), truncated=True
        )
    page = site.get(trial_path("cut-e", ARM_A, TASK_ID))

    assert page.status == 200
    printed = replayed(config_path, "cut-e", TASK_ID, ARM_A)
    assert "(transcript truncated: later events were not kept)" in printed
    assert _block(page.text, "transcript") == printed


# --- pieces on their own -------------------------------------------------------------------------


def test_a_head_joins_its_crumbs_one_a_line() -> None:
    """A page's head holds each crumb on a line of its own, then the title: two crumbs stand
    one after the other, with nothing between them but the break. The fixed links — the way
    back — are the nav of every page, not the head's."""
    head = _head(
        Pen(()),
        "Trial arm-a of six-1 at epoch 0",
        ("night-2026-12-09", "/eval/run/night-2026-12-09"),
        ("Compare arms", "/eval/compare"),
    )
    assert head == (
        '<a href="/eval/run/night-2026-12-09">night-2026-12-09</a>\n'
        '<a href="/eval/compare">Compare arms</a>\n'
        "<h1>Trial arm-a of six-1 at epoch 0</h1>\n"
    )


def test_as_printed_ends_a_text_in_one_newline() -> None:
    """A command's output is shown ending in exactly one newline, whatever it ended in."""
    assert _as_printed("ended in one\n") == "ended in one\n"
    assert _as_printed("ended in none") == "ended in none\n"
