"""A real network :class:`~assay.transport.http.Backend` over :mod:`urllib.request`.

The stub holds the names and signatures only; every body returns a harmless wrong
value so the red tests fail on assertions, never on an error.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.request import OpenerDirector

from assay.transport.http import Response

DEFAULT_TIMEOUT_SECONDS = 60.0

__all__ = ["DEFAULT_TIMEOUT_SECONDS", "UrllibBackend"]


class UrllibBackend:
    """The :class:`~assay.transport.http.Backend` for real sockets: one HTTP request per
    call, every HTTP status back as a :class:`Response`, only a network failure raising
    :class:`~assay.transport.http.BackendError`. C13's CLI wires it in."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        opener: OpenerDirector | None = None,
    ) -> None:
        self._timeout = timeout
        self._opener = opener

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        return Response(status=0, headers={}, body=b"")
