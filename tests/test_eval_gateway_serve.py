"""The gateway's control endpoint, and what its container runs (EV14b, option B).

The endpoint is the container's own loopback, which the harness reaches through
``docker exec``. These tests talk to it as the harness does, over HTTP. The proxy behind it
is the real one, with an upstream connection that refuses: nothing reaches a model API.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.gateway import Gateway, GatewayConfig, GatewaySession
from assay.eval.gateway_serve import CONTROL_HOST, control_server, serve
from assay.eval.gateway_service import CONFIG_ENV, GatewayService, parse_config

_HOST = "api.anthropic.com"
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
_CONFIG: dict[str, Any] = {
    "proxy_port": 0,
    "control_port": 0,
    "upstream": {
        "credential": "sub",
        "base_url": f"https://{_HOST}",
        "paths": ["/v1/messages"],
        "extra_headers": [],
    },
    "credential": {
        "name": "sub",
        "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
        "hosts": [_HOST],
        "source_env": _TOKEN_ENV,
        "shape": "anthropic",
        "placeholder_prefix": "",
    },
}
_OPEN: dict[str, Any] = {
    "host": "127.0.0.1",
    "allowed_models": ["m1"],
    "token_budget": 1_500_000,
    "token": _TOKEN,
}


def _no_upstream(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    raise AssertionError(f"the gateway tried to reach {host}:{port}")


def _gateway(config: GatewayConfig) -> Gateway:
    return Gateway(config, connection_factory=_no_upstream)


def _control(
    port: int,
    method: str,
    path: str = "/session",
    body: object = None,
    *,
    raw: bytes | None = None,
) -> tuple[int, Any]:
    """One call to the control endpoint, read back as ``(status, JSON or None)``."""
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    conn = http.client.HTTPConnection(CONTROL_HOST, port, timeout=10)
    try:
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        reply = response.read()
        return response.status, json.loads(reply) if reply else None
    finally:
        conn.close()


def _port(server: ThreadingHTTPServer) -> int:
    """The control endpoint's port. It is the loopback's, and only the loopback's.

    The address is written out, not read from the module: read from there, this would
    follow the constant wherever it went.
    """
    assert server.server_address[0] == "127.0.0.1"
    return int(server.server_address[1])


def _an_address_off_the_loopback() -> str | None:
    """An address of this host that is not the loopback's; None if it has none to say."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            # A UDP connect sends nothing: it only picks the route, and so the address.
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    return None if address.startswith("127.") else address


@contextmanager
def _serving(
    gateway_factory: Callable[[GatewayConfig], Gateway] = _gateway, **overrides: Any
) -> Iterator[tuple[GatewayService, ThreadingHTTPServer]]:
    """The control endpoint up and running: the config of this module, changed as asked."""
    service = GatewayService(
        parse_config({**_CONFIG, **overrides}), gateway_factory=gateway_factory
    )
    server = control_server(service)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield service, server
    finally:
        server.shutdown()
        server.server_close()
        service.close()
        thread.join(timeout=5)


def _proxy_request(base_url: str, *, path: str, placeholder: str | None) -> int:
    """One request to the proxy, as the agent's harness would send it."""
    headers = {"Content-Type": "application/json"}
    if placeholder is not None:
        headers["Authorization"] = f"Bearer {placeholder}"
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        conn.request("POST", path, body=b'{"model":"m1"}', headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((CONTROL_HOST, 0))
        return int(probe.getsockname()[1])


def test_before_a_session_the_endpoint_says_there_is_none_and_sits_on_the_loopback_only() -> None:
    with _serving() as (_, server):
        port = _port(server)
        assert server.server_address == (CONTROL_HOST, port)
        assert _control(port, "GET") == (200, {"open": False})


def test_an_open_is_passed_on_and_the_session_s_state_comes_back() -> None:
    with _serving() as (service, server):
        port = _port(server)
        status, opened = _control(port, "POST", body=_OPEN)
        assert status == 200
        assert service.gateway is not None
        assert set(opened) == {"base_url", "placeholder"}
        assert _proxy_request(opened["base_url"], path="/v1/messages", placeholder=None) == 401
        status, state = _control(port, "GET")
        assert status == 200 and state["open"] is True
        assert [(d["status"], d["reason"]) for d in state["denials"]] == [(401, "bad_credential")]
        assert _TOKEN not in json.dumps(state)
        assert opened["placeholder"] not in json.dumps(state)


def test_what_the_service_refuses_comes_back_with_its_status() -> None:
    with _serving() as (_, server):
        port = _port(server)
        _, first = _control(port, "POST", body=_OPEN)
        status, reply = _control(port, "POST", body=_OPEN)
        assert status == 409 and "already open" in reply["error"]
        # The first session is the one still open: its placeholder is still what counts.
        asked = _proxy_request(first["base_url"], path="/admin", placeholder=first["placeholder"])
        assert asked == 404

    cases: list[tuple[dict[str, Any], dict[str, Any], int, str]] = [
        # The gateway's own refusals: its message, which names a variable and never a value.
        ({}, {**_OPEN, "host": "0.0.0.0"}, 500, "refusing to bind to '0.0.0.0'"),
        ({}, {**_OPEN, "token": ""}, 500, f"environment variable {_TOKEN_ENV} is not set"),
        # A malformed call.
        ({}, {**_OPEN, "token_budget": True}, 400, "token_budget"),
        ({}, {**_OPEN, "source_env": "ANOTHER_VARIABLE"}, 400, "source_env"),
    ]
    for overrides, body, status, why in cases:
        with _serving(**overrides) as (service, server):
            port = _port(server)
            got, reply = _control(port, "POST", body=body)
            assert got == status and set(reply) == {"error"}, (body, reply)
            assert why in reply["error"], (body, reply)
            assert _TOKEN not in json.dumps(reply), body
            assert service.gateway is None
            assert _control(port, "GET") == (200, {"open": False})


def test_a_body_that_is_no_call_at_all_is_refused() -> None:
    for raw, why in (
        (b"not json", "not JSON"),
        (b"[1, 2]", "object"),
        (b'"open"', "object"),
        (b"", "no body"),
    ):
        with _serving() as (service, server):
            port = _port(server)
            status, reply = _control(port, "POST", raw=raw)
            assert status == 400 and why in reply["error"], (raw, reply)
            assert service.gateway is None


def test_the_endpoint_serves_two_routes_and_nothing_else() -> None:
    with _serving() as (service, server):
        port = _port(server)
        for method, path in (
            ("GET", "/"),
            ("GET", "/session/"),
            ("POST", "/other"),
            ("PUT", "/session"),
            ("DELETE", "/session"),
            ("PATCH", "/session"),
        ):
            status, reply = _control(port, method, path, body=_OPEN if method != "GET" else None)
            assert status == (405 if method in ("PUT", "DELETE", "PATCH") else 404), (method, path)
            assert set(reply) == {"error"}, (method, path)
        # A body over the cap is refused, and opens nothing.
        huge = json.dumps({**_OPEN, "allowed_models": ["m" * 100] * 1000}).encode()
        assert len(huge) > 64 * 1024
        status, reply = _control(port, "POST", raw=huge)
        assert status == 413 and set(reply) == {"error"}
        assert service.gateway is None


def test_a_failure_that_is_no_refusal_names_its_kind_and_never_a_value() -> None:
    class Leaky(Gateway):
        """A gateway whose open fails in a way that repeats what it was handed."""

        def open_session(
            self,
            *,
            allowed_models: Sequence[str],
            token_budget: int | None = None,
            environ: Mapping[str, str] | None = None,
        ) -> GatewaySession:
            assert environ is not None
            raise RuntimeError(f"a failure that repeats what it was holding: {environ[_TOKEN_ENV]}")

    def leaky(config: GatewayConfig) -> Gateway:
        return Leaky(config, connection_factory=_no_upstream)

    with _serving(gateway_factory=leaky) as (service, server):
        port = _port(server)
        status, reply = _control(port, "POST", body=_OPEN)
        assert status == 500
        assert reply["error"].startswith(
            "RuntimeError: a failure that repeats what it was holding:"
        )
        assert _TOKEN not in json.dumps(reply)
        assert service.gateway is None
        assert _control(port, "GET") == (200, {"open": False})


def test_serve_runs_the_control_endpoint_until_it_is_shut_down() -> None:
    running = serve(parse_config(_CONFIG))
    address = (CONTROL_HOST, _port(running))
    try:
        assert _control(address[1], "GET") == (200, {"open": False})
    finally:
        running.shutdown()
        running.server_close()
    with pytest.raises(OSError):
        _control(address[1], "GET")


def test_main_is_what_the_container_runs() -> None:
    port = _free_port()
    env = {
        CONFIG_ENV: json.dumps({**_CONFIG, "control_port": port}),
        "PATH": os.environ.get("PATH", ""),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "assay.eval.gateway_serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                _, opened = _control(port, "POST", body=_OPEN)
                break
            except OSError:
                if time.monotonic() > deadline:
                    pytest.fail("the control endpoint never answered")
                time.sleep(0.05)
        assert _proxy_request(opened["base_url"], path="/v1/messages", placeholder=None) == 401
    finally:
        process.terminate()
        out, err = process.communicate(timeout=10)
    said = out + err
    assert f"gateway control endpoint listening on {CONTROL_HOST}:{port}" in said
    assert _TOKEN not in said
    assert opened["placeholder"] not in said


def test_the_endpoint_the_container_runs_takes_calls_on_the_loopback_only() -> None:
    # It takes the real token and asks for nothing else, so it must be the container's
    # own: on the container's address it would be the trial's to call.
    port = _free_port()
    env = {
        CONFIG_ENV: json.dumps({**_CONFIG, "control_port": port}),
        "PATH": os.environ.get("PATH", ""),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "assay.eval.gateway_serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                assert _control(port, "GET") == (200, {"open": False})
                break
            except OSError:
                if time.monotonic() > deadline:
                    pytest.fail("the control endpoint never answered")
                time.sleep(0.05)
        off_the_loopback = _an_address_off_the_loopback()
        if off_the_loopback is not None:
            with pytest.raises(OSError):
                socket.create_connection((off_the_loopback, port), timeout=5).close()
    finally:
        process.terminate()
        out, err = process.communicate(timeout=10)
    assert f"gateway control endpoint listening on 127.0.0.1:{port}" in out + err


def test_main_refuses_to_start_on_a_config_it_cannot_read() -> None:
    for raw, why in (("{not json", "JSON"), ("", CONFIG_ENV)):
        done = subprocess.run(
            [sys.executable, "-m", "assay.eval.gateway_serve"],
            env={CONFIG_ENV: raw, "PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 2, done
        assert "the gateway cannot start" in done.stderr and why in done.stderr
