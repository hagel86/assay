"""A real network :class:`~assay.transport.http.Backend` over :mod:`urllib.request`.

C13's CLI wires it in; the retries, the sleeps and the rate-limit budget stay in
:class:`~assay.transport.http.HttpClient`, which sits on top of any ``Backend``.

Decisions this module owns:

- **Every HTTP status is a ``Response``.** The opener carries no error processor and
  no redirect handler, so a 3xx, a 4xx and a 5xx come back as a
  :class:`~assay.transport.http.Response`, never as an exception — and a redirect is
  never followed, because urllib's redirect handling re-sends the request headers,
  the ``Authorization`` header included, to whatever host the ``Location`` names.
- **No proxies.** The opener carries no ``ProxyHandler``, so ``http_proxy`` and
  friends in the environment are ignored: an operator's proxy hop must not see the
  bearer credential. A proxy can be a deliberate choice later (C13 or beyond); it is
  never an accident.
- **One attempt per call.** Retries are ``HttpClient``'s job. A URL whose authority
  carries userinfo is refused outright, before the opener runs, with a fixed message:
  a credential pasted into a URL never rides a request. A failure of the network
  itself — refused, timed out, reset, a host that never sent a status line — raises
  :class:`~assay.transport.http.BackendError`, whose message names the method, the
  host, the path and the failure itself only: the query string and fragment are never
  included, so a credential pasted into a URL cannot reach a message.
- **Repeated headers fold into one.** A repeated name keeps all of its values, joined
  with a ``, `` — the same joining HTTP itself defines — so a ``Link`` header split
  over two lines is still one value for :meth:`Response.header`, and pagination keeps
  working.
- **One request, one socket, closed.** The backend holds no connection pool: every
  call opens its own connection and closes it again as soon as the body is read, so
  no file descriptor waits for the garbage collector.
"""

from __future__ import annotations

import http.client
from collections.abc import Mapping
from email.message import Message
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, OpenerDirector, Request

from assay.transport.http import BackendError, Response

DEFAULT_TIMEOUT_SECONDS = 60.0

__all__ = ["DEFAULT_TIMEOUT_SECONDS", "UrllibBackend"]


def _headers(message: Message) -> dict[str, str]:
    """Every header of ``message``; a repeated name keeps all of its values, folded
    into one with a ``, ``."""
    folded: dict[str, str] = {}
    for name, value in message.items():
        previous = folded.get(name)
        folded[name] = f"{previous}, {value}" if previous is not None else str(value)
    return folded


def _describe(method: str, url: str) -> str:
    """``METHOD host/path`` for an error message: the userinfo is dropped, and the
    query string and fragment are never included, so no credential in the URL can
    reach a message."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return method
    return f"{method} {parts.netloc.rpartition('@')[2]}{parts.path or '/'}"


def _has_userinfo(url: str) -> bool:
    """Whether ``url`` carries userinfo (``user:password@``) in its authority."""
    try:
        return "@" in urlsplit(url).netloc
    except ValueError:
        return False


def _failure(method: str, url: str, error: OSError | http.client.HTTPException) -> BackendError:
    """The ``BackendError`` for a network failure of ``error``. The message names the
    failure itself: for a ``URLError`` that is the wrapped reason, not urllib's
    ``<urlopen error ...>`` wrapper. The text of an http.client exception or a
    ``ValueError`` is never interpolated — it quotes the request line or the URL
    fragment it tripped over, the query string included — so their class name stands
    in for it and no part of the URL can reach a message through it."""
    reason = error.reason if isinstance(error, URLError) else error
    detail: str = (
        type(reason).__name__
        if isinstance(reason, (http.client.HTTPException, ValueError))
        else str(reason)
    )
    return BackendError(f"{_describe(method, url)} failed: {detail}")


def _bare_opener() -> OpenerDirector:
    """An opener with exactly the two transport handlers: no ``ProxyHandler`` — the
    environment's ``http_proxy`` must not route the bearer credential through an
    operator's hop — and no redirect handler — a 3xx must come back as a ``Response``,
    never be followed."""
    opener = OpenerDirector()
    opener.add_handler(HTTPHandler())
    if HTTPSHandler is not None:
        opener.add_handler(HTTPSHandler())
    return opener


def _response(method: str, url: str, status: int, message: Message, body: Any) -> Response:
    """Read ``body`` to the end, close it (a socket nobody closes is a file descriptor
    nobody gets back until the garbage collector runs), and wrap it. Reading the body
    is part of the request: a read that fails — an ``IncompleteRead``, a timeout, a
    reset connection — is a network failure, so it maps to ``BackendError`` exactly
    like a failed open, and ``HttpClient`` retries it like one."""
    try:
        payload = body.read()
    except (OSError, http.client.HTTPException) as error:
        raise _failure(method, url, error) from error
    finally:
        body.close()
    return Response(status, _headers(message), payload)


class UrllibBackend:
    """The :class:`~assay.transport.http.Backend` for real sockets: one HTTP request
    per call, every HTTP status back as a :class:`Response`, only a network failure
    raising :class:`~assay.transport.http.BackendError`. C13's CLI wires it in.

    ``opener`` replaces the bare opener — the seam the tests use to script what the
    network does. It gets no handlers added; whatever handlers it carries are the ones
    the caller chose.
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        opener: OpenerDirector | None = None,
    ) -> None:
        self._timeout = timeout
        self._opener = opener if opener is not None else _bare_opener()

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        if _has_userinfo(url):
            # A credential pasted into a URL is refused before anything runs: no
            # request is built, no socket opened, no resolver consulted with the
            # mangled hostname. The message is fixed, so no part of the URL — the
            # userinfo least of all — can ever reach it.
            raise BackendError(f"{method} failed: the URL carries a credential")
        request = Request(url, data=body, headers=dict(headers), method=method)
        failure: BackendError | None = None
        try:
            raw = self._opener.open(request, timeout=self._timeout)
        except HTTPError as error:
            # An opener with more handlers than ours (say a caller-built one that adds
            # the standard error processor) reports a non-2xx as this exception; every
            # HTTP status is still a Response.
            return _response(method, url, error.code, error.headers, error)
        except (OSError, http.client.HTTPException) as error:
            # URLError wraps the real reason in ``<urlopen error ...>``; the message
            # names the failure itself, not the wrapper. The raise happens after the
            # block on purpose: raising here would chain ``error`` as ``__context__``,
            # and its text can quote the request line — the query string included.
            failure = _failure(method, url, error)
        else:
            return _response(method, url, raw.status, raw.headers, raw)
        raise failure from None
