"""The trial's gateway as a container: made, started, steered and taken away (EV14b, option B).

Every docker call goes to ``FakeGatewayDocker``, whose gateway containers are the real entry
point. So what runs here is all that will run on a real daemon, except Docker itself.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.gateway_container import ContainerGateway
from assay.eval.types import CredentialSpec, UpstreamSpec
from assay.testing.fake_gateway_docker import FakeGatewayDocker

_HOST = "api.anthropic.com"
_IMAGE = "python@sha256:" + "5b5f" * 16
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
_TRIAL = "assay-eval-net-test"
_CREDENTIAL = CredentialSpec(
    name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(_HOST,), source_env=_TOKEN_ENV
)
_UPSTREAM = UpstreamSpec(credential="sub", base_url=f"https://{_HOST}", paths=("/v1/messages",))
# The environment of every docker CLI call: the allowlisted kind, with no token in it.
_CHILD_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _gateway(docker: FakeGatewayDocker, **given: Any) -> ContainerGateway:
    ports = {"proxy_port": _free_port(), "control_port": _free_port()}
    return ContainerGateway(
        image=_IMAGE,
        credential=_CREDENTIAL,
        upstream=_UPSTREAM,
        network=_TRIAL,
        process=docker,
        stream=docker.stream,
        environ={_TOKEN_ENV: _TOKEN},
        child_env=_CHILD_ENV,
        **{**ports, **given},
    )


def _proxy_status(base_url: str, placeholder: str | None, model: str = "m1") -> int:
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        headers = {"Content-Type": "application/json"}
        if placeholder is not None:
            headers["Authorization"] = f"Bearer {placeholder}"
        conn.request(
            "POST", "/v1/messages", body=json.dumps({"model": model}).encode(), headers=headers
        )
        return conn.getresponse().status
    finally:
        conn.close()


def _kinds(docker: FakeGatewayDocker) -> list[str]:
    """What each call so far was, in order: ``network create``, ``cp``, ``exec``, ..."""
    return [f"{call[1]} {call[2]}" if call[1] == "network" else call[1] for call in docker.calls]


def _env_flags(argv: list[str]) -> dict[str, str]:
    return {
        argv[i + 1].partition("=")[0]: argv[i + 1].partition("=")[2]
        for i in range(len(argv) - 1)
        if argv[i] in ("--env", "-e")
    }


def _taken_away(docker: FakeGatewayDocker, gateway: ContainerGateway) -> None:
    """No container of the gateway's, no network of the gateway's; the trial's network stays."""
    assert not docker.alive(gateway.name)
    assert gateway.outbound not in docker.networks
    assert _TRIAL in docker.networks
    with pytest.raises(SandboxError, match="not started"):
        _ = gateway.address


def test_start_makes_the_container_on_the_trial_s_network_with_a_way_out_and_waits_for_it() -> None:
    docker = FakeGatewayDocker()
    docker(["docker", "network", "create", "--internal", _TRIAL], _CHILD_ENV, 10.0)
    gateway = _gateway(docker)
    try:
        gateway.start()
        assert gateway.name.startswith("assay-eval-gw-")
        assert gateway.outbound.startswith("assay-eval-out-")
        assert _kinds(docker)[:5] == ["network create", "create", "cp", "network connect", "start"]
        # Then it is asked, as often as it takes, whether it is up; then where it is.
        assert set(_kinds(docker)[5:-2]) == {"exec"}
        assert _kinds(docker)[-2:] == ["inspect", "inspect"]

        (create,) = docker.starting("docker", "create")
        assert create[create.index("--pull") + 1] == "never"
        assert create[create.index("--network") + 1] == _TRIAL
        config = json.loads(_env_flags(create)["ASSAY_GATEWAY_CONFIG"])
        assert config["proxy_port"] == gateway.proxy_port
        assert config["control_port"] == gateway.control_port
        assert config["upstream"]["base_url"] == f"https://{_HOST}"
        assert config["credential"]["source_env"] == _TOKEN_ENV

        # What it runs on is copied in, and the directory it was copied from is gone after.
        (copy,) = docker.starting("docker", "cp")
        assert copy[3] == f"{gateway.name}:/"
        assert not Path(copy[2]).exists()

        assert docker.containers[gateway.name].networks == [_TRIAL, gateway.outbound]
        assert docker.alive(gateway.name)
        assert gateway.address == ("127.0.0.1", gateway.proxy_port)
        assert gateway.base_url == f"http://127.0.0.1:{gateway.proxy_port}"
        # Every docker CLI call ran under the allowlisted environment, which holds no token.
        assert docker.call_envs and all(env == _CHILD_ENV for env in docker.call_envs)
        assert _TOKEN not in json.dumps(docker.calls)
    finally:
        docker.shutdown()


def test_a_session_opens_with_the_token_on_the_call_s_stdin_and_the_proxy_serves_the_trial() -> (
    None
):
    docker = FakeGatewayDocker()
    gateway = _gateway(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",), token_budget=1_500_000)
        posted = [
            (call, stdin)
            for call, stdin in zip(docker.calls, docker.stdins, strict=True)
            if call[1] == "exec" and call[11] == "POST"
        ]
        ((call, body),) = posted
        assert call[10] == str(gateway.control_port) and call[12] == "/session"
        assert call[4:9] == ["python", "-P", "-s", "-B", "-c"]
        assert json.loads(body or "null") == {
            "host": "127.0.0.1",
            "allowed_models": ["m1"],
            "token_budget": 1_500_000,
            "token": _TOKEN,
        }
        assert gateway.session is session
        assert len(session.placeholder) >= 32 and session.placeholder != _TOKEN
        base = gateway.base_url
        assert _proxy_status(base, None) == 401
        assert _proxy_status(base, session.placeholder, model="m2") == 403
        assert session.refresh() is True
        assert [(d.status, d.reason) for d in session.denials] == [
            (401, "bad_credential"),
            (403, "model_not_allowed"),
        ]
        with pytest.raises(SandboxError, match="already serves a session"):
            gateway.open_session(allowed_models=("m1",))
    finally:
        gateway.close()
        docker.shutdown()


def test_a_missing_token_is_refused_by_the_gateway_naming_the_variable_and_no_value() -> None:
    docker = FakeGatewayDocker()
    gateway = _gateway(docker, environ={})
    try:
        gateway.start()
        with pytest.raises(SandboxError) as caught:
            gateway.open_session(allowed_models=("m1",))
        assert _TOKEN_ENV in str(caught.value)
        assert "sk-ant" not in str(caught.value)
        assert gateway.session is None
    finally:
        gateway.close()
    _taken_away(docker, gateway)


def test_close_takes_the_container_and_its_network_away_after_relaying_the_request_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker = FakeGatewayDocker()
    gateway = _gateway(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",))
        with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
            assert _proxy_status(gateway.base_url, None) == 401
            gateway.close()
    finally:
        docker.shutdown()
    _taken_away(docker, gateway)
    assert gateway.session is None
    assert docker.starting("docker", "rm") == [["docker", "rm", "-f", gateway.name]]
    assert docker.starting("docker", "network", "rm") == [
        ["docker", "network", "rm", gateway.outbound]
    ]
    # The proxy's request log was written only in the container. It is in the harness's log now.
    lines = [record.getMessage() for record in caplog.records]
    assert [line for line in lines if " request " in line and "status=401" in line], lines
    assert _TOKEN not in caplog.text
    assert session.placeholder not in caplog.text
    # Closing again takes nothing, since there is nothing left.
    gateway.close()
    assert len(docker.starting("docker", "rm")) == 1


def test_an_image_that_is_not_pinned_is_refused_before_anything_is_made() -> None:
    docker = FakeGatewayDocker()
    gateway = _gateway(docker, image="python:3.12-slim")
    try:
        with pytest.raises(SandboxError, match="pinned"):
            gateway.start()
        assert docker.calls == []
        with pytest.raises(SandboxError, match="not started"):
            gateway.open_session(allowed_models=("m1",))
    finally:
        docker.shutdown()


@pytest.mark.parametrize(
    "made, why",
    [
        ({"fail": ("create",)}, "cannot create the gateway container: docker create failed"),
        (
            {"fail": ("cp",)},
            "cannot copy what the gateway runs on into its container: docker cp failed",
        ),
        ({"fail": ("connect",)}, "cannot attach the gateway: docker network connect failed"),
        ({"fail": ("start",)}, "cannot start the gateway container: docker start failed"),
        ({"address": "not-an-address"}, "did not say what address the gateway container has"),
        ({"die_with": "ImportError: no yaml here"}, "the gateway container is exited 1:"),
        ({"die_with": "ImportError: no yaml here"}, "ImportError: no yaml here"),
    ],
)
def test_a_start_that_fails_part_way_takes_away_what_was_made(
    made: dict[str, Any], why: str
) -> None:
    docker = FakeGatewayDocker(**made)
    gateway = _gateway(docker)
    try:
        with pytest.raises(SandboxError, match=why) as caught:
            gateway.start()
        assert _TOKEN not in str(caught.value)
        # Whatever was made is taken away, and no more than that.
        removed = [["docker", "rm", "-f", gateway.name]] if made.get("fail") != ("create",) else []
        assert docker.starting("docker", "rm") == removed
        assert docker.starting("docker", "network", "rm") == [
            ["docker", "network", "rm", gateway.outbound]
        ]
        assert _TRIAL in docker.networks
        with pytest.raises(SandboxError, match="not started"):
            _ = gateway.address
    finally:
        docker.shutdown()


def test_a_gateway_that_never_answers_is_given_up_when_its_time_is_up() -> None:
    docker = FakeGatewayDocker(live=False, deaf=True)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    gateway = _gateway(docker, clock=lambda: now[0], sleep=sleep, ready_seconds=0.5)
    try:
        with pytest.raises(SandboxError, match="did not answer its control endpoint within 0.5 s"):
            gateway.start()
        asks = docker.starting("docker", "exec")
        # Asked at 0, 0.1, 0.2, 0.3, 0.4 and 0.5 seconds: at the last the time is up.
        assert len(asks) == 6
        assert {call[10] for call in asks} == {str(gateway.control_port)}
        assert {call[11] for call in asks} == {"GET"}
        assert {call[12] for call in asks} == {"/session"}
        assert set(docker.stdins) == {None}
        assert docker.starting("docker", "rm") == [["docker", "rm", "-f", gateway.name]]
        assert docker.starting("docker", "network", "rm") == [
            ["docker", "network", "rm", gateway.outbound]
        ]
    finally:
        docker.shutdown()
