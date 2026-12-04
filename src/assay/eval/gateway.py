"""Credential gateway: a reverse proxy that holds the real model-API token (EV14a)."""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import secrets
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NoReturn, cast
from urllib.parse import SplitResult, urlsplit

from assay.config.redact import scrub
from assay.eval.types import CredentialSpec, UpstreamSpec

_LOG = logging.getLogger(__name__)

# Hop-by-hop fields (RFC 9110 section 7.6.1), the two proxies add, and the two a proxy
# uses to authenticate its own client. They describe one connection and are never forwarded.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "proxy-authorization",
        "proxy-authenticate",
    }
)
# A client's own credentials are dropped: the gateway speaks for the trial, with its own.
_CLIENT_CREDENTIALS = frozenset({"authorization", "x-api-key"})
_PLACEHOLDER_BYTES = 24
_DRAIN_LIMIT = 16 * 1024 * 1024
_STREAM_CHUNK = 65536


class GatewayError(RuntimeError):
    """Raised for a gateway that cannot be configured, opened or reached."""


def https_connection(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    """The connection to an upstream: TLS, to the host the config names."""
    return http.client.HTTPSConnection(host, port, timeout=timeout)


@dataclass(frozen=True)
class GatewayConfig:
    """One gateway in front of one upstream, for one credential."""

    credential: CredentialSpec
    upstream: UpstreamSpec
    host: str
    port: int = 0
    max_body_bytes: int = 1_048_576
    upstream_timeout_seconds: float = 600.0


class GatewaySession:
    """One trial's time on the gateway: what it presents, may ask for, and may spend.

    The real token is kept out of the repr, and goes nowhere but the upstream's
    ``Authorization`` header.
    """

    def __init__(
        self,
        placeholder: str,
        allowed_models: Sequence[str],
        token_budget: int | None,
        *,
        token: str,
    ) -> None:
        self.placeholder = placeholder
        self.allowed_models = tuple(allowed_models)
        self.token_budget = token_budget
        self.closed = False
        self._token = token

    @property
    def token(self) -> str:
        """The real credential, for the upstream request and for nothing else."""
        return self._token

    @property
    def provider_signal(self) -> str | None:
        """What the upstream has said about the credential or its limit."""
        return None


class _Refused(Exception):
    """A request the gateway answers itself instead of forwarding."""

    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message


class Gateway:
    """A reverse proxy in front of one upstream, serving one trial at a time.

    It listens on the one address it is given and refuses the wildcard ones: on a
    Docker bridge address that would offer every host service to the sandbox.
    """

    def __init__(
        self,
        config: GatewayConfig,
        *,
        connection_factory: Callable[[str, int, float], http.client.HTTPConnection] = (
            https_connection
        ),
    ) -> None:
        upstream = urlsplit(config.upstream.base_url)
        if upstream.scheme != "https" or not upstream.hostname:
            raise GatewayError(f"upstream base_url must be https, got {config.upstream.base_url!r}")
        if not config.host or config.host in ("0.0.0.0", "::"):
            raise GatewayError(
                f"refusing to bind to {config.host!r}:"
                " the gateway listens on one address, never on all of them"
            )
        self._config = config
        self._connection_factory = connection_factory
        self._upstream = (upstream.hostname, upstream.port or 443)
        self._host_header = upstream.netloc
        self._session: GatewaySession | None = None
        self._lock = threading.Lock()
        try:
            server = _Server((config.host, config.port), self)
        except OSError as exc:
            raise GatewayError(f"cannot listen on {config.host}:{config.port}: {exc}") from exc
        self._address: tuple[str, int] = cast(tuple[str, int], server.server_address)
        self._server = server
        # A short poll interval keeps close() quick: shutdown() waits for the next poll.
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="assay-gateway",
            daemon=True,
        )
        self._thread.start()

    @property
    def address(self) -> tuple[str, int]:
        """The address actually bound: the one asked for, and the port chosen when it was 0."""
        return self._address

    @property
    def base_url(self) -> str:
        host = self._address[0]
        return f"http://{'[' + host + ']' if ':' in host else host}:{self._address[1]}"

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(self._config.upstream.paths)

    @property
    def session(self) -> GatewaySession | None:
        return self._session

    @property
    def secrets_to_scrub(self) -> tuple[str, ...]:
        """What must never appear in a log line or an exception message."""
        session = self._session
        return () if session is None else (session.token, session.placeholder)

    def connection(self) -> http.client.HTTPConnection:
        """A fresh connection to the configured upstream, never to anyone else's host."""
        host, port = self._upstream
        return self._connection_factory(host, port, self._config.upstream_timeout_seconds)

    def forward_headers(
        self, request_headers: Iterable[tuple[str, str]], body: bytes
    ) -> dict[str, str]:
        """The headers the upstream gets: the client's, cleaned, and carrying the real token.

        The session must be open: the caller has checked the placeholder.
        """
        session = self._session
        assert session is not None and not session.closed
        drop = _HOP_BY_HOP | _CLIENT_CREDENTIALS | {"host", "content-length", "accept-encoding"}
        named = next((value for name, value in request_headers if name.lower() == "connection"), "")
        drop |= {token.strip().lower() for token in named.split(",") if token.strip()}
        headers = {name: value for name, value in request_headers if name.lower() not in drop}
        headers["Host"] = self._host_header
        headers["Authorization"] = f"Bearer {session.token}"
        headers["Accept-Encoding"] = "identity"
        if body:
            headers["Content-Length"] = str(len(body))
        headers.update(dict(self._config.upstream.extra_headers))
        return headers

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> GatewaySession:
        """Open the trial's session, reading the real token from the host environment.

        The token is read here, once, from the variable the credential's ``source_env``
        names. A variable that is missing or empty fails the open, naming the variable:
        there is no value to print, and there never will be one in this message.
        """
        name = self._config.credential.source_env
        if name is None:
            raise GatewayError(
                f"credential {self._config.credential.name!r} has no source_env"
                " naming the host variable that holds the token"
            )
        with self._lock:
            if self._session is not None:
                raise GatewayError("the gateway serves one session at a time; close it first")
            token = (os.environ if environ is None else environ).get(name, "").strip()
            if not token:
                raise GatewayError(
                    f"environment variable {name} is not set, so the gateway has no token"
                )
            placeholder = self._config.credential.placeholder_prefix + secrets.token_urlsafe(
                _PLACEHOLDER_BYTES
            )
            session = GatewaySession(placeholder, allowed_models, token_budget, token=token)
            self._session = session
            return session

    def close(self) -> None:
        """Stop serving, and end the session: its placeholder works for nothing after this."""
        with self._lock:
            if self._session is not None:
                self._session.closed = True
                self._session = None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], gateway: Gateway) -> None:
        super().__init__(address, _Handler)
        self.gateway = gateway

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A handler died on its own: name the failure, never what it was holding."""
        kind = sys.exc_info()[0]
        name = kind.__name__ if kind is not None else "unknown"
        _LOG.error(scrub(f"gateway handler failed: {name}", self.gateway.secrets_to_scrub))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "assay-gateway"
    sys_version = ""
    timeout = 120
    _started = False

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def gateway(self) -> Gateway:
        return cast("_Server", self.server).gateway

    def _handle(self) -> None:
        self._started = False
        try:
            self._proxy()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except _Refused as refused:
            self._send_error(refused.status, refused.kind, refused.message)
        except Exception as exc:
            self._log(f"error {type(exc).__name__}")
            if not self._started:
                self._send_error(502, "api_error", "the gateway failed on this request")
            self.close_connection = True

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle

    def do_CONNECT(self) -> None:
        self._send_error(403, "permission_error", "the gateway does not tunnel")

    def _refuse_early(self, status: int, kind: str, message: str) -> NoReturn:
        """Refuse a request before its body is read, so the reply is not lost to a reset.

        After the body has been read there is nothing left to drain, and waiting for
        it would be waiting for bytes that never come.
        """
        self._drain()
        raise _Refused(status, kind, message)

    def _proxy(self) -> None:
        session = self.gateway.session
        presented = self.headers.get("Authorization", "")
        if (
            session is None
            or session.closed
            or not hmac.compare_digest(presented.encode(), f"Bearer {session.placeholder}".encode())
        ):
            self._refuse_early(401, "authentication_error", "invalid credential")
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.path not in self.gateway.paths:
            self._refuse_early(404, "not_found_error", "no such path on this gateway")
        self._forward(self.command, target, self._read_body())

    def _read_body(self) -> bytes:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" not in encoding:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length > 0 else b""
        chunks: list[bytes] = []
        while True:
            size = int(self.rfile.readline(1024).split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while self.rfile.readline(65536) not in (b"\r\n", b"\n", b""):
                    pass
                return b"".join(chunks)
            chunks.append(self.rfile.read(size))
            self.rfile.read(2)

    def _forward(self, method: str, target: SplitResult, body: bytes) -> None:
        path = target.path + (f"?{target.query}" if target.query else "")
        try:
            connection = self.gateway.connection()
            connection.request(
                method,
                path,
                body=body or None,
                headers=self.gateway.forward_headers(self.headers.items(), body),
            )
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            self._log(f"upstream {type(exc).__name__}")
            raise _Refused(502, "api_error", "the gateway could not reach the model API") from exc
        try:
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in _HOP_BY_HOP:
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self._started = True
            self.close_connection = True
            try:
                while chunk := response.read1(_STREAM_CHUNK):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException) as exc:
                # The reply is half sent: nothing more can be said on this connection.
                self._log(f"stream {type(exc).__name__}")
        finally:
            response.close()
            connection.close()
        self._log(f"request method={method} path={target.path} status={response.status}")

    def _drain(self) -> None:
        """Read what the client is still sending, so its refusal is not lost to a reset."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= _DRAIN_LIMIT:
            self.rfile.read(length)

    def _send_error(self, status: int, kind: str, message: str) -> None:
        payload = json.dumps({"type": "error", "error": {"type": kind, "message": message}})
        data = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _log(self, message: str) -> None:
        _LOG.info(scrub(message, self.gateway.secrets_to_scrub))
