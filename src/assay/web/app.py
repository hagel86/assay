"""The local review app (`assay web`): where it listens, what it refuses, what it shows.

An ``http.client`` connection talks to the real server on the loopback, over a catalog built in
a temp dir. No browser, no agent, no container: the app reads the catalog and writes it only
through ``assay.review.queue``.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from assay.config.schema import CollectorConfig

DEFAULT_PORT = 8765
BODY_CAP = 1024 * 1024
POLICY = ""


class WebRefused(Exception):
    """The app is asked to serve where it will not."""


def bind_address(host: str) -> str:
    """The address the app listens on for ``host``."""
    return "127.0.0.1"


@dataclass(frozen=True)
class Request:
    """One HTTP request as the app reads it: the method and the path without its query, the
    query's values, the headers by lower-case name, the declared body length and the body."""

    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    length: int | None
    body: bytes
    port: int


@dataclass(frozen=True)
class Response:
    """One HTTP answer."""

    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    location: str | None = None


class WebApp:
    """The app over the catalog one collector config names."""

    def __init__(self, config: CollectorConfig, *, token: str | None = None) -> None:
        self.config = config
        self.token = token or secrets.token_urlsafe(32)

    def respond(self, request: Request) -> Response:
        """Answer one request."""
        return Response(404, b"No such page.\n")

    def listen(self, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
        """A server of this app on the loopback at ``port``; 0 takes a free one."""
        return _Server(self, port)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app: WebApp, port: int) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.app = app


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 — the name http.server calls
        self._answer()

    def do_POST(self) -> None:  # noqa: N802 — the name http.server calls
        self._answer()

    def _answer(self) -> None:
        target, _, query = self.path.partition("?")
        request = Request(
            self.command,
            target,
            {key: values[0] for key, values in parse_qs(query).items()},
            {key.lower(): value for key, value in self.headers.items()},
            None,
            b"",
            self.server.server_address[1],
        )
        response = self.server.app.respond(request)  # type: ignore[attr-defined]
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        if response.location is not None:
            self.send_header("Location", response.location)
        self.end_headers()
        self.wfile.write(response.body)

    def log_message(self, format: str, *args: object) -> None:
        """Never log a request."""


def run_web(config: CollectorConfig, *, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> int:
    """`assay web --config FILE`: serve the app until Ctrl-C."""
    bind_address(host)
    return 0
