"""The queue's page, a page that says one thing, and `assay review web` end to end.

The page functions of :mod:`assay.web.pages` are asked directly: the HTML a reviewer reads
is the behaviour, down to the join of the select's options and the eval link's place. The
answers on the wire are read from the real server, headers as they are spelled there. The
command is served through :func:`assay.web.app.run_web` on the loopback and its arguments
asked of the real parser the way the other CLI tests do.
"""

from __future__ import annotations

import html
import http.client
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import make_task_record
from test_catalog_store import FakeClock
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word
from test_cli_main_dispatch import _CONFIG, _FakeConfig, _Handled, _recorder
from test_collect_cli import source_entry
from test_edit_statement import NOW, TASK_ID
from test_review import write_config
from test_web_app import (
    ADMITTED,
    BRIEF,
    OTHER,
    SERVED,
    TOKEN,
    TOKEN_ENV,
    Site,
    _declarations,
    _value,
    add,
    badges,
    build,
    href,
    item,
    served,
    site,
)
from test_web_eval_pages import eval_runs, review_app, write_eval_config

from assay import cli
from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.eval.config import load_eval_config
from assay.review import queue
from assay.web.app import WebApp, run_web
from assay.web.pages import Pen, page, queue_page, said


@pytest.fixture
def eval_pages_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over a catalog of pending items, serving the eval runs stored in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / "catalog", config)
    with served(review_app(tmp_path, config)) as running:
        yield running


# --- the queue's page -----------------------------------------------------------------------------

NO_EVAL = '<h1>Queue</h1>\n<form method="get" action="/">'


def test_the_queue_page_holds_its_selects_its_rows_and_no_eval_link_without_the_pages() -> None:
    """The filters as they stand, one row per record, and no eval link where the app was
    built without an eval config: the page a reviewer reads, option for option."""
    body = queue_page(
        Pen(()),
        [make_task_record()],
        ["payments-core", "ledger"],
        source="payments-core",
        status="pending_review",
    )

    assert body.startswith(NO_EVAL), body[:120]
    assert (
        '<select name="source">\n'
        '<option value="">every source</option>\n'
        '<option value="payments-core" selected>payments-core</option>\n'
        '<option value="ledger">ledger</option>\n'
        "\n</select></label>"
    ) in body, body[:600]
    assert (
        '<select name="status">\n'
        '<option value="all">every status</option>\n'
        '<option value="candidate">candidate</option>\n'
        '<option value="pending_review" selected>pending_review</option>\n'
        '<option value="admitted">admitted</option>\n'
        '<option value="rejected">rejected</option>\n'
        '<option value="retired">retired</option>\n'
        '<option value="orphaned">orphaned</option>\n'
        "\n</select></label>"
    ) in body, body[:600]
    row = (
        '<tr><td><a href="/item/github%3Aacme%2Fpayments-core%3A4821">'
        "github:acme/payments-core:4821</a></td><td>payments-core</td>"
        f"<td>{badges('severity', '0')}</td>"
        "<td>none</td><td>1</td><td>1</td><td>2026-11-16</td></tr>"
    )
    assert row in body, body


def test_the_queue_page_links_the_eval_runs_above_the_heading_in_the_nav() -> None:
    """With the eval pages served, their link stands in the nav above the heading and the
    queue writes none of its own; an empty queue is one row saying so, and an unchosen filter
    is no option marked as chosen."""
    body = queue_page(Pen(()), [], (), source="", status="all")
    whole = page(Pen((), eval_runs="/eval/"), 200, "Queue", body).body.decode()

    assert body.startswith('<h1>Queue</h1>\n<form method="get" action="/">'), body[:200]
    assert (
        '<a href="/eval/">Evals</a>\n<a href="/eval/compare">Compare</a>\n'
        '<a href="/eval/trends">Trends</a>\n'
        '</nav>\n<main id="main" tabindex="-1">\n<h1>Queue</h1>\n'
        '<form method="get" action="/">'
    ) in whole, whole[:400]
    assert whole.count('<a href="/eval/">Evals</a>') == 1, whole[:400]
    assert '<option value="" selected>every source</option>' in body, body[:600]
    assert '<option value="all" selected>every status</option>' in body, body[:600]
    assert '<tr><td colspan="7">No items.</td></tr>' in body, body


# --- a page that says one thing -------------------------------------------------------------------


def test_a_said_page_puts_its_title_in_the_frame_and_its_words_in_the_body() -> None:
    """The title twice: in the layout's title element and in the heading, the text after
    it, and nothing else — what a refused request answers with."""
    reply = said(Pen(()), 404, "Not found", "No item is stored for github:acme/gone:1.")

    assert reply.status == 404, reply.status
    text = reply.body.decode("utf-8")
    assert "<title>assay review – Not found</title>" in text, text[:200]
    assert text.endswith(
        "<h1>Not found</h1>\n<p>No item is stored for github:acme/gone:1.</p>\n\n</main>\n</body>\n"
        "</html>\n"
    ), text
    # the way back stands above what the page says, as it does on every page
    assert (
        '<a href="/">Review</a>\n</nav>\n<main id="main" tabindex="-1">\n<h1>Not found</h1>'
    ) in text, text


# --- the answers on the wire ----------------------------------------------------------------------


def test_a_post_to_the_eval_pages_is_refused_with_an_allow_header_spelled_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal names the method it would take in a header spelled ``Allow``: a client
    reads the name as it is sent, not folded to any case a receiver would take."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    with served(review_app(tmp_path, None)) as site:
        connection = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
        try:
            connection.request("POST", "/eval/")
            response = connection.getresponse()
            headers = response.getheaders()
            text = response.read().decode("utf-8")
        finally:
            connection.close()

    assert response.status == 405, response.status
    assert ("Allow", "GET") in headers, headers
    assert "These pages are read-only: they answer a GET and nothing else." in text, text[:300]


def test_a_blank_arm_in_the_query_still_asks_the_compare_page_for_its_note(
    eval_pages_site: Site,
) -> None:
    """Every value of a query name arrives as it came, an empty one included: ``?arm=`` is
    one arm chosen, and one arm is too few to compare."""
    reply = eval_pages_site.get("/eval/compare?arm=")

    assert reply.status == 200, reply.status
    assert '<p class="note">Compare needs two arms or more.</p>' in reply.text, reply.text[:300]


# --- the command ----------------------------------------------------------------------------------


def _get(port: int, path: str) -> tuple[int | None, str]:
    """One GET of the app on ``port``, its status and its page; no answer is (None, "")."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")
    except OSError:
        return None, ""
    finally:
        connection.close()


def _probed(monkeypatch: pytest.MonkeyPatch, talk: Callable[[int], None]) -> None:
    """Make serving end as Ctrl-C does, once ``talk`` has asked the port for its pages."""
    loop = ThreadingHTTPServer.serve_forever  # the real accept loop, read before the patch

    def serve_and_talk(server: ThreadingHTTPServer) -> None:
        serving = threading.Thread(target=loop, args=(server,), daemon=True)
        serving.start()
        talk(int(server.server_address[1]))
        server.shutdown()
        serving.join()
        raise KeyboardInterrupt

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", serve_and_talk)


def test_run_web_serves_the_queue_of_the_config_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app the command builds reads the catalog the collector config names: the queue
    it serves on the loopback lists that catalog's pending items."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    asked: list[tuple[int | None, str]] = []
    _probed(monkeypatch, lambda port: asked.append(_get(port, "/")))

    assert run_web(load_config(str(write_config(tmp_path, [entry]))), port=0) == 0

    ((status, page),) = asked
    assert status == 200, (status, page[:200])
    assert f'<a href="/item/{href(TASK_ID)}">{TASK_ID}</a>' in page, page[:400]


def test_run_web_serves_the_eval_pages_of_the_eval_config_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an eval config the queue carries the link to the eval pages and the pages
    themselves answer: the app was built with the config the command loaded."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / "catalog", eval_config)
    asked: list[tuple[int | None, str]] = []
    _probed(monkeypatch, lambda port: asked.extend((_get(port, "/"), _get(port, "/eval/"))))

    assert (
        run_web(load_config(str(write_config(tmp_path, [entry]))), port=0, eval_config=eval_config)
        == 0
    )

    (status, page), (eval_status, eval_page) = asked
    assert '<a href="/eval/">Evals</a>' in page, page[:400]
    assert eval_status == 200, (eval_status, eval_page[:200])
    assert "<h1>Runs</h1>" in eval_page, eval_page[:400]


# --- the command's arguments ----------------------------------------------------------------------


WEB_HELP_ROWS: list[tuple[str, str, tuple[str, ...]]] = [
    ("--config", "FILE", ("the collector YAML",)),
    ("--port", "N", ("the port to listen on",)),
    ("--host", "ADDRESS", ("only 127.0.0.1 is served",)),
    ("--eval-config", "FILE", ("also serve the eval runs of this assay-eval.yaml, read-only",)),
]


@pytest.mark.parametrize(
    ("token", "metavar", "phrases"),
    WEB_HELP_ROWS,
    ids=[row[0].lstrip("-") for row in WEB_HELP_ROWS],
)
def test_the_help_entry_of_every_web_option_shows_its_metavar_and_its_own_words(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    token: str,
    metavar: str,
    phrases: tuple[str, ...],
) -> None:
    """`assay web --help` gives each option its metavar and its own words, read from the
    real parser as a reader of the help sees them, at a width that wraps nothing."""
    monkeypatch.setenv("COLUMNS", "200")
    entry = _entry(_help_text(capsys, ["web", "--help"]), token)

    assert _word(entry, f"{token} {metavar}"), (token, entry)
    for phrase in phrases:
        assert _word(entry, phrase), (token, phrase, entry)


def test_the_web_command_loads_the_collector_yaml_its_config_option_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config `run_web` starts from is the one `--config` names, read by the module's
    own loader; the eval config comes from its own option's file."""
    seen: list[object] = []
    eval_config = _FakeConfig()

    def fake_load_config(path: str) -> _FakeConfig:
        seen.append(path)
        return _CONFIG

    monkeypatch.setattr(cli, "load_config", fake_load_config)
    monkeypatch.setattr(cli, "load_eval_config", lambda _path: eval_config)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_web", _recorder(handled))

    rc = cli.main(["web", "--config", "collector.yaml", "--eval-config", "assay-eval.yaml"])

    assert rc == 0, rc
    assert seen == ["collector.yaml"], seen
    expected = (_CONFIG,), {"host": "127.0.0.1", "port": 8765, "eval_config": eval_config}
    assert handled == [expected], handled


# --- the queue's status chips, and the way on ------------------------------------------------

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

_STATUSES = ("candidate", "pending_review", "admitted", "rejected", "retired", "orphaned")
_WORDS = {  # each status, and every status at once, as a chip names it
    "candidate": "Candidate",
    "pending_review": "Pending review",
    "admitted": "Admitted",
    "rejected": "Rejected",
    "retired": "Retired",
    "orphaned": "Orphaned",
    "all": "All",
}


CURRENT = ' aria-current="true"'


def chips(page: str) -> list[tuple[str, str, bool]]:
    """Each chip of the queue's statuses: where it goes, what it says, and whether it is the
    one the queue is read by."""
    lists = re.findall(r'<ul class="chips" aria-label="Statuses">\n(.*?)</ul>\n', page, re.S)
    assert len(lists) == 1, "the page holds one list of status chips"
    read = re.findall(r'<li><a href="([^"]+)"( aria-current="true")?>(.*?)</a></li>\n', lists[0])
    return [(one, html.unescape(said), bool(current)) for one, current, said in read]


def test_queue_shows_a_count_chip_per_status(site: Site, tmp_path: Path) -> None:
    """One chip for each status there is and one for every status at once, each saying how many
    items stand under it, each a link to the queue read by it."""
    page = site.get("/").text
    with FileCatalog(tmp_path / SERVED) as catalog:
        every = catalog.list_records()
    counts = Counter(one.admission_status.value for one in every)

    assert page.count('aria-label="Statuses"') == 1
    expected = [
        (f"/?status={one}", f"{_WORDS[one]} ({counts[one]})", one == "pending_review")
        for one in _STATUSES
    ] + [(("/?status=all"), f"All ({len(every)})", False)]
    assert chips(page) == expected
    # and nothing else stands in the list: each chip its own item, one after the other
    items = "".join(
        f'<li><a href="{href}"{CURRENT if current else ""}>{said}</a></li>\n'
        for href, said, current in expected
    )
    assert '<ul class="chips" aria-label="Statuses">\n' + items + "</ul>\n" in page
    assert sum(counts.values()) == len(every) == 3


@pytest.mark.parametrize("status", ["pending_review", "rejected", "all"])
def test_queue_chip_for_the_effective_status_has_aria_current_true(site: Site, status: str) -> None:
    """The chip of the status the queue is read by — the one asked for, or pending review where
    nothing was — and no other says it is current, as a chip is not a page; nothing on the page
    is current as a page but the nav's own link."""
    page = site.get("/" if status == "pending_review" else f"/?status={status}").text

    assert [one for one, _, current in chips(page) if current] == [f"/?status={status}"]
    assert page.count('aria-current="true"') == 1
    # the one link current as a page is the nav's own, to the queue
    assert page.count('aria-current="page"') == 1
    assert '<a href="/" aria-current="page">Review</a>' in page


def test_queue_chips_are_a_list_after_the_form_and_not_a_nav(site: Site) -> None:
    """The chips stand between the filter form and the table, as a list; the nav is the one
    the page had."""
    page = site.get("/").text
    body = page[page.index('<main id="main" tabindex="-1">') :]

    assert page.count("<nav") == 1
    chips_at = body.index('aria-label="Statuses"')
    assert body.index("</form>\n") < chips_at
    assert body.index("</ul>\n") < body.index('<div class="table-wrap"')


def test_a_queue_page_asked_for_without_chips_has_none_between_its_form_and_its_table() -> None:
    """The page function, asked with no chips, puts nothing between the form and the table."""
    body = queue_page(Pen(()), [], (), source="", status="all")

    assert '</form>\n<div class="table-wrap"' in body, body[300:500]


def next_item(page: str) -> tuple[str, str] | str:
    """The way on to the next item: where the link goes and its words; or the words that say
    there is none."""
    found = re.findall(r'<p class="next">(.*?)</p>\n', page, re.S)
    assert len(found) == 1, "the page says once where the next item is"
    link = re.fullmatch(r'<a href="([^"]+)">(.*?)</a>', found[0])
    return (html.unescape(link[1]), link[2]) if link else found[0]


def test_item_links_to_the_next_pending_item_by_task_id(site: Site) -> None:
    """The first pending item links to the pending item whose task id sorts after it; an item
    of another status links there too, as the way on does not depend on what it is."""
    # the admitted item sorts before both pending ones, so its way on is the first of them
    assert ADMITTED < TASK_ID < OTHER
    for shown, way_on in ((TASK_ID, OTHER), (ADMITTED, TASK_ID)):
        page = site.get(item(shown)).text

        assert next_item(page) == (item(way_on), "Next pending item")


def test_the_way_on_stands_after_the_notice_and_before_the_statement(site: Site) -> None:
    """On an item's page the way on is a line of its own: after the notice the page carries
    where it was reached by a decision, and before the problem statement."""
    page = site.get(f"{item(TASK_ID)}?done=request_changes").text
    assert '<p class="notice">Changes requested; the item still waits.</p>' in page

    notice = page.index('<p class="notice">')
    way_on = page.index('<p class="next">')
    statement = page.index('<section id="statement">')
    assert notice < way_on < statement
    for shown in (ADMITTED, OTHER):
        page = site.get(item(shown)).text
        assert '<p class="notice">' not in page
        assert page.index('<p class="next">') < page.index('<section id="statement">')


def test_the_queue_s_chips_wrap_and_the_current_one_is_filled_with_the_accent(
    site: Site,
) -> None:
    """The chips are a list that wraps and carries no markers, so in a narrow window they take
    as many lines as they need; the chip of the status the queue is read by is filled with the
    accent, under its own ink."""
    css = site.get("/static/app.css").text

    chips = _declarations(css, ".chips")
    assert _value(chips, "flex-wrap") == "wrap"
    assert _value(chips, "list-style") == "none"
    current = _declarations(css, '.chips a[aria-current="true"]')
    assert _value(current, "background") == "var(--accent)"
    assert _value(current, "color") == "var(--accent-ink)"


def test_last_pending_item_links_to_the_first_other_pending_item(site: Site) -> None:
    page = site.get(item(OTHER)).text

    assert next_item(page) == (item(TASK_ID), "Next pending item")


def test_with_no_pending_item_left_the_item_says_no_pending_items(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / SERVED, clock=FakeClock(NOW)) as catalog:
        queue.approve(catalog, OTHER, reviewer="hana", bucket="15_min_1_h", brief=BRIEF)
    page = site.get(item(TASK_ID)).text
    assert next_item(page) == "No pending items."
    assert "Next pending item" not in page
    # the item just approved still has its way on: the one pending item left
    page = site.get(item(OTHER)).text
    assert next_item(page) == (item(TASK_ID), "Next pending item")


def test_next_item_links_quote_their_identifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task id holding what a path reads specially comes through the link as what it is."""
    ids = ['github:acme/a&b#c?"/x:1', 'github:acme/a&b#c?"/x:2']
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    config = write_config(tmp_path, [entry])
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    with FileCatalog(tmp_path / SERVED) as catalog:
        for task_id in ids:
            add(catalog, task_id, "payments-core", "Fix it", AdmissionStatus.PENDING_REVIEW)
    with served(WebApp(load_config(str(config)))) as running:
        (first, second) = (running.get(item(one)).text for one in ids)

    assert next_item(first) == (item(ids[1]), "Next pending item")
    assert next_item(second) == (item(ids[0]), "Next pending item")


def test_existing_redirects_are_unchanged(site: Site) -> None:
    reply = site.post(
        f"{item()}/request-changes", {"reviewer": "hana", "note": "say which error is returned"}
    )

    assert (reply.status, reply.headers.get("location")) == (
        303,
        f"{item()}?done=request_changes",
    )


# --- what the gate found no test reading ----------------------------------------------------------

BEFORE = "github:acme/aaa:1"  # a task id that sorts before every other of the site


def test_the_way_on_passes_over_a_pending_item_that_sorts_before(
    site: Site, tmp_path: Path
) -> None:
    """Where a pending item sorts before the one shown and another after it, the way on is the
    one after: the first other pending item is taken only where none sorts after."""
    assert BEFORE < TASK_ID < OTHER
    with FileCatalog(tmp_path / SERVED, clock=FakeClock(NOW)) as catalog:
        add(catalog, BEFORE, "ledger", "Fix it", AdmissionStatus.PENDING_REVIEW)

    page = site.get(item(TASK_ID)).text
    assert next_item(page) == (item(OTHER), "Next pending item")
    page = site.get(item(OTHER)).text
    assert next_item(page) == (item(BEFORE), "Next pending item")


def test_a_status_that_is_no_status_is_refused_with_a_page_saying_not_found(site: Site) -> None:
    reply = site.get("/?status=finished")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text


def test_the_queue_is_titled_Queue_however_it_is_read(site: Site) -> None:
    for path in ("/", "/?status=all", "/?status=pending_review", "/?source=ledger&status=all"):
        assert "<title>assay review – Queue</title>" in site.get(path).text, path


def test_the_way_on_passes_over_an_item_that_is_not_pending_and_sorts_ids_as_text(
    site: Site, tmp_path: Path
) -> None:
    """Task ids sort as text — ``:10`` before ``:2`` — and an item that is not pending is
    passed over wherever it sorts: from ``zz:10`` the way on is ``zz:2``, over the admitted
    ``zz:11``."""
    first, middle, last = "github:acme/zz:1", "github:acme/zz:10", "github:acme/zz:2"
    admitted = "github:acme/zz:11"
    assert first < middle < admitted < last
    with FileCatalog(tmp_path / SERVED, clock=FakeClock(NOW)) as catalog:
        for task_id in (first, middle, last):
            add(catalog, task_id, "ledger", "Fix it", AdmissionStatus.PENDING_REVIEW)
        add(catalog, admitted, "ledger", "Fix it", AdmissionStatus.ADMITTED)

    assert next_item(site.get(item(first)).text) == (item(middle), "Next pending item")
    assert next_item(site.get(item(middle)).text) == (item(last), "Next pending item")
    assert next_item(site.get(item(admitted)).text) == (item(last), "Next pending item")


def test_the_queue_reads_every_record_once_for_its_chips_and_its_sources(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chips' counts and the list of sources come from one read of every record, beside
    the one read of the rows the queue shows."""
    reads: list[int] = []
    listed = FileCatalog.list_records

    def counting(self: FileCatalog, *wanted: Any) -> Any:
        reads.append(len(wanted))
        return listed(self, *wanted)

    monkeypatch.setattr(FileCatalog, "list_records", counting)
    page = site.get("/?source=ledger&status=all")

    assert page.status == 200
    assert 'aria-label="Statuses"' in page.text
    assert reads == [1, 0], "the rows read with a filter, every record read without one"


def test_under_a_source_filter_the_chips_are_of_the_whole_queue(site: Site, tmp_path: Path) -> None:
    """The chips count every record of the catalog whatever source the queue is read by, and
    each leads to the queue of every source read by its status."""
    page = site.get("/?source=ledger&status=all").text
    with FileCatalog(tmp_path / SERVED) as catalog:
        every = catalog.list_records()
    counts = Counter(one.admission_status.value for one in every)

    assert any(one.source.source_id != "ledger" for one in every), "the filter leaves records out"
    assert chips(page) == [
        (f"/?status={one}", f"{_WORDS[one]} ({counts[one]})", False) for one in _STATUSES
    ] + [("/?status=all", f"All ({len(every)})", True)]
