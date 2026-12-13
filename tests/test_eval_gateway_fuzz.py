"""The gateway's reading of a request, fuzzed (item 7 of the testing-methods brief).

What an agent sends its gateway is not to be trusted, and the gateway reads it with a
parser of its own: the length a request says its body has, and a body sent in chunks.
Here Hypothesis draws the request, byte by byte where it matters, and a law written
here, apart from the gateway's code, says what the answer must be:

- a length that is not a number, or two that disagree: **400**, and nothing is sent
  upstream; the space or tab at either end of a length is not part of its value;
- a body over the cap, however it is framed and whatever comes after it: **413**, and
  nothing is sent upstream;
- a chunk size that is not a number: **400**;
- a chunk of no size, wherever it comes: the body is whole there, and **200** for what
  came before it;
- a body that ends, or that the client says is over, before it is whole: **400**;
- a body that is whole and within the cap: **200**, and what goes upstream is exactly
  what was sent;
- a body in chunks that the client has not said is over: nothing is owed yet.

And of every answer: it comes without waiting for the client to go away, it is never the
gateway's own 502 (nothing upstream failed here), and the gateway's log has one line for
the request, with the status that was sent.

Two failings this file was begun for, both open before it: a length that was not a number
was answered 502 with no line for the request, and a chunked body over the cap whose
remainder was not a chunked body was answered 400.
"""

from __future__ import annotations

import logging
import re
import socket
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from test_eval_gateway import _running, _Upstream

from assay.eval.gateway import Gateway

_CAP = 64
_STATUS = {"forward": 200, "too_large": 413, "malformed": 400, "cut short": 400, "not over": 400}
_HEX = re.compile(r"[0-9A-Fa-f]+")


def _size_of(line: str) -> int | None:
    """How many bytes a chunk's size line says it has; None where the line is not one.
    The digits come first, up to a semicolon, and spaces about them are nothing."""
    digits = line.split(";", 1)[0].strip()
    return int(digits, 16) if _HEX.fullmatch(digits) else None


# How long the fuzzed client gives the gateway to answer. A gateway that waits for the
# client to go away first never answers in it.
_ANSWERED_IN = 3.0
# How long the client holds a body it has not said is over, to see that nothing is owed.
_HELD = 0.2


class _Client:
    """One connection to the gateway, as raw as it goes: what is sent is what an agent
    would send, and what comes back is read until the gateway closes or falls silent."""

    def __init__(self, gateway: Gateway) -> None:
        self._sock = socket.create_connection(gateway.address, timeout=_ANSWERED_IN)
        self._got = b""

    def send(self, payload: bytes) -> None:
        self._sock.sendall(payload)

    def said_over(self) -> None:
        """The client will send nothing more: the connection's writing side is closed."""
        self._sock.shutdown(socket.SHUT_WR)

    def answered(self, within: float = _ANSWERED_IN) -> int | None:
        """The status the gateway answered with, or None when it said nothing in the time.
        What came is kept, whole or not."""
        self._sock.settimeout(within)
        try:
            while part := self._sock.recv(65536):
                self._got += part
        except OSError:
            pass
        first = self._got.split(b"\r\n", 1)[0]
        if not first.startswith(b"HTTP/1.1 "):
            return None
        return int(first.split(b" ", 2)[1])

    def said(self) -> bytes:
        return self._got

    def close(self) -> None:
        self._sock.close()


def _head(placeholder: str, *headers: str) -> bytes:
    """The start-line and headers of a request to the gateway's one path."""
    said = "POST /v1/messages HTTP/1.1\r\nHost: the-gateway\r\n"
    said += f"Authorization: Bearer {placeholder}\r\nContent-Type: application/json\r\n"
    for header in headers:
        said += header + "\r\n"
    return (said + "\r\n").encode()


def _logged(caplog: pytest.LogCaptureFixture) -> list[int]:
    """The status of each request the gateway says it was asked, in order."""
    said = [
        record.getMessage()
        for record in caplog.records
        if record.name == "assay.eval.gateway" and " request " in record.getMessage()
    ]
    return [int(line.split("status=")[1].split(" ")[0]) for line in said]


def _checked(
    upstream: _Upstream,
    caplog: pytest.LogCaptureFixture,
    verdict: str,
    status: int | None,
    came: bytes,
    what: object,
    forwarded: bytes = b"",
) -> None:
    """The law, for one request: the status is the verdict's, it is said once in the log
    with that status, and what went upstream is what the verdict says."""
    where = (what, verdict, status, came[:200])
    assert status == _STATUS[verdict], where
    assert _logged(caplog) == [status], (*where, _logged(caplog))
    if verdict == "forward":
        assert [request["body"] for request in upstream.requests] == [forwarded], where
    else:
        assert upstream.requests == [], where


@pytest.fixture(scope="module")
def front() -> Iterator[tuple[_Upstream, Gateway, str]]:
    """A gateway before a fake model API, its cap at 64 bytes, with one session open: for
    the whole file. Each example empties what the upstream was asked."""
    fake = _Upstream()
    try:
        with _running(fake, max_body_bytes=_CAP) as (gateway, session):
            yield fake, gateway, session.placeholder
    finally:
        fake.close()


# --- The length a request says its body has ---


def _length_law(values: list[str], body: bytes) -> tuple[str, bytes]:
    """What the gateway must answer, from the lengths the request names and what came
    after its head; and, for a body that is sent on, what exactly.

    A length is a header field's value, and the space or tab at either end of one is not
    part of it (RFC 9112, section 5): the digits that stand between them name the length.
    """
    said = [value.strip(" \t") for value in values]
    if any(not (value.isascii() and value.isdigit()) for value in said):
        return "malformed", b""
    if len(set(int(value) for value in said)) > 1:
        return "malformed", b""
    length = int(said[0]) if said else 0
    if length > _CAP:
        return "too_large", b""
    if len(body) < length:
        return "cut short", b""
    return "forward", body[:length]


# No CR or LF in a header's value: those end a header, and what follows the head is then
# another thing, for http.server to answer and not the gateway.
_VALUE = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=126, blacklist_characters=";"),
    min_size=0,
    max_size=12,
)


# The upstream and the log are the test's, and are emptied at each example: they are
# not reset between examples as a fixture per test would be.
@settings(
    max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@example(values=["abc"], body=b"x" * 3)
@example(values=["-5"], body=b'{"model":"m1"}')
@example(values=["+12"], body=b"x" * 12)
@example(values=["5", "7"], body=b"x" * 5)
@example(values=["65"], body=b"x" * 65)
@example(values=["20"], body=b"x" * 12)
@example(values=["0 "], body=b"")
@example(values=[" 12", "\t12"], body=b"x" * 12)
@given(values=st.lists(_VALUE, min_size=1, max_size=2), body=st.binary(max_size=80))
def test_a_body_s_length_is_read_strictly_and_answered_for_what_came(
    front: tuple[_Upstream, Gateway, str],
    caplog: pytest.LogCaptureFixture,
    values: list[str],
    body: bytes,
) -> None:
    upstream, gateway, placeholder = front
    upstream.requests.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        client = _Client(gateway)
        try:
            client.send(_head(placeholder, *[f"Content-Length: {v}" for v in values]) + body)
            # The client has said all it means to.
            client.said_over()
            verdict, forwarded = _length_law(values, body)
            status = client.answered()
            came = client.said()
        finally:
            client.close()
    _checked(upstream, caplog, verdict, status, came, (values, len(body)), forwarded)


# --- A body in chunks ---


_SIZE_LINE = st.one_of(
    # A size, in hexadecimal, of a chunk no longer than the cap can hold several of.
    st.from_regex(r"[1-9A-Fa-f][0-9A-Fa-f]{0,15}", fullmatch=True),
    # What is not one: a sign, a prefix, a letter, a space, two numbers, nothing.
    st.sampled_from(["", "-1", "+5", "0x10", "g", "1z", "1 2"]),
    st.text(alphabet="0123456789abcdefABCDEFxyz ;	", max_size=6),
)


@st.composite
def _chunk(draw: st.DrawFn) -> tuple[str, bytes]:
    """One chunk of a body: the line that says how long it is, and its bytes.

    Where the line does say a size, the chunk has that many bytes unless it is declared
    longer than 70: the cap is 64, so past that the verdict is made before the chunk's
    end, and the rest of it need not come."""
    line = draw(_SIZE_LINE) + draw(st.from_regex(r"(;[A-Za-z0-9=]*)?", fullmatch=True))
    size = _size_of(line)
    if size is None:
        # What follows a size that is not one is anything, and short.
        length = draw(st.integers(0, 70))
    else:
        length = min(size, 70)
    return line, draw(st.binary(min_size=length, max_size=length))


_PIECES = st.lists(_chunk(), max_size=3)
_TRAILERS = st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", max_size=8), max_size=2)


def _chunked_law(pieces: list[tuple[str, bytes]], over: bool) -> tuple[str, bytes]:
    """What the gateway must answer of a chunked body, read as the law above reads it."""
    received = 0
    body = b""
    for line, data in pieces:
        size = _size_of(line)
        if size is None:
            return "malformed", b""
        if size == 0:
            # The last chunk, wherever it comes: the body is whole from there, and what is
            # sent after it is no part of the body.
            return "forward", body
        received += size
        if received > _CAP:
            return "too_large", b""
        body += data
    if not over:
        return "not over", b""
    return "forward", body


def _chunked(pieces: list[tuple[str, bytes]], over: bool, trailers: list[str]) -> bytes:
    said = b""
    for line, data in pieces:
        said += line.encode("ascii") + b"\r\n" + data + b"\r\n"
    if over:
        said += b"0\r\n" + b"".join(t.encode() + b"\r\n" for t in trailers) + b"\r\n"
    return said


@settings(
    max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
# The one this file was begun for, and three more the first probes found.
@example(pieces=[("41", b"x" * 65), ("not-a-size", b"")], over=False, trailers=[])
# A chunk of no size is the last one, wherever it comes: the body is whole from there, and
# what follows it, even a size that is not one, is no part of the body.
@example(pieces=[("0", b"")], over=False, trailers=[])
@example(pieces=[("1", b"A"), ("0", b""), ("1", b"B")], over=False, trailers=[])
@example(
    pieces=[("2", b"ab"), (" 0;ext=1 ", b""), ("not-a-size", b"zz")], over=True, trailers=["x"]
)
@example(pieces=[("41", b"x" * 65)], over=False, trailers=[])
@example(pieces=[("FFFFFFFFFFFFFFFF", b"x" * 10)], over=False, trailers=[])
@example(pieces=[("-1", b"")], over=True, trailers=[])
@example(pieces=[("28", b"x" * 40), ("28", b"x" * 40)], over=True, trailers=[])
@given(pieces=_PIECES, over=st.booleans(), trailers=_TRAILERS)
def test_a_body_in_chunks_is_answered_by_its_law_whatever_comes_after_the_verdict(
    front: tuple[_Upstream, Gateway, str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    pieces: list[tuple[str, bytes]],
    over: bool,
    trailers: list[str],
) -> None:
    verdict, forwarded = _chunked_law(pieces, over)
    upstream, gateway, placeholder = front
    upstream.requests.clear()
    caplog.clear()
    # The gateway waits a while for each piece of a body it is throwing away, so that a
    # client which is still sending gets its 413. Here nothing is ever still sending: a
    # short wait shows the same thing, and costs a hundredth of the time.
    monkeypatch.setattr("assay.eval.gateway._DRAIN_SECONDS", 0.05)
    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        client = _Client(gateway)
        try:
            client.send(
                _head(placeholder, "Transfer-Encoding: chunked") + _chunked(pieces, over, trailers)
            )
            # The client keeps the connection open and waits for its answer: the worst
            # case for a gateway that would rather the rest came first.
            if verdict == "not over":
                assert client.answered(within=_HELD) is None, (pieces, client.said()[:200])
                # It will say nothing more. A body cut short is not one to send on.
                client.said_over()
            status = client.answered()
            came = client.said()
        finally:
            client.close()
    _checked(upstream, caplog, verdict, status, came, (pieces, over, trailers), forwarded)
