"""The real network ``Backend`` over a real socket: a local ``http.server`` on
127.0.0.1, no internet (C12.5)."""

from __future__ import annotations

import base64
import http.client
import io
import json
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import IO, Any, cast
from urllib.error import HTTPError, URLError
from urllib.request import HTTPHandler, HTTPSHandler, OpenerDirector, ProxyHandler

import pytest

from assay.config.schema import RetryConfig
from assay.transport import (
    BackendError,
    HttpClient,
    RateLimiters,
    Response,
    RetriesExhausted,
    UrllibBackend,
)
from assay.transport.urllib_backend import _bare_opener, _describe

SECRET = "tok-9f3Qx7LmZ2"


class _EchoHandler(BaseHTTPRequestHandler):
    """Answers every request with a JSON echo of what arrived, the status the
    ``X-Assay-Status`` request header names (200 by default), a fixed response header,
    and two ``Link`` headers — the duplicated name a proxy may re-fold into one line."""

    def log_message(self, *args: object) -> None:
        pass  # a quiet server keeps the test output readable

    def do_GET(self) -> None:
        self._echo()

    def do_POST(self) -> None:
        self._echo()

    def _echo(self) -> None:
        assert isinstance(self.server, _EchoServer)
        self.server.paths.append(self.path)
        wanted = int(self.headers.get("X-Assay-Status", "200"))
        length = int(self.headers.get("Content-Length") or 0)
        received = self.rfile.read(length) if length else b""
        payload = json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "headers": dict(self.headers.items()),
                "body_b64": base64.b64encode(received).decode("ascii"),
            }
        ).encode("utf-8")
        self.send_response(wanted)
        self.send_header("X-Assay-Server", "echo")
        if 300 <= wanted < 400:
            # ``X-Assay-Location`` spells the Location a 3xx carries, so a test can
            # point it anywhere — another host included.
            self.send_header("Location", self.headers.get("X-Assay-Location") or "/elsewhere")
        self.send_header("Link", '</page/2>; rel="next"')
        self.send_header("Link", '</page/1>; rel="prev"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)


class _EchoServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _EchoHandler)
        self.paths: list[str] = []


@dataclass
class _Echo:
    """The local server: its port and every request path it received."""

    port: int
    paths: list[str]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def echo() -> Iterator[_Echo]:
    httpd = _EchoServer(("127.0.0.1", 0))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield _Echo(httpd.server_address[1], httpd.paths)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_status_headers_body_round_trip(echo: _Echo) -> None:
    backend = UrllibBackend(timeout=5.0)
    body = b'{"q": 1}\x00\xff'  # bytes are bytes: text and binary ride the same way
    response = backend.request(
        "POST",
        f"{echo.url}/repos/o/r/pulls?page=2",
        {"X-Assay-Client": "round-trip", "Authorization": f"Bearer {SECRET}"},
        body,
    )
    assert isinstance(response, Response)
    assert response.status == 200
    assert response.header("X-Assay-Server") == "echo"
    seen = json.loads(response.body)
    assert seen["method"] == "POST"
    assert seen["path"] == "/repos/o/r/pulls?page=2"
    sent = {name.lower(): value for name, value in seen["headers"].items()}
    assert sent["x-assay-client"] == "round-trip"
    assert sent["authorization"] == f"Bearer {SECRET}"
    assert base64.b64decode(seen["body_b64"]) == body


def test_non_2xx_is_a_response_not_an_exception(echo: _Echo) -> None:
    backend = UrllibBackend(timeout=5.0)
    refused = backend.request("GET", f"{echo.url}/anything", {"X-Assay-Status": "404"}, None)
    assert refused.status == 404
    assert json.loads(refused.body)["path"] == "/anything"
    broken = backend.request("GET", f"{echo.url}/anything", {"X-Assay-Status": "500"}, None)
    assert broken.status == 500


def test_a_redirect_comes_back_and_is_not_followed(echo: _Echo) -> None:
    backend = UrllibBackend(timeout=5.0)
    response = backend.request("GET", f"{echo.url}/moved", {"X-Assay-Status": "302"}, None)
    assert response.status == 302
    assert response.header("Location") == "/elsewhere"
    assert echo.paths == ["/moved"]  # the Location was never requested


def test_repeated_headers_are_joined(echo: _Echo) -> None:
    backend = UrllibBackend(timeout=5.0)
    response = backend.request("GET", f"{echo.url}/page", {}, None)
    assert response.header("Link") == '</page/2>; rel="next", </page/1>; rel="prev"'


def test_an_env_proxy_is_ignored(echo: _Echo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("no_proxy", raising=False)
    backend = UrllibBackend(timeout=5.0)
    response = backend.request("GET", f"{echo.url}/proxied", {}, None)
    assert response.status == 200
    assert echo.paths == ["/proxied"]


@pytest.fixture
def silent() -> Iterator[int]:
    """A local listener that accepts nothing: the connection sits in its backlog and
    nothing ever answers, so a call against it can only end at its time box. A route
    a sandbox might refuse outright (the private-address-space stand-in this
    replaces) is never involved."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


def test_a_connect_timeout_raises_backend_error_without_the_secret(silent: int) -> None:
    backend = UrllibBackend(timeout=0.5)
    url = f"http://127.0.0.1:{silent}/no-answer?token={SECRET}"
    with pytest.raises(BackendError) as raised:
        backend.request("GET", url, {"Authorization": f"Bearer {SECRET}"}, None)
    message = str(raised.value)
    assert message == f"GET 127.0.0.1:{silent}/no-answer failed: timed out"
    assert SECRET not in message  # the query and the header both stay out


def test_a_scheme_less_url_is_refused_with_a_fixed_message() -> None:
    # A URL whose scheme urllib cannot name raises a raw ValueError from Request whose
    # text carries the whole URL — the query string included. The refusal is the
    # backend's, before anything runs, and says nothing from the URL.
    opener = _ScriptedOpener(_ScriptedResponse())
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request(
            "GET", f"host.example/x?token={SECRET}", {}, None
        )
    assert str(raised.value) == "GET failed: only the http and https schemes are allowed"
    for link in _chain(raised.value):
        assert SECRET not in str(link)
    assert opener.kwargs == []


@pytest.mark.parametrize(
    "url",
    ["ftp://host.example/p", "data:text/plain,hello"],
    ids=["ftp", "data"],
)
def test_a_non_http_scheme_is_refused_before_the_opener_runs(url: str) -> None:
    # The bare opener only speaks http and https: anything else would come back from
    # ``open`` as None and die as an AttributeError one call later. Any scheme but the
    # two is refused outright, with a fixed message.
    opener = _ScriptedOpener(_ScriptedResponse())
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request("GET", url, {}, None)
    assert str(raised.value) == "GET failed: only the http and https schemes are allowed"
    assert opener.kwargs == []


@pytest.mark.parametrize(
    "url",
    [f"http://host.example/p?token={SECRET}\n", f"\nhttp://host.example/p?token={SECRET}"],
    ids=["trailing-newline", "leading-newline"],
)
def test_a_url_with_surrounding_whitespace_is_refused_before_anything_runs(url: str) -> None:
    # urllib strips whitespace at the ends of a URL and sends what is left: a token
    # URL that ends in a newline would ride the request as if it had been spelled
    # cleanly. Surrounding whitespace is refused outright instead — mid-string
    # control characters still die in http.client as InvalidURL, never sent.
    opener = _ScriptedOpener(_ScriptedResponse())
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request("GET", url, {}, None)
    assert str(raised.value) == "GET failed: the URL carries surrounding whitespace"
    for link in _chain(raised.value):
        assert SECRET not in str(link)
    assert opener.kwargs == []


def test_headers_fold_case_insensitively_keeping_the_first_spelling() -> None:
    # HTTP header names are case-insensitive: a proxy may re-spell ``Link`` as ``link``
    # on the second line, and the two lines are still one value for pagination. The
    # first spelling seen stands for the folded value.
    message = Message()
    message["Link"] = '</page/2>; rel="next"'
    message["link"] = '</page/1>; rel="prev"'
    scripted = _ScriptedResponse()
    scripted.headers = message
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(scripted)))

    response = backend.request("GET", "http://host.example/p", {}, None)

    assert response.headers == {"Link": '</page/2>; rel="next", </page/1>; rel="prev"'}
    assert response.header("link") == '</page/2>; rel="next", </page/1>; rel="prev"'


class _ScriptedOpener:
    """The ``opener`` seam, scripted to answer every call with ``outcome`` — an
    exception is raised, anything else is returned as the response — and to record
    every keyword argument it was called with."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.kwargs: list[dict[str, object]] = []

    def open(self, *args: object, **kwargs: object) -> object:
        self.kwargs.append(kwargs)
        outcome = self.outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _ScriptedResponse:
    """A response whose body read raises ``error``, or reads empty when ``error`` is
    ``None``; ``close`` is remembered, so a test can pin that the body was closed."""

    def __init__(self, error: Exception | None = None) -> None:
        self.status = 200
        self.headers = Message()
        self._error = error
        self.closed = False

    def read(self) -> bytes:
        if self._error is not None:
            raise self._error
        return b""

    def close(self) -> None:
        self.closed = True


def _opener(fake: object) -> OpenerDirector:
    """``fake`` as the ``opener`` seam: the backend only calls ``open`` on it."""
    return cast(OpenerDirector, fake)


def _chain(error: BaseException) -> Iterator[BaseException]:
    """``error`` plus everything reachable from it through ``__cause__`` and
    ``__context__``, so a secret hiding in a suppressed link is still seen."""
    seen: set[int] = {id(error)}
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        yield current
        for link in (current.__cause__, current.__context__):
            if link is not None and id(link) not in seen:
                seen.add(id(link))
                pending.append(link)


def test_a_network_failure_names_the_request_without_the_query() -> None:
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(OSError("connection reset"))))
    url = f"http://host.example/p/q?token={SECRET}"
    with pytest.raises(BackendError) as raised:
        backend.request("GET", url, {}, None)
    assert str(raised.value) == "GET host.example/p/q failed: connection reset"


def test_a_url_with_userinfo_fails_with_the_credential_nowhere_in_the_message(
    echo: _Echo,
) -> None:
    # urllib's own failure for a credentialed URL is an accident — the mangled
    # hostname cannot resolve — so the refusal is explicit: it happens before the
    # opener runs, and the message it reports carries no part of the URL at all.
    backend = UrllibBackend(timeout=5.0)
    assert backend.request("GET", f"{echo.url}/plain", {}, None).status == 200
    with pytest.raises(BackendError) as raised:
        backend.request("GET", f"http://user:{SECRET}@127.0.0.1:{echo.port}/credentialed", {}, None)
    message = str(raised.value)
    assert message == "GET failed: the URL carries a credential"
    assert SECRET not in message
    assert "user" not in message
    assert echo.paths == ["/plain"]  # the credentialed URL never reached the server


@pytest.mark.parametrize(
    "url",
    [
        f"http://user:{SECRET}@host.example/p",
        f"http://user:{SECRET}@host.example:8080/p",
        "http://ghp_SECRETTOKEN@host.example/p",
    ],
    ids=["user-password", "explicit-port", "token-only"],
)
def test_a_url_with_userinfo_is_refused_before_the_opener_runs(url: str) -> None:
    # A credential pasted into a URL never rides a request: the call is refused before
    # the opener runs, with a fixed message — no part of the URL, the userinfo least
    # of all, reaches it or anything chained to it.
    opener = _ScriptedOpener(OSError("connection reset"))
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request("GET", url, {}, None)
    assert str(raised.value) == "GET failed: the URL carries a credential"
    assert SECRET not in str(raised.value)
    for link in _chain(raised.value):
        assert SECRET not in str(link)
        assert "SECRETTOKEN" not in str(link)
    assert opener.kwargs == []  # the opener was never called


def test_the_refusal_names_the_method() -> None:
    opener = _ScriptedOpener(OSError("connection reset"))
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request(
            "POST", f"http://user:{SECRET}@host.example/p", {}, None
        )
    assert str(raised.value) == "POST failed: the URL carries a credential"
    assert opener.kwargs == []


def test_an_at_sign_outside_the_authority_is_not_userinfo(echo: _Echo) -> None:
    # ``@`` is legal in a path or a query; only one in the authority is userinfo.
    backend = UrllibBackend(timeout=5.0)
    response = backend.request("GET", f"{echo.url}/at@sign?q=a@b", {}, None)
    assert response.status == 200
    assert echo.paths[-1] == "/at@sign?q=a@b"


@pytest.mark.parametrize("character", [" ", "\n"], ids=["space", "newline"])
def test_a_broken_query_leaves_the_url_out_of_the_error_and_the_chain(character: str) -> None:
    # http.client refuses a request line that carries control characters and quotes
    # the whole line — the query string included — in its text. That text is urllib's,
    # so none of it reaches the message, and the failure is raised with no cause and
    # no context that could carry it either.
    backend = UrllibBackend(timeout=5.0)
    url = f"http://host.example/p?token=SECRET{character}VALUE"
    with pytest.raises(BackendError) as raised:
        backend.request("GET", url, {}, None)
    assert str(raised.value) == "GET host.example/p failed: InvalidURL"
    for link in _chain(raised.value):
        assert "SECRETVALUE" not in str(link)


def test_a_value_error_reason_leaves_the_url_out_of_the_error_and_the_chain() -> None:
    # urlsplit and friends raise ValueError with the offending fragment of the URL in
    # hand; interpolated, that fragment is a credential. The class name stands in.
    opener = _ScriptedOpener(
        URLError(ValueError("Port could not be cast to integer value as 'SECRETVALUE'"))
    )
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request("GET", "http://host.example/p", {}, None)
    assert str(raised.value) == "GET host.example/p failed: ValueError"
    for link in _chain(raised.value):
        assert "SECRETVALUE" not in str(link)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (http.client.IncompleteRead(b"partial", 10), "IncompleteRead"),
        (TimeoutError("timed out"), "timed out"),
        (OSError("connection reset"), "connection reset"),
    ],
    ids=["incomplete-read", "timeout", "reset"],
)
def test_a_body_read_failure_is_a_backend_error(error: Exception, detail: str) -> None:
    # Reading the body is part of the request: a read that dies mid-flight is a
    # network failure like any other, so it maps to BackendError and HttpClient may
    # retry it — it must not escape as the raw exception.
    opener = _ScriptedOpener(_ScriptedResponse(error))
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request("GET", "http://host.example/p", {}, None)
    assert str(raised.value) == f"GET host.example/p failed: {detail}"
    assert raised.value.__cause__ is error  # the read failure itself is the cause


def test_a_failed_read_of_an_http_error_body_is_a_backend_error() -> None:
    # An HTTPError is a Response whose body still has to be read; a read that fails
    # maps to BackendError all the same.
    opener = _ScriptedOpener(
        HTTPError(
            "http://host.example/refused",
            404,
            "Not Found",
            Message(),
            cast("IO[bytes]", _ScriptedResponse(TimeoutError("timed out"))),
        )
    )
    with pytest.raises(BackendError) as raised:
        UrllibBackend(opener=_opener(opener)).request(
            "GET", "http://host.example/refused", {}, None
        )
    assert str(raised.value) == "GET host.example/refused failed: timed out"


def test_a_body_read_failure_is_retried_by_http_client() -> None:
    # The retry contract is HttpClient's: a BackendError is a network failure, so the
    # call is attempted again — here until the attempts run out.
    scripted = _ScriptedResponse(TimeoutError("timed out"))
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(scripted)))
    sleeps: list[float] = []
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        retry=RetryConfig(max_attempts=3),
        sleep=sleeps.append,
        rng=lambda: 0.0,
    )
    with pytest.raises(RetriesExhausted) as raised:
        client.request("GET", "http://host.example/p", headers={}, body=None)
    assert str(raised.value) == "GET host.example/p failed after 3 attempt(s); last: BackendError"
    assert sleeps == [0.0, 0.0]  # three attempts, two backoffs: the failure was retried


def test_the_time_box_reaches_the_opener() -> None:
    # The configured box bounds the request, so it must ride the opener call itself:
    # the default and an explicit value are both observable through the seam.
    default = _ScriptedOpener(_ScriptedResponse())
    UrllibBackend(opener=_opener(default)).request("GET", "http://host.example/p", {}, None)
    assert default.kwargs == [{"timeout": 60.0}]
    explicit = _ScriptedOpener(_ScriptedResponse())
    UrllibBackend(opener=_opener(explicit), timeout=2.5).request(
        "GET", "http://host.example/p", {}, None
    )
    assert explicit.kwargs == [{"timeout": 2.5}]


def test_the_bare_opener_speaks_http_and_https_and_nothing_else() -> None:
    # The two transport handlers are the whole opener: dropping the HTTPSHandler
    # would turn every https URL into an unknown-scheme failure, and sneaking a
    # ProxyHandler back in would route the credential through the environment's proxy.
    opener: Any = _bare_opener()  # urllib's type stubs omit ``handlers``
    handlers = cast("tuple[object, ...]", tuple(opener.handlers))
    assert any(isinstance(handler, HTTPHandler) for handler in handlers)
    assert any(isinstance(handler, HTTPSHandler) for handler in handlers)
    assert not any(isinstance(handler, ProxyHandler) for handler in handlers)


def test_a_url_urlsplit_cannot_parse_is_refused_with_a_fixed_message() -> None:
    # A URL urlsplit rejects — a broken IPv6 literal, say — has no authority to
    # check: the userinfo refusal does not fire for it, and instead of a raw parse
    # error the call is refused with a fixed message that names nothing from the URL
    # — the query string least of all — here or anywhere chained to it.
    backend = UrllibBackend(timeout=5.0)
    with pytest.raises(BackendError) as raised:
        backend.request("GET", f"http://[::1/p?token={SECRET}", {}, None)
    message = str(raised.value)
    assert message == "GET failed: the URL could not be parsed"
    assert SECRET not in message
    for link in _chain(raised.value):
        assert SECRET not in str(link)


def test_the_failure_description_drops_userinfo_and_survives_a_broken_url() -> None:
    # Defense in depth: no failure description is ever built for a userinfo URL in a
    # live call (the refusal fires first), and a URL urlsplit rejects still yields a
    # description with nothing from the URL in it.
    assert _describe("GET", f"http://user:{SECRET}@host/p?token={SECRET}") == "GET host/p"
    assert _describe("GET", "http://[::1") == "GET"


def test_the_failure_description_carries_the_ipv6_netloc_and_the_missing_path() -> None:
    # A description never loses the host: an IPv6 literal rides in its brackets, with
    # its port, and a URL without a path still names the root it would have asked for.
    assert _describe("GET", "http://[::1]:8080/x") == "GET [::1]:8080/x"
    assert _describe("GET", "http://host.example") == "GET host.example/"


def test_the_body_is_closed_once_the_response_is_read() -> None:
    # One request, one socket, closed: the backend reads the body and closes it in the
    # same breath, so no file descriptor waits for the garbage collector.
    body = _ScriptedResponse()
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(body)))

    assert backend.request("GET", "http://host.example/p", {}, None).status == 200

    assert body.closed


def test_a_redirect_to_another_host_is_not_followed(echo: _Echo) -> None:
    # The exact leak the bare opener exists to prevent: a 3xx whose Location names a
    # different host must never be requested — the Authorization header would be
    # re-sent there.
    other = _EchoServer(("127.0.0.1", 0))
    thread = threading.Thread(target=other.serve_forever, daemon=True)
    thread.start()
    backend = UrllibBackend(timeout=5.0)
    try:
        response = backend.request(
            "GET",
            f"{echo.url}/moved",
            {
                "X-Assay-Status": "302",
                "X-Assay-Location": f"http://127.0.0.1:{other.server_address[1]}/elsewhere",
            },
            None,
        )
        assert response.status == 302
        assert other.paths == []
    finally:
        other.shutdown()
        other.server_close()
        thread.join(timeout=5)
    assert echo.paths == ["/moved"]


def test_an_http_error_object_is_still_a_response() -> None:
    # An opener that carries urllib's own error processor reports a non-2xx by raising
    # HTTPError; the backend's contract holds anyway: every status is a Response.
    error = HTTPError("http://host.example/refused", 404, "Not Found", Message(), io.BytesIO(b"b"))
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(error)))
    response = backend.request("GET", "http://host.example/refused", {}, None)
    assert response.status == 404
    assert response.body == b"b"


def test_an_explicit_method_without_a_body_stays_that_method(echo: _Echo) -> None:
    # urllib's own default is POST when a body rides along and GET when none does; an
    # explicit method must survive a bodyless call either way.
    backend = UrllibBackend(timeout=5.0)
    seen = json.loads(backend.request("POST", f"{echo.url}/posted", {}, None).body)
    assert seen["method"] == "POST"


def test_a_host_that_never_sent_a_status_line_is_a_backend_error() -> None:
    # http.client.BadStatusLine is what a host that closes the connection without a
    # status line answers with; that is a network failure, so HttpClient may retry it.
    backend = UrllibBackend(opener=_opener(_ScriptedOpener(http.client.BadStatusLine(""))))
    with pytest.raises(BackendError):
        backend.request("GET", "http://host.example/garbage", {}, None)


def test_the_time_box_is_honoured(silent: int) -> None:
    # The configured box is what bounds the call, not the OS's own connect timeout:
    # without the knob the failure only arrives when the kernel gives up (a minute or
    # more), with a message indistinguishable from the timed-out one above.
    backend = UrllibBackend(timeout=0.5)
    start = time.monotonic()
    with pytest.raises(BackendError):
        backend.request("GET", f"http://127.0.0.1:{silent}/no-answer", {}, None)
    assert time.monotonic() - start < 30
