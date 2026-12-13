"""The review app's answers, as a browser and its script read them.

The page a refusal is answered with, the headers an answer carries on the wire, the request
the server hands the app, and where the server it builds listens — all asserted exactly, over
the same real socket as ``test_web_app``, whose helpers and fixture shape this file reuses.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from test_collect_cli import source_entry
from test_edit_statement import TASK_ID
from test_review import write_config
from test_web_app import (
    ADMITTED,
    OTHER,
    ROW,
    SERVED,
    TOKEN,
    TOKEN_ENV,
    Reply,
    Site,
    build,
    edits_of,
    item,
    served,
    shown,
)

from assay.config import load_config
from assay.web import app as app_module
from assay.web.app import FORM, Request, WebApp


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app of ``test_web_app`` over its catalog, the source's credential in the environment."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    with served(WebApp(load_config(str(write_config(tmp_path, [entry]))))) as running:
        yield running


def post_body(site: Site, path: str, body: bytes) -> Reply:
    """A post of an exact body, with the headers a form of these pages carries."""
    sent = {"Content-Type": FORM, "Origin": site.origin, "Content-Length": str(len(body))}
    connection = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    try:
        connection.request("POST", path, body=body, headers=sent)
        response = connection.getresponse()
        return Reply(
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read().decode("utf-8"),
        )
    finally:
        connection.close()


# --- the page a refusal is answered with ----------------------------------------------------------


def test_a_refused_host_is_answered_with_the_exact_page(site: Site) -> None:
    """A page bound to another name gets no queue and one line of refusal instead."""
    reply = site.get("/", host=f"evil.example:{site.port}")

    assert reply.status == 403
    assert "<title>assay review – Refused</title>" in reply.text, reply.text[:300]
    assert "<h1>Refused</h1>" in reply.text
    assert "<p>This address does not serve the app.</p>" in reply.text


def test_an_untrusted_post_is_answered_with_the_exact_page(site: Site) -> None:
    """A post from another origin is refused before it is read as a form, in one line."""
    reply = site.post(
        f"{item()}/reject",
        {"reviewer": "hana", "reason": "not a task"},
        origin="http://evil.example",
    )

    assert reply.status == 403
    assert "<title>assay review – Refused</title>" in reply.text, reply.text[:300]
    assert "<h1>Refused</h1>" in reply.text
    assert "<p>The post did not come from these pages.</p>" in reply.text


def test_an_unreadable_catalog_is_said_under_its_own_title(site: Site, tmp_path: Path) -> None:
    (tmp_path / SERVED / "catalog.sqlite").write_bytes(b"not a database" * 100)

    reply = site.get("/")

    assert reply.status == 500
    assert "<title>assay review – Not built</title>" in reply.text
    assert "<h1>Not built</h1>" in reply.text
    assert "<p>The catalog could not be read: " in reply.text
    assert "catalog is not usable: file is not a database" in reply.text


# --- what the app reads off the wire --------------------------------------------------------------


def test_a_blank_field_in_a_post_is_kept_and_the_refusal_names_it(
    site: Site, tmp_path: Path
) -> None:
    """The first ``text`` a post names is blank: the edit is refused for the blank it was
    given, not for the field it never read."""
    body = (
        f"csrf={site.app.token}&reviewer=hana&reason=why&text=&text="
        + quote("A statement a solver can follow.")
    ).encode("utf-8")

    reply = post_body(site, f"{item()}/statement", body)

    message = (
        f"cannot record an edit_statement for {TASK_ID}: say what the task asks, "
        "in one non-blank text"
    )
    assert reply.status == 400, reply.text[:300]
    assert f'<p class="error">{shown(message)}</p>' in reply.text
    assert edits_of(tmp_path / SERVED, TASK_ID) == ()


def test_a_body_holding_a_bad_byte_is_read_with_the_byte_replaced(site: Site) -> None:
    """A post may carry bytes no text names: the form is read as UTF-8 with them replaced,
    and the answer still comes."""
    body = f"csrf={site.app.token}&reason=".encode() + b"\xff"

    reply = post_body(site, f"{item()}/statement/preview", body)

    assert reply.status == 400, reply.text[:300]
    assert json.loads(reply.text) == {
        "error": f"cannot record an edit_statement for {TASK_ID}: say what the task asks, in one "
        "non-blank text"
    }


def test_a_blank_value_first_in_the_query_keeps_the_queue_on_its_default(site: Site) -> None:
    """The queue reads the first value the query names: a blank ``status`` before a real one
    stays the default, and the admitted item stays off the page."""
    page = site.get("/?status=&status=all").text

    assert page.count(ROW) == 2
    assert ADMITTED not in page
    assert '<option value="pending_review" selected>pending_review</option>' in page


def test_the_server_hands_the_app_the_request_it_read(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the handler read off the socket is the request the app answers: its method and
    path, its query, the headers by lower-case name, and no body where none was read."""
    seen: list[Request] = []
    real = app_module.Request

    def recorded(*args: Any, **kwargs: Any) -> Request:
        request = real(*args, **kwargs)
        seen.append(request)
        return request

    monkeypatch.setattr(app_module, "Request", recorded)
    reply = site.get("/?status=all")

    assert reply.status == 200
    [request] = seen
    assert (request.method, request.path) == ("GET", "/")
    assert request.query == {"status": "all"}
    assert request.headers.get("host") == f"127.0.0.1:{site.port}"
    assert request.length is None
    assert request.body == b""
    assert request.port == site.port


# --- what an answer carries -----------------------------------------------------------------------


def test_an_answer_carries_its_headers_by_their_exact_names(site: Site) -> None:
    """The headers go out under the names a browser reads: the type and the exact length of
    the body on every answer, a redirect's Location where it sends the reviewer on."""
    connection = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        body = response.read()
        headers = dict(response.getheaders())
    finally:
        connection.close()

    assert response.status == 200
    assert headers.get("Content-Type") == "text/html; charset=utf-8"
    assert headers.get("Content-Length") == str(len(body))

    form = urlencode(
        {"csrf": site.app.token, "reviewer": "hana", "reason": "the tests are wrong"}
    ).encode("utf-8")
    connection = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    try:
        connection.request(
            "POST",
            f"{item(OTHER)}/reject",
            body=form,
            headers={"Content-Type": FORM, "Origin": site.origin},
        )
        response = connection.getresponse()
        headers = dict(response.getheaders())
        response.read()
    finally:
        connection.close()

    assert response.status == 303
    assert headers.get("Location") == f"{item(OTHER)}?done=rejected"


# --- where it listens -----------------------------------------------------------------------------


def test_a_server_listens_where_it_was_asked_and_serves_its_app(tmp_path: Path) -> None:
    """``listen`` binds the loopback — port 0 takes a free one — and the server answers for
    the app it was built over."""
    config = load_config(str(write_config(tmp_path)))

    with served(WebApp(config)) as site:
        assert site.address == ("127.0.0.1", site.port)
        assert site.app.config == config
        answer = site.get("/")

    assert answer.status == 200
    assert "No items." in answer.text
