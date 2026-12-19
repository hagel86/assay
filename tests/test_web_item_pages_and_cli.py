"""The review app's item pages, what its actions hand the queue, and `assay web` itself.

A GET of a path with no page is said so exactly; a pull that earned no record is served as its
task's page at 200 under the task's id; a statement that is no UTF-8 is read forgivingly, one
replacement character a bad byte; and a rejected item's page ends at its patches, with no
actions and nothing more. The verdict and edit actions hand the queue's own functions the
config's resolved credentials, so what a reviewer's free text stores is scrubbed of them, and
the approve hands it the config's own brief minimum and the bucket as given. `run_web` builds
the app from the config and serves its queue over HTTP. And the `assay web` command's help is
behaviour: the command's own entry and each option's metavar and phrases, asked for from the
real parser; the config file reaches `load_config` as the command was given it; and a config
it cannot load prints one line naming that file and exits 1.

An ``http.client`` connection talks to the real server on the loopback over a catalog built in
a temp dir (the fixtures and helpers of ``test_web_app``); the CLI tests drive the real parser
and inject doubles the way ``test_cli_main_dispatch`` does.
"""

from __future__ import annotations

import http.client
import threading
from collections.abc import Iterator
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseServer

import pytest
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word
from test_cli_main_dispatch import _CONFIG, _FakeConfig, _Handled, _recorder
from test_collect_cli import source_entry
from test_edit_statement import CLEAN, GOLD, LATER, TASK_ID
from test_review import write_config
from test_web_app import (
    BRIEF,
    BUCKET,
    OTHER,
    REFUSED,
    SERVED,
    TOKEN,
    TOKEN_ENV,
    Site,
    build,
    edits_of,
    flat,
    item,
    served,
    shown,
    stored,
    verdicts,
)

from assay import cli
from assay.catalog.records import AdmissionStatus, ReviewVerdict, StatementEdit
from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.config.errors import ConfigError
from assay.review import queue
from assay.web.app import WebApp, run_web


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app of ``test_web_app`` over its catalog of three records and one decision, with the
    source's credential in the environment and ``review.min_brief_chars`` set to 10 — a brief
    minimum a config may set, under the queue's own default."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    config = write_config(tmp_path, [entry], review={"min_brief_chars": 10})
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / SERVED)
    with served(WebApp(load_config(str(config)))) as running:
        yield running


# --- the pages of an item -------------------------------------------------------------------------


def test_a_get_of_a_path_with_no_page_is_said_so_exactly(site: Site) -> None:
    reply = site.get("/no-such-page")
    unrouted = site.get(f"{item()}/approve")  # a get of an item's post-only action

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "<p>No such page.</p>" in reply.text
    assert (unrouted.status, "<p>No such page.</p>" in unrouted.text) == (404, True)


def test_a_decision_is_served_as_the_task_s_page_at_200_under_the_task_s_id(site: Site) -> None:
    """A pull that earned no record is its task's page: the title and the heading are the
    task's id, and the answer is 200."""
    reply = site.get(item(REFUSED))

    assert reply.status == 200
    assert f"<title>assay review – {REFUSED}</title>" in reply.text
    assert f"<h1>{REFUSED}</h1>" in reply.text


def test_a_pending_item_s_page_answers_200(site: Site) -> None:
    assert site.get(item()).status == 200


def test_the_item_page_lists_the_tests_inside_the_gold_patch(site: Site, tmp_path: Path) -> None:
    with FileCatalog(tmp_path / SERVED) as catalog:
        record = stored(tmp_path / SERVED, TASK_ID)
        catalog.upsert_record(replace(record, inline_tests=("src/refund.py", "src/gateway.py")))

    page = flat(site.get(item()).text)

    assert "tests inside the gold patch: src/refund.py, src/gateway.py" in page
    assert "check that the statement or the brief says what they must check, or reject." in page


def test_a_statement_that_is_no_utf8_is_read_forgivingly_one_replacement_a_bad_byte(
    site: Site, tmp_path: Path
) -> None:
    """A statement blob that is no UTF-8 does not break the page: every bad byte is one
    replacement character on it, and the answer is still 200."""
    with FileCatalog(tmp_path / SERVED) as catalog:
        record = stored(tmp_path / SERVED, TASK_ID)
        catalog.upsert_record(
            replace(
                record,
                problem_statement_ref=catalog.put_blob(b"before \xff middle \xfe after"),
            )
        )

    reply = site.get(item())

    assert reply.status == 200
    assert '<pre class="statement prose">before \ufffd middle \ufffd after</pre>' in reply.text


def test_a_rejected_item_s_page_ends_at_its_patches_with_no_actions(site: Site) -> None:
    refused = site.post(
        f"{item(OTHER)}/reject", {"reviewer": "hana", "reason": "the tests are wrong"}
    )
    assert refused.status == 303

    page = flat(site.get(item(OTHER)).text)

    assert 'id="actions"' not in page
    assert 'id="editor"' not in page
    assert (
        "<details><summary>Gold patch</summary>"
        f'<pre class="patch">{shown(GOLD)}</pre></details></section></main></body></html>' in page
    )


# --- what a verdict or an edit hands the queue ----------------------------------------------------


def test_a_reject_stores_its_reason_scrubbed_of_the_config_s_credentials(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)

    reply = site.post(
        f"{item(OTHER)}/reject", {"reviewer": "hana", "reason": f"the log holds {TOKEN} in full"}
    )

    assert reply.status == 303
    assert verdicts(tmp_path / SERVED, OTHER) == (
        ReviewVerdict(OTHER, "hana", "reject", ("the log holds *** in full",), (), LATER),
    )


def test_a_request_for_changes_stores_its_note_scrubbed_of_the_config_s_credentials(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)

    reply = site.post(
        f"{item()}/request-changes",
        {"reviewer": "hana", "note": f"the statement embeds {TOKEN}; shorten it"},
    )

    assert reply.status == 303
    assert verdicts(tmp_path / SERVED, TASK_ID) == (
        ReviewVerdict(
            TASK_ID,
            "hana",
            "request_changes",
            ("the statement embeds ***; shorten it",),
            (),
            LATER,
        ),
    )


def test_an_approve_stores_the_brief_scrubbed_of_the_config_s_credentials(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    brief = f"{BRIEF} The run's token is {TOKEN}."

    reply = site.post(f"{item()}/approve", {"reviewer": "hana", "bucket": BUCKET, "brief": brief})

    assert (reply.status, reply.headers.get("location")) == (303, f"{item()}?done=approved")
    web = stored(tmp_path / SERVED, TASK_ID)
    assert web.admission_status is AdmissionStatus.ADMITTED
    assert web.requirements_brief == f"{BRIEF} The run's token is ***."


def test_a_statement_edit_stores_its_reason_scrubbed_of_the_config_s_credentials(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    before = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref

    reply = site.post(
        f"{item()}/statement",
        {"reviewer": "hana", "reason": f"it showed {TOKEN} to the solver", "text": CLEAN},
    )

    assert (reply.status, reply.headers.get("location")) == (
        303,
        f"{item()}?done=statement_saved",
    )
    after = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref
    assert after != before
    assert edits_of(tmp_path / SERVED, TASK_ID) == (
        StatementEdit(TASK_ID, "hana", "it showed *** to the solver", before, after, LATER),
    )


def test_an_approve_refuses_a_brief_that_is_the_bucket_s_own_name(site: Site) -> None:
    """A brief that says the bucket and nothing else is a placeholder the app refuses before
    anything is stored, whatever its length."""
    reply = site.post(
        f"{item()}/approve", {"reviewer": "hana", "bucket": BUCKET, "brief": "15 min 1 h"}
    )

    assert reply.status == 400
    message = (
        f"cannot approve {TASK_ID}: the brief is a placeholder (it is the bucket's name); "
        "write what the task asks for, or tick the force box to approve it as it is"
    )
    assert f'<p class="error">{shown(message)}</p>' in reply.text


def test_a_forced_approve_says_in_its_row_the_brief_minimum_the_config_set(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app hands the queue the config's own ``review.min_brief_chars``: a brief forced
    past the guardrail says, in its audit row, the minimum this config set."""
    monkeypatch.setattr(queue, "_now", lambda: LATER)

    reply = site.post(
        f"{item()}/approve",
        {"reviewer": "hana", "bucket": BUCKET, "brief": "short", "force": "yes"},
    )

    assert (reply.status, reply.headers.get("location")) == (303, f"{item()}?done=approved")
    assert verdicts(tmp_path / SERVED, TASK_ID) == (
        ReviewVerdict(
            TASK_ID,
            "hana",
            "approve",
            (
                "approved with --force: the brief is 5 characters, under the 10 of "
                "review.min_brief_chars",
            ),
            (),
            LATER,
        ),
    )


# --- run_web --------------------------------------------------------------------------------------


def test_run_web_builds_the_app_from_its_config_and_serves_its_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`assay web` serves the config's queue over HTTP until serving ends, prints the address
    once, and returns 0."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    pages: list[tuple[int, str]] = []
    where: list[str] = []

    def one_queue_page(server: ThreadingHTTPServer) -> None:
        """Serve for one request, read the queue page off the socket, then stop."""
        loop = threading.Thread(target=BaseServer.serve_forever, args=(server,), daemon=True)
        loop.start()
        port = int(server.server_address[1])
        where.append(f"http://127.0.0.1:{port}")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            response = connection.getresponse()
            pages.append((response.status, response.read().decode("utf-8")))
        finally:
            connection.close()
            server.shutdown()
            loop.join()

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", one_queue_page)

    assert run_web(load_config(str(write_config(tmp_path, [entry]))), port=0) == 0

    assert len(pages) == 1 and pages[0][0] == 200, pages
    assert "<h1>Queue</h1>" in pages[0][1] and TASK_ID in pages[0][1]
    assert capsys.readouterr().out == f"assay web: listening on {where[0]}\n"


# --- the assay web command ------------------------------------------------------------------------

# One row per help entry: the --help that is asked, the token whose own entry is asserted on,
# the metavar the entry must show (None for the command's own entry), and phrases of its help.
WEB_HELP_ROWS: list[tuple[list[str], str, str | None, tuple[str, ...]]] = [
    (
        ["--help"],
        "web",
        None,
        ("serve the review queue and each item in a browser, on the loopback (E8)",),
    ),
    (["web", "--help"], "--config", "FILE", ("the collector YAML",)),
    (["web", "--help"], "--port", "N", ("the port to listen on",)),
    (["web", "--help"], "--host", "ADDRESS", ("only 127.0.0.1 is served",)),
]

WEB_HELP_IDS = [
    f"{'-'.join(argv[:-1]) or 'assay'}-{token.lstrip('-')}" for argv, token, _, _ in WEB_HELP_ROWS
]


@pytest.mark.parametrize(("argv", "token", "metavar", "phrases"), WEB_HELP_ROWS, ids=WEB_HELP_IDS)
def test_the_help_entry_of_the_web_command_and_of_every_option_carries_its_metavar_and_phrases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    token: str,
    metavar: str | None,
    phrases: tuple[str, ...],
) -> None:
    entry = _entry(_help_text(capsys, argv), token)
    if metavar is not None:
        wanted = f"{token} {metavar}" if token.startswith("-") else metavar
        assert _word(entry, wanted), (
            f"the help entry of {token} does not show {wanted!r}: {entry!r}"
        )
    for phrase in phrases:
        assert _word(entry, phrase), f"the help entry of {token} does not say {phrase!r}: {entry!r}"


def test_web_hands_load_config_the_file_as_given_and_run_web_the_parsed_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded: list[object] = []

    def fake_load(path: str) -> _FakeConfig:
        loaded.append(path)
        return _CONFIG

    handled: _Handled = []
    monkeypatch.setattr(cli, "load_config", fake_load)
    monkeypatch.setattr(cli, "run_web", _recorder(handled))

    rc = cli.main(["web", "--config", "review.yaml", "--port", "9000", "--host", "127.0.0.1"])

    assert rc == 0
    assert loaded == ["review.yaml"], loaded
    expected = (_CONFIG,), {"host": "127.0.0.1", "port": 9000, "eval_config": None}
    assert handled == [expected], handled


def test_a_web_config_error_names_the_file_the_command_was_given_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A config the command cannot load is one line per problem on stderr, led by the config
    file as the command was given it, and the exit code is 1."""

    def refuse(_path: str) -> _FakeConfig:
        raise ConfigError(("sources.acme: bad entry",))

    monkeypatch.setattr(cli, "load_config", refuse)

    rc = cli.main(["web", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: collector.yaml: sources.acme: bad entry\n", out.err
    assert out.out == "", out.out
