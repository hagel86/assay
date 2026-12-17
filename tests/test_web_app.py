"""The local review app (`assay web`): where it listens, what it refuses, what it shows.

An ``http.client`` connection talks to the real server on the loopback, over a catalog built in
a temp dir. No browser, no agent, no container: the app reads the catalog and writes it only
through ``assay.review.queue``.
"""

from __future__ import annotations

import difflib
import html
import http.client
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from conftest import COLLECTED, make_task_record
from test_catalog_store import FakeClock, make_record
from test_collect_cli import source_entry
from test_edit_statement import (
    CHECKED,
    CLEAN,
    DRAIN,
    GOLD,
    GOLD_PATHS,
    LATER,
    LEAKY,
    NAMES,
    NOW,
    RAISE,
    TASK_ID,
    TEST,
)
from test_review import write_config

from assay.catalog.records import (
    LEAK_KINDS,
    AdmissionStatus,
    DecisionRun,
    ReviewVerdict,
    StatementEdit,
    TaskRecord,
)
from assay.catalog.store import FileCatalog
from assay.collect.record import build_statement
from assay.collect.runlog import SETUP_FAILED
from assay.collect.statement import FixFacts, find_leaks
from assay.config import load_config
from assay.review import queue
from assay.web.app import (
    BODY_CAP,
    FORM,
    POLICY,
    Request,
    WebApp,
    WebRefused,
    _declared,
    bind_address,
    run_web,
)

OTHER = "github:acme/payments-core:2"  # pending, a ticket's statement
ADMITTED = "github:acme/ledger:7"  # admitted by a reviewer, one test pruned
REFUSED = "github:acme/ledger:8"  # a decision and no record
SCRIPT = "<script>alert(1)</script>"
F2P = "tests/test_refund.py::test_retry_twice"
KEPT = "tests/test_refund.py::test_retry_never"
P2P = "tests/test_refund.py::test_success"
TOKEN_ENV = "ASSAY_WEB_TEST_TOKEN"
TOKEN = "ghp_" + "a1" * 16
BRIEF = "The retry may run twice at most, and only after a timeout."
PRUNE_REASON = "the test is flaky on the arm runners"
DETAIL = "[setup_failed] state C run 1: no pytest-json report was found in the log"
LOG = "npm ERR! could not find a passwd entry for the current user\n"
ROW = '<tr><td><a href="/item/'


def shown(text: str) -> str:
    """The text as a page holds it: HTML-escaped, quotes included."""
    return html.escape(text, quote=True)


def flat(text: str) -> str:
    """The page as a browser reads it, without the line breaks between two tags."""
    return re.sub(r">\s+<", "><", text)


def _open_tags(page: str, tag: str) -> list[str]:
    """The opening tags of ``tag`` on a page, attributes included."""
    return re.findall(rf"<{tag}\b[^>]*>", page)


def _classes(tag: str) -> list[str]:
    """The classes an opening tag names."""
    found = re.search(r'\bclass="([^"]*)"', tag)
    return found.group(1).split() if found else []


def _declarations(css: str, selector: str) -> str:
    """The declarations of every rule whose selector list names ``selector`` exactly,
    comments aside. A selector the sheet does not write has none."""
    bare = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    bodies = []
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", bare):
        names = [one.strip() for one in sel.split(",")]
        if selector in names:
            bodies.append(body)
    return "\n".join(bodies)


def _value(body: str, prop: str) -> str:
    """The last value a declaration block gives ``prop``, or nothing when it sets none.
    The last one wins, as it does in a style sheet."""
    found = ""
    for match in re.finditer(rf"(?:^|[;\n])\s*{re.escape(prop)}\s*:\s*([^;]+)", body):
        found = match.group(1).strip()
    return found


def badges(group: str, *values: str, sep: str = "") -> str:
    """``values`` as the pages badge them: a span whose class names the group and the value.
    Two badges stand with nothing between on a page read through ``flat``, and with ``sep``
    between on a page as it is served."""
    return sep.join(f'<span class="badge badge-{group}-{one}">{one}</span>' for one in values)


def href(task_id: str = TASK_ID) -> str:
    """The item's path: its task id as one path segment."""
    return quote(task_id, safe="")


def item(task_id: str = TASK_ID) -> str:
    return f"/item/{href(task_id)}"


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    text: str


class Site:
    """The app, as a browser on the same machine talks to it."""

    def __init__(self, app: WebApp, server: ThreadingHTTPServer) -> None:
        self.app = app
        self.address = (str(server.server_address[0]), int(server.server_address[1]))

    @property
    def port(self) -> int:
        return self.address[1]

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def get(self, path: str, *, host: str | None = None) -> Reply:
        return self.send("GET", path, host=host)

    def post(self, path: str, form: dict[str, str] | None = None, *, origin: str = "same") -> Reply:
        """A form post carrying the app's token. ``origin`` is ``"same"`` for the app's own
        origin and ``""`` to send none; a form may override ``csrf``."""
        fields = {"csrf": self.app.token, **(form or {})}
        sent = {"Content-Type": "application/x-www-form-urlencoded"}
        if origin:
            sent["Origin"] = self.origin if origin == "same" else origin
        return self.send("POST", path, form=fields, headers=sent)

    def send(
        self,
        method: str,
        path: str,
        *,
        form: dict[str, str] | None = None,
        host: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        sent = dict(headers or {})
        if host is not None:
            sent["Host"] = host
        body = urlencode(form).encode("utf-8") if form is not None else None
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            return Reply(
                response.status,
                {key.lower(): value for key, value in response.getheaders()},
                response.read().decode("utf-8"),
            )
        finally:
            connection.close()


def add(
    catalog: FileCatalog,
    task_id: str,
    source_id: str,
    text: str,
    status: AdmissionStatus,
    *,
    checked: bool = False,
    test_patch: str = TEST,
    **overrides: Any,
) -> None:
    """Store one record as the collector would have: its statement with the canary, its two
    patches as blobs, and — when the pull's own text stood for the statement — what reading it
    for the fix found."""
    statement = build_statement(text, "", catalog.canary_id)
    facts = FixFacts(GOLD, test_patch, GOLD_PATHS, NAMES if checked else ())
    leaks = find_leaks(statement, facts) if checked else ()
    fields: dict[str, Any] = {
        "status": status,
        "collected_at": COLLECTED,
        "rejection_code": None,
        "canary_id": catalog.canary_id,
        "problem_statement_ref": catalog.put_blob(statement.encode("utf-8")),
        "test_patch_ref": catalog.put_blob(test_patch.encode("utf-8")),
        "gold_patch_ref": catalog.put_blob(GOLD.encode("utf-8")),
        "tracker": CHECKED if checked else make_task_record().tracker,
        "gates": replace(
            make_task_record().gates,
            leak_flags=tuple(kind for kind in LEAK_KINDS if any(one.kind == kind for one in leaks)),
        ),
        "statement_leaks": leaks,
        "gold_paths": GOLD_PATHS if checked else (),
        "fix_identifiers": NAMES if checked else (),
    }
    fields.update(overrides)
    catalog.upsert_record(make_record(task_id, source_id, **fields))


def build(root: Path) -> None:
    """A catalog of three records and one decision (see the ``site`` fixture)."""
    log = LOG.encode("utf-8")
    with FileCatalog(root, clock=FakeClock(NOW)) as catalog:
        add(catalog, TASK_ID, "payments-core", LEAKY, AdmissionStatus.PENDING_REVIEW, checked=True)
        add(
            catalog,
            OTHER,
            "payments-core",
            f"Fix the retry {SCRIPT} now",
            AdmissionStatus.PENDING_REVIEW,
            fail_to_pass=(F2P, KEPT),
        )
        add(
            catalog,
            ADMITTED,
            "ledger",
            CLEAN,
            AdmissionStatus.PENDING_REVIEW,
            test_patch=f"+# {SCRIPT}\n",
            fail_to_pass=(F2P, KEPT),
        )
        queue.approve(
            catalog,
            ADMITTED,
            reviewer="hana",
            bucket="under_15_min",
            brief=BRIEF,
            prune_f2p=(F2P,),
            prune_reason=PRUNE_REASON,
            decided_at=NOW,
        )
        catalog.record_decision(
            REFUSED,
            source_id="ledger",
            outcome="rejected",
            code=SETUP_FAILED,
            stage="validate",
            collector_version="0.1.0",
            config_hash="sha256:" + "a" * 64,
            detail=DETAIL,
            runs=(DecisionRun("C", 1, 137, catalog.put_blob(log), len(log)),),
        )


def stored(root: Path, task_id: str) -> TaskRecord:
    """The record stored under ``task_id`` in the catalog at ``root``, read afresh."""
    with FileCatalog(root) as catalog:
        record = catalog.get_record(task_id)
        assert record is not None, f"no record is stored for {task_id}"
        return record


def verdicts(root: Path, task_id: str) -> tuple[ReviewVerdict, ...]:
    """The verdict rows stored for ``task_id`` in the catalog at ``root``."""
    with FileCatalog(root) as catalog:
        return catalog.review_verdicts(task_id)


SERVED = "catalog"  # the catalog the app serves
EXPECTED = "expected"  # its twin, for what the queue's own functions write


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """A serving app over a catalog of four: TASK_ID pending, its leaky pull statement read for
    the fix; OTHER pending, a ticket's statement holding a script tag; ADMITTED admitted by a
    reviewer with a brief and a test pruned, its test patch holding a script tag; REFUSED a
    decision with its kept log. The source's credential is TOKEN."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    config = write_config(tmp_path, [entry])
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / SERVED)
    build(tmp_path / EXPECTED)
    with served(WebApp(load_config(str(config)))) as running:
        yield running


@contextmanager
def served(app: WebApp) -> Iterator[Site]:
    """``app``, serving on a free loopback port until the block ends."""
    server = app.listen(0)
    # The accept loop notices that the block is over when its poll returns, so it polls twenty
    # times a second: its half second is a long wait, a few hundred blocks into a run.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield Site(app, server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# --- where it listens -----------------------------------------------------------------------------


def test_the_app_binds_to_the_loopback_only() -> None:
    assert bind_address("127.0.0.1") == "127.0.0.1"
    for host in ("0.0.0.0", "localhost", "::1", "127.0.0.2", ""):
        with pytest.raises(WebRefused) as error:
            bind_address(host)
        assert str(error.value) == f"the app binds to 127.0.0.1 only, not {host!r}"


def _interrupted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Make serving end at once, as Ctrl-C does, and keep where each server listened."""
    listened: list[tuple[Any, ...]] = []

    def interrupt(server: ThreadingHTTPServer) -> None:
        listened.append(server.server_address)
        raise KeyboardInterrupt

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", interrupt)
    return listened


def test_run_web_refuses_another_address_before_it_listens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listened = _interrupted(monkeypatch)

    with pytest.raises(WebRefused):
        run_web(load_config(str(write_config(tmp_path))), host="0.0.0.0", port=0)

    assert listened == []


def test_run_web_says_where_it_listens_and_ends_quietly_on_an_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listened = _interrupted(monkeypatch)

    assert run_web(load_config(str(write_config(tmp_path))), port=0) == 0

    assert len(listened) == 1 and listened[0][0] == "127.0.0.1"
    assert capsys.readouterr().out == (
        f"assay web: listening on http://127.0.0.1:{listened[0][1]}\n"
    )


# --- what it refuses ------------------------------------------------------------------------------


def test_the_server_listens_on_the_loopback_only(site: Site) -> None:
    assert site.address[0] == "127.0.0.1"
    assert site.get("/").status == 200


def test_a_foreign_host_header_is_refused(site: Site) -> None:
    """A page bound to a name but the loopback is what a rebinding attack needs."""
    port = site.port
    for host in (
        f"evil.example:{port}",
        f"127.0.0.1.evil.example:{port}",
        "127.0.0.1",
        f"localhost:{port + 1}",
        "",
    ):
        reply = site.get("/", host=host)
        assert reply.status == 403, host
        assert "payments-core" not in reply.text

    assert site.get("/", host=f"localhost:{port}").status == 200
    assert site.get("/", host=f"127.0.0.1:{port}").status == 200


def test_a_post_without_the_token_or_from_another_origin_is_refused_and_writes_nothing(
    site: Site, tmp_path: Path
) -> None:
    good = {"reviewer": "hana", "reason": "not a task"}
    refusals = [
        (good, "http://evil.example"),
        (good, f"http://127.0.0.1:{site.port + 1}"),
        (good, f"https://localhost:{site.port}"),
        (good, ""),
        ({**good, "csrf": "x" * 43}, "same"),
        ({**good, "csrf": ""}, "same"),
    ]
    for form, origin in refusals:
        reply = site.post(f"{item()}/reject", form, origin=origin)
        assert reply.status == 403, (form, origin)
        assert "payments-core" not in reply.text

    record = stored(tmp_path / SERVED, TASK_ID)
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.review_verdicts(TASK_ID) == ()


def test_a_post_that_is_no_form_or_too_long_is_refused_and_writes_nothing(
    site: Site, tmp_path: Path
) -> None:
    form = {"csrf": site.app.token, "reviewer": "hana", "reason": "not a task"}
    plain = site.send(
        "POST",
        f"{item()}/reject",
        form=form,
        headers={"Content-Type": "text/plain", "Origin": site.origin},
    )
    assert plain.status == 415

    trusted = {
        "host": f"127.0.0.1:{site.port}",
        "origin": site.origin,
        "content-type": FORM,
    }
    post = Request("POST", f"{item()}/reject", {}, trusted, None, b"", site.port)
    assert site.app.respond(post).status == 411
    at_cap = replace(post, length=BODY_CAP)
    assert site.app.respond(at_cap).status == 403  # read as a form, and it has no token
    assert site.app.respond(replace(post, length=BODY_CAP + 1)).status == 413
    assert _declared("abc") is None
    assert _declared("12") == 12

    record = stored(tmp_path / SERVED, TASK_ID)
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW


def test_every_answer_carries_the_content_security_policy(site: Site) -> None:
    for path in ("/", item(), "/no-such-page", f"{item()}/reject"):
        reply = site.get(path)
        assert reply.headers.get("content-security-policy") == POLICY, path
        assert reply.headers.get("x-content-type-options") == "nosniff"
        assert reply.headers.get("referrer-policy") == "no-referrer"
        assert reply.headers.get("cache-control") == "no-store"

    assert POLICY == (
        "default-src 'none'; script-src 'self'; style-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'; connect-src 'self'"
    )


def _sources(policy: str, name: str) -> tuple[str, ...]:
    """The sources one directive of a content security policy names, in the order written.
    A directive the policy does not set names nothing."""
    for part in policy.split(";"):
        words = part.split()
        if words and words[0] == name:
            return tuple(words[1:])
    return ()


def test_the_served_policy_lets_a_page_connect_to_itself_and_nothing_broader(site: Site) -> None:
    """The preview posts to its own origin with fetch, and the page's policy is what allows
    or blocks that. connect-src must name ``'self'`` and nothing broader: no star, no
    ``http:`` or ``https:`` scheme, and no other host."""
    header = site.get(item()).headers.get("content-security-policy", "")
    sources = _sources(header, "connect-src")
    assert sources == ("'self'",)
    assert "*" not in sources
    assert not any(source.startswith(("http:", "https:")) for source in sources)
    assert not any("://" in source for source in sources)


def test_no_page_holds_an_inline_script_or_a_style_attribute(site: Site) -> None:
    pages = [site.get(path).text for path in ("/", item(), item(OTHER), item(ADMITTED))]
    # a post that is refused is answered with the item's page again
    pages.append(site.post(f"{item()}/reject", {"reviewer": "hana", "reason": "  "}).text)
    assert pages[-1]
    for page in pages:
        assert re.findall(r"<script[^>]*>", page) == ['<script src="/static/app.js" defer>']
        assert " style=" not in page
        assert "javascript:" not in page


def test_the_style_sheet_and_the_script_are_served_and_nothing_beside_them(site: Site) -> None:
    style = site.get("/static/app.css")
    assert (style.status, style.headers.get("content-type")) == (200, "text/css; charset=utf-8")
    script = site.get("/static/app.js")
    assert (script.status, script.headers.get("content-type")) == (
        200,
        "text/javascript; charset=utf-8",
    )
    assert style.headers.get("content-security-policy") == POLICY
    assert site.get("/static/other.js").status == 404
    assert site.get("/static/../app.py").status == 404


# --- what it shows --------------------------------------------------------------------------------


def test_the_queue_lists_the_pending_items_with_what_a_reviewer_sorts_them_by(site: Site) -> None:
    page = site.get("/").text

    assert page.count(ROW) == 2
    merged = make_task_record().source.merged_at.date().isoformat()
    leaky = (
        f'<tr><td><a href="{item()}">{TASK_ID}</a></td><td>payments-core</td>'
        f"<td>{badges('severity', '2')}</td>"
        f"<td>{badges('flag', 'code_block', 'gold_line', 'new_identifier', sep=' ')}</td>"
        f"<td>1</td><td>1</td><td>{merged}</td></tr>"
    )
    assert leaky in page
    assert f'<a href="{item(OTHER)}">{OTHER}</a>' in page
    assert "<h1>Queue</h1>" in page
    assert ADMITTED not in page


def test_the_queue_filters_by_source_and_by_status(site: Site) -> None:
    assert site.get("/?source=payments-core").text.count(ROW) == 2
    assert site.get("/?source=ledger").text.count(ROW) == 0
    assert "No items." in site.get("/?source=ledger").text
    assert site.get("/?status=admitted").text.count(ROW) == 1
    assert f'<a href="{item(ADMITTED)}">{ADMITTED}</a>' in site.get("/?status=admitted").text
    assert site.get("/?status=all").text.count(ROW) == 3
    assert REFUSED not in site.get("/?status=all").text

    both = site.get("/?source=ledger&status=all").text
    assert both.count(ROW) == 1
    assert '<option value="ledger" selected>ledger</option>' in both
    assert '<option value="all" selected>every status</option>' in both
    assert '<option value="pending_review" selected>pending_review</option>' in site.get("/").text

    reply = site.get("/?status=finished")
    assert reply.status == 404
    assert "No status is called finished." in reply.text


def test_an_unknown_item_is_not_found(site: Site) -> None:
    reply = site.get("/item/nope")
    assert reply.status == 404
    assert "No item is stored for nope." in reply.text

    posted = site.post("/item/nope/reject", {"reviewer": "hana", "reason": "not a task"})
    assert posted.status == 404
    assert "No item is stored for nope." in posted.text
    assert site.post(f"{item()}/retire", {"reviewer": "hana"}).status == 404
    assert site.get("/no-such-page").status == 404


def test_the_item_page_shows_the_statement_the_tests_and_the_gates(
    site: Site, tmp_path: Path
) -> None:
    page = flat(site.get(item()).text)
    record = stored(tmp_path / SERVED, TASK_ID)
    with FileCatalog(tmp_path / "catalog") as catalog:
        statement = catalog.get_blob(record.problem_statement_ref).decode("utf-8")

    assert f"<h1>{TASK_ID}</h1>" in page
    assert (
        f"<p>{badges('status', 'pending_review')}, severity {badges('severity', '2')}</p>" in page
    )
    assert "source payments-core, pull 4821, merged 2026-11-16" in page
    assert f'<pre class="statement prose">{shown(statement)}</pre>' in page
    assert f"leak flags: {badges('flag', 'code_block', 'gold_line', 'new_identifier')}" in page
    leaks = (
        f"leaked from the fix: code_block ({shown(DRAIN)}), gold_line ({shown(DRAIN)}), "
        f"gold_line ({shown(RAISE)}), new_identifier (_drain_queue)"
    )
    assert leaks in page
    assert "statement: pull_request" in page
    assert (
        '<section id="tests"><h2>Tests</h2>'
        "<h3>Fail to pass (1)</h3>"
        f'<ul class="tests"><li>{F2P}</li></ul>'
        "<h3>Pass to pass (1)</h3>"
        f'<ul class="tests"><li>{P2P}</li></ul>'
        "<h3>Pruned by review</h3><p>none</p>"
        "<h3>Pruned as flaky</h3><p>none</p>"
        "<h3>Excused at base</h3><p>none</p>"
        "</section>"
    ) in page
    assert (
        '<section id="gates"><h2>Gates</h2>'
        '<dl class="gates"><dt>G1 oracle</dt><dd>pass</dd><dt>G2 pre-fix failure</dt><dd>pass</dd>'
        "<dt>G3 flake runs</dt><dd>3</dd><dt>G4 exploit</dt><dd>not_run</dd>"
        "<dt>Redactions</dt><dd>1</dd></dl>"
        f"<p>leak flags: {badges('flag', 'code_block', 'gold_line', 'new_identifier')}</p>"
        f"<p>{leaks}</p>"
        "<p>statement: pull_request</p>"
        "</section>"
    ) in page


def test_an_admitted_item_shows_its_verdicts_its_brief_and_its_pruned_test(
    site: Site, tmp_path: Path
) -> None:
    page = flat(site.get(item(ADMITTED)).text)

    assert f"<p>{badges('status', 'admitted')}, severity {badges('severity', '0')}</p>" in page
    assert "source ledger, pull 4821, merged 2026-11-16" in page
    assert "statement: ticket" in page
    assert "<h3>Fail to pass (1)</h3>" in page
    assert f'<ul class="tests"><li>{KEPT}</li></ul>' in page
    assert f'<h3>Pruned by review</h3><ul class="tests"><li>{F2P}</li></ul>' in page
    assert (
        '<section id="verdicts"><h2>Verdicts</h2><ol class="verdicts">'
        "<li>2026-12-10T09:00:00+00:00 by hana: approve — the test is flaky on the arm "
        "runners"
        "</li></ol></section>"
    ) in page
    assert (
        '<section id="brief"><h2>Requirements brief</h2>'
        f"<p>{BRIEF}</p><p>Difficulty bucket: under_15_min</p></section>"
    ) in page
    other = flat(site.get(item(OTHER)).text)
    assert '<section id="verdicts"><h2>Verdicts</h2><p>none</p></section>' in other
    assert (
        '<section id="brief"><h2>Requirements brief</h2><p>none</p>'
        "<p>Difficulty bucket: 15_min_1_h</p></section>"
    ) in other


def test_the_patches_are_shown_as_diffs_with_the_gold_patch_folded(
    site: Site, tmp_path: Path
) -> None:
    page = flat(site.get(item()).text)

    assert (
        '<section id="patches"><h2>Patches</h2>'
        "<details open><summary>Test patch</summary>"
        f'<pre class="patch">{shown(TEST)}</pre></details>'
        f'<details><summary>Gold patch</summary><pre class="patch">{shown(GOLD)}</pre></details>'
        "</section>"
    ) in page
    admitted = flat(site.get(item(ADMITTED)).text)
    patched = "+" + shown(f"# {SCRIPT}") + "\n"
    assert (
        f'<details open><summary>Test patch</summary><pre class="patch">{patched}</pre></details>'
        in admitted
    )


def test_the_statement_is_prose_and_a_patch_is_not(site: Site, tmp_path: Path) -> None:
    """The problem statement and a text of its history are prose: the page marks them so, and
    the style sheet wraps a long line of that class while keeping the breaks. A patch, the
    preview's diff and a run's log are not, so they still scroll sideways. Every textarea
    wraps: none turns wrapping off, and the sheet does not stop one."""
    page = site.get(item()).text
    pres = _open_tags(page, "pre")
    statements = [one for one in pres if "statement" in _classes(one)]
    patches = [one for one in pres if "patch" in _classes(one)]
    diffs = [one for one in pres if 'id="diff"' in one]
    assert statements
    assert all("prose" in _classes(one) for one in statements), statements
    assert patches
    assert all("prose" not in _classes(one) for one in patches), patches
    assert diffs
    assert all("prose" not in _classes(one) for one in diffs), diffs

    ref = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref
    history = [
        one
        for one in _open_tags(site.get(f"{item()}/statement/{ref}").text, "pre")
        if "statement" in _classes(one)
    ]
    assert history
    assert all("prose" in _classes(one) for one in history), history
    logs = [
        one for one in _open_tags(site.get(item(REFUSED)).text, "pre") if "log" in _classes(one)
    ]
    assert logs
    assert all("prose" not in _classes(one) for one in logs), logs

    areas = _open_tags(page, "textarea")
    assert areas
    assert all('wrap="off"' not in one for one in areas), areas
    css = site.get("/static/app.css").text
    prose = _declarations(css, ".prose")
    assert _value(prose, "white-space") == "pre-wrap"
    assert _value(prose, "overflow-wrap") == "anywhere"
    assert "pre-wrap" not in _declarations(css, "pre")
    assert "pre-wrap" not in _declarations(css, ".patch")
    assert "pre-wrap" not in _declarations(css, "#diff")
    textarea_css = _declarations(css, "textarea")
    assert textarea_css
    assert "nowrap" not in textarea_css
    assert re.search(r"white-space\s*:\s*pre\s*(?:;|$)", textarea_css) is None


def test_the_skip_link_is_out_of_sight_but_not_out_of_reach_and_in_view_once_focused(
    site: Site,
) -> None:
    """The style sheet hides the skip link without taking it out of the order a keyboard moves
    through — it is the first thing a keyboard reaches on a page — and shows it, in the page
    above the nav, once it has the focus."""
    css = site.get("/static/app.css").text

    hidden = _declarations(css, ".skip")
    assert _value(hidden, "position") == "absolute"
    assert _value(hidden, "clip-path") == "inset(50%)"
    assert _value(hidden, "display") != "none" and _value(hidden, "visibility") != "hidden"
    shown = _declarations(css, ".skip:focus")
    assert _value(shown, "position") == "static"
    assert _value(shown, "clip-path") == "none" and _value(shown, "overflow") == "visible"


def test_a_label_of_a_form_that_only_chooses_gives_way_to_the_width_of_its_row(
    site: Site,
) -> None:
    """A select grows to the longest line its list shows, and the label around it grew with it,
    past the edge of a narrow window. In a form that only chooses what to show the label now
    gives way to the width of its row, and the select in it narrows inside the label."""
    css = site.get("/static/app.css").text

    label = _declarations(css, 'form[method="get"] label')
    assert _value(label, "min-width") == "0"
    assert _value(label, "max-width") == "100%"
    assert _value(_declarations(css, 'form[method="get"] select'), "min-width") == "0"


def test_the_headings_of_a_run_s_arms_table_wrap_so_no_column_stands_behind_the_scroll(
    site: Site,
) -> None:
    """A scoped heading stays on one line, and a table whose columns do not fit scrolls to its
    last ones. The arms table of a run's page has more columns than a wide window holds that way,
    and its cost and egress columns stood behind the scroll: its column headings wrap instead."""
    css = site.get("/static/app.css").text

    assert _value(_declarations(css, 'th[scope="col"]'), "white-space") == "nowrap"
    assert _value(_declarations(css, '.arms th[scope="col"]'), "white-space") == "normal"


def test_a_rejected_pull_is_shown_by_its_decision_with_what_its_runs_printed(site: Site) -> None:
    page = flat(site.get(item(REFUSED)).text)

    assert f'<main id="main" tabindex="-1"><h1>{REFUSED}</h1><p>source ledger</p>' in page
    assert (
        '<section id="decision"><h2>Decision</h2>'
        "<p>rejected, setup_failed, at validate</p>"
        f"<p>detail: {DETAIL}</p>"
        f"<details open><summary>C run 1, exit 137 ({len(LOG.encode('utf-8'))} B)</summary>"
        f'<pre class="log">{shown(LOG)}</pre></details>'
        "</section>"
    ) in page
    assert 'id="decision"' not in flat(site.get(item(OTHER)).text)


def test_everything_a_pull_wrote_is_escaped(site: Site, tmp_path: Path) -> None:
    """A statement, a patch, a brief, a reason or a log holding markup is text on the page."""
    with FileCatalog(tmp_path / "catalog", clock=FakeClock(NOW)) as catalog:
        queue.request_changes(
            catalog, OTHER, reviewer=f'mallory"{SCRIPT}', note=f"<b>{SCRIPT}</b>", decided_at=NOW
        )
    pages = {
        path: site.get(path).text
        for path in ("/", item(), item(OTHER), item(ADMITTED), item(REFUSED))
    }
    for path, page in pages.items():
        assert SCRIPT not in page, path
        assert "<b><script>" not in page, path

    other = pages[item(OTHER)]
    assert f"Fix the retry {shown(SCRIPT)} now" in other
    reviewer = 'mallory"' + SCRIPT
    assert (
        "<li>2026-12-10T09:00:00+00:00 by "
        f"{shown(reviewer)}: request_changes — {shown('<b>' + SCRIPT + '</b>')}</li>"
    ) in other
    assert f"+{shown('# ' + SCRIPT)}" in pages[item(ADMITTED)]
    assert 'by mallory"' not in other


def test_a_credential_value_is_never_displayed(site: Site, tmp_path: Path) -> None:
    """A value that reached the catalog unscrubbed is not shown: the page shows ``***``."""
    with FileCatalog(tmp_path / "catalog", clock=FakeClock(NOW)) as catalog:
        record = stored(tmp_path / SERVED, ADMITTED)
        catalog.upsert_record(replace(record, requirements_brief=f"use {TOKEN} to log in"))

    page = site.get(item(ADMITTED)).text
    assert TOKEN not in page
    assert "use *** to log in" in page
    rows = site.get("/").text
    assert TOKEN not in rows


def test_pages_are_utf8_with_a_charset_the_browser_reads(site: Site) -> None:
    reply = site.get(item(OTHER))
    assert reply.headers.get("content-type") == "text/html; charset=utf-8"
    assert '<meta charset="utf-8">' in reply.text
    assert "<!doctype html>" in reply.text
    assert f"<title>assay review – {OTHER}</title>" in reply.text


# --- what else a page says -----------------------------------------------------------------------


def test_the_token_is_made_afresh_for_each_app_and_is_long_enough(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path)))

    one, two = WebApp(config), WebApp(config)

    assert len(one.token) == 43 and len(two.token) == 43
    assert one.token != two.token


def test_an_unreadable_catalog_is_one_page_saying_so_not_a_traceback(
    site: Site, tmp_path: Path
) -> None:
    (tmp_path / "catalog" / "catalog.sqlite").write_bytes(b"not a database" * 100)

    reply = site.get("/")

    assert reply.status == 500
    assert "The catalog could not be read: " in reply.text
    assert "catalog is not usable: file is not a database" in reply.text
    assert "Traceback" not in reply.text


def test_a_row_without_a_leak_flag_says_none_and_a_filter_it_cannot_read_is_escaped(
    site: Site,
) -> None:
    page = site.get("/").text
    merged = make_task_record().source.merged_at.date().isoformat()
    plain = (
        f'<tr><td><a href="{item(OTHER)}">{OTHER}</a></td><td>payments-core</td>'
        f"<td>{badges('severity', '0')}</td>"
        f"<td>none</td><td>2</td><td>1</td><td>{merged}</td></tr>"
    )
    assert plain in page
    assert site.get("/?source=payments-core").text.count(ROW) == 2

    reply = site.get("/?status=" + quote(SCRIPT, safe=""))

    assert reply.status == 404
    assert f"No status is called {shown(SCRIPT)}." in reply.text
    assert SCRIPT not in reply.text


def test_a_run_that_raised_and_one_whose_log_was_dropped_are_each_said(
    site: Site, tmp_path: Path
) -> None:
    skipped = "github:acme/ledger:9"
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.record_decision(
            skipped,
            source_id="ledger",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version="0.1.0",
            config_hash="sha256:" + "a" * 64,
            runs=(DecisionRun("B", 2, None), DecisionRun("C", 1, 1)),
        )

    page = flat(site.get(item(skipped)).text)

    assert (
        '<section id="decision"><h2>Decision</h2><p>skipped, not_merged, at gate</p>'
        "<p>B run 2, the runner raised, no log is kept</p>"
        "<p>C run 1, exit 1, no log is kept</p></section>"
    ) in page
    assert "detail:" not in page


# --- the actions ---------------------------------------------------------------------------------

BUCKET = "15_min_1_h"
GUARD = "write what the task asks for, or tick the force box to approve it as it is"


def twin(record: TaskRecord) -> TaskRecord:
    """The record as it compares with its twin in the other catalog: the two were made apart,
    so their canaries differ, with the name of the statement blob that carries them, and the
    app's catalog keeps the real clock while its twin keeps a fake one."""
    return replace(
        record,
        updated_at=COLLECTED,
        canary_id="twin",
        problem_statement_ref="sha256:" + "0" * 64,
    )


def test_an_approve_through_the_web_writes_the_rows_the_queue_writes(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    form = {"reviewer": "hana", "bucket": BUCKET, "brief": BRIEF}

    reply = site.post(f"{item()}/approve", form)

    assert (reply.status, reply.headers.get("location")) == (303, f"{item()}?done=approved")
    assert reply.text == ""
    page = site.get(reply.headers.get("location", "")).text
    assert '<p class="notice">Approved: the item is admitted.</p>' in page
    with FileCatalog(tmp_path / EXPECTED) as catalog:
        queue.approve(
            catalog, TASK_ID, reviewer="hana", bucket=BUCKET, brief=BRIEF, decided_at=LATER
        )

    web = stored(tmp_path / SERVED, TASK_ID)
    assert twin(web) == twin(stored(tmp_path / EXPECTED, TASK_ID))
    assert web.admission_status is AdmissionStatus.ADMITTED
    assert (web.requirements_brief, web.difficulty.human_bucket) == (BRIEF, BUCKET)
    assert verdicts(tmp_path / SERVED, TASK_ID) == verdicts(tmp_path / EXPECTED, TASK_ID)


def test_a_reject_through_the_web_writes_the_rows_the_queue_writes(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)

    reply = site.post(
        f"{item(OTHER)}/reject", {"reviewer": "hana", "reason": "the tests are wrong"}
    )

    assert (reply.status, reply.headers.get("location")) == (303, f"{item(OTHER)}?done=rejected")
    page = site.get(reply.headers.get("location", "")).text
    assert '<p class="notice">Rejected: the item is review_rejected.</p>' in page
    with FileCatalog(tmp_path / EXPECTED) as catalog:
        queue.reject(
            catalog, OTHER, reviewer="hana", reason="the tests are wrong", decided_at=LATER
        )

    web = stored(tmp_path / SERVED, OTHER)
    assert web.admission_status is AdmissionStatus.REJECTED
    assert web.rejection_code == "review_rejected"
    assert twin(web) == twin(stored(tmp_path / EXPECTED, OTHER))
    assert verdicts(tmp_path / SERVED, OTHER) == verdicts(tmp_path / EXPECTED, OTHER)


def test_a_request_for_changes_through_the_web_writes_the_row_and_keeps_the_item(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)

    reply = site.post(
        f"{item()}/request-changes", {"reviewer": "hana", "note": "say which error is returned"}
    )

    assert (reply.status, reply.headers.get("location")) == (
        303,
        f"{item()}?done=request_changes",
    )
    with FileCatalog(tmp_path / EXPECTED) as catalog:
        queue.request_changes(
            catalog,
            TASK_ID,
            reviewer="hana",
            note="say which error is returned",
            decided_at=LATER,
        )

    web = stored(tmp_path / SERVED, TASK_ID)
    assert web.admission_status is AdmissionStatus.PENDING_REVIEW
    assert twin(web) == twin(stored(tmp_path / EXPECTED, TASK_ID))
    assert verdicts(tmp_path / SERVED, TASK_ID) == verdicts(tmp_path / EXPECTED, TASK_ID)


def test_an_approve_can_prune_a_test_when_it_says_why(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    form = {"reviewer": "hana", "prune": F2P, "prune_reason": PRUNE_REASON}

    refused = site.post(f"{item(OTHER)}/approve", {"reviewer": "hana", "prune": F2P})
    reply = site.post(f"{item(OTHER)}/approve", form)

    assert refused.status == 400
    assert f"cannot approve {OTHER}: pruning 1 test(s) needs a reason" in refused.text
    assert (reply.status, reply.headers.get("location")) == (303, f"{item(OTHER)}?done=approved")
    with FileCatalog(tmp_path / EXPECTED) as catalog:
        queue.approve(
            catalog,
            OTHER,
            reviewer="hana",
            prune_f2p=(F2P,),
            prune_reason=PRUNE_REASON,
            decided_at=LATER,
        )

    web = stored(tmp_path / SERVED, OTHER)
    assert (web.fail_to_pass, web.review_pruned_tests) == ((KEPT,), (F2P,))
    assert twin(web) == twin(stored(tmp_path / EXPECTED, OTHER))
    assert verdicts(tmp_path / SERVED, OTHER) == verdicts(tmp_path / EXPECTED, OTHER)


def test_what_the_queue_refuses_is_said_on_the_item_page_and_nothing_is_written(
    site: Site, tmp_path: Path
) -> None:
    refusals = [
        (
            {"reviewer": "hana", "brief": BRIEF},
            f"cannot approve {TASK_ID} at severity 2: pick a bucket from under_15_min, "
            "15_min_1_h, 1_4_h, over_4_h",
        ),
        (
            {"reviewer": "hana", "bucket": BUCKET},
            f"cannot approve {TASK_ID} at severity 2: write a requirements brief",
        ),
        (
            {"reviewer": "hana", "bucket": "hour", "brief": BRIEF},
            f"cannot approve {TASK_ID}: bucket 'hour' is not one of under_15_min, 15_min_1_h, "
            "1_4_h, over_4_h",
        ),
        (
            {"reviewer": "", "bucket": BUCKET, "brief": BRIEF},
            "a verdict needs a non-blank reviewer id",
        ),
        (
            {"reviewer": "hana", "bucket": BUCKET, "brief": "TODO"},
            f"cannot approve {TASK_ID}: the brief is a placeholder (it says 'todo'); {GUARD}",
        ),
        (
            {"reviewer": "hana", "bucket": BUCKET, "brief": "short"},
            f"cannot approve {TASK_ID}: the brief is 5 characters, under the 40 of "
            "review.min_brief_chars; write more, or tick the force box to approve it as it is",
        ),
        (
            {"reviewer": "hana", "prune": KEPT, "prune_reason": "not a test of this item"},
            f"cannot approve {TASK_ID}: {KEPT} is not one of the record's fail-to-pass tests",
        ),
    ]
    for form, message in refusals:
        reply = site.post(f"{item()}/approve", form)

        assert reply.status == 400, form
        assert f'<p class="error">{shown(message)}</p>' in reply.text, form
        assert f"<h1>{TASK_ID}</h1>" in reply.text
    assert f'<textarea name="brief">{shown("TODO")}</textarea>' not in site.get(item()).text

    assert stored(tmp_path / SERVED, TASK_ID).admission_status is AdmissionStatus.PENDING_REVIEW
    assert verdicts(tmp_path / SERVED, TASK_ID) == ()
    for action, field in (("reject", "reason"), ("request-changes", "note")):
        reply = site.post(f"{item()}/{action}", {"reviewer": "hana", field: "  "})
        assert reply.status == 400
        expected = f"cannot record a {'reject' if action == 'reject' else 'request_changes'} for"
        assert f"{expected} {TASK_ID}: say why, in one non-blank {field}" in reply.text
    assert verdicts(tmp_path / SERVED, TASK_ID) == ()


def test_a_placeholder_brief_is_approved_only_with_the_force_box_ticked_and_the_row_says_so(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    form = {"reviewer": "hana", "bucket": BUCKET, "brief": "TODO"}
    page = site.get(item()).text
    assert '<input type="checkbox" name="force" value="yes">' in page
    assert "Approve as it is, past the brief's guardrail" in page

    refused = site.post(f"{item()}/approve", form)
    assert refused.status == 400
    assert verdicts(tmp_path / SERVED, TASK_ID) == ()

    reply = site.post(f"{item()}/approve", {**form, "force": "yes"})

    assert (reply.status, reply.headers.get("location")) == (303, f"{item()}?done=approved")
    said = "approved with --force: the brief is a placeholder (it says 'todo')"
    assert verdicts(tmp_path / SERVED, TASK_ID) == (
        ReviewVerdict(TASK_ID, "hana", "approve", (said,), (), LATER),
    )


def test_after_a_verdict_the_item_page_says_what_was_done(site: Site) -> None:
    reply = site.post(
        f"{item()}/request-changes", {"reviewer": "hana", "note": "say which error is returned"}
    )

    assert reply.status == 303
    page = site.get(reply.headers.get("location", "")).text
    assert '<p class="notice">Changes requested; the item still waits.</p>' in page
    assert '<p class="notice">' not in site.get(item()).text
    assert '<p class="notice">' not in site.get(f"{item()}?done=nonsense").text


def test_the_item_page_offers_the_three_verdicts_each_with_the_token(site: Site) -> None:
    page = site.get(item()).text

    for action in ("approve", "reject", "request-changes"):
        assert page.count(f'<form method="post" action="{item()}/{action}">') == 1
    assert page.count(f'<input type="hidden" name="csrf" value="{site.app.token}">') == 4
    assert '<section id="actions"><h2>Actions</h2>' in page
    assert '<input type="checkbox" name="prune" value="' + shown(F2P) + '">' in page
    assert '<input type="checkbox" name="prune" value="' + shown(KEPT) + '">' not in page
    for bucket in ("under_15_min", "15_min_1_h", "1_4_h", "over_4_h"):
        assert f'<option value="{bucket}">{bucket}</option>' in page
    assert 'id="actions"' not in site.get(item(ADMITTED)).text


def test_an_admitted_item_has_no_forms_and_a_verdict_or_an_edit_posted_to_it_is_refused(
    site: Site, tmp_path: Path
) -> None:
    page = site.get(item(ADMITTED)).text
    assert 'id="actions"' not in page
    assert 'id="editor"' not in page
    assert (
        '<section id="closed"><p>To change it, retire it and review it again.</p></section>' in page
    )

    for action, fields in (
        ("approve", {"bucket": BUCKET, "brief": BRIEF}),
        ("reject", {"reason": "no"}),
        ("request-changes", {"note": "no"}),
    ):
        reply = site.post(f"{item(ADMITTED)}/{action}", {"reviewer": "hana", **fields})
        assert reply.status == 400, action
        expected = f"cannot record a verdict for {ADMITTED}: it is admitted, not pending_review"
        assert f'<p class="error">{expected}</p>' in reply.text, action

    reply = site.post(
        f"{item(ADMITTED)}/statement", {"reviewer": "hana", "reason": "no", "text": CLEAN}
    )
    assert reply.status == 400
    expected = f"cannot edit the statement of {ADMITTED}: it is admitted, not pending_review"
    assert f'<p class="error">{expected}</p>' in reply.text
    assert verdicts(tmp_path / SERVED, ADMITTED) == verdicts(tmp_path / EXPECTED, ADMITTED)
    assert edits_of(tmp_path / SERVED, ADMITTED) == ()


# --- the statement editor -------------------------------------------------------------------------


HINT = "A hint, never a block: it says whether the draft shows the fix, and nothing more."
LATER_TEXT = "Later: the limiter raises RateExceeded once a burst is over its limit."


def statement_of(root: Path, task_id: str = TASK_ID) -> str:
    """The statement stored for ``task_id`` in the catalog at ``root``."""
    with FileCatalog(root) as catalog:
        return catalog.get_blob(stored(root, task_id).problem_statement_ref).decode("utf-8")


def edits_of(root: Path, task_id: str) -> tuple[StatementEdit, ...]:
    with FileCatalog(root) as catalog:
        return catalog.statement_edits(task_id)


def editor_of(page: str) -> str:
    """The editor section of an item's page."""
    assert '<section id="editor">' in page, "the page offers no editor"
    start = page.index('<section id="editor">')
    return page[start : page.index("</section>", start)]


def preview(site: Site, text: str) -> dict[str, Any]:
    reply = site.post(f"{item()}/statement/preview", {"text": text})
    assert reply.status == 200, reply.text
    assert reply.headers.get("content-type") == "application/json; charset=utf-8"
    view: dict[str, Any] = json.loads(reply.text)
    return view


def test_the_editor_holds_the_statement_and_the_tests_beside_it_and_says_the_hint_is_one(
    site: Site, tmp_path: Path
) -> None:
    editor = editor_of(site.get(item()).text)

    assert "<h2>Edit the statement</h2>" in editor
    assert (
        '<textarea id="draft" name="text" rows="16" cols="80" required>'
        f"{shown(statement_of(tmp_path / SERVED))}</textarea>"
    ) in editor
    assert f'<form method="post" action="{item()}/statement">' in editor
    assert f'<input type="hidden" name="csrf" value="{site.app.token}">' in editor
    assert '<p><label>Reviewer <input name="reviewer" required></label></p>' in editor
    assert '<p><label>Reason <input name="reason" required></label></p>' in editor
    assert f'<ul class="tests"><li>{F2P}</li></ul>' in editor
    assert '<button type="button" id="preview">Preview</button>' in editor
    assert '<pre id="diff"></pre>' in editor
    assert '<ul id="hints"></ul>' in editor
    assert f'<p class="hint">{HINT}</p>' in editor


def test_an_edit_through_the_web_writes_the_rows_the_command_writes(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    before = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref

    reply = site.post(
        f"{item()}/statement", {"reviewer": "hana", "reason": "it showed the fix", "text": CLEAN}
    )

    assert (reply.status, reply.headers.get("location")) == (
        303,
        f"{item()}?done=statement_saved",
    )
    with FileCatalog(tmp_path / EXPECTED) as catalog:
        queue.edit_statement(
            catalog,
            TASK_ID,
            reviewer="hana",
            reason="it showed the fix",
            text=CLEAN,
            decided_at=LATER,
        )

    web, same = stored(tmp_path / SERVED, TASK_ID), stored(tmp_path / EXPECTED, TASK_ID)
    assert twin(web) == twin(same)
    assert (web.gates.leak_flags, web.statement_leaks) == ((), ())
    assert web.problem_statement_ref != before
    row = StatementEdit(
        TASK_ID, "hana", "it showed the fix", before, web.problem_statement_ref, LATER
    )
    assert edits_of(tmp_path / SERVED, TASK_ID) == (row,)
    # the twin's audit row: the same who, why and when; its refs are its own catalog's
    said = [
        (one.reviewer, one.reason, one.decided_at) for one in edits_of(tmp_path / EXPECTED, TASK_ID)
    ]
    assert said == [("hana", "it showed the fix", LATER)]

    page = site.get(reply.headers.get("location", "")).text
    assert (
        f"<p>{badges('status', 'pending_review')}, severity {badges('severity', '1')}</p>" in page
    )
    assert '<p class="notice">Statement saved.</p>' in page
    assert f'<pre class="statement prose">{shown(statement_of(tmp_path / SERVED))}</pre>' in page
    history = (
        '<h3>Statement history</h3><ol class="history">'
        f"<li>{LATER.isoformat()} by hana: it showed the fix"
        f' <a href="{item()}/statement/{before}">the text before</a>,'
        f' <a href="{item()}/statement/{web.problem_statement_ref}">the text after</a></li></ol>'
    )
    assert history in flat(page)


def test_the_same_statement_again_is_no_edit_and_the_page_says_so(
    site: Site, tmp_path: Path
) -> None:
    reply = site.post(
        f"{item()}/statement",
        {"reviewer": "hana", "reason": "no change", "text": statement_of(tmp_path / SERVED)},
    )

    assert (reply.status, reply.headers.get("location")) == (
        303,
        f"{item()}?done=statement_unchanged",
    )
    assert edits_of(tmp_path / SERVED, TASK_ID) == ()
    page = site.get(reply.headers.get("location", "")).text
    assert '<p class="notice">The statement is the same; nothing was written.</p>' in page


def test_what_an_edit_is_refused_for_is_said_with_the_draft_kept_and_nothing_is_written(
    site: Site, tmp_path: Path
) -> None:
    before = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref
    said = "cannot record an edit_statement for "
    refusals = [
        (
            {"reviewer": "hana", "reason": "why"},
            f"{said}{TASK_ID}: say what the task asks, in one non-blank text",
        ),
        ({"reviewer": "hana", "text": CLEAN}, f"{said}{TASK_ID}: say why, in one non-blank reason"),
        (
            {"reviewer": "hana", "reason": "why", "text": "<!-- only a comment -->"},
            f"{said}{TASK_ID}: nothing is left of the text once its HTML comments are gone",
        ),
        (
            {"reviewer": "", "reason": "why", "text": CLEAN},
            "a verdict needs a non-blank reviewer id",
        ),
    ]
    for form, message in refusals:
        reply = site.post(f"{item()}/statement", form)

        assert reply.status == 400, form
        assert f'<p class="error">{shown(message)}</p>' in reply.text, form
        if "text" in form:
            kept = '<textarea id="draft" name="text" rows="16" cols="80" required>'
            assert kept + shown(form["text"]) + "</textarea>" in reply.text

    assert stored(tmp_path / SERVED, TASK_ID).problem_statement_ref == before
    assert edits_of(tmp_path / SERVED, TASK_ID) == ()


def test_a_damaged_statement_is_said_and_nothing_is_written(site: Site, tmp_path: Path) -> None:
    with FileCatalog(tmp_path / SERVED) as catalog:
        record = stored(tmp_path / SERVED, TASK_ID)
        bare = catalog.put_blob(b"no canary here")
        catalog.upsert_record(replace(record, problem_statement_ref=bare))

    reply = site.post(f"{item()}/statement", {"reviewer": "hana", "reason": "why", "text": CLEAN})

    assert reply.status == 400
    message = (
        f"cannot edit the statement of {TASK_ID}: the stored statement carries no canary, "
        "so the record is damaged"
    )
    assert f'<p class="error">{message}</p>' in reply.text
    assert stored(tmp_path / SERVED, TASK_ID).problem_statement_ref == bare
    assert edits_of(tmp_path / SERVED, TASK_ID) == ()


def test_the_preview_shows_the_diff_and_hints_at_the_fix_and_writes_nothing(
    site: Site, tmp_path: Path
) -> None:
    before = stored(tmp_path / SERVED, TASK_ID)
    current = statement_of(tmp_path / SERVED)

    def diff_to(text: str) -> str:
        return "".join(
            difflib.unified_diff(
                current.splitlines(keepends=True),
                text.splitlines(keepends=True),
                fromfile="statement",
                tofile="draft",
            )
        )

    clean = preview(site, CLEAN)
    assert list(clean) == ["diff", "diff_lines", "flags", "hints", "note", "severity"]
    assert clean["diff"] == diff_to(build_statement(CLEAN, "", before.canary_id))
    assert (clean["hints"], clean["flags"], clean["severity"], clean["note"]) == (
        [],
        [],
        1,
        HINT,
    )

    leaky = preview(site, LEAKY)
    assert leaky["hints"] == [
        {"kind": "code_block", "detail": DRAIN},
        {"kind": "gold_line", "detail": DRAIN},
        {"kind": "gold_line", "detail": RAISE},
        {"kind": "new_identifier", "detail": "_drain_queue"},
    ]
    assert (leaky["flags"], leaky["severity"], leaky["diff"]) == (
        ["code_block", "gold_line", "new_identifier"],
        2,
        "",
    )

    # the names the tests hold are no leak, and a path only the gold patch changes is one
    tested = preview(site, "BurstLimiter.allow(key) raises RateExceeded.")
    assert (tested["hints"], tested["flags"]) == ([], [])
    path = preview(site, f"Edit {GOLD_PATHS[0]} so that a burst is refused.")
    assert path["hints"] == [{"kind": "gold_path", "detail": GOLD_PATHS[0]}]
    assert (path["flags"], path["severity"]) == (["gold_path"], 1)

    commented = preview(site, "Fix it. <!-- a note -->")
    assert (commented["hints"], commented["flags"], commented["severity"]) == (
        [],
        ["html_comment"],
        1,
    )
    assert commented["diff"] == diff_to("Fix it.\n\n" + build_statement("", "", before.canary_id))

    assert stored(tmp_path / SERVED, TASK_ID) == before
    assert edits_of(tmp_path / SERVED, TASK_ID) == ()


def test_the_preview_says_what_it_cannot_read_and_refuses_what_it_must(
    site: Site, tmp_path: Path
) -> None:
    blank = site.post(f"{item()}/statement/preview", {"text": "  "})
    assert blank.status == 400
    assert json.loads(blank.text) == {
        "error": f"cannot record an edit_statement for {TASK_ID}: say what the task asks, in one "
        "non-blank text"
    }

    admitted = site.post(f"{item(ADMITTED)}/statement/preview", {"text": CLEAN})
    assert admitted.status == 400
    assert json.loads(admitted.text) == {
        "error": f"cannot edit the statement of {ADMITTED}: it is admitted, not pending_review"
    }
    assert site.post("/item/nope/statement/preview", {"text": CLEAN}).status == 404
    foreign = site.post(
        f"{item()}/statement/preview", {"text": CLEAN}, origin="http://evil.example"
    )
    assert foreign.status == 403
    assert edits_of(tmp_path / SERVED, ADMITTED) == ()


def test_every_text_of_the_history_is_readable_and_no_other_blob_is(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue, "_now", lambda: LATER)
    first = statement_of(tmp_path / SERVED)
    canary = stored(tmp_path / SERVED, TASK_ID).canary_id
    site.post(f"{item()}/statement", {"reviewer": "hana", "reason": "first", "text": CLEAN})
    site.post(f"{item()}/statement", {"reviewer": "mio", "reason": "second", "text": LATER_TEXT})
    history = edits_of(tmp_path / SERVED, TASK_ID)
    assert len(history) == 2
    one, two = history
    assert (one.new_ref, two.old_ref, two.reviewer) == (one.new_ref, one.new_ref, "mio")

    original = flat(site.get(f"{item()}/statement/{one.old_ref}").text)
    assert (
        f'<main id="main" tabindex="-1"><a href="{item()}">{TASK_ID}</a>'
        f"<h1>{TASK_ID}</h1><p>the text before edit 1</p>"
    ) in original
    assert f'<pre class="statement prose">{shown(first)}</pre>' in original
    middle = flat(site.get(f"{item()}/statement/{one.new_ref}").text)
    assert (
        f'<main id="main" tabindex="-1"><a href="{item()}">{TASK_ID}</a>'
        f"<h1>{TASK_ID}</h1><p>the text after edit 1, before edit 2</p>"
    ) in middle
    cleaned = shown(build_statement(CLEAN, "", canary))
    assert f'<pre class="statement prose">{cleaned}</pre>' in middle
    last = flat(site.get(f"{item()}/statement/{two.new_ref}").text)
    assert (
        f'<main id="main" tabindex="-1"><a href="{item()}">{TASK_ID}</a>'
        f"<h1>{TASK_ID}</h1><p>the statement as it stands, after edit 2</p>"
    ) in last
    later = shown(build_statement(LATER_TEXT, "", canary))
    assert f'<pre class="statement prose">{later}</pre>' in last
    assert f'<p><a href="{item()}">Back to the item</a></p>' in last

    other = stored(tmp_path / SERVED, OTHER).problem_statement_ref
    stranger = site.get(f"{item()}/statement/{other}")
    assert stranger.status == 404
    assert f"No statement of {TASK_ID} is named {other}." in stranger.text
    assert site.get(f"{item()}/statement/not-a-ref").status == 404
