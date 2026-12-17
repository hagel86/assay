"""What the eval run pages are titled and flagged, what a run without trials says, which config
a page's report is read by, and how the app hands its paths out and scrubs what it shows.

The existing eval page tests read a page's tables and blocks; these pin the frame around them:
the ``<title>`` and the ``<h1>`` of every eval answer, the run's flags, the config at hand
behind a report, and the review config's own credential on the eval pages.

And a run's pass rate per arm: the chart the page draws of it, one image to a reader, and
the table beside it with the numbers the chart draws.
And a run's trials as a reader looks for one: by arm, by outcome, never more than a page of
them without asking, with the way back to all of them.
"""

from __future__ import annotations

import html
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, item, served, shown
from test_web_charts import attr, by_id, smallest_text_px, tagged, text_of
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    DAY,
    HASH,
    RUN,
    _after,
    _block,
    _cells,
    _interval,
    _pct,
    _terms,
    _text,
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
from assay.eval.report import build_report
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome
from assay.web.eval_pages import _arm_row
from assay.web.pages import Pen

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
    assert "<title>assay review – Runs</title>" in page.text
    assert "<h1>Runs</h1>" in page.text


def test_a_run_that_is_not_stored_is_said_not_found_with_its_name(site: Site) -> None:
    reply = site.get("/eval/run/no-such-run")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "No eval run is stored for no-such-run." in reply.text


def test_a_catalog_with_no_run_is_told_of_it_in_a_note_and_holds_no_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(tmp_path / CATALOG)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with served(review_app(tmp_path, eval_config)) as empty:
        reply = empty.get("/eval/")

    assert reply.status == 200
    assert '<p class="note">No runs yet.</p>' in reply.text
    assert "<table" not in reply.text


# --- the runs table: when each run was made, its trials counted, and each arm linked --------------

NIGHT = "5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; 1 pending"


def _bar(done: int, planned: int, words: str) -> str:
    """A run's progress as its cell's text: the bar, then the words that name it."""
    return _text(f'<progress value="{done}" max="{planned}"></progress>{words}')


def test_the_runs_page_is_headed_runs_and_still_titled_eval_runs(site: Site) -> None:
    page = site.get("/eval/")

    assert "<h1>Runs</h1>" in page.text
    assert "<h1>Eval runs</h1>" not in page.text


def test_the_runs_table_has_a_column_for_when_a_run_was_made_its_trials_and_its_progress(
    site: Site,
) -> None:
    """The columns are Run, Created, Status, Arms, Trials, Progress. Created is when the run
    was made, to the minute and in UTC as it is stamped; Trials is how many trials it has,
    counted whatever their status; Progress is the bar beside the words that say how far it
    got, as it was."""
    page = site.get("/eval/").text
    (head,) = re.findall(r"<thead>(.*?)</thead>", _after(page, "<h1>Runs</h1>"), re.S)

    assert [_text(one) for one in re.findall(r"<th[^>]*>(.*?)</th>", head)] == [
        "Run",
        "Created",
        "Status",
        "Arms",
        "Trials",
        "Progress",
    ]
    rows = {cells[0]: cells for cells in _cells(page, "<h1>Runs</h1>")}
    assert rows == {
        RUN: [RUN, "2026-12-10 21:00", "running", "arm-a (m1), arm-b (m2)", "5", _bar(4, 5, NIGHT)],
        DAY: [
            DAY,
            "2026-12-10 09:00",
            "finished",
            "arm-a (m1)",
            "1",
            _bar(1, 1, "1 trial: 1 passed"),
        ],
    }


def test_the_created_cell_is_the_stored_time_rendered_whatever_the_machine_s_zone(
    site: Site, tmp_path: Path, ten_behind: None
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        stamped = {run.run_id: run.created_at for run in EvalStore(catalog).list_runs()}
    rows = {cells[0]: cells for cells in _cells(site.get("/eval/").text, "<h1>Runs</h1>")}

    assert stamped == {RUN: "2026-12-10T21:00:00+00:00", DAY: "2026-12-10T09:00:00+00:00"}
    assert [rows[run][1] for run in stamped] == ["2026-12-10 21:00", "2026-12-10 09:00"]
    assert [rows[run][1] for run in stamped] == [
        datetime.fromisoformat(stamped[run]).strftime("%Y-%m-%d %H:%M") for run in stamped
    ]


def test_each_arm_in_the_runs_table_is_a_link_to_the_comparison_with_it_chosen(site: Site) -> None:
    page = site.get("/eval/").text
    chosen = {"arm": f"{RUN}:arm-a"}

    assert urlencode(chosen) == "arm=night-2026-12-09%3Aarm-a"
    assert (
        '<td><a href="/eval/compare?arm=night-2026-12-09%3Aarm-a">arm-a (m1)</a>, '
        '<a href="/eval/compare?arm=night-2026-12-09%3Aarm-b">arm-b (m2)</a></td>' in page
    )
    assert '<td><a href="/eval/compare?arm=day-2026-12-08%3Aarm-a">arm-a (m1)</a></td>' in page


def test_an_arm_s_link_quotes_its_run_and_arm_and_escapes_its_names(
    site: Site, tmp_path: Path
) -> None:
    """A run and an arm named with what a query and a page read specially: the link quotes
    both as a query writes them, and the names stand escaped, opening nothing."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    run_id, arm_id, model = 'run "one"&two', "arm/one?", '<img src=x onerror="alert(1)">'
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, run_id, ())
        store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, model, "{}"))
        stamped = next(run for run in store.list_runs() if run.run_id == run_id).created_at
        made = datetime.fromisoformat(stamped).strftime("%Y-%m-%d %H:%M")
    page = site.get("/eval/").text

    assert _cells(page, "<h1>Runs</h1>")[0] == [
        run_id,
        made,
        "running",
        f"{arm_id} ({model})",
        "0",
        "0 trials",
    ]
    assert (
        f'<td><a href="/eval/compare?{urlencode({"arm": f"{run_id}:{arm_id}"})}">'
        + html.escape(f"{arm_id} ({model})", quote=True)
        + "</a></td>"
        in page
    )
    assert '<a href="/eval/run/run%20%22one%22%26two">' in page


@pytest.fixture
def ten_behind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The machine ten hours behind UTC, as far as this process reads the time."""
    monkeypatch.setenv("TZ", "HST10")
    time.tzset()
    yield
    time.tzset()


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


# --- a run's pass rate per arm: the chart, and the table beside it --------------------------------

PLANNED = "planned-2026-12-10"  # a run whose one trial never finished
NINE = "wide-2026-12-02"  # nine arms over two tasks each
TASKS = [f"github:acme/rates:{n}" for n in range(1, 11)]  # tasks no record holds


def svgs(page: str) -> list[tuple[ET.Element, str]]:
    """Each chart drawing of the page as a tree, with the markup it was read from."""
    found = re.findall(r"<svg [^>]*>.*?</svg>", page, re.S)
    assert found, "the page draws no chart"
    return [(ET.fromstring(one), one) for one in found]


def section(page: str) -> str:
    """The pass rate section of a run's page: from its heading to the next heading."""
    return _after(page, "<h2>Pass rate</h2>").split("\n<h2>", 1)[0]


def rows_of(markup: str) -> list[list[str]]:
    """The rows of the first table in ``markup``, each as the text of its cells, the row's own
    name first."""
    tbody = _after(markup, "<tbody>")
    tbody = tbody[: tbody.index("</tbody>")]
    return [
        [_text(one) for one in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
        for row in re.findall(r"<tr>.*?</tr>\n", tbody)
    ]


def _y(rate: float) -> str:
    """Where a rate stands on the wide drawing's scale — 14 at the top of its plot and 192 at
    the bottom — written as a coordinate is."""
    return f"{192 - 178 * rate:g}"


def test_a_run_page_holds_a_pass_rate_chart_named_as_an_image_and_a_table(site: Site) -> None:
    """The chart is one image to a reader, named by a title that says what it is; under it sits
    the table of the same name, in a box a keyboard enters and named by its caption."""
    page = site.get(f"/eval/run/{RUN}")

    assert page.status == 200
    assert "<h2>Pass rate</h2>\n" in page.text
    for root, _ in svgs(page.text):
        assert root.get("role") == "img"
        (title, _) = attr(root, "aria-labelledby").split()
        assert text_of(by_id(root, title)) == "Pass rate per arm"
    assert (
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="pass-rate-caption">'
        '\n<table class="pass-rate">\n<caption id="pass-rate-caption">Pass rate per arm</caption>'
    ) in section(page.text)
    assert "<h2>Pass rate</h2>\n<h3>Pass rate per arm</h3>\n" in page.text


def test_run_page_has_pass_rate_chart_and_matching_table(site: Site, tmp_path: Path) -> None:
    """One row per arm, its cells what the report says of the arm; and the chart draws the same
    numbers: each point at the row's pass rate and each whisker over the row's interval."""
    page = site.get(f"/eval/run/{RUN}").text
    report = json.loads(reported(tmp_path / "assay-eval.yaml", "report", RUN))

    rows = {row[0]: row for row in rows_of(section(page))}
    assert list(rows) == [arm["arm_id"] for arm in report["arms"]]
    wide, _ = svgs(page)[0]
    labels = [text_of(one) for one in tagged(wide, "chart-label")]
    for index, arm in enumerate(report["arms"]):
        row = rows[arm["arm_id"]]
        assert row == [
            arm["arm_id"],
            str(arm["n_tasks"]),
            _pct(arm["pass_at_1"]),
            _interval(arm["bootstrap_ci"]) + " (degenerate)",
            f"{arm['valid_trials']} / {arm['finished_trials']} / {arm['planned_trials']}",
            str(len(arm["dropped_tasks"])),
            "unreliable" if arm["unreliable"] else "",
        ], row
        assert labels[index] == arm["arm_id"]
        assert text_of(tagged(wide, "chart-value")[index]) == row[2]
        # drawn in the colour of its model: m1's is the palette's third and m2's its second
        series = {"m1": "series-3", "m2": "series-2"}[arm["model"]]
        (whisker,) = [one for one in tagged(wide, "whisker") if attr(one, "class").endswith(series)]
        low, high = arm["bootstrap_ci"]
        assert (attr(whisker, "y1"), attr(whisker, "y2")) == (_y(high), _y(low))


def test_the_chart_says_which_arm_is_highest_and_draws_an_unreliable_arm_hollow(
    site: Site,
) -> None:
    page = site.get(f"/eval/run/{RUN}").text

    (summary,) = re.findall(r'<p class="summary">(.*?)</p>', section(page), re.S)
    assert summary == "arm-a has the highest pass rate, 100.0%."
    wide, _ = svgs(page)[0]
    # each in the colour of its model, m1 and m2
    assert [attr(one, "class") for one in tagged(wide, "point-hollow")] == [
        "point-hollow series-3",
        "point-hollow series-2",
    ]
    assert not tagged(wide, "point")
    assert '<li><span class="swatch swatch-hollow swatch-1"></span> unreliable</li>' in page


# --- how a rate is written ------------------------------------------------------------------------


def test_degenerate_interval_is_printed_as_such(site: Site, tmp_path: Path) -> None:
    """An interval that is one point wide — which one task gives, or scores that all agree —
    says so; one the bootstrap spread does not."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "mixed-2026-12-06", (ARM_A,), status="finished")
        make_trial(store, "mixed-2026-12-06", ARM_A, TASKS[0], Outcome.PASSED)
        make_trial(store, "mixed-2026-12-06", ARM_A, TASKS[1], Outcome.FAILED_TESTS)

    one_task = rows_of(section(site.get(f"/eval/run/{RUN}").text))
    two_tasks_page = site.get("/eval/run/mixed-2026-12-06")
    two_tasks = rows_of(section(two_tasks_page.text))

    assert [row[3] for row in one_task] == [
        "[100.0%, 100.0%] (degenerate)",
        "[0.0%, 0.0%] (degenerate)",
    ]
    (row,) = two_tasks
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", "mixed-2026-12-06"))
    (arm,) = printed["arms"]
    low, high = arm["bootstrap_ci"]
    assert low < high, "two tasks that disagree give an interval with two ends"
    assert row[1:4] == ["2", _pct(arm["pass_at_1"]), _interval(arm["bootstrap_ci"])], row
    (whisker,) = tagged(svgs(two_tasks_page.text)[0][0], "whisker")
    assert (attr(whisker, "y1"), attr(whisker, "y2")) == (_y(high), _y(low))


def test_small_sample_note_is_shown_under_ten_tasks(site: Site, tmp_path: Path) -> None:
    """A rate over fewer than ten tasks is a small sample and the chart says so; over ten it
    says nothing. Tasks are counted, not trials: nine tasks tried at two epochs are eighteen
    valid trials and still nine tasks."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        for run_id, tasks in (("nine-2026-12-05", TASKS[:9]), ("ten-2026-12-04", TASKS[:10])):
            make_run(store, catalog, config, run_id, (ARM_A,), status="finished")
            for number, task in enumerate(tasks):
                outcome = Outcome.PASSED if number % 2 else Outcome.FAILED_TESTS
                make_trial(store, run_id, ARM_A, task, outcome)
        make_run(store, catalog, config, "twice-2026-12-03", (ARM_A,), status="finished")
        for task in TASKS[:9]:
            for epoch in range(2):
                make_trial(store, "twice-2026-12-03", ARM_A, task, Outcome.PASSED, epoch=epoch)

    few = site.get("/eval/run/nine-2026-12-05").text
    ten = site.get("/eval/run/ten-2026-12-04").text
    twice = site.get("/eval/run/twice-2026-12-03").text

    assert section(few).count('<p class="flag">Small sample: fewer than 10 tasks.</p>') == 1
    assert "Small sample" not in ten
    (row,) = rows_of(section(twice))
    assert row[1:5] == ["9", "100.0%", "[100.0%, 100.0%] (degenerate)", "18 / 18 / 18"]
    assert section(twice).count('<p class="flag">Small sample: fewer than 10 tasks.</p>') == 1


# --- an arm with no rate to draw ------------------------------------------------------------------


def test_arm_with_no_valid_trials_is_listed_not_plotted(site: Site, tmp_path: Path) -> None:
    """An arm whose finished trials were all excluded has no rate: it keeps its row in the
    table, saying so, and no point is drawn for it."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "rateless-2026-12-03", (ARM_A, ARM_B), status="finished")
        make_trial(store, "rateless-2026-12-03", ARM_A, TASKS[0], Outcome.GRADER_ERROR)
        make_trial(store, "rateless-2026-12-03", ARM_B, TASKS[0], Outcome.PASSED)
    page = site.get("/eval/run/rateless-2026-12-03").text

    assert rows_of(section(page)) == [
        [ARM_A, "0", "not measured", "not measured", "0 / 1 / 1", "1", "no valid trials"],
        [ARM_B, "1", "100.0%", "[100.0%, 100.0%] (degenerate)", "1 / 1 / 1", "0", ""],
    ]
    for root, _ in svgs(page):
        assert [text_of(one) for one in tagged(root, "chart-label")] == [ARM_B]


def test_run_with_no_finished_trial_lists_its_arms_and_draws_no_point(
    site: Site, tmp_path: Path
) -> None:
    """A run with no finished trial has no report: its arms are still listed, each over its
    planned trials and saying it has no finished trial, and no chart is drawn."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, PLANNED, (ARM_A, ARM_B))
        make_trial(store, PLANNED, ARM_A, TASKS[0], None)
        make_trial(store, PLANNED, ARM_A, TASKS[1], None)
    page = site.get(f"/eval/run/{PLANNED}")

    assert page.status == 200
    assert "<svg" not in page.text
    assert rows_of(section(page.text)) == [
        [ARM_A, "0", "not measured", "not measured", "0 / 0 / 2", "2", "no finished trials"],
        [ARM_B, "0", "not measured", "not measured", "0 / 0 / 0", "0", "no finished trials"],
    ]
    assert '<p class="summary">No points to plot.</p>' in section(page.text)


# --- the chart as a reader meets it ---------------------------------------------------------------


def test_chart_text_is_at_least_11px_at_400(site: Site, tmp_path: Path) -> None:
    """No drawing's text is under 11px in a 360px page, whatever the arms: one, two or nine."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(
            store,
            catalog,
            config,
            NINE,
            tuple(f"arm-{n}" for n in range(9)),
            status="finished",
        )
        for number in range(9):
            arm = f"arm-{number}"
            make_trial(store, NINE, arm, TASKS[number], Outcome.PASSED)
            make_trial(store, NINE, arm, TASKS[9], Outcome.FAILED_TESTS)

    for run_id in (f"/eval/run/{DAY}", f"/eval/run/{RUN}", f"/eval/run/{NINE}"):
        page = site.get(run_id)
        assert page.status == 200, run_id
        assert len(svgs(page.text)) == 2, run_id
        for opening in re.findall(r"<svg [^>]*>", page.text):
            assert smallest_text_px(opening) >= 11, (run_id, opening)


def test_chart_desc_equals_its_summary(site: Site) -> None:
    """What a reader is told of the chart is what the summary line under it says, word for
    word, on the wide drawing and on the narrow one."""
    page = site.get(f"/eval/run/{RUN}").text

    (summary,) = re.findall(r'<p class="summary">(.*?)</p>', section(page), re.S)
    descs = []
    for root, _ in svgs(page):
        title, desc = attr(root, "aria-labelledby").split()
        assert text_of(by_id(root, desc)) == summary, title
        descs.append(desc)
    assert descs == ["run-desc", "run-narrow-desc"] and summary


# --- a run's trials by arm and by outcome ---------------------------------------------------------

ARM_B_TRIALS = [
    [ARM_B, TASK_ID, "0", "done", "grader_error (no_report)"],
    [ARM_B, OTHER, "0", "done", "failed_tests"],
]
TRIALS = "<h2>Trials</h2>\n"
LISTED = '<div class="table-wrap"'


def _trials(page: str) -> list[list[str]]:
    """What a run's table of trials says of each trial: its arm, task, epoch, status, outcome."""
    return [row[:5] for row in _cells(page, TRIALS)]


def _over_trials(page: str) -> str:
    """What the run's page holds from the heading of its trials on."""
    assert TRIALS in page, "the page has no heading for its trials"
    return _after(page, TRIALS)[len(TRIALS) :]


def test_run_trials_filter_by_arm(site: Site) -> None:
    whole = site.get(f"/eval/run/{RUN}")
    page = site.get(f"/eval/run/{RUN}?arm={ARM_B}")

    assert page.status == 200
    assert len(_trials(whole.text)) == 5
    assert _trials(page.text) == ARM_B_TRIALS
    # the page says what it lists, between its heading and its table, and says nothing when it
    # lists all; everything else on it is the run's own, the filter's or not
    assert _over_trials(page.text).startswith(
        f'<p class="note">2 trials of arm {ARM_B}.</p>\n{LISTED}'
    )
    assert _over_trials(whole.text).startswith(LISTED)
    assert _cells(page.text, "<h2>Arms</h2>") == _cells(whole.text, "<h2>Arms</h2>")
    assert _terms(page.text) == _terms(whole.text)


@pytest.mark.parametrize(
    ("outcome", "trials"),
    [
        ("passed", [[ARM_A, TASK_ID, "0", "done", "passed"]]),
        ("failed_tests", [[ARM_B, OTHER, "0", "done", "failed_tests"]]),
    ],
)
def test_run_trials_filter_by_outcome(site: Site, outcome: str, trials: list[list[str]]) -> None:
    page = site.get(f"/eval/run/{RUN}?outcome={outcome}")

    assert page.status == 200
    assert _trials(page.text) == trials
    assert _over_trials(page.text).startswith(
        f'<p class="note">1 trial with outcome {outcome}.</p>\n{LISTED}'
    )


def test_a_filter_given_twice_is_read_once_by_its_first_value(site: Site) -> None:
    """A filter's parameter given more than once in a query is read once, by its first value, as
    the page's other parameters are."""
    page = site.get(f"/eval/run/{RUN}?arm={ARM_A}&arm={ARM_B}")

    assert page.status == 200
    assert {row[0] for row in _trials(page.text)} == {ARM_A}
    assert _over_trials(page.text).startswith(
        f'<p class="note">3 trials of arm {ARM_A}.</p>\n{LISTED}'
    )


def test_run_trials_filter_by_arm_and_outcome_together(site: Site) -> None:
    page = site.get(f"/eval/run/{RUN}?arm={ARM_A}&outcome=infra_error")

    assert page.status == 200
    assert _trials(page.text) == [[ARM_A, OTHER, "0", "done", "infra_error (sandbox_unavailable)"]]
    assert _over_trials(page.text).startswith(
        f'<p class="note">1 trial of arm {ARM_A} with outcome infra_error.</p>\n{LISTED}'
    )


def test_a_filter_that_leaves_no_trial_out_says_so_and_shows_no_table(site: Site) -> None:
    page = site.get(f"/eval/run/{RUN}?arm={ARM_A}&outcome=failed_tests")

    assert page.status == 200
    assert _over_trials(page.text).startswith(
        f"<p>No trial of arm {ARM_A} with outcome failed_tests is stored for this run.</p>\n"
    )
    assert '<table class="trials">' not in page.text


@pytest.mark.parametrize(
    ("query", "refusal"),
    [
        ("?arm=arm-c", "No arm 'arm-c' is stored for run night-2026-12-09."),
        ("?arm=", "No arm '' is stored for run night-2026-12-09."),
        (f"?arm={DAY}:{ARM_A}", f"No arm '{DAY}:{ARM_A}' is stored for run night-2026-12-09."),
        ("?outcome=pass", "No such outcome: 'pass'."),
        ("?outcome=pending", "No such outcome: 'pending'."),  # a status is no outcome
        ("?outcome=", "No such outcome: ''."),
    ],
)
def test_run_trial_filter_rejects_an_unknown_value_with_404(
    site: Site, query: str, refusal: str
) -> None:
    reply = site.get(f"/eval/run/{RUN}{query}")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert shown(refusal) in reply.text
    assert TRIALS not in reply.text


def test_a_run_with_no_trial_says_so_however_it_is_asked_to_be_filtered(
    site: Site, tmp_path: Path
) -> None:
    """A run that stored no trial at all says so without naming a filter, whatever filter is
    asked: there is nothing for the filter to leave out."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        make_run(EvalStore(catalog), catalog, config, "empty-2026-12-10", (ARM_A,))

    for query in ("", "?arm=arm-a", "?outcome=passed", "?arm=arm-a&outcome=passed"):
        page = site.get(f"/eval/run/empty-2026-12-10{query}")

        assert page.status == 200, query
        assert "<h2>Trials</h2>\n<p>No trial is stored for this run.</p>\n" in page.text, query


# --- one page of a run's trials at most, and the way to all of them ------------------------------

REFS = "refs-2026-12-10"  # a run of one passed trial of a record, its statement ref replaced
MANY = "many-2026-12-11"  # 200 passed trials on one arm, eight trials of every kind on the other
CAP = 200
RATES = "github:acme/rates"


@pytest.fixture
def many(site: Site, tmp_path: Path) -> Site:
    """The site with a run of more trials than its page lists at once."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        make_run(store, catalog, config, MANY, (ARM_A, ARM_B), status="finished")
        for number in range(CAP):
            make_trial(store, MANY, ARM_A, f"{RATES}:{number}", Outcome.PASSED)
        kinds = (Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.GRADER_ERROR, None)
        for number in range(8):
            make_trial(store, MANY, ARM_B, f"{RATES}:b{number}", kinds[number % 4])
    return site


def _tasks(page: str) -> list[str]:
    return [row[1] for row in _trials(page)]


def test_run_trials_are_capped_with_a_show_all_link(many: Site) -> None:
    """A run's page lists at most two hundred trials, the first two hundred, and says how many
    it left out with a link to all of them; asked for all, it lists every one and offers no
    link. Two hundred exactly is a page whole, with nothing left out to link to."""
    page = many.get(f"/eval/run/{MANY}")
    whole = many.get(f"/eval/run/{MANY}?arm={ARM_A}")
    one_over = many.get(f"/eval/run/{MANY}?outcome=passed")
    every = many.get(f"/eval/run/{MANY}?all=1")

    tasks = _tasks(page.text)
    assert len(tasks) == CAP
    assert (tasks[0], tasks[-1]) == (f"{RATES}:0", f"{RATES}:{CAP - 1}")
    assert _over_trials(page.text).startswith(
        f'<p class="note">Showing {CAP} of {CAP + 8} trials. '
        f'<a href="/eval/run/{MANY}?all=1">Show all</a></p>\n{LISTED}'
    )
    assert len(_tasks(whole.text)) == CAP and "Show all" not in whole.text
    assert _over_trials(whole.text).startswith(
        f'<p class="note">{CAP} trials of arm {ARM_A}.</p>\n{LISTED}'
    )
    assert len(_tasks(one_over.text)) == CAP
    assert _over_trials(one_over.text).startswith(
        f'<p class="note">Showing {CAP} of {CAP + 2} trials with outcome passed. '
        f'<a href="/eval/run/{MANY}?outcome=passed&amp;all=1">Show all</a></p>\n{LISTED}'
    )
    assert len(_tasks(every.text)) == CAP + 8
    assert _over_trials(every.text).startswith(LISTED)


# --- the links a run's page makes: a statement's text, an arm's trials ---------------------------


def test_statement_ref_is_quoted_in_its_path(site: Site, tmp_path: Path) -> None:
    """A statement's ref is one segment of the path to its text, whatever it holds, and the page
    that path names reads the segment back as the ref it was."""
    odd = 'ref/one?two=3&four#five"six'
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, load_eval_config(tmp_path / "assay-eval.yaml"), REFS, (ARM_A,))
        planned = make_trial(store, REFS, ARM_A, OTHER, Outcome.PASSED)
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_trials SET statement_ref = ? WHERE trial_id = ?",
                (odd, planned.trial_id),
            )
    listing = site.get(f"/eval/run/{REFS}").text
    trial_page = site.get(trial_path(REFS, ARM_A, OTHER)).text

    href = f"{item(OTHER)}/statement/{quote(odd, safe='')}"
    for page in (listing, trial_page):
        assert f'<a href="{href}">' in page
        assert f"/statement/{odd}" not in page
    answer = site.get(href)
    assert answer.status == 404
    assert shown(f"No statement of {OTHER} is named {odd}.") in answer.text


def _linked(text: str, pattern: str) -> str:
    """The one link ``pattern`` finds in ``text``, as a browser reads it; none, or several,
    fails the test."""
    found = re.findall(pattern, text)
    assert len(found) == 1, (len(found), pattern)
    return html.unescape(found[0])


def _rows(page: str, after: str) -> list[str]:
    """The rows of the first table after ``after`` in ``page``, each as its markup."""
    body = _after(_after(page, after), "<tbody>")
    return re.findall(r"<tr>.*?</tr>\n", body[: body.index("</tbody>")], re.S)


def test_an_arm_s_name_links_to_its_trials_and_its_outcomes_to_the_trials_that_ended_in_them(
    site: Site,
) -> None:
    """In the arms table an arm's name is a link to its trials alone, and each outcome it
    counted a link to the trials that ended in it: one failing trial of one arm is two pages
    from the run, whatever the run's size."""
    page = site.get(f"/eval/run/{RUN}").text
    first, second = _rows(page, "<h2>Arms</h2>")

    assert f'<td><a href="/eval/run/{RUN}?arm={ARM_A}">{ARM_A}</a></td>' in first
    assert (
        '<a href="/eval/run/night-2026-12-09?arm=arm-a&amp;outcome=infra_error">infra_error=1</a>, '
        '<a href="/eval/run/night-2026-12-09?arm=arm-a&amp;outcome=passed">passed=1</a>'
    ) in first
    failed = _linked(second, r'href="([^"]+)">failed_tests=1</a>')
    assert failed == f"/eval/run/{RUN}?arm={ARM_B}&outcome=failed_tests"
    assert _trials(site.get(failed).text) == [[ARM_B, OTHER, "0", "done", "failed_tests"]]
    arm = _linked(page, rf'<td><a href="([^"]+)">{ARM_A}</a></td>')
    assert {row[0] for row in _trials(site.get(html.unescape(arm)).text)} == {ARM_A}


def test_show_all_and_arm_links_survive_identifiers_with_query_characters(
    site: Site, tmp_path: Path
) -> None:
    """A run and an arm whose names hold every character a path or a query gives a meaning to.
    The links built from them — to the arm's trials, to its failed ones, to all of a list cut
    short — come back whole, and each leads to the page it names."""
    odd_run, odd_arm = 'run&2026-12-11?x"y#z/1', 'arm&b?c"d#e'
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, odd_run, (odd_arm,), status="finished")
        for number in range(CAP + 1):
            make_trial(store, odd_run, odd_arm, f"{RATES}:{number}", Outcome.PASSED)
        make_trial(store, odd_run, odd_arm, f"{RATES}:failed", Outcome.FAILED_TESTS)
    base = f"/eval/run/{quote(odd_run, safe='')}"
    page = site.get(base).text

    assert len(_tasks(page)) == CAP
    to_all = r'<a href="([^"]+)">Show all</a>'
    every = _linked(page, to_all)
    assert every == f"{base}?all=1"
    assert len(_tasks(site.get(every).text)) == CAP + 2
    arm = _linked(page, rf'<td><a href="([^"]+)">{re.escape(shown(odd_arm))}</a></td>')
    assert arm == f"{base}?{urlencode({'arm': odd_arm})}"
    failed = _linked(page, r'href="([^"]+)">failed_tests=1</a>')
    assert failed == f"{base}?{urlencode({'arm': odd_arm, 'outcome': 'failed_tests'})}"
    assert _tasks(site.get(failed).text) == [f"{RATES}:failed"]
    cut = site.get(arm).text
    assert _linked(cut, to_all) == f"{base}?{urlencode({'arm': odd_arm, 'all': '1'})}"
    assert len(_tasks(site.get(_linked(cut, to_all)).text)) == CAP + 2


def test_an_arm_s_outcomes_are_written_through_the_pen_whatever_they_are_named(
    site: Site, tmp_path: Path
) -> None:
    """Each outcome's name and count in an arm's row are written as everything else a body
    holds, through the pen: markup in a name is shown and never read, and the link beside it
    carries the name encoded."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        report = build_report(EvalStore(catalog), RUN, catalog=catalog, config=config, costs={})
    (arm,) = [one for one in report.arms if one.arm_id == ARM_A]
    hostile = "<b>passed</b>"

    row = _arm_row(Pen(()), replace(arm, outcome_counts={hostile: 1}), RUN)

    assert row.count("<b>") == 0, "the name's markup is escaped"
    (href,) = re.findall(r'href="([^"]+)">&lt;b&gt;passed&lt;/b&gt;=1</a>', row)
    assert html.unescape(href) == f"/eval/run/{RUN}?arm={ARM_A}&outcome=" + quote(hostile, safe="")


def test_a_run_s_raw_report_stands_closed_under_a_summary_that_names_it(
    judged: tuple[Site, Path],
) -> None:
    """The raw report is kept and folded away: a details that opens closed — it carries no
    `open` — whose summary says what it holds, with the report itself inside it, whole."""
    app, config_path = judged
    page = app.get(f"/eval/run/{RUN}").text

    found = re.findall(
        r"<details([^>]*)><summary>(.*?)</summary>\s*(<pre id=\"report-json\">.*?</pre>)"
        r"</details>",
        page,
        re.S,
    )
    assert [(opened, said, html.unescape(held)) for opened, said, held in found] == [
        (
            "",
            "What <code>assay eval report --json</code> prints",
            f'<pre id="report-json">{reported(config_path, "report", RUN)}</pre>',
        ),
    ]


# --- a run's table of arms: the tasks an arm dropped ----------------------------------------------

ARMS_HEAD = [
    "Arm",
    "Harness",
    "Model",
    "Tasks",
    "Epochs",
    "Planned / valid / finished / excluded",
    "Dropped tasks",
    "pass@1",
    "Bootstrap CI",
    "Outcomes",
    "Mean wall",
    "Tokens",
    "Egress denied",
    "Cost",
]


def _arms_table(page: str) -> tuple[list[str], dict[str, list[str]]]:
    """A run's table of arms: the text of its heading's cells, and its rows by arm."""
    # the first table after the heading is the arms'; the pass rate's and the trials' follow
    (head, *_) = re.findall(r"<thead>(.*?)</thead>", _after(page, "<h2>Arms</h2>"), re.S)
    return [_text(one) for one in re.findall(r"<th[^>]*>(.*?)</th>", head)], {
        cells[0]: cells for cells in _cells(page, "<h2>Arms</h2>")
    }


def test_the_arms_table_says_of_each_arm_how_many_tasks_it_dropped(
    site: Site, tmp_path: Path
) -> None:
    """After the arm's trials stands "Dropped tasks": how many of the run's tasks the arm has
    no valid trial of, as the report counts them."""
    head, rows = _arms_table(site.get(f"/eval/run/{RUN}").text)
    report = json.loads(reported(tmp_path / "assay-eval.yaml", "report", RUN))

    assert head == ARMS_HEAD
    assert [len(arm["dropped_tasks"]) for arm in report["arms"]] == [2, 1]
    assert [rows[arm["arm_id"]][6] for arm in report["arms"]] == ["2", "1"]


def test_an_interval_that_is_one_point_wide_is_said_to_be_degenerate(
    site: Site, tmp_path: Path
) -> None:
    """An arm's bootstrap interval that is one point wide — what one task or all-equal scores
    give — is written "[x, x] (degenerate)"; one with two ends is written without the word."""
    (_, all_alike) = _arms_table(site.get(f"/eval/run/{RUN}").text)
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "mixed-2026-12-10", (ARM_A,))
        make_trial(store, "mixed-2026-12-10", ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, "mixed-2026-12-10", ARM_A, OTHER, Outcome.FAILED_TESTS)
    (arm, *_) = json.loads(reported(tmp_path / "assay-eval.yaml", "report", "mixed-2026-12-10"))[
        "arms"
    ]
    (_, of_two_ends) = _arms_table(site.get("/eval/run/mixed-2026-12-10").text)

    assert [all_alike[ARM_A][8], all_alike[ARM_B][8]] == [
        "[100.0%, 100.0%] (degenerate)",
        "[0.0%, 0.0%] (degenerate)",
    ]
    assert arm["bootstrap_ci"][0] != arm["bootstrap_ci"][1]
    assert of_two_ends[ARM_A][8] == "[" + ", ".join(_pct(one) for one in arm["bootstrap_ci"]) + "]"
    assert "(degenerate)" not in of_two_ends[ARM_A][8]


def test_what_an_arm_did_not_measure_is_said_so_and_a_stored_zero_is_written_zero(
    site: Site, tmp_path: Path
) -> None:
    """Where the report has nothing of an arm — no valid trial, no time, no tokens — the table
    of arms says "not measured", never a zero or a dash; what was stored as zero is written 0.
    The arm's cost is said as the cost tests have it, and is not read here."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "unmeasured-2026-12-10", (ARM_A, ARM_B))
        make_trial(store, "unmeasured-2026-12-10", ARM_A, TASK_ID, Outcome.INFRA_ERROR)
        make_trial(
            store,
            "unmeasured-2026-12-10",
            ARM_B,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=0.0,
            input_tokens=0,
            output_tokens=0,
        )
    (_, unmeasured) = _arms_table(site.get("/eval/run/unmeasured-2026-12-10").text)
    (_, stored) = _arms_table(site.get(f"/eval/run/{RUN}").text)

    # arm-a: its one trial is no valid trial, and nothing of it was timed or counted
    assert unmeasured[ARM_A][5:13] == [
        "1 / 0 / 1 / 1",
        "1",
        "not measured",
        "not measured",
        "infra_error=1",
        "not measured",
        "not measured",
        "0",
    ]
    # arm-b: a zero stored is a zero written
    assert unmeasured[ARM_B][5:13] == [
        "1 / 1 / 1 / 0",
        "0",
        "100.0%",
        "[100.0%, 100.0%] (degenerate)",
        "passed=1",
        "0.0 s",
        "0",
        "0",
    ]
    # the site's own run: an arm whose tokens no harness counted
    assert stored[ARM_B][11] == "not measured"


def test_the_heading_cells_of_the_runs_table_and_of_the_arms_table_say_they_head_columns(
    site: Site,
) -> None:
    """Every cell of each table's heading row says it heads a column, as a screen reader reads
    a table by."""
    runs = _after(site.get("/eval/").text, "<h1>Runs</h1>")
    arms = _after(site.get(f"/eval/run/{RUN}").text, "<h2>Arms</h2>")
    for table in (runs, arms):
        (head, *_) = re.findall(r"<thead>(.*?)</thead>", table, re.S)
        cells = [cell.strip() for cell in re.findall(r"<th([^>]*)>", head)]
        assert cells and cells == ['scope="col"'] * len(cells), (table[:80], cells)


def test_the_arms_table_of_a_run_page_opens_with_its_name_and_its_caption(site: Site) -> None:
    """Under its heading the table of a run's arms opens as a table of its own: in the box a
    keyboard enters, named for the page's tables, captioned "Arms" — not a heading over bare
    rows."""
    page = site.get(f"/eval/run/{RUN}").text

    assert (
        '<h2>Arms</h2>\n<div class="table-wrap" tabindex="0" role="region" '
        'aria-labelledby="arms-caption">\n<table class="arms">\n'
        '<caption id="arms-caption">Arms</caption>' in page
    )
