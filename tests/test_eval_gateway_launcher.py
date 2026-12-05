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
from assay.eval.sandbox.gateway_container import ContainerGateway, said_in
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
    """A gateway for a trial whose internal network the backend has made already."""
    docker(["docker", "network", "create", "--internal", _TRIAL], _CHILD_ENV, 10.0)
    base: dict[str, Any] = {
        "image": _IMAGE,
        "credential": _CREDENTIAL,
        "upstream": _UPSTREAM,
        "network": _TRIAL,
        "proxy_port": _free_port(),
        "control_port": _free_port(),
        "process": docker,
        "stream": docker.stream,
        "environ": {_TOKEN_ENV: _TOKEN},
    }
    return ContainerGateway(**{**base, **given})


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
    gateway = _gateway(docker)
    try:
        gateway.start()
        assert gateway.name.startswith("assay-eval-gw-")
        assert gateway.outbound.startswith("assay-eval-out-")
        # The trial's network is the backend's; then come the gateway's own steps, in order.
        assert _kinds(docker)[:6] == [
            "network create",
            "network create",
            "create",
            "cp",
            "network connect",
            "start",
        ]
        # Then it is asked whether it is up, as often as it takes, and where it is last.
        after_start = _kinds(docker)[6:]
        assert set(after_start) == {"exec", "inspect"}
        assert after_start[0] == "exec" and after_start[-1] == "inspect"

        (create,) = docker.starting("docker", "create")
        config = json.loads(_env_flags(create)["ASSAY_GATEWAY_CONFIG"])
        assert config["proxy_port"] == gateway.proxy_port
        assert config["control_port"] == gateway.control_port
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
        assert set().union(*docker.call_envs) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}
        assert _TOKEN not in json.dumps(docker.calls) + json.dumps(docker.call_envs)
    finally:
        docker.shutdown()


def test_a_session_opens_with_the_token_on_the_call_s_stdin_and_the_proxy_serves_the_trial() -> (
    None
):
    docker = FakeGatewayDocker()
    # Asked for any port, it has to say which one it got.
    gateway = _gateway(docker, proxy_port=0)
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
        assert json.loads(body or "null") == {
            "host": "127.0.0.1",
            "allowed_models": ["m1"],
            "token_budget": 1_500_000,
            "token": _TOKEN,
        }
        assert gateway.session is session
        assert len(session.placeholder) >= 32 and session.placeholder != _TOKEN
        assert gateway.address[0] == "127.0.0.1" and gateway.address[1] != 0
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
        # Whatever close does, the double's processes and scratch go too.
        try:
            gateway.close()
        finally:
            docker.shutdown()


def test_close_takes_the_container_and_its_network_away_and_once_only() -> None:
    docker = FakeGatewayDocker()
    gateway = _gateway(docker)
    try:
        gateway.start()
        gateway.open_session(allowed_models=("m1",))
        assert docker.alive(gateway.name)
        gateway.close()
        _taken_away(docker, gateway)
        assert gateway.session is None
        assert docker.starting("docker", "rm") == [["docker", "rm", "-f", gateway.name]]
        # Closing again takes nothing, since there is nothing left.
        gateway.close()
        assert len(docker.starting("docker", "rm")) == 1
    finally:
        docker.shutdown()


def test_close_says_what_the_container_said_in_the_harness_s_log_before_it_is_taken_away(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The proxy writes its request log in the container. Once the container is gone nobody
    # can read it, so it is said again in the harness's log first, as the proxy said it.
    docker = FakeGatewayDocker()
    gateway = _gateway(docker, proxy_port=0)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",))
        with caplog.at_level(logging.INFO):
            assert _proxy_status(gateway.base_url, None) == 401
            assert _proxy_status(gateway.base_url, session.placeholder, model="m2") == 403
            gateway.close()
        calls = docker.calls
        (read,) = (i for i, call in enumerate(calls) if call == ["docker", "logs", gateway.name])
        assert calls[read + 1 : read + 3] == [
            ["docker", "kill", gateway.name],
            ["docker", "rm", "-f", gateway.name],
        ]
        requests = [
            (record.name, record.levelno, record.getMessage())
            for record in caplog.records
            if " request " in record.getMessage()
        ]
        assert [(name, level) for name, level, _ in requests] == [
            ("assay.eval.gateway", logging.INFO)
        ] * 2
        assert [line.split("status=")[1].split()[0] for _, _, line in requests] == ["401", "403"]
        assert all("method=POST path=/v1/messages" in line for _, _, line in requests)
        assert _TOKEN not in caplog.text
        assert session.placeholder not in caplog.text
    finally:
        docker.shutdown()


def test_a_log_that_cannot_be_read_costs_one_warning_and_the_container_is_taken_away_all_the_same(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The request log is nobody's to grade by. A trial's refusals and usage are read from
    # the session, so a log that cannot be read is said and forgotten, and costs nothing.
    docker = FakeGatewayDocker(fail=("logs",))
    gateway = _gateway(docker)
    try:
        gateway.start()
        with caplog.at_level(logging.WARNING):
            gateway.close()
        warnings = [record.getMessage() for record in caplog.records]
        assert [said for said in warnings if "docker logs failed" in said], warnings
        _taken_away(docker, gateway)
    finally:
        docker.shutdown()


def test_what_the_container_said_is_taken_as_logging_wrote_it() -> None:
    # The container writes each record as LEVEL:logger:message. What it writes with no such
    # shape, the lines of a traceback for one, is the rest of the record before it.
    assert said_in(
        "INFO:assay.eval.gateway_serve:gateway control endpoint listening on 127.0.0.1:8090\n"
        "ERROR:assay.eval.gateway:gateway handler failed: ValueError\n"
        "Traceback (most recent call last):\n"
        "ValueError: boom\n"
        "WARNING:assay.eval.gateway:refused: bad_credential\n"
    ) == [
        (
            "assay.eval.gateway_serve",
            logging.INFO,
            "gateway control endpoint listening on 127.0.0.1:8090",
        ),
        (
            "assay.eval.gateway",
            logging.ERROR,
            "gateway handler failed: ValueError\n"
            "Traceback (most recent call last):\n"
            "ValueError: boom",
        ),
        ("assay.eval.gateway", logging.WARNING, "refused: bad_credential"),
    ]
    # With no record before it, or no logger of this package's to its name, it is said as it
    # is, as a warning of this module's.
    for text in ("nonsense\nmore of it", "INFO:some.other.module:not from in here"):
        assert said_in(text) == [("assay.eval.sandbox.gateway_container", logging.WARNING, text)], (
            text
        )


def test_an_image_that_is_not_pinned_is_refused_before_anything_is_made() -> None:
    docker = FakeGatewayDocker()
    gateway = _gateway(docker, image="python:3.12-slim")
    try:
        with pytest.raises(SandboxError, match="pinned"):
            gateway.start()
        # Nothing but the trial's network, which was made before the gateway was asked.
        assert docker.calls == [["docker", "network", "create", "--internal", _TRIAL]]
        with pytest.raises(SandboxError, match="not started"):
            gateway.open_session(allowed_models=("m1",))
    finally:
        docker.shutdown()


@pytest.mark.parametrize(
    "made, why",
    [
        # Nothing was made at all.
        (
            {"fail": ("network create",)},
            "cannot create the gateway's outbound network: docker network create failed",
        ),
        ({"fail": ("create",)}, "cannot create the gateway container: docker create failed"),
        (
            {"fail": ("cp",)},
            "cannot copy what the gateway runs on into its container: docker cp failed",
        ),
        (
            {"fail": ("network connect",)},
            "cannot attach the gateway to its outbound network: docker network connect failed",
        ),
        ({"fail": ("start",)}, "cannot start the gateway container: docker start failed"),
        ({"address": "not-an-address"}, "did not say what address the gateway container has"),
        (
            {"die_with": "ImportError: no yaml here"},
            r"the gateway container is exited 1: .*ImportError: no yaml here",
        ),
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
        # Whatever was made is taken away, and no more than that. A container counts as
        # made from the moment the call that makes it goes out, since that call may make it.
        no_container = made.get("fail") == ("network create",)
        removed = [] if no_container else [["docker", "rm", "-f", gateway.name]]
        assert docker.starting("docker", "rm") == removed
        assert docker.starting("docker", "network", "rm") == [
            ["docker", "network", "rm", gateway.outbound]
        ]
        # The trial's network is not the gateway's to take. (When every network creation
        # fails, there is none, and none was taken.)
        assert (_TRIAL in docker.networks) == (made.get("fail") != ("network create",))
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
        assert {(c[10], c[11], c[12]) for c in asks} == {
            (str(gateway.control_port), "GET", "/session")
        }
        assert set(docker.stdins) == {None}
        assert docker.starting("docker", "rm") == [["docker", "rm", "-f", gateway.name]]
        assert docker.starting("docker", "network", "rm") == [
            ["docker", "network", "rm", gateway.outbound]
        ]
    finally:
        docker.shutdown()
