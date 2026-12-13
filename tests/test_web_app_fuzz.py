"""The review app's reading of a request, fuzzed.

What the server reads off the socket is none of the app's own: the length a post declares, the
request line, the headers and the body. Hypothesis draws each of them malformed, huge and oddly
encoded, a raw socket carries the bytes to the real server, and the laws here — written apart
from the app's code — say what must come of them:

- a declared length is the number it names, or one over the cap when that number is over the
  cap, and no length at all unless it is ASCII digits and nothing else;
- a request is refused as the app's first checks say — the host first; then, for a post, its
  length, cap and kind; then its origin and token — and otherwise taken to a page; whatever it
  holds, the server answers it, the answer carries the policy, and nothing is printed;
- what a reviewer types into a field comes back to the page escaped, whatever the text.

The pinned examples are the inputs that broke the first two laws: a length written with a
character ``str.isdigit`` counts and ``int`` refuses (``²``, ``①``), one with more digits than
``int`` reads, and a length over the cap sent with almost none of its body.
"""

from __future__ import annotations

import html
import http.client
import re
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from test_collect_cli import source_entry
from test_edit_statement import TASK_ID
from test_review import write_config
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, item, served

from assay.config import load_config
from assay.web.app import BODY_CAP, FORM, POLICY, WebApp, _declared

ROUTED = (200, 400, 404)  # what the app answers a request it takes to a page
HEADERS = (  # every answer carries these, the server's own refusals included
    ("Content-Security-Policy", POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
LOOPBACK = "loopback"  # a Wire's name for the Host the server answers on
ABSENT = "none"  # and for a header it does not send
TOKEN_PREFIX = len("csrf=" + "x" * 43 + "&")  # the field the body starts with
SENT = len("text=hello")  # what a trusted post of the pinned examples sends after it


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app of ``test_web_app`` over its catalog, the source's credential in the environment."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / "catalog")
    config = load_config(str(write_config(tmp_path, [entry])))
    with served(WebApp(config)) as running:
        yield running


@dataclass(frozen=True)
class Answer:
    """What the server sent back."""

    status: int
    headers: dict[str, str]
    text: str


def raw(site: Site, request: bytes) -> Answer | None:
    """What the server answers to ``request``, sent as bytes; ``None`` when it closes the
    connection without an answer."""
    with socket.create_connection(site.address, timeout=20) as sock:
        sock.sendall(request)
        response = http.client.HTTPResponse(sock)
        try:
            response.begin()
        except (OSError, http.client.HTTPException):
            return None
        return Answer(
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read().decode("utf-8"),
        )


@dataclass(frozen=True)
class Wire:
    """A request as bytes go over the wire.

    ``host`` and ``origin`` name the header sent: the loopback, ``localhost``, ``none``, or the
    text itself. The body is ``csrf=<the app's token>&`` when ``token`` is set, then ``body``.
    A client sends the body it declares: as long as the declared length says when that is
    within the cap, the body repeated to reach it; all there is when none is declared or it is
    over the cap.
    """

    method: str
    target: str
    host: str
    origin: str
    kind: str | None
    declared: str | None
    body: bytes
    token: bool = True
    lower: bool = False

    def bytes(self, port: int, token: str) -> bytes:
        sent = (f"csrf={token}&".encode() if self.token else b"") + self.body
        read = _length(self.declared)
        if read is not None and read <= BODY_CAP:
            # a client sends the body it declares: as long as it says, and no longer
            sent = ((sent or b"-") * (read + 1))[:read]
        headers = (
            ("Host", self._host(port)),
            ("Origin", self._origin(port)),
            ("Content-Type", self.kind),
            ("Content-Length", self.declared),
        )
        lines = [f"{self.method} {self.target} HTTP/1.1"]
        for name, value in headers:
            if value is not None:
                lines.append(f"{name.lower() if self.lower else name}: {value}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + sent

    def _host(self, port: int) -> str | None:
        if self.host == ABSENT:
            return None
        named = {LOOPBACK: f"127.0.0.1:{port}", "localhost": f"localhost:{port}"}
        return named.get(self.host, self.host)

    def _origin(self, port: int) -> str | None:
        if self.origin == ABSENT:
            return None
        return f"http://127.0.0.1:{port}" if self.origin == "same" else self.origin


def _number(digits: str) -> int:
    """The number ``digits`` names, added a digit at a time: ``int`` refuses a long one."""
    total = 0
    for digit in digits:
        total = total * 10 + ord(digit) - ord("0")
    return total


def _length(declared: str | None) -> int | None:
    """The law of a declared length: no length unless it is ASCII digits and nothing else; else
    the number it names, or one over the cap when that number is over the cap."""
    if declared is None or declared == "" or not all("0" <= char <= "9" for char in declared):
        return None
    return min(_number(declared), BODY_CAP + 1)


def _refusal(wire: Wire, port: int) -> int | None:
    """The status the app must answer a request before it opens the catalog, or ``None`` for
    one it takes to a page."""
    if wire.host not in (LOOPBACK, "localhost"):
        return 403
    if wire.method != "POST":
        return None
    length = _length(wire.declared)
    if length is None:
        return 411
    if length > BODY_CAP:
        return 413
    if (wire.kind or "")[: len(FORM)] != FORM:
        return 415
    origins = ("same", f"http://127.0.0.1:{port}", f"http://localhost:{port}")
    # the token is the post's only when the body sent holds its whole field; the ``&`` after
    # the field may be cut off
    if not (wire.token and length >= TOKEN_PREFIX - 1 and wire.origin in origins):
        return 403
    return None


# what can go over the wire as itself: one byte of Latin-1, on a line, no blank
_CHARS = st.characters(min_codepoint=0x21, max_codepoint=0xFF, exclude_characters="\x7f")
# the request line holds no byte that str.split() reads as a blank: the server itself
# refuses such a line before the app sees it
_LINE = st.characters(min_codepoint=0x21, max_codepoint=0xFF, exclude_characters="\x7f\x85\xa0")
# a header's value as the server reads it, on one line and with no blank at its edges
_VALUE = st.text(_CHARS, max_size=24).map(lambda text: text.strip())
_DIGITS = "0123456789٠١٢٣٤٥٦٧٨٩０１２３４５６７８９²¹³"  # of every script
_WIRE_DIGITS = "0123456789²¹³½"  # the ones a header can carry: ASCII, and Latin-1's
_PREVIEW = item(OTHER) + "/statement/preview"  # a page a post can reach and never write
_TARGETS = (
    "/",
    item(TASK_ID),
    _PREVIEW,
    "/static/app.css",
    "/static/app.js",
    "/item",
)
_LENGTHS = st.one_of(
    st.sampled_from(
        ("", "12 ", "+12", "-1", "1e3", "0x10", "²", "¹", "³", "½", "12.0", "00000010")
    ),
    st.text(_WIRE_DIGITS, min_size=1, max_size=9),
    st.integers(4290, 4305).map(lambda size: "1" * size),
    st.integers(BODY_CAP + 1, BODY_CAP * 99).map(str),
)


@st.composite
def _wire(draw: st.DrawFn) -> Wire:
    token = draw(st.booleans())
    body = draw(st.binary(min_size=48, max_size=72))
    # a length at or around the end of what the body holds
    short = str(draw(st.integers(0, len(body) + TOKEN_PREFIX * token)))
    return Wire(
        draw(st.sampled_from(("GET", "POST"))),
        draw(st.one_of(st.sampled_from(_TARGETS), st.text(_LINE, max_size=60).map(_slashed))),
        draw(st.one_of(st.sampled_from((LOOPBACK, "localhost", ABSENT)), _VALUE)),
        draw(st.one_of(st.sampled_from(("same", ABSENT)), _VALUE)),
        draw(st.one_of(st.none(), st.just(FORM), st.just(FORM + "; charset=utf-8"), _VALUE)),
        draw(st.one_of(st.none(), st.just(short), _LENGTHS)),
        body,
        token,
        draw(st.booleans()),
    )


def _slashed(text: str) -> str:
    return "/" + text


def _carries(answer: Answer) -> None:
    for name, value in HEADERS:
        assert answer.headers.get(name.lower()) == value, name


@example(Wire("POST", "/", LOOPBACK, "same", FORM, "²", b"", token=False))
@example(Wire("POST", "/", LOOPBACK, "same", FORM, "¹", b"", token=False))
@example(Wire("POST", "/", LOOPBACK, "same", FORM, "²x", b"", token=False))
@example(Wire("POST", "/", LOOPBACK, "same", FORM, "1" * 5000, b"", token=False))
@example(Wire("POST", "/", LOOPBACK, "same", FORM, str(BODY_CAP + 1), b"csrf=x", token=False))
@example(Wire("POST", "/", LOOPBACK, "same", FORM, "00000010", b"0123456789", token=False))
@example(Wire("POST", "/", LOOPBACK, ABSENT, FORM, "10", b"0123456789", token=False))
@example(Wire("POST", _PREVIEW, LOOPBACK, "same", FORM, str(TOKEN_PREFIX + SENT), b"text=hello"))
@example(
    Wire("POST", "/no/such/page", LOOPBACK, "same", FORM, str(TOKEN_PREFIX + SENT), b"text=hello")
)
@example(
    Wire("POST", "/no/such/page", LOOPBACK, "same", FORM, str(TOKEN_PREFIX - 2), b"text=hello")
)
@example(Wire("GET", "/", "localhost", ABSENT, None, None, b"x" * 48, lower=True))
@example(Wire("GET", "/", "evil.example", ABSENT, None, None, b"x" * 48))
# One app serves every example: none of the requests writes, so none depends on another.
@settings(
    deadline=None,
    max_examples=150,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(_wire())
def test_whatever_a_request_holds_it_is_answered_as_the_first_checks_say(
    site: Site, capfd: pytest.CaptureFixture[str], wire: Wire
) -> None:
    answer = raw(site, wire.bytes(site.port, site.app.token))

    assert answer is not None, "the server closed the connection without an answer"
    refused = _refusal(wire, site.port)
    assert answer.status in ((refused,) if refused is not None else ROUTED), answer.text[:300]
    _carries(answer)
    assert capfd.readouterr().err == "", "the server printed something"


@example(None)
@example("")
@example("12")
@example("0")
@example("²")
@example("①")
@example("١٢")
@example("１２")
@example("00000010")
@example(str(BODY_CAP))
@example(str(BODY_CAP + 1))
@example("1" * 5000)
@given(
    st.none()
    | st.text(max_size=9)
    | st.text(_DIGITS, min_size=1, max_size=12)
    | st.integers(4290, 4305).map(lambda size: "1" * size)
)
def test_a_declared_length_is_the_number_it_names_or_no_length(declared: str | None) -> None:
    assert _declared(declared) == _length(declared)


def _field(page: str, name: str) -> str:
    """What the page shows in the text field ``name``: its value, as a browser reads it."""
    found = re.search(rf'<input name="{name}" value="([^"]*)"', page)
    assert found is not None, f"the page has no {name} field"
    return found.group(1)


@example("<script>alert(1)</script>")
@example('"><script>alert(1)</script>')
@example("&lt;script&gt;")
@example("' onfocus='alert(1)")
@example("a\nb\tc")
@example("")
@example("<b>" * 5000)
# Every approve is refused, so the item one app serves is the same for every example.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.text(st.characters(codec="utf-8"), max_size=120))
def test_what_a_reviewer_types_comes_back_to_the_page_escaped(site: Site, reviewer: str) -> None:
    """An approve with no bucket and no brief is refused, and the page shows the form as it
    was posted."""
    reply = site.post(f"{item(TASK_ID)}/approve", {"reviewer": reviewer})

    assert reply.status == 400, reply.text[:300]
    assert _field(reply.text, "reviewer") == html.escape(reviewer, quote=True)


def test_a_post_as_long_as_the_cap_is_read_and_one_declaring_more_is_refused_unread(
    site: Site,
) -> None:
    """The cap itself is a body the app reads; a post that declares more is refused while it
    has sent little, instead of waiting for the rest."""
    body = f"csrf={site.app.token}&text=".encode()
    body += b"x" * (BODY_CAP - len(body))
    head = (
        f"POST {item(OTHER)}/statement/preview HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{site.port}\r\n"
        f"Origin: http://127.0.0.1:{site.port}\r\n"
        f"Content-Type: {FORM}\r\n"
        "Content-Length: {}\r\n\r\n"
    )
    at_cap = raw(site, head.format(BODY_CAP).encode() + body)
    over = raw(site, head.format(BODY_CAP + 1).encode() + b"csrf=x")

    assert at_cap is not None and at_cap.status == 200, at_cap
    assert over is not None and over.status == 413, over


def test_the_server_s_own_refusal_carries_the_policy_too(site: Site) -> None:
    """A method the app does not serve is refused by the server itself, with an answer of its
    own writing."""
    head = f"OPTIONS * HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n\r\n"
    answer = raw(site, head.encode())

    assert answer is not None, "the server closed the connection without an answer"
    assert answer.status == 501
    _carries(answer)
