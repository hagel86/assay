"""Acceptance tests for EV14a: the credential gateway (proxy, policy, usage: 1 to 3 of 3)."""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import threading
import time
from base64 import urlsafe_b64decode
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest

from assay.eval.gateway import (
    Gateway,
    GatewayConfig,
    GatewayError,
    GatewaySession,
    TokenUsage,
    UsageMeter,
)
from assay.eval.types import CredentialSpec, UpstreamSpec

_TOKEN = "sk-ant-REAL-TOKEN-0123456789abcdef"
_ENV = "ASSAY_TEST_TOKEN"
_CREDENTIAL = CredentialSpec(
    name="tok", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=("api.example.com",), source_env=_ENV
)
_HOP_BY_HOP = (
    "connection",
    "transfer-encoding",
    "te",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "upgrade",
    "trailer",
)


class _UpstreamServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream: _Upstream) -> None:
        super().__init__(("127.0.0.1", 0), _UpstreamHandler)
        self.upstream = upstream


class _UpstreamHandler(BaseHTTPRequestHandler):
    """Answers each request with the next reply its upstream was given."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _answer(self) -> None:
        upstream = cast("_UpstreamServer", self.server).upstream
        length = int(self.headers.get("Content-Length") or 0)
        upstream.requests.append(
            {
                "method": self.command,
                "target": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": self.rfile.read(length) if length else b"",
            }
        )
        reply: dict[str, Any] = (
            upstream.replies.pop(0) if upstream.replies else {"status": 200, "body": b"{}"}
        )
        if reply.get("close"):
            self.close_connection = True
            return
        if "sse" in reply:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in reply["sse"]:
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
                time.sleep(reply.get("pause", 0.0))
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            upstream.finished_at = time.monotonic()
            self.close_connection = True
            return
        body = reply.get("body", b"")
        self.send_response(reply["status"])
        for name, value in reply.get("headers", ()):
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer
    do_DELETE = _answer


class _Upstream:
    """A fake model API on loopback: it records what it is asked and answers from a script."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.finished_at = 0.0
        self._server = _UpstreamServer(self)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def connection(self, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        """Stand-in for the TLS connection the gateway would open to ``host``."""
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def reply(self, **what: Any) -> None:
        self.replies.append(what)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _config(**what: Any) -> GatewayConfig:
    base: dict[str, Any] = {
        "credential": _CREDENTIAL,
        "upstream": UpstreamSpec(
            credential="tok", base_url="https://api.example.com", paths=("/v1/messages",)
        ),
        "host": "127.0.0.1",
    }
    return GatewayConfig(**{**base, **what})


@contextmanager
def _running(
    fake: _Upstream, *, budget: int | None = None, **what: Any
) -> Iterator[tuple[Gateway, GatewaySession]]:
    """A gateway in front of ``fake``, one session open, the token in "the environment"."""
    gateway = Gateway(_config(**what), connection_factory=fake.connection)
    try:
        session = gateway.open_session(
            allowed_models=("m1", "m2"), token_budget=budget, environ={_ENV: _TOKEN}
        )
        yield gateway, session
    finally:
        gateway.close()


def _call(
    gateway: Gateway,
    *,
    placeholder: str | None,
    method: str = "POST",
    target: str = "/v1/messages",
    body: bytes = b'{"model":"m1"}',
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """One request to the gateway as a client would send it; its status, headers and body."""
    sent = {"Content-Type": "application/json"}
    if placeholder is not None:
        sent["Authorization"] = f"Bearer {placeholder}"
    conn = http.client.HTTPConnection(gateway.address[0], gateway.address[1], timeout=10)
    try:
        conn.request(
            method,
            target,
            body=body if method != "CONNECT" else None,
            headers={**sent, **(headers or {})},
        )
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


@pytest.fixture
def upstream() -> Iterator[_Upstream]:
    server = _Upstream()
    try:
        yield server
    finally:
        server.close()


def test_a_request_without_the_sessions_placeholder_gets_401_and_never_reaches_the_upstream(
    upstream: _Upstream,
) -> None:
    with _running(upstream) as (gateway, session):
        for headers in (
            {"Authorization": "Bearer not-the-placeholder"},
            {"Authorization": f"Bearer {session.placeholder}x"},
            {"Authorization": session.placeholder},
            {"x-api-key": session.placeholder},
            {},
        ):
            status, _, body = _call(gateway, placeholder=None, headers=headers)
            assert status == 401
            assert json.loads(body)["error"]["type"] == "authentication_error"
        assert upstream.requests == []


def test_a_valid_request_reaches_the_upstream_with_the_real_token_and_clean_headers(
    upstream: _Upstream,
) -> None:
    upstream.reply(
        status=200,
        headers=(("request-id", "req_1"), ("content-type", "application/json")),
        body=b'{"ok":true}',
    )
    static = UpstreamSpec(
        credential="tok",
        base_url="https://api.example.com",
        paths=("/v1/messages",),
        extra_headers=(("x-static", "from-config"),),
    )
    with _running(upstream, upstream=static) as (gateway, session):
        body = b'{"model":"m1","messages":[{"role":"user","content":"PROMPT-SENTINEL"}]}'
        status, headers, data = _call(
            gateway,
            placeholder=session.placeholder,
            target="/v1/messages?beta=true",
            body=body,
            headers={
                "Host": "10.0.0.5:8123",
                "x-api-key": "a-key-the-client-brings",
                "Connection": "keep-alive",
                "TE": "trailers",
                "Keep-Alive": "timeout=5",
                "Proxy-Authorization": "Basic dXNlcjpwYXNz",
                "Upgrade": "h2c",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "prompt-caching-2024-07-31",
            },
        )
    assert (status, data) == (200, b'{"ok":true}')
    assert headers["request-id"] == "req_1"
    assert headers["content-type"] == "application/json"
    (request,) = upstream.requests
    assert request["method"] == "POST"
    assert request["target"] == "/v1/messages?beta=true"
    assert request["body"] == body
    sent = request["headers"]
    assert sent["authorization"] == f"Bearer {_TOKEN}"
    assert sent["host"] == "api.example.com"
    assert sent["content-type"] == "application/json"
    assert sent["anthropic-version"] == "2023-06-01"
    assert sent["anthropic-beta"] == "prompt-caching-2024-07-31"
    assert sent["x-static"] == "from-config"
    assert "x-api-key" not in sent
    for header in _HOP_BY_HOP:
        assert header not in sent
    # The upstream sees the real token, and never the placeholder.
    assert session.placeholder not in json.dumps(sent)
    assert session.placeholder.encode() not in request["body"]


def test_the_upstream_is_taken_from_config_never_from_the_request(upstream: _Upstream) -> None:
    with _running(upstream) as (gateway, session):
        status, _, _ = _call(
            gateway, placeholder=session.placeholder, headers={"Host": "evil.example"}
        )
        assert status == 200
        assert upstream.requests[-1]["headers"]["host"] == "api.example.com"

        # A request line in absolute form names another host; it is still only a path here.
        status, _, _ = _call(
            gateway,
            placeholder=session.placeholder,
            target="http://evil.example/v1/messages",
        )
        assert status == 404
        status, _, _ = _call(
            gateway, placeholder=session.placeholder, method="CONNECT", target="evil.example:443"
        )
        assert status == 403
        assert len(upstream.requests) == 1


def test_a_tunnel_asked_of_the_gateway_is_refused_and_kept_as_a_denial(upstream: _Upstream) -> None:
    # CONNECT is the one request that would take a trial out through its gateway to any host
    # at all. It is refused before its target is looked at, nothing reaches the upstream, and
    # the refusal is kept and counted with the trial's, as each of the gateway's is.
    with _running(upstream) as (gateway, session):
        status, _, _ = _call(
            gateway, placeholder=session.placeholder, method="CONNECT", target="evil.example:443"
        )
        assert status == 403
    assert upstream.requests == []
    assert session.denials_counted == ((403, "tunnel", 1),)
    assert [refusal.reason for refusal in session.denials] == ["tunnel"]


def test_a_streamed_response_reaches_the_client_intact_and_as_it_arrives(
    upstream: _Upstream,
) -> None:
    chunks: Sequence[bytes] = (
        b"event: message_start\n",
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":12}}}\n\n',
        b"event: message_stop\n",
        b'data: {"type":"message_stop"}\n\n',
    )
    upstream.reply(sse=chunks, pause=0.1)
    with _running(upstream) as (gateway, session):
        conn = http.client.HTTPConnection(gateway.address[0], gateway.address[1], timeout=10)
        try:
            conn.request(
                "POST",
                "/v1/messages",
                body=b'{"model":"m1","stream":true}',
                headers={"Authorization": f"Bearer {session.placeholder}"},
            )
            resp = conn.getresponse()
            assert resp.getheader("Content-Type") == "text/event-stream"
            received: list[tuple[float, bytes]] = []
            while chunk := resp.read1(4096):
                received.append((time.monotonic(), chunk))
        finally:
            conn.close()
    assert [data for _, data in received] == list(chunks)
    first_arrived = received[0][0]
    assert upstream.finished_at > first_arrived + 0.05


def test_the_gateway_binds_only_to_the_address_it_is_given(upstream: _Upstream) -> None:
    for host in ("0.0.0.0", "", "::"):
        with pytest.raises(GatewayError, match="bind"):
            Gateway(_config(host=host), connection_factory=upstream.connection)
    plain = UpstreamSpec(credential="tok", base_url="http://api.example.com", paths=("/x",))
    with pytest.raises(GatewayError, match="https"):
        Gateway(_config(upstream=plain), connection_factory=upstream.connection)
    # The token of one credential must never be sent to another credential's upstream.
    other = UpstreamSpec(
        credential="someone-else", base_url="https://api.example.com", paths=("/x",)
    )
    with pytest.raises(GatewayError, match="credential"):
        Gateway(_config(upstream=other), connection_factory=upstream.connection)

    gateway = Gateway(_config(host="127.0.0.1"), connection_factory=upstream.connection)
    try:
        assert gateway.address[0] == "127.0.0.1"
        assert gateway.base_url == f"http://127.0.0.1:{gateway.address[1]}"
        with socket.create_connection(gateway.address, timeout=5):
            pass
    finally:
        gateway.close()
    with pytest.raises(OSError):
        socket.create_connection(gateway.address, timeout=1)


def test_the_token_comes_from_the_variable_the_credential_names(upstream: _Upstream) -> None:
    gateway = Gateway(_config(), connection_factory=upstream.connection)
    try:
        for environ in ({}, {_ENV: ""}, {_ENV: "   "}):
            with pytest.raises(GatewayError) as caught:
                gateway.open_session(allowed_models=("m1",), environ=environ)
            assert _ENV in str(caught.value)
            assert "sk-ant" not in str(caught.value)
        session = gateway.open_session(allowed_models=("m1", "m2"), environ={_ENV: _TOKEN})
        assert session.allowed_models == ("m1", "m2")
        assert session.token_budget is None
        assert session.placeholder
        assert session.placeholder != _TOKEN
        assert _TOKEN not in repr(session) + str(session)
        with pytest.raises(GatewayError, match="one session"):
            gateway.open_session(allowed_models=("m1",), environ={_ENV: _TOKEN})
    finally:
        gateway.close()


def _chunked(
    gateway: Gateway, placeholder: str, parts: Sequence[bytes]
) -> tuple[int, dict[str, str], bytes]:
    """A request whose body arrives in chunks, as a streaming client would send it."""
    conn = http.client.HTTPConnection(gateway.address[0], gateway.address[1], timeout=10)
    try:
        # encode_chunked makes http.client frame the parts as chunks of a chunked body.
        conn.request(
            "POST",
            "/v1/messages",
            body=iter(parts),
            headers={"Authorization": f"Bearer {placeholder}", "Content-Type": "application/json"},
            encode_chunked=True,
        )
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def test_a_model_outside_the_allowed_list_is_refused_and_never_forwarded(
    upstream: _Upstream,
) -> None:
    with _running(upstream) as (gateway, session):
        status, _, body = _call(
            gateway, placeholder=session.placeholder, body=b'{"model":"other-model"}'
        )
        assert status == 403
        assert json.loads(body)["error"]["type"] == "permission_error"
        assert upstream.requests == []
        status, _, _ = _call(gateway, placeholder=session.placeholder, body=b'{"model":"m2"}')
        assert status == 200
        assert len(upstream.requests) == 1


def test_a_path_outside_the_configured_ones_is_refused(upstream: _Upstream) -> None:
    with _running(upstream) as (gateway, session):
        for target in ("/v1/messages/count_tokens", "/v1/messages/", "/", "/admin"):
            status, _, body = _call(gateway, placeholder=session.placeholder, target=target)
            assert status == 404
            assert json.loads(body)["error"]["type"] == "not_found_error"
        assert upstream.requests == []


def test_a_body_over_the_size_cap_is_refused_however_it_is_sent(upstream: _Upstream) -> None:
    fits = b'{"model":"m1","pad":"' + b"y" * 41 + b'"}'
    assert len(fits) == 64
    with _running(upstream, max_body_bytes=64) as (gateway, session):
        for body in (b"x" * 65, b'{"model":"' + b"m" * 60 + b'"}'):
            status, _, reply = _call(gateway, placeholder=session.placeholder, body=body)
            assert status == 413
            assert json.loads(reply)["error"]["type"] == "request_too_large"
        status, _, _ = _chunked(gateway, session.placeholder, [b"x" * 40, b"x" * 40])
        assert status == 413
        assert upstream.requests == []
        # At the cap exactly, a body goes through, chunked or not.
        assert _call(gateway, placeholder=session.placeholder, body=fits)[0] == 200
        assert _chunked(gateway, session.placeholder, [fits[:10], fits[10:]])[0] == 200
        assert [request["body"] for request in upstream.requests] == [fits, fits]


def test_a_body_that_claims_to_be_chunked_and_is_not_is_refused(upstream: _Upstream) -> None:
    with _running(upstream) as (gateway, session):
        conn = http.client.HTTPConnection(gateway.address[0], gateway.address[1], timeout=10)
        try:
            conn.request(
                "POST",
                "/v1/messages",
                body=iter([b"not a chunk size\n"]),
                headers={
                    "Authorization": f"Bearer {session.placeholder}",
                    "Transfer-Encoding": "chunked",
                },
            )
            resp = conn.getresponse()
            assert resp.status == 400
            assert json.loads(resp.read())["error"]["type"] == "invalid_request_error"
        finally:
            conn.close()
        assert upstream.requests == []


def test_upstream_errors_pass_through_and_set_the_sessions_signal(upstream: _Upstream) -> None:
    limited = {
        "status": 429,
        "headers": (("retry-after", "7"), ("request-id", "req_r")),
        "body": b'{"type":"error","error":{"type":"rate_limit_error"}}',
    }
    with _running(upstream) as (gateway, session):
        assert session.provider_signal is None
        upstream.reply(**limited)
        status, headers, body = _call(gateway, placeholder=session.placeholder)
        assert (status, body) == (429, limited["body"])
        assert headers["retry-after"] == "7"
        assert headers["request-id"] == "req_r"
        assert session.provider_signal == "provider_limit"

        # A later success on the same session clears it.
        upstream.reply(status=200, body=b"{}")
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.provider_signal is None

        # An error of the provider's own is said the same way, and cleared the same way.
        upstream.reply(status=500, body=b"boom")
        assert _call(gateway, placeholder=session.placeholder)[:1] == (500,)
        assert session.provider_signal == "provider_error"
        upstream.reply(status=503, body=b"busy")
        assert _call(gateway, placeholder=session.placeholder)[:1] == (503,)
        assert session.provider_signal == "provider_error"
        # The whole of the 5xx is the provider's, and not the four of a storm only.
        upstream.reply(status=529, body=b"overloaded")
        assert _call(gateway, placeholder=session.placeholder)[:1] == (529,)
        assert session.provider_signal == "provider_error"
        upstream.reply(status=200, body=b"{}")
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.provider_signal is None

        # Not every reply that is not a success is the provider's. A 404 is the agent's
        # asking for what is not there, and says nothing to the trial about the provider:
        # a trial it ends is the harness's crash, and is not run again.
        upstream.reply(status=404, body=b"no such model")
        assert _call(gateway, placeholder=session.placeholder)[0] == 404
        assert session.provider_signal is None

        upstream.reply(status=403, body=b"denied")
        assert _call(gateway, placeholder=session.placeholder)[0] == 403
        assert session.provider_signal == "credential_rejected"
        upstream.reply(status=200, body=b"{}")
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.provider_signal == "credential_rejected"


def test_a_provider_that_cannot_be_reached_is_the_providers_failure_to_the_trial(
    upstream: _Upstream,
) -> None:
    # The gateway answers a 502 of its own when the model API cannot be reached. To the
    # agent that is one more error of the provider's, and to the trial it is the same: the
    # provider is down, and the harness did not crash.
    with _running(upstream) as (gateway, session):
        upstream.reply(close=True)
        status, _, body = _call(gateway, placeholder=session.placeholder)
        assert status == 502
        error = json.loads(body)["error"]
        assert error["message"] == "the gateway could not reach the model API"
        assert session.provider_signal == "provider_error"

        upstream.reply(status=200, body=b"{}")
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.provider_signal is None


def test_the_real_token_is_in_no_log_line_and_a_request_line_holds_only_its_numbers(
    upstream: _Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    upstream.reply(status=200, body=b'{"ok":true}')
    upstream.reply(close=True)
    with _running(upstream) as (gateway, session):
        with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
            status, _, _ = _call(
                gateway,
                placeholder=session.placeholder,
                body=b'{"model":"m1","messages":"PROMPT-SENTINEL"}',
                headers={"x-api-key": "CLIENT-KEY-SENTINEL"},
            )
            assert status == 200
            status, _, _ = _call(gateway, placeholder=session.placeholder)
            assert status == 502
    messages = [record.message for record in caplog.records]
    assert _TOKEN not in caplog.text
    assert session.placeholder not in caplog.text
    # One line per request: the time, then the method, the path without its query, the
    # status, the model and the token count, and nothing from any header or body. The
    # upstream's first reply carries no usage the gateway can read, and it drops the
    # second request outright, so those counts are unknown and none.
    stamped = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z "
    (ok,) = [message for message in messages if "status=200" in message]
    assert re.fullmatch(
        stamped + r"request method=POST path=/v1/messages status=200 model=m1 tokens=unknown", ok
    )
    (failed,) = [message for message in messages if "status=502" in message]
    assert re.fullmatch(
        stamped + r"request method=POST path=/v1/messages status=502 model=m1 tokens=-", failed
    )
    assert any(message.startswith("upstream ") for message in messages)


_ANTHROPIC_JSON = (
    b'{"id":"msg_1","usage":{"input_tokens":25,"output_tokens":150,'
    b'"cache_creation_input_tokens":3,"cache_read_input_tokens":7}}'
)
# The start event carries the input side and an output_tokens of 1; the delta event
# carries the output total. A stream is sent in pieces, cut anywhere, including inside
# an event.
_ANTHROPIC_SSE: Sequence[bytes] = (
    b"event: message_start\n",
    b'data: {"type":"message_start","message":{"usage":{"input_tokens":25,',
    b'"output_tokens":1,"cache_creation_input_tokens":3,"cache_read_input_tokens":7}}}\n\n',
    b"event: content_block_delta\n",
    b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n',
    b"event: message_delta\n",
    b'data: {"type":"message_delta","usage":{"output_tokens":150}}\n\n',
    b"event: message_stop\n",
    b'data: {"type":"message_stop"}\n\n',
)
_OPENAI = CredentialSpec(
    name="tok",
    env_var="OPENAI_API_KEY",
    hosts=("api.openai.com",),
    source_env=_ENV,
    shape="openai",
)
_OPENAI_JSON = (
    b'{"id":"chatcmpl-1","usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}'
)
_OPENAI_SSE: Sequence[bytes] = (
    b'data: {"id":"chatcmpl-1","choices":[{"delta":{"content":"he"}}],"usage":null}\n\n',
    b'data: {"id":"chatcmpl-1","choices":[{"delta":{"content":"llo"}}],"usage":null}\n\n',
    b'data: {"id":"chatcmpl-1","choices":[],"usage":{"prompt_tokens":10,',
    b'"completion_tokens":5,"total_tokens":15}}\n\n',
    b"data: [DONE]\n\n",
)
_JSON = (("content-type", "application/json"),)


def test_usage_from_a_json_response_is_attributed_to_the_session_exactly(
    upstream: _Upstream,
) -> None:
    upstream.reply(status=200, headers=_JSON, body=_ANTHROPIC_JSON)
    with _running(upstream) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == TokenUsage(25, 150, 3, 7)
        assert session.usage.tokens.total_tokens == 185
        assert session.usage.unknown is False
        upstream.reply(status=200, headers=_JSON, body=_ANTHROPIC_JSON)
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == TokenUsage(50, 300, 6, 14)

    upstream.reply(status=200, headers=_JSON, body=_OPENAI_JSON)
    with _running(upstream, credential=_OPENAI) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == TokenUsage(10, 5)
        assert session.usage.unknown is False


def test_usage_from_an_sse_stream_is_attributed_exactly(upstream: _Upstream) -> None:
    upstream.reply(sse=_ANTHROPIC_SSE)
    with _running(upstream) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == TokenUsage(25, 150, 3, 7)
        assert session.usage.unknown is False

    upstream.reply(sse=_OPENAI_SSE)
    with _running(upstream, credential=_OPENAI) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == TokenUsage(10, 5)
        assert session.usage.unknown is False


def test_a_stream_whose_start_could_not_be_read_is_unknown_not_zero_input(
    upstream: _Upstream,
) -> None:
    # The input side comes in message_start. When that event cannot be read, the output
    # count in message_delta is not a usage: taken alone it says the input was zero, and
    # unknown is not zero.
    upstream.reply(
        sse=[
            b"event: message_start\n",
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":null,',
            b'"output_tokens":1}}}\n\n',
            b"event: message_delta\n",
            b'data: {"type":"message_delta","usage":{"output_tokens":150}}\n\n',
        ]
    )
    with _running(upstream) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.unknown is True
        assert session.usage.tokens == TokenUsage()


# The start event alone, with the input side and the output count's placeholder of 1.
_START_ONLY: Sequence[bytes] = (
    b"event: message_start\n",
    b'data: {"type":"message_start","message":{"usage":{"input_tokens":25,',
    b'"output_tokens":1}}}\n\n',
)


def test_a_stream_that_stops_after_its_start_is_unknown_not_measured(
    upstream: _Upstream,
) -> None:
    # The stream ends before its message_delta and message_stop: the client hung up, or
    # the upstream dropped it. The output count read so far is the placeholder, so what
    # was spent is not in what passed. None of it is a measurement, the input side
    # included: reported alone it would be the whole story.
    upstream.reply(sse=list(_START_ONLY))
    with _running(upstream) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.unknown is True
        assert session.usage.tokens == TokenUsage()


def test_a_stream_cut_short_by_an_error_event_is_unknown_not_measured(
    upstream: _Upstream,
) -> None:
    # The same, with the upstream saying so in the stream: an error event ends it.
    upstream.reply(
        sse=[
            *_START_ONLY,
            b"event: content_block_delta\n",
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n',
            b"event: error\n",
            b'data: {"type":"error","error":{"type":"overloaded_error"}}\n\n',
        ]
    )
    with _running(upstream) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.unknown is True
        assert session.usage.tokens == TokenUsage()


def test_an_unrecognized_response_marks_usage_unknown_not_zero(upstream: _Upstream) -> None:
    upstream.reply(status=200, headers=_JSON, body=_ANTHROPIC_JSON)
    upstream.reply(status=200, headers=_JSON, body=b'{"ok":true}')
    upstream.reply(status=200, headers=(("content-type", "text/html"),), body=b"<html></html>")
    upstream.reply(
        sse=[b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error"}}\n\n']
    )
    with _running(upstream) as (gateway, session):
        _call(gateway, placeholder=session.placeholder)
        assert session.usage.unknown is False
        for _ in range(3):
            _call(gateway, placeholder=session.placeholder)
            assert session.usage.unknown is True
        # What was known still counts, cache tokens included; the rest is unknown,
        # which is not zero.
        assert session.usage.tokens == TokenUsage(25, 150, 3, 7)


def test_over_the_token_budget_the_next_call_gets_the_gateways_own_429(
    upstream: _Upstream,
) -> None:
    big = {"status": 200, "headers": _JSON, "body": _ANTHROPIC_JSON}  # 185 tokens in it
    upstream.reply(status=429, body=b'{"from":"the upstream"}')
    upstream.reply(**big)
    with _running(upstream, budget=185) as (gateway, session):
        assert session.token_budget == 185
        status, headers, body = _call(gateway, placeholder=session.placeholder)
        assert (status, body) == (429, b'{"from":"the upstream"}')
        assert "assay-gateway" not in headers
        assert session.provider_signal == "provider_limit"

        # At the budget exactly the session is not over it.
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.provider_signal is None
        upstream.reply(**big)
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens.total_tokens == 370

        # Over it, every later call is the gateway's own 429, and none reaches the upstream.
        for refused in (1, 2):
            status, headers, body = _call(gateway, placeholder=session.placeholder)
            assert status == 429
            assert headers["assay-gateway"] == "token-budget"
            error = json.loads(body)
            assert error["type"] == "error"
            assert error["assay_gateway"] == {"reason": "token_budget"}
            assert session.budget_refusals == refused
        assert len(upstream.requests) == 3
        # The gateway's own 429 is a thing of its own: neither the provider's limit nor
        # nothing. It says the trial spent its budget.
        assert session.provider_signal == "token_budget_exceeded"


def test_a_spent_budget_outranks_an_earlier_provider_limit_but_not_a_rejected_credential(
    upstream: _Upstream,
) -> None:
    # The provider's limit first, then a reply of 185 tokens that takes a session with a
    # budget of 100 over it.
    upstream.reply(status=429, body=b'{"type":"error"}')
    upstream.reply(**{"status": 200, "headers": _JSON, "body": _ANTHROPIC_JSON})
    with _running(upstream, budget=100) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 429
        assert session.provider_signal == "provider_limit"
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        # From here on the gateway's own refusal is the last thing said on the session.
        assert _call(gateway, placeholder=session.placeholder)[0] == 429
        assert session.provider_signal == "token_budget_exceeded"

    upstream.reply(status=401, body=b'{"type":"error"}')
    upstream.reply(**{"status": 200, "headers": _JSON, "body": _ANTHROPIC_JSON})
    with _running(upstream, budget=100) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 401
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert _call(gateway, placeholder=session.placeholder)[0] == 429
        assert session.provider_signal == "credential_rejected"


def test_responses_settling_together_are_all_counted() -> None:
    # Each request has a thread of its own, and the session's meter is one. What one
    # response spent is read while another is being added, so a meter that adds in the
    # open loses one of them: the trial under-counts, and its budget's 429 comes late.

    class _Arriving(TokenUsage):
        """A usage still coming in: its input count takes a moment to read."""

        @property
        def input_tokens(self) -> int:
            time.sleep(0.05)
            return 1

        @input_tokens.setter
        def input_tokens(self, value: int) -> None:
            pass

    meter = UsageMeter()
    together = threading.Barrier(4)

    def settle() -> None:
        together.wait()
        meter.record(_Arriving())

    settling = [threading.Thread(target=settle) for _ in range(4)]
    for thread in settling:
        thread.start()
    for thread in settling:
        thread.join()
    assert meter.tokens.input_tokens == 4


def test_a_json_reply_is_accounted_for_before_the_client_can_finish_reading_it(
    upstream: _Upstream,
) -> None:
    # A reply with a Content-Length is over for the client the moment its last byte
    # lands. Whatever the gateway learned from it must be on the session by then. The
    # body is large enough that a gateway still writing it has not finished when the
    # client has its first byte.
    padded = (
        b'{"usage":{"input_tokens":25,"output_tokens":150,"cache_creation_input_tokens":3,'
        b'"cache_read_input_tokens":7},"pad":"' + b"y" * 3_000_000 + b'"}'
    )
    upstream.reply(status=200, headers=_JSON, body=padded)
    with _running(upstream) as (gateway, session):
        conn = http.client.HTTPConnection(gateway.address[0], gateway.address[1], timeout=10)
        try:
            conn.request(
                "POST",
                "/v1/messages",
                body=b'{"model":"m1"}',
                headers={"Authorization": f"Bearer {session.placeholder}"},
            )
            resp = conn.getresponse()
            assert resp.read(1) == b"{"
            assert session.usage.tokens == TokenUsage(25, 150, 3, 7)
            assert resp.read() == padded[1:]
        finally:
            conn.close()


def test_the_placeholder_is_32_random_bytes_and_never_twice_the_same(
    upstream: _Upstream,
) -> None:
    seen = set()
    for _ in range(2):
        gateway = Gateway(_config(), connection_factory=upstream.connection)
        try:
            session = gateway.open_session(allowed_models=("m1",), environ={_ENV: _TOKEN})
            padded = session.placeholder + "=" * (-len(session.placeholder) % 4)
            assert len(urlsafe_b64decode(padded)) == 32
            seen.add(session.placeholder)
        finally:
            gateway.close()
    assert len(seen) == 2


def test_a_json_reply_too_large_to_account_for_still_arrives_whole(
    upstream: _Upstream,
) -> None:
    # Past the 4 MiB the gateway will hold to read usage from. The reply is marked
    # unknown, not zero, and nothing of it is held back or lost.
    padded = (
        b'{"usage":{"input_tokens":25,"output_tokens":150},"pad":"'
        + b"y" * (4 * 1024 * 1024 + 100_000)
        + b'"}'
    )
    upstream.reply(status=200, headers=_JSON, body=padded)
    with _running(upstream) as (gateway, session):
        status, _, body = _call(gateway, placeholder=session.placeholder)
        assert status == 200
        assert body == padded
        assert session.usage.unknown is True
        assert session.usage.tokens == TokenUsage()


def test_the_session_records_each_refusal_the_gateway_made_on_its_own(
    upstream: _Upstream,
) -> None:
    before = datetime.now(UTC)
    with _running(upstream) as (gateway, session):
        # Each way of being refused by the gateway itself, in the order they happened.
        assert _call(gateway, placeholder=None)[0] == 401
        assert _call(gateway, placeholder="not-the-placeholder")[0] == 401
        assert _call(gateway, placeholder=session.placeholder, target="/admin")[0] == 404
        refused = _call(gateway, placeholder=session.placeholder, body=b'{"model":"other-model"}')
        assert refused[0] == 403
        # None of these is the provider's doing, and none leaves a signal of the provider's:
        # a trial the gateway itself refuses is not one for a resume to run again.
        assert session.provider_signal is None
        # A refusal that came from the upstream is its signal, not an attempt to leave.
        upstream.reply(status=401, body=b'{"from":"the upstream"}')
        assert _call(gateway, placeholder=session.placeholder)[0] == 401
        assert session.provider_signal == "credential_rejected"
        after = datetime.now(UTC)
        denials = session.denials
    assert [(d.status, d.reason) for d in denials] == [
        (401, "bad_credential"),
        (401, "bad_credential"),
        (404, "path"),
        (403, "model_not_allowed"),
    ]
    assert all(before <= d.time <= after for d in denials)
    assert _TOKEN not in repr(denials)
    assert session.placeholder not in repr(denials)


def test_each_refusal_the_gateway_makes_itself_says_what_it_is(upstream: _Upstream) -> None:
    # The words of each, as a client reads them: a harness told why it was refused can stop
    # or wait, and a log read later can say which refusal it was.
    upstream.reply(**{"status": 200, "headers": _JSON, "body": _ANTHROPIC_JSON})  # 185 tokens
    with _running(upstream, budget=100) as (gateway, session):
        _, _, body = _call(gateway, placeholder=None)
        assert json.loads(body)["error"] == {
            "type": "authentication_error",
            "message": "invalid credential",
        }
        _, _, body = _call(gateway, placeholder=session.placeholder, target="/admin")
        assert json.loads(body)["error"] == {
            "type": "not_found_error",
            "message": "no such path on this gateway",
        }
        refused = _call(gateway, placeholder=session.placeholder, body=b'{"model":"other-model"}')
        assert refused[0] == 403
        assert json.loads(refused[2])["error"] == {
            "type": "permission_error",
            "message": "model not allowed on this trial",
        }
        # The one reply takes the session over its budget, and the next call is refused.
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        _, _, body = _call(gateway, placeholder=session.placeholder)
        error = json.loads(body)["error"]
        assert error["type"] == "rate_limit_error"
        assert error["message"] == (
            "this trial's token budget is spent: a token read from the provider's cache "
            "counts as a tenth of one"
        )
    assert len(upstream.requests) == 1


def test_a_gateway_with_no_session_open_refuses_every_request_as_a_bad_credential(
    upstream: _Upstream,
) -> None:
    # Before a session is opened, and after one is closed, there is no placeholder anything
    # could present; the gateway is not a proxy for whatever asks.
    gateway = Gateway(_config(), connection_factory=upstream.connection)
    try:
        status, _, body = _call(gateway, placeholder=None)
        _, _, with_header = _call(gateway, placeholder=None, headers={"Authorization": "Bearer x"})
    finally:
        gateway.close()

    assert status == 401
    for refused in (body, with_header):
        assert json.loads(refused)["error"]["type"] == "authentication_error"
    assert upstream.requests == []


def test_a_target_that_names_a_scheme_or_an_authority_and_not_both_is_no_path(
    upstream: _Upstream,
) -> None:
    # An absolute target is refused whether it is whole or not: what is not a path on this
    # gateway is not forwarded, whatever else it says.
    with _running(upstream) as (gateway, session):
        for target in ("http:/v1/messages", ":8123/v1/messages"):
            status, _, _ = _call(gateway, placeholder=session.placeholder, target=target)
            assert status == 404, target
    assert upstream.requests == []


def test_a_model_that_is_no_text_is_no_model_stated(upstream: _Upstream) -> None:
    # Only a model the arm allows goes on; a model that is not text is none to allow or
    # refuse, and the request goes on as one that said no model.
    with _running(upstream) as (gateway, session):
        for body in (b'{"model":123}', b'{"model":null}', b'{"model":["m1"]}', b'{"model":true}'):
            status, _, _ = _call(gateway, placeholder=session.placeholder, body=body)
            assert status == 200, body
    assert len(upstream.requests) == 4


def test_what_is_not_an_attempt_to_go_somewhere_is_not_a_denial(upstream: _Upstream) -> None:
    big = {"status": 200, "headers": _JSON, "body": _ANTHROPIC_JSON}  # 185 tokens in it
    upstream.reply(**big)
    upstream.reply(**big)
    with _running(upstream, budget=185, max_body_bytes=64) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder, body=b"x" * 65)[0] == 413
        # The gateway's own refusal is no word of the provider's, and leaves no signal of it.
        assert session.provider_signal is None
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        # Over the budget: the gateway's own 429.
        refused = _call(gateway, placeholder=session.placeholder)
        assert refused[0] == 429 and refused[1]["assay-gateway"] == "token-budget"
        assert session.budget_refusals == 1
        assert session.denials == ()


def test_a_session_keeps_its_first_refusals_one_by_one_and_counts_the_rest() -> None:
    # A session's state is read back through a call with a cap on its answer. With every
    # refusal said one by one, a trial refused a thousand times over could not be read.
    session = GatewaySession("the-placeholder", ("m1",), None, token=_TOKEN)
    for _ in range(1000):
        session.note_denial(401, "bad_credential")
    for _ in range(5):
        session.note_denial(404, "path")
    denials = session.denials
    assert 0 < len(denials) <= 256
    # The first ones, in order; and every one counted under what it was.
    assert [d.reason for d in denials] == ["bad_credential"] * len(denials)
    assert session.denials_counted == ((401, "bad_credential", 1000), (404, "path", 5))
