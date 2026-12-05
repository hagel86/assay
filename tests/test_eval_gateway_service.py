"""The config the gateway's container is given, and the one session it keeps (EV14b, option B).

The proxy in these tests is the real one. None of it reaches a model API: the upstream
connection is one that refuses, and every request made is one the gateway answers itself.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.gateway import Gateway, GatewayConfig, GatewayError, TokenUsage
from assay.eval.gateway_service import (
    CONFIG_ENV,
    GatewayService,
    Refused,
    config_from_environ,
    parse_config,
)
from assay.eval.types import CredentialSpec, UpstreamSpec

_HOST = "api.anthropic.com"
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
# Everything the container is told before it runs. A name of a variable holds the place
# of the token, which arrives later, on the call that opens the session.
_CONFIG: dict[str, Any] = {
    "proxy_port": 0,
    "control_port": 0,
    "upstream": {
        "credential": "sub",
        "base_url": f"https://{_HOST}",
        "paths": ["/v1/messages"],
        "extra_headers": [["anthropic-beta", "one"]],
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


def _service(**overrides: Any) -> GatewayService:
    return GatewayService(parse_config({**_CONFIG, **overrides}), gateway_factory=_gateway)


@contextmanager
def _opened(**overrides: Any) -> Iterator[tuple[GatewayService, dict[str, Any]]]:
    """A service with its session open, and what the open said. Closed on the way out."""
    service = _service(**overrides)
    try:
        yield service, service.open(_OPEN)
    finally:
        service.close()


def _proxy_request(base_url: str, *, path: str, placeholder: str | None, model: str = "m1") -> int:
    """One request to the proxy, as the agent's harness would send it."""
    headers = {"Content-Type": "application/json"}
    if placeholder is not None:
        headers["Authorization"] = f"Bearer {placeholder}"
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        conn.request("POST", path, body=json.dumps({"model": model}).encode(), headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _refuse_three(base_url: str, placeholder: str) -> None:
    """Three requests the gateway answers itself: wrong credential, wrong path, wrong model."""
    assert _proxy_request(base_url, path="/v1/messages", placeholder=None) == 401
    assert _proxy_request(base_url, path="/admin", placeholder=placeholder) == 404
    assert _proxy_request(base_url, path="/v1/messages", placeholder=placeholder, model="m2") == 403


def _address_of(base_url: str) -> tuple[str, int]:
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    return target.hostname, target.port


def _listening(address: tuple[str, int]) -> bool:
    try:
        with socket.create_connection(address, timeout=1):
            return True
    except OSError:
        return False


def test_the_config_comes_from_the_environment_and_refuses_any_key_it_does_not_know() -> None:
    config = config_from_environ({CONFIG_ENV: json.dumps(_CONFIG), "PATH": "/bin"})
    assert config.proxy_port == 0
    assert config.control_port == 0
    assert config.credential == CredentialSpec(
        name="sub",
        env_var="CLAUDE_CODE_OAUTH_TOKEN",
        hosts=(_HOST,),
        source_env=_TOKEN_ENV,
        shape="anthropic",
    )
    assert config.upstream == UpstreamSpec(
        credential="sub",
        base_url=f"https://{_HOST}",
        paths=("/v1/messages",),
        extra_headers=(("anthropic-beta", "one"),),
    )
    assert config.max_body_bytes == 1_048_576
    assert config.upstream_timeout_seconds == 600.0

    def refused(environ: dict[str, str], why: str) -> None:
        with pytest.raises(GatewayError, match=why):
            config_from_environ(environ)

    refused({}, CONFIG_ENV)
    refused({CONFIG_ENV: "not json"}, "JSON")
    refused({CONFIG_ENV: "[1, 2]"}, "object")
    # A key that would carry a value is refused: the token never rides in the environment.
    refused({CONFIG_ENV: json.dumps({**_CONFIG, "token": _TOKEN})}, "token")
    upstream = _CONFIG["upstream"]
    refused({CONFIG_ENV: json.dumps({**_CONFIG, "upstream": {**upstream, "x": 1}})}, "x")
    credential = _CONFIG["credential"]
    refused(
        {CONFIG_ENV: json.dumps({**_CONFIG, "credential": {**credential, "token": _TOKEN}})},
        "token",
    )
    # And so is one that is missing.
    without_upstream = {k: v for k, v in _CONFIG.items() if k != "upstream"}
    refused({CONFIG_ENV: json.dumps(without_upstream)}, "upstream")
    no_hosts = {k: v for k, v in credential.items() if k != "hosts"}
    refused({CONFIG_ENV: json.dumps({**_CONFIG, "credential": no_hosts})}, "hosts")
    for port in ("8080", -1, 65536, True):
        refused({CONFIG_ENV: json.dumps({**_CONFIG, "proxy_port": port})}, "proxy_port")
    for headers in ("none", [["one"]], [["a", 1]], [[1, "one"]]):
        refused(
            {
                CONFIG_ENV: json.dumps(
                    {**_CONFIG, "upstream": {**upstream, "extra_headers": headers}}
                )
            },
            "extra_headers",
        )


def test_before_a_session_there_is_none_and_one_opens_where_asked() -> None:
    service = _service()
    assert service.gateway is None
    assert service.state() == {"open": False}
    opened = service.open(_OPEN)
    try:
        gateway = service.gateway
        assert gateway is not None
        assert set(opened) == {"base_url", "placeholder"}
        base_url, placeholder = opened["base_url"], opened["placeholder"]
        assert base_url == f"http://127.0.0.1:{gateway.address[1]}" == gateway.base_url
        # The placeholder is another value altogether, and the token is in no reply.
        assert len(placeholder) >= 32 and placeholder != _TOKEN
        assert _TOKEN not in json.dumps(opened)

        session = gateway.session
        assert session is not None
        assert session.allowed_models == ("m1",)
        assert session.token_budget == 1_500_000
        assert session.token == _TOKEN
        # What the upstream would be given: the real token, and the static headers of the
        # config. The connection itself is never made here.
        headers = gateway.forward_headers([("Authorization", f"Bearer {placeholder}")], b"")
        assert headers["Authorization"] == f"Bearer {_TOKEN}"
        assert headers["Host"] == _HOST
        assert headers["anthropic-beta"] == "one"
        _refuse_three(base_url, placeholder)
    finally:
        service.close()


def test_the_state_is_what_the_session_knows_and_nothing_more() -> None:
    with _opened() as (service, opened):
        _refuse_three(opened["base_url"], opened["placeholder"])
        gateway = service.gateway
        assert gateway is not None
        session = gateway.session
        assert session is not None

        state = service.state()
        assert set(state) == {"open", "provider_signal", "usage", "denials", "denials_counted"}
        assert state["open"] is True
        assert state["provider_signal"] is None
        assert state["usage"] == {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "unknown": False,
        }
        assert set(state["denials"][0]) == {"time", "status", "reason"}
        assert [(d["status"], d["reason"]) for d in state["denials"]] == [
            (401, "bad_credential"),
            (404, "path"),
            (403, "model_not_allowed"),
        ]
        for denial in state["denials"]:
            moment = datetime.fromisoformat(denial["time"])
            assert moment.utcoffset() == timedelta(0)
        # Each refusal counted under what it was, the ones said one by one included.
        assert state["denials_counted"] == [
            {"status": 401, "reason": "bad_credential", "count": 1},
            {"status": 404, "reason": "path", "count": 1},
            {"status": 403, "reason": "model_not_allowed", "count": 1},
        ]
        # Neither the token nor the placeholder is part of what the state says.
        assert _TOKEN not in json.dumps(state)
        assert opened["placeholder"] not in json.dumps(state)

        session.usage.record(TokenUsage(25, 150, 3, 7))
        session.note_upstream(429)
        state = service.state()
        assert state["usage"] == {
            "input_tokens": 25,
            "output_tokens": 150,
            "cache_creation_tokens": 3,
            "cache_read_tokens": 7,
            "unknown": False,
        }
        assert state["provider_signal"] == "provider_limit"
        session.note_upstream(401)
        session.usage.record(None)
        state = service.state()
        assert state["provider_signal"] == "credential_rejected"
        assert state["usage"]["unknown"] is True


def test_one_gateway_one_session() -> None:
    with _opened() as (service, first):
        with pytest.raises(Refused) as caught:
            service.open(_OPEN)
        assert caught.value.status == 409
        # The first session is the one still open: its placeholder is still what counts.
        asked = _proxy_request(first["base_url"], path="/admin", placeholder=first["placeholder"])
        assert asked == 404


def test_an_open_that_cannot_be_made_refuses_and_leaves_nothing_half_open() -> None:
    def plain(**changes: Any) -> dict[str, Any]:
        return {**_OPEN, **changes}

    # The gateway's own refusals come back as its messages, which name a variable, never a value.
    for overrides, body, why in [
        # The proxy is asked to listen on every address, which it never does.
        ({}, plain(host="0.0.0.0"), "refusing to bind to '0.0.0.0'"),
        ({}, plain(token=""), f"environment variable {_TOKEN_ENV} is not set"),
        ({}, plain(token="   "), f"environment variable {_TOKEN_ENV} is not set"),
        # A credential with no variable named for its token has none to read.
        (
            {"credential": {**_CONFIG["credential"], "source_env": None}},
            plain(),
            "has no source_env",
        ),
    ]:
        service = _service(**overrides)
        with pytest.raises(GatewayError, match=why) as caught:
            service.open(body)
        assert _TOKEN not in str(caught.value)
        assert service.gateway is None
        assert service.state() == {"open": False}

    # A malformed call is refused before the gateway hears of it.
    for call, why in [
        (plain(extra="x"), "extra"),
        (plain(host=""), "host"),
        (plain(allowed_models="m1"), "allowed_models"),
        (plain(allowed_models=[1]), "allowed_models"),
        (plain(token_budget=True), "token_budget"),
        (plain(token_budget=-1), "token_budget"),
        (plain(token=1), "token"),
        # The token is read from the variable the config named, not one the call names.
        (plain(source_env="ANOTHER_VARIABLE"), "source_env"),
        ([_OPEN], "object"),
        ("open", "object"),
    ]:
        service = _service()
        with pytest.raises(Refused) as refused:
            service.open(call)
        assert refused.value.status == 400
        assert why in refused.value.message, (call, refused.value.message)
        assert service.gateway is None
        assert service.state() == {"open": False}
        # Nothing stuck: the service still opens a good session after a bad call.
        service.open(_OPEN)
        service.close()


def test_close_ends_the_session_so_that_its_placeholder_is_worth_nothing() -> None:
    with _opened() as (service, first):
        address = _address_of(first["base_url"])
        assert _listening(address)
        service.close()
        assert not _listening(address)
        assert service.state() == {"open": False}
        # After a close the service opens again, and never with the old placeholder.
        second = service.open(_OPEN)
        assert second["placeholder"] != first["placeholder"]
    assert not _listening(_address_of(second["base_url"]))


def test_the_token_reaches_no_log_line_and_no_state_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _opened() as (service, opened), caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        _refuse_three(opened["base_url"], opened["placeholder"])
        state = service.state()
    lines = [record.getMessage() for record in caplog.records]
    assert any(" request " in line and "status=401" in line for line in lines), lines
    assert _TOKEN not in caplog.text
    assert opened["placeholder"] not in caplog.text
    assert _TOKEN not in json.dumps(state)
    assert opened["placeholder"] not in json.dumps(state)
