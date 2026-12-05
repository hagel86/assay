"""The gateway container's config and call, and the session as the harness reads it (EV14b)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from assay.eval.gateway import GatewayDenial, TokenUsage
from assay.eval.gateway_service import CONFIG_ENV, ServeConfig, parse_config
from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.gateway_container import (
    CONTAINER_COMMAND,
    CONTROL_PORT,
    PROXY_PORT,
    ContainerSession,
    config_json,
    create_argv,
)
from assay.eval.types import CredentialSpec, UpstreamSpec

_HOST = "api.anthropic.com"
_IMAGE = "python@sha256:" + "5b5f" * 16
_CREDENTIAL = CredentialSpec(
    name="sub",
    env_var="CLAUDE_CODE_OAUTH_TOKEN",
    hosts=(_HOST,),
    source_env="ASSAY_TEST_MODEL_TOKEN",
    shape="anthropic",
    placeholder_prefix="pfx-",
)
_UPSTREAM = UpstreamSpec(
    credential="sub",
    base_url=f"https://{_HOST}",
    paths=("/v1/messages", "/v1/messages/count_tokens"),
    extra_headers=(("anthropic-beta", "one"), ("x-empty", "")),
)


def test_the_config_the_container_is_told_is_what_it_reads_back() -> None:
    told = config_json(_CREDENTIAL, _UPSTREAM, proxy_port=8080, control_port=8090)
    assert parse_config(json.loads(told)) == ServeConfig(
        proxy_port=8080, control_port=8090, upstream=_UPSTREAM, credential=_CREDENTIAL
    )
    # A credential with no variable named for its token is told so, as null, and read the same.
    bare = CredentialSpec(name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(_HOST,))
    assert parse_config(json.loads(config_json(bare, _UPSTREAM))) == ServeConfig(
        proxy_port=PROXY_PORT, control_port=CONTROL_PORT, upstream=_UPSTREAM, credential=bare
    )


def test_the_call_that_makes_the_container() -> None:
    argv = create_argv("assay-eval-gw-1", _IMAGE, "assay-eval-net-1", "{}")
    assert argv[:8] == [
        "docker",
        "create",
        "--name",
        "assay-eval-gw-1",
        "--pull",
        "never",
        "--network",
        "assay-eval-net-1",
    ]
    assert argv[8 : argv.index("--env")] == [
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "65534:65534",
        "--pids-limit",
        "64",
        "--workdir",
        "/",
    ]
    # Site-packages are left out in the container too: the payload and the standard library.
    assert argv[-9:] == [_IMAGE, "python", *CONTAINER_COMMAND]
    assert CONTAINER_COMMAND == ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")
    env = dict(argv[i + 1].partition("=")[::2] for i in range(len(argv) - 1) if argv[i] == "--env")
    assert env == {"PYTHONPATH": "/assay-lib", CONFIG_ENV: "{}"}
    # No volume, no published port, no added host, nothing of the host's: the container has
    # what it is given here, and that is all.
    for flag in ("--volume", "-v", "--publish", "-p", "--add-host", "--privileged", "--cap-add"):
        assert flag not in argv, flag


class _Endpoint:
    """What a control endpoint says of a session, as the harness's call brings it back."""

    def __init__(self, reply: object) -> None:
        self.reply = reply
        self.asked: list[tuple[str, object | None]] = []

    def __call__(self, method: str, body: object | None) -> tuple[int, Any]:
        self.asked.append((method, body))
        if isinstance(self.reply, Exception):
            raise self.reply
        return (200, self.reply)


_STATE: dict[str, Any] = {
    "open": True,
    "provider_signal": "provider_limit",
    "usage": {
        "input_tokens": 25,
        "output_tokens": 150,
        "cache_creation_tokens": 3,
        "cache_read_tokens": 7,
        "unknown": False,
    },
    "denials": [
        {"time": "2026-12-04T12:00:00.123456+00:00", "status": 401, "reason": "bad_credential"}
    ],
    "denials_counted": [{"status": 401, "reason": "bad_credential", "count": 1}],
}


def test_the_session_is_what_the_control_endpoint_says_of_it() -> None:
    endpoint = _Endpoint(_STATE)
    session = ContainerSession(
        placeholder="the-placeholder", address=("172.18.0.3", 8080), call=endpoint
    )
    assert session.provider_signal is None
    assert session.usage.tokens == TokenUsage()
    assert not session.denials
    assert session.refresh() is True
    assert endpoint.asked == [("GET", None)]
    assert session.provider_signal == "provider_limit"
    assert session.usage.tokens == TokenUsage(25, 150, 3, 7)
    assert session.usage.unknown is False
    assert session.denials == (
        GatewayDenial(datetime(2026, 12, 4, 12, 0, 0, 123456, tzinfo=UTC), 401, "bad_credential"),
    )
    # Read again, it is what is said now; the usage that was measured is kept when some is not.
    endpoint.reply = {
        **_STATE,
        "provider_signal": "credential_rejected",
        "usage": {**_STATE["usage"], "unknown": True},
    }
    assert session.refresh() is True
    assert session.provider_signal == "credential_rejected"
    assert session.usage.unknown is True
    assert session.usage.tokens == TokenUsage(25, 150, 3, 7)
    assert session.placeholder == "the-placeholder"
    assert session.address == ("172.18.0.3", 8080)


def test_a_state_that_cannot_be_read_leaves_what_was_last_read_standing() -> None:
    endpoint = _Endpoint(_STATE)
    session = ContainerSession(
        placeholder="the-placeholder", address=("172.18.0.3", 8080), call=endpoint
    )
    assert session.refresh() is True
    last = (session.provider_signal, session.usage, session.denials)
    # The endpoint cannot be reached, says no session is open, or says nothing well-formed.
    for reply in (
        SandboxError("cannot reach the gateway container"),
        {"open": False},
        {**_STATE, "usage": "none"},
        {**_STATE, "provider_signal": 4},
        {**_STATE, "denials": [{"status": 401}]},
    ):
        endpoint.reply = reply
        assert session.refresh() is False, reply
        assert (session.provider_signal, session.usage, session.denials) == last
    endpoint.reply = _STATE
    assert session.refresh() is True
