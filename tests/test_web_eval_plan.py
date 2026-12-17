"""The plan page: what the loaded eval config would run, without running it — its tasks, its
epochs and the trials it plans, its arms, its budget caps, the smallest gap of pass rate it
could tell from its tasks and the power it would have for a five-point one, and the command
that would run it. Read-only, and reached from the eval runs page, not the nav."""

from __future__ import annotations

import http.client
import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseServer
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_collect_cli import source_entry
from test_edit_statement import CLEAN, NOW
from test_review import write_config
from test_web_app import TOKEN, TOKEN_ENV, Site, add, served
from test_web_eval_compare_page import caption, head_of
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    _after,
    _text,
    digest,
    review_app,
    site,
    write_eval_config,
)
from test_web_eval_run_pages import rows_of

from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.eval.config import eval_config_hash, load_eval_config
from assay.eval.paired import mde, power
from assay.eval.run import plan
from assay.eval.tasks import select_tasks
from assay.eval.types import EvalConfig, canonical_json
from assay.web.app import run_web

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

PLAN = "/eval/plan"  # the plan page
Q = 0.2  # the discordance the page assumes, as it names it
HUNDRED = 100  # the tasks of a catalog large enough for the smallest gap to be worked out


def _terms(page: str) -> list[tuple[str, str]]:
    """Every term of a page's definition lists with what it defines, in the order written."""
    found = re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", page, re.S)
    return [(_text(term), _text(value)) for term, value in found]


def _said(page: str, term: str) -> str:
    """What the page defines ``term`` as; a term it does not define once fails the test."""
    found = [value for name, value in _terms(page) if name == term]
    assert len(found) == 1, (term, _terms(page))
    return found[0]


def _command(page: str) -> str:
    """The command the page gives for the run it planned, as a browser reads it."""
    (found,) = [one for one in re.findall(r"<code>(.*?)</code>", page, re.S) if "eval run" in one]
    return str(_text(found))


def _nav(page: str) -> str:
    """The page's nav alone."""
    (found,) = re.findall(r"<nav .*?</nav>", page, re.S)
    return str(found)


FEW = 5  # too few tasks for any gap to reach the power asked for
WORKED_OUT = 500  # the tasks up to which the page counts the figures exactly


def _admitted(tmp_path: Path, count: int) -> None:
    """A catalog of ``count`` admitted tasks, each its own pull of one ledger."""
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        for number in range(1, count + 1):
            add(
                catalog,
                f"github:acme/ledger:{number}",
                "ledger",
                CLEAN,
                AdmissionStatus.ADMITTED,
                test_patch=f"+# {number}\n",
                visibility="public",  # the config's pages read public tasks alone
            )


@contextmanager
def app_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, **changed: Any
) -> Iterator[tuple[Site, EvalConfig]]:
    """The site's app over a catalog of ``count`` admitted tasks, with the site's eval config
    as the app loads it, ``changed`` set in its document."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    _admitted(tmp_path, count)
    path = write_eval_config(tmp_path)
    document: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    document.update(changed)
    document["tasks"] = {"tenant": "payments", **document.get("tasks", {})}  # the records' tenant
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    eval_config = load_eval_config(path)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running, eval_config


GIVEN = "assay-eval.yaml"  # a config's path as it is typed on a command line
MARKED_UP = "<configs>/assay-eval.yaml"  # one with markup in it, to be written as text


# --- what the page is ----------------------------------------------------------------------------


def test_plan_is_get_only_and_has_no_form(site: Site, tmp_path: Path) -> None:
    """The plan page answers a GET with the plan and nothing to fill in: no form and no input;
    a POST is refused as every eval page's is."""
    reply = site.get(PLAN)

    assert reply.status == 200
    assert "<h1>Plan a run</h1>" in reply.text
    assert "<form" not in reply.text and "<input" not in reply.text
    assert site.post(PLAN, {"reviewer": "hana"}).status == 405
    assert site.get("/eval/plan/").status == 404, "the page is asked for by its path alone"


def test_plan_writes_nothing(site: Site, tmp_path: Path) -> None:
    """Reading the plan leaves the catalog as it found it."""
    before = digest(tmp_path)

    assert site.get(PLAN).status == 200
    assert digest(tmp_path) == before


def test_plan_without_an_eval_config_is_no_page(tmp_path: Path) -> None:
    """An app given no eval config has no plan page, as it has no eval pages."""
    with served(review_app(tmp_path, None)) as plain:
        reply = plain.get(PLAN)

    assert reply.status == 404
    assert "Plan a run" not in reply.text


def test_evals_page_links_to_the_plan_and_the_nav_does_not(site: Site) -> None:
    """The eval runs page links to the plan page; the nav of no page does."""
    runs = site.get("/eval/").text

    assert re.findall(r"<a href=\"(/eval/plan)\">(Plan a run)</a>", runs) == [
        ("/eval/plan", "Plan a run")
    ]
    for page in (runs, site.get(PLAN).text, site.get("/").text):
        assert "/eval/plan" not in _nav(page)


def test_the_plan_page_is_titled_plan_a_run(site: Site) -> None:
    """The page's title names it, as the tab and the history read it."""
    reply = site.get(PLAN)

    assert "<title>assay review – Plan a run</title>" in reply.text


def test_the_plan_page_has_no_crumb(site: Site) -> None:
    """The plan page has no crumb: the only page above it, the comparison of arms, is a
    destination of the nav, which the page carries. Its title opens ``main``, and nothing
    outside the nav leads to the compare page."""
    page = site.get(PLAN).text
    _, rest = page.split("</nav>\n", 1)

    assert page.count('</nav>\n<main id="main" tabindex="-1">\n<h1>Plan a run</h1>\n') == 1
    assert "/eval/compare" not in rest and "Compare arms" not in rest


# --- what it says --------------------------------------------------------------------------------


def test_plan_gives_tasks_epochs_and_planned_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page says how many tasks the config selects, how many epochs it runs each, and how
    many trials it plans: what ``assay eval run`` would plan with them."""
    with app_over(tmp_path, monkeypatch, FEW, epochs=2) as (site, config):
        with FileCatalog(tmp_path / CATALOG) as catalog:
            selection = select_tasks(catalog, config)
        page = site.get(PLAN).text
    planned = len(plan(config, selection).items)

    assert (_said(page, "Tasks"), _said(page, "Epochs")) == (str(FEW), "2")
    assert _said(page, "Planned trials") == str(planned) == str(FEW * 2 * len(config.arms))


def test_plan_lists_every_configured_arm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An arms table, captioned "Arms", holds one row for each arm the config names, in its
    order: the arm as the heading of its row, its harness and its model."""
    with app_over(
        tmp_path,
        monkeypatch,
        FEW,
        arms=[
            {"id": ARM_A, "harness": "fake", "model": "m1"},
            {"id": ARM_B, "harness": "fake", "model": "m2"},
            {"id": "arm-c", "harness": "fake", "model": "m3"},
        ],
    ) as (site, _):
        page = site.get(PLAN).text

    assert caption(page, "arms") == "Arms"
    assert head_of(_after(page, '<table class="arms">')) == ["Arm", "Harness", "Model"]
    # each cell of the head heads a column, and says so
    (head, *_) = re.findall(r"<thead>(.*?)</thead>", _after(page, '<table class="arms">'), re.S)
    cells = [cell.strip() for cell in re.findall(r"<th([^>]*)>", head)]
    assert cells == ['scope="col"'] * 3, cells
    # and the first cell of each row is the row's heading, and says so
    (body,) = re.findall(r"</thead>(.*?)</table>", _after(page, '<table class="arms">'), re.S)
    assert re.findall(r"<tr>(<th[^>]*>)", body) == ['<th scope="row">'] * 3, body
    assert rows_of(_after(page, '<table class="arms">')) == [
        [ARM_A, "fake", "m1"],
        [ARM_B, "fake", "m2"],
        ["arm-c", "fake", "m3"],
    ]


def test_nothing_is_written_in_the_arms_table_outside_its_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The table holds its rows and nothing else: no words between one arm's row and the next."""
    with app_over(
        tmp_path,
        monkeypatch,
        FEW,
        arms=[
            {"id": ARM_A, "harness": "fake", "model": "m1"},
            {"id": ARM_B, "harness": "fake", "model": "m2"},
        ],
    ) as (site, _):
        page = site.get(PLAN).text
    body = _after(page, "<tbody>")
    body = body[len("<tbody>") : body.index("</tbody>")]  # the rows and what lies between

    assert [one.strip() for one in re.split(r"<tr>.*?</tr>", body, flags=re.S)] == ["", "", ""]


def test_plan_gives_budget_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page gives each cap of the config's budget — its trials, its hours, and its tokens
    where it sets them — and says a cap it does not set is not set."""
    with app_over(tmp_path, monkeypatch, FEW) as (site, _):
        page = site.get(PLAN).text
    assert [_said(page, name) for name in ("Max trials", "Max wall hours")] == ["20", "1"]
    assert [_said(page, name) for name in ("Max tokens", "Max tokens per trial")] == [
        "not set",
        "not set",
    ]

    with app_over(
        tmp_path,
        monkeypatch,
        FEW,
        budget={
            "max_trials": 200,
            "max_wall_hours": 4.5,
            "max_tokens": 1_000_000,
            "max_tokens_per_trial": 100_000,
        },
    ) as (site, _):
        page = site.get(PLAN).text

    assert [
        _said(page, name)
        for name in ("Max trials", "Max wall hours", "Max tokens", "Max tokens per trial")
    ] == ["200", "4.5", "1,000,000", "100,000"]


def test_plan_gives_mde_and_power_at_this_n(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the tasks are enough to tell a gap at the power asked for, the page gives the
    smallest gap of pass rate it could tell in points (dp) at that many tasks, under its one
    assumption about how many tasks the arms split on, and the power a five-point gap would
    have under the same."""
    assert mde(HUNDRED, Q) < Q, "at this many tasks some gap reaches the power"
    with app_over(tmp_path, monkeypatch, HUNDRED) as (site, config):
        page = site.get(PLAN).text

    assert (_said(page, "Tasks"), _said(page, "Planned trials")) == (
        str(HUNDRED),
        str(HUNDRED * config.epochs * len(config.arms)),
    )
    assert (
        _said(page, "MDE")
        == f"{100 * mde(HUNDRED, Q):.1f} dp at {HUNDRED} tasks, q = {Q}, power 0.80"
    )
    assert _said(page, "Power") == (
        f"{power(HUNDRED, Q, 0.05):.2f} at {HUNDRED} tasks, q = {Q}, for a 5-point gap"
    )
    assert re.search(r"\d+(\.\d)? dp", _said(page, "MDE"))


def test_plan_names_its_assumption_of_how_many_tasks_the_arms_split_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page says that how many tasks the arms split on is not known before the run, and
    that its figures assume a fifth of them; each figure names it too."""
    with app_over(tmp_path, monkeypatch, HUNDRED) as (site, _):
        page = site.get(PLAN).text

    assert re.findall(r"<p>([^<]*assum[^<]*q = 0\.2[^<]*)</p>", page), "the assumption is named"
    assert _said(page, "MDE").count(f"q = {Q}") == _said(page, "Power").count(f"q = {Q}") == 1


def test_plan_says_not_computable_at_this_n_when_no_gap_reaches_the_power(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the tasks are too few for any gap to reach the power asked for, the page says so
    of the smallest gap rather than giving a figure that does not hold, and still gives the
    power of a five-point gap."""
    assert mde(FEW, Q) == Q, "no gap reaches the power at this n"
    with app_over(tmp_path, monkeypatch, FEW) as (site, _):
        page = site.get(PLAN).text

    assert _said(page, "Tasks") == str(FEW)
    assert _said(page, "MDE") == "Not computable at this n"
    assert "power 0.80" not in _said(page, "MDE")
    assert _said(page, "Power") == (
        f"{power(FEW, Q, 0.05):.2f} at {FEW} tasks, q = {Q}, for a 5-point gap"
    )


def test_plan_with_no_tasks_says_mde_is_not_computable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config that selects no task, though the catalog holds tasks, plans no trial; the page
    says the smallest gap and the power are not computable, there being no tasks to compute
    them on."""
    with app_over(tmp_path, monkeypatch, FEW, tasks={"ids": ["github:acme/none:1"]}) as (site, _):
        reply = site.get(PLAN)

    assert reply.status == 200
    assert (_said(reply.text, "Tasks"), _said(reply.text, "Planned trials")) == ("0", "0")
    assert _said(reply.text, "MDE") == "Not computable: no tasks."
    assert _said(reply.text, "Power") == "Not computable: no tasks."


def test_beyond_five_hundred_tasks_the_figures_stand_on_five_hundred_and_say_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The smallest gap and the power are counted exactly, which grows past bearing with the
    tasks: beyond five hundred the page gives the figures for five hundred of them and says
    so."""
    with app_over(tmp_path, monkeypatch, WORKED_OUT + 100) as (site, _):
        reply = site.get(PLAN)

    assert reply.status == 200
    assert _said(reply.text, "Tasks") == str(WORKED_OUT + 100)
    assert _said(reply.text, "MDE") == (
        f"{100 * mde(WORKED_OUT, Q):.1f} dp at {WORKED_OUT} of the {WORKED_OUT + 100} tasks, "
        f"q = {Q}, power 0.80; beyond {WORKED_OUT} tasks the figure is not worked out here"
    )
    assert _said(reply.text, "Power") == (
        f"{power(WORKED_OUT, Q, 0.05):.2f} at {WORKED_OUT} of the {WORKED_OUT + 100} tasks, "
        f"q = {Q}, for a 5-point gap"
    )


# --- the command ---------------------------------------------------------------------------------


def _loaded_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str) -> EvalConfig:
    """The site's eval config, loaded from the file at ``given``, a path relative to the
    directory the command is typed in."""
    written = write_eval_config(tmp_path)
    path = tmp_path / given
    path.parent.mkdir(parents=True, exist_ok=True)
    if path != written:
        shutil.copy(written, path)
    monkeypatch.chdir(tmp_path)
    return load_eval_config(given)


def test_the_config_says_the_path_it_was_loaded_from_and_that_is_no_part_of_what_it_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config read from a file says the path it was read from, as it was given. That is no
    part of what the config says: read from the one file by two paths, the two are one config
    — equal, of one hash and of one stored form, neither naming a path."""
    write_eval_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    typed = load_eval_config(GIVEN)
    absolute = load_eval_config(tmp_path / GIVEN)

    assert getattr(typed, "given_path", None) == GIVEN, "the path, as it was given"
    assert getattr(absolute, "given_path", None) == str(tmp_path / GIVEN)
    assert typed == absolute
    assert canonical_json(typed) == canonical_json(absolute)
    assert eval_config_hash(typed) == eval_config_hash(absolute)
    assert GIVEN not in canonical_json(typed)


def test_plan_shows_the_cli_command_with_the_config_path_in_a_code_element(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command names the eval config by the path it was given by — the path the config was
    loaded from, as it was given; a path with markup in it is written as text; and where the
    config names no path, the command says so in its place."""
    _admitted(tmp_path, FEW)
    typed = _loaded_from(tmp_path, monkeypatch, GIVEN)
    marked_up = _loaded_from(tmp_path, monkeypatch, MARKED_UP)
    pages = []
    for config in (typed, marked_up, replace(typed, given_path=None)):
        with served(review_app(tmp_path, config)) as running:
            pages.append(running.get(PLAN).text)

    assert [_command(one) for one in pages] == [
        f"assay eval run --config {GIVEN}",
        f"assay eval run --config {MARKED_UP}",
        "assay eval run --config <the path of the eval config>",
    ]
    assert "&lt;configs&gt;/assay-eval.yaml" in pages[1] and MARKED_UP not in pages[1]


def test_the_served_plan_page_names_the_config_by_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`assay web` serves the plan page over the eval config it was given, and the page names
    the config by the path that config was loaded from."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    _admitted(tmp_path, FEW)
    eval_config = _loaded_from(tmp_path, monkeypatch, GIVEN)
    pages: list[tuple[int, str]] = []

    def one_plan_page(server: ThreadingHTTPServer) -> None:
        """Serve for one request, read the plan page off the socket, then stop."""
        loop = threading.Thread(target=BaseServer.serve_forever, args=(server,), daemon=True)
        loop.start()
        port = int(server.server_address[1])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", PLAN, headers={"Host": f"127.0.0.1:{port}"})
            response = connection.getresponse()
            pages.append((response.status, response.read().decode("utf-8")))
        finally:
            connection.close()
            server.shutdown()
            loop.join()

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", one_plan_page)

    served_ = run_web(
        load_config(str(write_config(tmp_path, [entry]))), port=0, eval_config=eval_config
    )

    assert served_ == 0
    assert [status for status, _ in pages] == [200]
    assert _command(pages[0][1]) == f"assay eval run --config {GIVEN}"


def test_plan_shows_the_run_s_command_in_a_code_element(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page gives the command that would run what it planned, in a code element to select
    and copy: ``assay eval run`` with the eval config's flag, and nothing it would not run."""
    with app_over(tmp_path, monkeypatch, FEW, epochs=3) as (site, _):
        page = site.get(PLAN).text

    assert _command(page).startswith("assay eval run --config ")
    assert "<button" not in page and "clipboard" not in page.lower()
    assert [str(_text(one)) for one in re.findall(r"<code>(.*?)</code>", page, re.S)] == [
        _command(page)
    ], "one command, once"


def test_the_line_that_gives_the_command_calls_it_that_and_no_more(site: Site) -> None:
    """The line that gives the command calls it a command. It promises nothing of what a run of
    it would do."""
    page = site.get(PLAN).text

    assert f"<p>Command: <code>{_command(page)}</code></p>" in page
    assert "To run" not in page
