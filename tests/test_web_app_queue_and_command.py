"""The queue's page, a page that says one thing, and `assay review web` end to end.

The page functions of :mod:`assay.web.pages` are asked directly: the HTML a reviewer reads
is the behaviour, down to the join of the select's options and the eval link's place. The
answers on the wire are read from the real server, headers as they are spelled there. The
command is served through :func:`assay.web.app.run_web` on the loopback and its arguments
asked of the real parser the way the other CLI tests do.
"""

from __future__ import annotations

import http.client
import threading
from collections.abc import Callable, Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import make_task_record
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word
from test_cli_main_dispatch import _CONFIG, _FakeConfig, _Handled, _recorder
from test_collect_cli import source_entry
from test_edit_statement import TASK_ID
from test_review import write_config
from test_web_app import TOKEN, TOKEN_ENV, Site, badges, build, href, served
from test_web_eval_pages import eval_runs, review_app, write_eval_config

from assay import cli
from assay.config import load_config
from assay.eval.config import load_eval_config
from assay.web.app import run_web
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
    assert "<h1>Eval runs</h1>" in eval_page, eval_page[:400]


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
