"""What the server does with a body the app never reads.

A post over the cap is refused before its body is read, and a get's body is never read, so
the client may still be sending when the answer is written. A connection closed over what
it never read is reset at the client's end, and the answer with it: the server lets the
client finish first, within limits. Each is pinned here over a raw socket, a chunk at a
time, on the app of ``test_web_app``.
"""

from __future__ import annotations

import http.client
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_review import write_config
from test_web_app import Site, served

from assay.config import load_config
from assay.web.app import BODY_CAP, FORM, WebApp

_CHUNK = 1 << 14  # what the client sends at a time
_SETTLED = 0.3  # seconds the server is given to answer a head before the body follows


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    """The app over a config with nothing collected: every request here is refused or asks
    for the empty queue, so no catalog is built."""
    with served(WebApp(load_config(str(write_config(tmp_path))))) as running:
        yield running


def _over_the_cap(port: int) -> bytes:
    """The head of a post that declares a body one byte over the cap: refused unread."""
    return (
        "POST / HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"Content-Type: {FORM}\r\n"
        f"Content-Length: {BODY_CAP + 1}\r\n\r\n"
    ).encode()


def _answer(sock: socket.socket) -> tuple[int, str] | None:
    """The status and the text the server answered with; ``None`` when none arrived."""
    response = http.client.HTTPResponse(sock)
    try:
        response.begin()
        return response.status, response.read().decode("utf-8")
    except (OSError, http.client.HTTPException):
        return None


def _still_taking(sock: socket.socket, for_seconds: float) -> bool:
    """Whether the server went on taking what was written to it for ``for_seconds``."""
    deadline = time.monotonic() + for_seconds
    while time.monotonic() < deadline:
        try:
            sock.sendall(b"x")
        except OSError:
            return False
        time.sleep(0.02)
    return True


def test_a_refusal_reaches_a_client_that_is_still_sending_the_body_it_declares(
    site: Site, capfd: pytest.CaptureFixture[str]
) -> None:
    """A post over the cap is answered while its body is still arriving, and the answer is
    the client's to read when it has sent all it meant to: the server lets it finish before
    the connection closes, and signs the end of its answer first, so that a client which has
    not said it is done is not kept waiting for it."""
    with socket.create_connection(site.address, timeout=20) as sock:
        sock.sendall(_over_the_cap(site.port))
        time.sleep(_SETTLED)  # the server has answered by now
        try:
            for _ in range(BODY_CAP // _CHUNK):
                sock.sendall(b"x" * _CHUNK)
            sent = True
        except OSError:
            sent = False
        answer = _answer(sock)
        sock.settimeout(2)
        try:
            ended = sock.recv(1) == b""
        except OSError:
            ended = False

    assert sent, "the server closed the connection while the client was still sending"
    assert answer is not None, "the client could not read the answer"
    assert answer[0] == 413, answer
    assert answer[1].count("<h1>Refused</h1>\n<p>The post is over one mebibyte.</p>\n") == 1, (
        answer[1]
    )
    assert ended, "the server did not sign the end of its answer while it waited"
    assert capfd.readouterr().err == "", "the server printed something"


def test_a_get_s_connection_is_closed_by_the_server_once_it_is_answered(site: Site) -> None:
    """Nothing of a get is read, and nothing of it was declared: there is nothing to wait
    for. Once a get is answered, the server closes the connection, and what is written to it
    afterwards is refused."""
    head = f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n\r\n".encode()
    with socket.create_connection(site.address, timeout=20) as sock:
        sock.sendall(head)
        answer = _answer(sock)
        taking = _still_taking(sock, 0.5)

    assert answer is not None and answer[0] == 200, answer
    assert not taking, "the server went on taking what was written to it after the answer"


def test_a_client_that_falls_silent_is_given_up_after_a_second_without_a_word(
    site: Site, capfd: pytest.CaptureFixture[str]
) -> None:
    """The wait for what was not read is not without end: a client that says nothing for a
    second is let go, and the server says nothing of it."""
    with socket.create_connection(site.address, timeout=20) as sock:
        sock.sendall(_over_the_cap(site.port))
        answer = _answer(sock)
        time.sleep(1.3)
        taking = _still_taking(sock, 0.5)

    assert answer is not None and answer[0] == 413, answer
    assert not taking, "the server was still waiting for a client that had fallen silent"
    assert capfd.readouterr().err == "", "the server printed something"
