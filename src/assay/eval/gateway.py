"""Credential gateway: a reverse proxy that holds the real model-API token (EV14a)."""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import re
import secrets
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NoReturn, Protocol, cast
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
_PLACEHOLDER_BYTES = 32
_DRAIN_LIMIT = 16 * 1024 * 1024
_STREAM_CHUNK = 65536
# How long a chunk's size line may be, and what one holds: hexadecimal digits, and after
# a semicolon whatever else the client likes.
_CHUNK_LINE = 1024
_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]+")
# How long the socket waits for each piece of a body that is being thrown away.
_DRAIN_SECONDS = 1.0
# How much of a client-supplied model name or path a log line will carry.
_MODEL_LOG_CHARS = 80
_LOG_PATH_CHARS = 200
# The most of a response the gateway will hold to read usage from it.
_USAGE_JSON_LIMIT = 4 * 1024 * 1024
_USAGE_LINE_LIMIT = 1024 * 1024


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


@dataclass(frozen=True)
class GatewayDenial:
    """A request the gateway refused on its own, before any upstream saw it."""

    time: datetime
    status: int
    reason: str


# How many refusals a session keeps one by one. The rest are only counted. A session's
# state is read back through a call with a cap on its answer, of some sixty kilobytes,
# and each refusal said one by one is about a hundred bytes of it.
DENIALS_KEPT = 200

# What the provider can do to a trial, as the trial layer reads it. A limit and an error of
# the provider's own are alike (SPEC.md, 4.7): the agent waits and asks again, and a trial
# cut off by either is the platform's failure, which a resume runs again: so it is when it
# produced nothing, and when its time went on the waiting, which is not time spent working
# (SPEC.md, 4.5).
PROVIDER_LIMIT = "provider_limit"
PROVIDER_ERROR = "provider_error"
PROVIDER_FAILURES = (PROVIDER_LIMIT, PROVIDER_ERROR)


def provider_failure(error_code: str | None) -> str | None:
    """The code if it is the provider's, by its limit or by an error of its own."""
    return error_code if error_code in PROVIDER_FAILURES else None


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
        self._last_upstream_status: int | None = None
        self._credential_rejected = False
        self.usage = UsageMeter()
        self.budget_refusals = 0
        self._denials: list[GatewayDenial] = []
        # Every refusal by what it was, the ones kept one by one included.
        self._denial_counts: dict[tuple[int, str], int] = {}
        # Each request is handled in a thread of its own, and refusals are noted there.
        self._denials_lock = threading.Lock()

    @property
    def token(self) -> str:
        """The real credential, for the upstream request and for nothing else."""
        return self._token

    @property
    def provider_signal(self) -> str | None:
        """What the upstream has said about the credential or its limit, for the trial.

        ``credential_rejected`` once any upstream reply was a 401 or 403, and it stays:
        the run stops at once. ``token_budget_exceeded`` once the gateway has turned a
        call away for the trial's budget: every call after that is turned away too, so
        nothing from the upstream comes later. ``provider_limit`` only while the last
        upstream reply was a 429, and ``provider_error`` only while it was a 5xx, or the
        model API could not be reached at all: the upstream's next reply replaces it, and
        the trial layer is the one that decides whether there was a patch all the same.
        """
        if self._credential_rejected:
            return "credential_rejected"
        if self.budget_refusals:
            return "token_budget_exceeded"
        return _provider_said(self._last_upstream_status)

    @property
    def denials(self) -> tuple[GatewayDenial, ...]:
        """The first ``DENIALS_KEPT`` the gateway refused on its own, in order: a wrong
        placeholder, a model the trial may not ask for, a path it does not serve, a tunnel
        it does not make."""
        return tuple(self._denials)

    @property
    def denials_counted(self) -> tuple[tuple[int, str, int], ...]:
        """Every refusal counted under its status and reason: ``(status, reason, count)``,
        in the order they were first refused. None is left out, kept or not."""
        return tuple((status, reason, n) for (status, reason), n in self._denial_counts.items())

    def note_denial(self, status: int, reason: str) -> None:
        """Remember a refusal the gateway made itself: always counted, kept to ``DENIALS_KEPT``."""
        with self._denials_lock:
            kind = (status, reason)
            self._denial_counts[kind] = self._denial_counts.get(kind, 0) + 1
            if len(self._denials) < DENIALS_KEPT:
                self._denials.append(GatewayDenial(datetime.now(UTC), status, reason))

    def note_upstream(self, status: int) -> None:
        """Remember what the upstream last said, for ``provider_signal``."""
        self._last_upstream_status = status
        if status in (401, 403):
            self._credential_rejected = True

    def note_unreachable(self) -> None:
        """The model API could not be reached at all. To the trial that is one more error
        of the provider's own: the gateway answers a 502 for it, and clears it the same."""
        self._last_upstream_status = 502


def _provider_said(status: int | None) -> str | None:
    """The signal for what the upstream last replied: its limit, or an error of its own.
    Anything else, or nothing yet, says nothing."""
    if status == 429:
        return PROVIDER_LIMIT
    if status is not None and 500 <= status < 600:
        return PROVIDER_ERROR
    return None


# How many tokens read from the provider's cache the per-trial cap counts as one. A cache
# read is charged at about a tenth of an input token.
CACHE_READS_A_TOKEN = 10


@dataclass(frozen=True)
class TokenUsage:
    """What a response, or a trial, spent, as the upstream counted it."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
        )

    @property
    def cap_tokens(self) -> int:
        """What the per-trial cap counts: each token as one, and one read from the provider's
        cache as a tenth of one, since that is about what it is charged. ``total_tokens`` is
        what was moved."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens // CACHE_READS_A_TOKEN
        )


class UsageMeter:
    """A session's token use: what was measured, and whether anything went unmeasured.

    A response whose usage could not be read sets ``unknown``. What other responses
    measured still counts: unknown is not zero, and not a reason to drop the rest.

    Each request is handled in a thread of its own and they share the session, so what
    is added is added under a lock. ``tokens`` is replaced whole, so whoever reads it
    reads one response's worth or the next's, never a sum half made.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tokens = TokenUsage()
        self.unknown = False

    def record(self, usage: TokenUsage | None) -> None:
        """Count one upstream response: its usage, or that there was none to read."""
        with self._lock:
            if usage is None:
                self.unknown = True
                return
            self.tokens = TokenUsage(
                self.tokens.input_tokens + usage.input_tokens,
                self.tokens.output_tokens + usage.output_tokens,
                self.tokens.cache_creation_tokens + usage.cache_creation_tokens,
                self.tokens.cache_read_tokens + usage.cache_read_tokens,
            )


class _NotUsage(Exception):
    """A field that should have been a token count, and is not."""


def _count(value: Any) -> int:
    """A token count as the upstream wrote it. Missing, negative or not an integer: no."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _NotUsage
    return value


def usage_in_json(shape: str, body: bytes) -> TokenUsage | None:
    """The usage in a JSON response of the credential's ``shape``; ``None`` if there is none.

    Anthropic reports input and output apart, with cache writes and cache reads as their
    own counts. OpenAI reports prompt and completion tokens, cached tokens being part of
    the prompt count.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    try:
        if shape == "openai":
            return TokenUsage(
                input_tokens=_count(usage.get("prompt_tokens")),
                output_tokens=_count(usage.get("completion_tokens")),
            )
        return TokenUsage(
            input_tokens=_count(usage.get("input_tokens")),
            output_tokens=_count(usage.get("output_tokens", 0)),
            cache_creation_tokens=_count(usage.get("cache_creation_input_tokens", 0)),
            cache_read_tokens=_count(usage.get("cache_read_input_tokens", 0)),
        )
    except _NotUsage:
        return None


class SseUsageReader:
    """Reads the usage out of an SSE stream as it passes through.

    The gateway does not hold a stream back to measure it. This takes the bytes as they
    arrive, keeps the one line still incomplete, and reads each ``data:`` line as an
    event. A chunk may end anywhere, inside an event included.

    Anthropic sends the input side in ``message_start`` and the output total in
    ``message_delta``; the output count at the start is a placeholder, so the larger of
    the two is kept and counted once. An Anthropic stream is a usage only once its
    ``message_stop`` has passed: one that ends before it (the client hung up, the upstream
    dropped, an ``error`` event came) spent more than it says. OpenAI sends ``usage`` on
    its last chunk, or on each one as a running total: either way the last one sent is
    the one kept.
    """

    def __init__(self, shape: str) -> None:
        self._shape = shape
        self._pending = b""
        self._usage: TokenUsage | None = None
        # An Anthropic stream is counted once its message_stop was seen. An OpenAI chunk
        # carries a usage that is whole, so there each one already stands on its own.
        self._ended = shape == "openai"

    def feed(self, chunk: bytes) -> None:
        self._pending += chunk
        while (end := self._pending.find(b"\n")) >= 0:
            self._event(self._pending[:end])
            self._pending = self._pending[end + 1 :]
        if len(self._pending) > _USAGE_LINE_LIMIT:
            # Nothing that runs this long without a newline is an event stream.
            self._pending = b""
            self._usage = None

    def finish(self) -> TokenUsage | None:
        """The stream's usage; ``None`` if the stream ended before its end event."""
        if self._pending:
            self._event(self._pending)
            self._pending = b""
        return self._usage if self._ended else None

    def _event(self, line: bytes) -> None:
        line = line.rstrip(b"\r")
        if not line.startswith(b"data:"):
            return
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        try:
            self._read(event)
        except _NotUsage:
            pass

    def _read(self, event: dict[str, Any]) -> None:
        if self._shape == "openai":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self._usage = TokenUsage(
                    input_tokens=_count(usage.get("prompt_tokens")),
                    output_tokens=_count(usage.get("completion_tokens")),
                )
            return
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                self._usage = TokenUsage(
                    input_tokens=_count(usage.get("input_tokens")),
                    output_tokens=_count(usage.get("output_tokens", 0)),
                    cache_creation_tokens=_count(usage.get("cache_creation_input_tokens", 0)),
                    cache_read_tokens=_count(usage.get("cache_read_input_tokens", 0)),
                )
        elif kind == "message_stop":
            self._ended = True
        elif kind == "message_delta":
            # Only on top of a start that was read: the input side comes there, and an
            # output count alone would say the input was zero.
            usage = event.get("usage")
            if isinstance(usage, dict) and self._usage is not None:
                self._usage = replace(
                    self._usage,
                    output_tokens=max(
                        self._usage.output_tokens, _count(usage.get("output_tokens"))
                    ),
                )


class _JsonUsage:
    """Collects a JSON response, to read its usage once it is whole."""

    def __init__(self, shape: str) -> None:
        self._shape = shape
        self._body = bytearray()
        self._overflowed = False

    def feed(self, chunk: bytes) -> None:
        if len(self._body) + len(chunk) > _USAGE_JSON_LIMIT:
            self._overflowed = True
            return
        self._body.extend(chunk)

    @property
    def overflowed(self) -> bool:
        return self._overflowed

    @property
    def body(self) -> bytes:
        """What was collected: the whole reply, unless it overflowed."""
        return bytes(self._body)

    def finish(self) -> TokenUsage | None:
        if self._overflowed:
            return None
        return usage_in_json(self._shape, bytes(self._body))


class _NoUsage:
    """A response of a kind there is no usage to read."""

    def feed(self, chunk: bytes) -> None:
        return

    def finish(self) -> TokenUsage | None:
        return None


class _Tap(Protocol):
    """What reads a response's usage while the gateway streams it through."""

    def feed(self, chunk: bytes) -> None: ...

    def finish(self) -> TokenUsage | None: ...


def usage_tap(shape: str, content_type: str) -> _Tap:
    """How to read usage from a response, by what the upstream says it is."""
    kind = content_type.split(";", 1)[0].strip().lower()
    if kind == "text/event-stream":
        return SseUsageReader(shape)
    if kind == "application/json" or kind.endswith("+json"):
        return _JsonUsage(shape)
    return _NoUsage()


class _Refused(Exception):
    """A request the gateway answers itself instead of forwarding."""

    def __init__(
        self,
        status: int,
        kind: str,
        message: str,
        *,
        gateway_reason: str | None = None,
        denial: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        # Set for the refusals the trial is told about, as the reason it is given.
        self.denial = denial
        # Set when it is the gateway, not the upstream, that refuses: a client can tell
        # the gateway's own 429 from one passed through.
        self.gateway_reason = gateway_reason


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
        if config.upstream.credential != config.credential.name:
            raise GatewayError(
                f"the upstream is for credential {config.upstream.credential!r},"
                f" but the gateway holds {config.credential.name!r}"
            )
        if config.max_body_bytes < 1 or config.upstream_timeout_seconds <= 0:
            raise GatewayError(
                "max_body_bytes must be at least 1 and upstream_timeout_seconds above 0"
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
    def max_body_bytes(self) -> int:
        return self._config.max_body_bytes

    @property
    def shape(self) -> str:
        """The response shape the credential's usage comes in: how the gateway reads it."""
        return self._config.credential.shape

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
    _model: str | None = None
    _tokens = "-"
    _settled = False

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def gateway(self) -> Gateway:
        return cast("_Server", self.server).gateway

    def _handle(self) -> None:
        self._started = False
        self._model = None
        self._tokens = "-"
        self._settled = False
        try:
            self._proxy()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except _Refused as refused:
            session = self.gateway.session
            if refused.denial is not None and session is not None:
                session.note_denial(refused.status, refused.denial)
            self._log_request(refused.status)
            self._send_error(refused.status, refused.kind, refused.message, refused.gateway_reason)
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
        # A tunnel would take the trial out through its gateway to any host at all. It is
        # refused before its target is looked at, and kept with the trial's other refusals.
        session = self.gateway.session
        if session is not None:
            session.note_denial(403, "tunnel")
        self._log_request(403)
        self._send_error(403, "permission_error", "the gateway does not tunnel")

    def _refuse_early(
        self,
        status: int,
        kind: str,
        message: str,
        *,
        gateway_reason: str | None = None,
        denial: str | None = None,
    ) -> NoReturn:
        """Refuse a request before its body is read, so the reply is not lost to a reset.

        After the body has been read there is nothing left to drain, and waiting for
        it would be waiting for bytes that never come.
        """
        self._drain()
        raise _Refused(status, kind, message, gateway_reason=gateway_reason, denial=denial)

    def _proxy(self) -> None:
        session = self.gateway.session
        presented = self.headers.get("Authorization", "")
        if (
            session is None
            or session.closed
            or not hmac.compare_digest(presented.encode(), f"Bearer {session.placeholder}".encode())
        ):
            self._refuse_early(
                401, "authentication_error", "invalid credential", denial="bad_credential"
            )
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.path not in self.gateway.paths:
            self._refuse_early(
                404, "not_found_error", "no such path on this gateway", denial="path"
            )
        budget = session.token_budget
        if budget is not None and session.usage.tokens.cap_tokens > budget:
            # The trial's token budget is spent, as the cap counts it (``TokenUsage.cap_tokens``).
            # Every later call on this session gets the gateway's own 429, and none of them
            # reaches the upstream again.
            session.budget_refusals += 1
            self._refuse_early(
                429,
                "rate_limit_error",
                "this trial's token budget is spent: a token read from the provider's cache "
                "counts as a tenth of one",
                gateway_reason="token_budget",
            )
        body = self._read_body()
        payload = _json_object(body)
        model = payload.get("model")
        self._model = model if isinstance(model, str) else None
        # A harness must not silently swap models: only what the arm allows goes on.
        if self._model is not None and self._model not in session.allowed_models:
            raise _Refused(
                403,
                "permission_error",
                "model not allowed on this trial",
                denial="model_not_allowed",
            )
        self._forward(self.command, target, body)

    def _read_body(self) -> bytes:
        """The request body, whole. Over the cap it is a 413, once the rest is discarded."""
        limit = self.gateway.max_body_bytes
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        too_large = _Refused(413, "request_too_large", "request body over the size cap")
        if "chunked" not in encoding:
            length = self._content_length()
            if length > limit:
                self._drain()
                raise too_large
            body = self.rfile.read(length) if length > 0 else b""
            if len(body) < length:
                # The client's side closed before it had said all it would. That is not
                # the message it framed, and it is not one to send on.
                raise _Refused(400, "invalid_request_error", "request body shorter than its length")
            return body
        chunks: list[bytes] = []
        received = 0
        while (size := self._chunk_size()) > 0:
            received += size
            if received > limit:
                self._discard_rest(size)
                raise too_large
            # A client whose side closes inside a chunk is refused by the size line that
            # follows it, at which nothing is left.
            chunks.append(self.rfile.read(size))
            self.rfile.read(2)
        self._skip_trailers()
        return b"".join(chunks)

    def _content_length(self) -> int:
        """The body's length as the request says it: digits, and the same each time it is
        said. Anything else is the client's doing, and a 400 says so before a byte is read."""
        said = [value.strip() for value in self.headers.get_all("Content-Length", [])]
        if any(not (value.isascii() and value.isdigit()) for value in said):
            raise _Refused(400, "invalid_request_error", "malformed Content-Length")
        lengths = {int(value) for value in said}
        if len(lengths) > 1:
            raise _Refused(400, "invalid_request_error", "Content-Length said twice, differently")
        return next(iter(lengths), 0)

    def _chunk_size(self) -> int:
        """How many bytes the next chunk has; zero for the last one. A line that is not a
        size, or no line at all, is the client's fault, and a 400 says so."""
        line = self.rfile.readline(_CHUNK_LINE).split(b";")[0].strip()
        if not _CHUNK_SIZE.fullmatch(line):
            raise _Refused(400, "invalid_request_error", "malformed chunked body")
        return int(line, 16)

    def _skip_trailers(self) -> None:
        while self.rfile.readline(65536) not in (b"\r\n", b"\n", b""):
            pass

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
            session = self.gateway.session
            if session is not None:
                # Said to the trial as the provider's own error, which the 502 below is to
                # the agent: the provider is down, and the harness did not crash.
                session.note_unreachable()
            raise _Refused(502, "api_error", "the gateway could not reach the model API") from exc
        session = self.gateway.session
        if session is not None:
            session.note_upstream(response.status)
        # Usage is looked for where tokens could have been spent: a successful POST.
        # An error reply, or a GET, carries none without that meaning anything.
        spends = self.command == "POST" and 200 <= response.status < 300
        tap = usage_tap(self.gateway.shape, response.getheader("Content-Type", ""))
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
                if isinstance(tap, _JsonUsage):
                    # A JSON reply is of no use until it is whole, and a client with its
                    # Content-Length is done the moment the last byte lands. So it is
                    # read whole and accounted for before any of it is written.
                    too_much = b""
                    while not tap.overflowed:
                        chunk = response.read1(_STREAM_CHUNK)
                        if not chunk:
                            break
                        tap.feed(chunk)
                        if tap.overflowed:
                            # Too large to account for: the tap kept what came before
                            # this chunk, so this one goes on with it and the rest streams.
                            too_much = chunk
                    self._settle(tap, session, spends)
                    self.wfile.write(tap.body + too_much)
                    self.wfile.flush()
                # An event stream is written as it arrives. So is what is left of a JSON
                # reply too large to account for.
                while chunk := response.read1(_STREAM_CHUNK):
                    tap.feed(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException) as exc:
                # The reply is half sent: nothing more can be said on this connection.
                self._log(f"stream {type(exc).__name__}")
        finally:
            # For a stream, the end is told by the connection closing, so it can be
            # accounted for first; cut short, it is one whose usage was not all seen.
            if not self._settled:
                self._settle(tap, session, spends)
            response.close()
            connection.close()
        self._log_request(response.status)

    def _settle(self, tap: _Tap, session: GatewaySession | None, spends: bool) -> None:
        """Account for one upstream response: its usage on the session, its count for the log."""
        self._settled = True
        usage = tap.finish() if spends else None
        if spends:
            if session is not None:
                session.usage.record(usage)
            self._tokens = str(usage.total_tokens) if usage is not None else "unknown"

    def _discard_rest(self, size: int) -> None:
        """Throw the rest of a chunked body away, from the chunk of ``size`` bytes on.

        That chunk's own bytes are still unread when the cap is crossed. Without this
        the client's 413 would be lost to the reset that follows unread data.

        The verdict is made before this is called, and nothing read here changes it.
        So no more than ``_DRAIN_LIMIT`` is thrown away, the socket waits
        ``_DRAIN_SECONDS`` for each piece and no longer, and a remainder that is not a
        chunked body any more is left where it is: the 413 is answered all the same.
        """
        self.connection.settimeout(_DRAIN_SECONDS)
        thrown = 0
        try:
            while size > 0 and thrown <= _DRAIN_LIMIT:
                piece = min(size + 2, _DRAIN_LIMIT + 2 - thrown)
                self.rfile.read(piece)
                thrown += piece
                size = self._chunk_size()
            if size == 0:
                self._skip_trailers()
        except (_Refused, OSError):
            # The remainder is not a chunked body, or it stopped coming. Nothing more to
            # throw away.
            pass

    def _drain(self) -> None:
        """Read what the client is still sending, so its refusal is not lost to a reset."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return
        try:
            length = self._content_length()
        except _Refused:
            # Said in a shape that says nothing of how long the body is: nothing to read.
            return
        if 0 < length <= _DRAIN_LIMIT:
            self.rfile.read(length)

    def _send_error(
        self, status: int, kind: str, message: str, gateway_reason: str | None = None
    ) -> None:
        error: dict[str, Any] = {"type": "error", "error": {"type": kind, "message": message}}
        if gateway_reason is not None:
            error["assay_gateway"] = {"reason": gateway_reason}
        data = json.dumps(error).encode()
        self.send_response(status)
        if gateway_reason is not None:
            self.send_header("assay-gateway", gateway_reason.replace("_", "-"))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _log_request(self, status: int) -> None:
        """One line per request: time, method, path, status, model and the token count.

        Never a header and never a body: the client's own fields, and whatever it put
        in a path, are not the gateway's to repeat.
        """
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        path = urlsplit(self.path).path[:_LOG_PATH_CHARS]
        model = (self._model if self._model is not None else "-")[:_MODEL_LOG_CHARS]
        self._log(
            f"{now} request method={self.command} path={path} status={status}"
            f" model={model} tokens={self._tokens}"
        )

    def _log(self, message: str) -> None:
        _LOG.info(scrub(message, self.gateway.secrets_to_scrub))


def _json_object(body: bytes) -> dict[str, Any]:
    """The request body as a JSON object, or an empty one when it is not one."""
    if not body:
        return {}
    try:
        payload = json.loads(body)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}
