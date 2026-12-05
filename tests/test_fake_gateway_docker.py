"""The docker CLI the gateway container's tests run against, checked against the real entry point.

Its gateway containers are real processes running the real entry point. This is where that
is shown to hold, so that a failure in the launcher's tests can be taken as the launcher's.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from assay.eval.gateway_serve import CONTROL_HOST
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.gateway_control import control_argv, control_stdin, read_control
from assay.eval.sandbox.gateway_payload import stage_gateway_payload
from assay.testing.fake_gateway_docker import FakeGatewayDocker

_NAME = "assay-eval-gw-test"
_TRIAL = "assay-eval-net-test"
_OUTBOUND = "assay-eval-out-test"
_IMAGE = "python@sha256:" + "5b5f" * 16
_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
_ENV = {"PATH": os.environ.get("PATH", "")}
_CONFIG: dict[str, Any] = {
    "proxy_port": 0,
    "control_port": 0,
    "upstream": {
        "credential": "sub",
        "base_url": "https://api.anthropic.com",
        "paths": ["/v1/messages"],
        "extra_headers": [],
    },
    "credential": {
        "name": "sub",
        "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
        "hosts": ["api.anthropic.com"],
        "source_env": "ASSAY_TEST_MODEL_TOKEN",
        "shape": "anthropic",
        "placeholder_prefix": "",
    },
}
_OPEN: dict[str, Any] = {
    "host": "127.0.0.1",
    "allowed_models": ["m1"],
    "token_budget": None,
    "token": _TOKEN,
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((CONTROL_HOST, 0))
        return int(probe.getsockname()[1])


def _proxy_status(base_url: str, placeholder: str | None) -> int:
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        headers = {} if placeholder is None else {"Authorization": f"Bearer {placeholder}"}
        conn.request("POST", "/v1/messages", body=b'{"model":"m1"}', headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _create(docker: FakeGatewayDocker, config: str) -> None:
    (code, _, err) = docker(
        [
            "docker",
            "create",
            "--name",
            _NAME,
            "--network",
            _TRIAL,
            "--env",
            "PYTHONPATH=/assay-lib",
            "--env",
            f"{CONFIG_ENV}={config}",
            _IMAGE,
            "python",
            "-P",
            "-s",
            "-S",
            "-B",
            "-u",
            "-m",
            "assay.eval.gateway_serve",
        ],
        _ENV,
        30.0,
    )
    assert (code, err) == (0, "")


def test_a_gateway_container_it_starts_is_the_real_entry_point() -> None:
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        assert docker(["docker", "network", "create", "--internal", _TRIAL], _ENV, 10.0)[0] == 0
        assert docker(["docker", "network", "create", _OUTBOUND], _ENV, 10.0)[0] == 0
        _create(docker, config)
        assert docker.containers[_NAME].env == {
            "PYTHONPATH": "/assay-lib",
            CONFIG_ENV: config,
        }
        with tempfile.TemporaryDirectory() as scratch:
            payload = stage_gateway_payload(Path(scratch))
            assert docker(["docker", "cp", str(payload), f"{_NAME}:/"], _ENV, 30.0) == (0, "", "")
        assert docker(["docker", "network", "connect", _OUTBOUND, _NAME], _ENV, 10.0) == (0, "", "")
        assert docker.containers[_NAME].networks == [_TRIAL, _OUTBOUND]
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert docker.alive(_NAME)

        # The control calls are the harness's own argv, and the script in them is the
        # harness's own script, run here against the process the double started.
        deadline = time.monotonic() + 30
        while True:
            code, out, err, _ = docker.stream(
                control_argv(_NAME, control_port, "GET"), _ENV, 10.0, None, 65536
            )
            if code == 0:
                break
            if time.monotonic() > deadline:
                raise AssertionError(f"the entry point never answered: {err} {docker.logs(_NAME)}")
            time.sleep(0.05)
        assert read_control(code, out, err) == (200, {"open": False})
        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        status, opened = read_control(code, out, err)
        assert status == 200
        assert opened["base_url"] == f"http://{CONTROL_HOST}:{proxy_port}"
        assert _proxy_status(opened["base_url"], None) == 401

        asked = '{{(index .NetworkSettings.Networks "' + _TRIAL + '").IPAddress}}'
        assert docker(["docker", "inspect", "--format", asked, _NAME], _ENV, 10.0) == (
            0,
            CONTROL_HOST + "\n",
            "",
        )
        (code, logs, _) = docker(["docker", "logs", _NAME], _ENV, 10.0)
        assert code == 0
        assert f"gateway control endpoint listening on {CONTROL_HOST}:{control_port}" in logs
        assert " request " in logs and "status=401" in logs
        assert _TOKEN not in logs

        assert docker(["docker", "rm", "-f", _NAME], _ENV, 10.0) == (0, _NAME, "")
        assert not docker.alive(_NAME)
        assert docker(["docker", "network", "rm", _OUTBOUND], _ENV, 10.0) == (0, "", "")
        assert docker.networks == {_TRIAL}
        # One control call opened the session; the rest asked whether one was open.
        methods = [call[-3] for call in docker.starting("docker", "exec")]
        assert methods.count("POST") == 1 and set(methods) == {"GET", "POST"}
    finally:
        docker.shutdown()


def test_it_refuses_what_docker_would_and_fails_where_it_is_told() -> None:
    docker = FakeGatewayDocker(fail=("create", "network connect"))
    try:
        assert docker(["docker", "create", "--name", _NAME, _IMAGE, "python"], _ENV, 10.0) == (
            1,
            "",
            "docker create failed",
        )
        assert docker(["docker", "network", "connect", _OUTBOUND, _NAME], _ENV, 10.0) == (
            1,
            "",
            "docker network connect failed",
        )
        assert _NAME not in docker.containers

        docker.fail = ()
        _create(docker, json.dumps(_CONFIG))
        assert docker(["docker", "cp", "/nowhere", f"{_NAME}:/"], _ENV, 10.0)[0] == 1
        assert (
            docker(["docker", "cp", str(Path.home()), "assay-eval-gw-none:/"], _ENV, 10.0)[2]
            == "Error response from daemon: No such container: assay-eval-gw-none:/"
        )
        assert (
            docker(["docker", "network", "connect", _OUTBOUND, "assay-eval-gw-none"], _ENV, 10.0)[2]
            == "Error response from daemon: No such container: assay-eval-gw-none"
        )
        assert docker(["docker", "network", "rm", "assay-eval-out-none"], _ENV, 10.0)[2] == (
            "Error response from daemon: network assay-eval-out-none not found"
        )
        # Started before anything was copied in, there is nothing for it to run.
        assert docker(["docker", "start", _NAME], _ENV, 10.0) == (
            1,
            "",
            f"Error response from daemon: nothing was copied into {_NAME} to run",
        )
        with tempfile.TemporaryDirectory() as scratch:
            docker(["docker", "cp", scratch, f"{_NAME}:/"], _ENV, 30.0)
        docker(["docker", "network", "connect", _TRIAL, _NAME], _ENV, 10.0)
        assert docker.stream(control_argv(_NAME, 8090, "GET"), _ENV, 10.0, None, 4096)[:3] == (
            1,
            "",
            f"Error response from daemon: Container {_NAME} is not running",
        )
    finally:
        docker.shutdown()


def test_a_container_that_dies_at_once_is_seen_to_and_what_it_said_is_kept() -> None:
    docker = FakeGatewayDocker(die_with="ModuleNotFoundError: No module named 'yaml'")
    try:
        docker(["docker", "network", "create", _TRIAL], _ENV, 10.0)
        _create(docker, json.dumps(_CONFIG))
        with tempfile.TemporaryDirectory() as scratch:
            docker(["docker", "cp", scratch, f"{_NAME}:/"], _ENV, 30.0)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        state = "{{.State.Status}} {{.State.ExitCode}}"
        for _ in range(500):
            if "exited 1" in docker(["docker", "inspect", "--format", state, _NAME], _ENV, 10.0)[1]:
                break
            time.sleep(0.02)
        assert (
            docker(["docker", "inspect", "--format", state, _NAME], _ENV, 10.0)[1] == "exited 1\n"
        )
        assert "ModuleNotFoundError: No module named 'yaml'" in docker.logs(_NAME)
        assert not docker.alive(_NAME)
    finally:
        docker.shutdown()


def test_scripted_it_answers_the_control_endpoint_without_starting_anything() -> None:
    docker = FakeGatewayDocker(live=False)
    try:
        docker(["docker", "network", "create", _TRIAL], _ENV, 10.0)
        _create(docker, json.dumps({**_CONFIG, "proxy_port": 8080}))
        with tempfile.TemporaryDirectory() as scratch:
            assert docker(["docker", "cp", scratch, f"{_NAME}:/"], _ENV, 30.0) == (0, "", "")
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        code, out, err, _ = docker.stream(control_argv(_NAME, 8090, "GET"), _ENV, 10.0, None, 4096)
        assert read_control(code, out, err) == (200, {"open": False})
        code, out, err, _ = docker.stream(
            control_argv(_NAME, 8090, "POST"), _ENV, 10.0, control_stdin(_OPEN), 4096
        )
        assert read_control(code, out, err) == (
            200,
            {
                "base_url": "http://127.0.0.1:8080",
                "placeholder": "fake-placeholder-0123456789abcdefghijklmnop",
            },
        )
        assert docker.opened == [_OPEN]
        assert docker.containers[_NAME].process is None
    finally:
        docker.shutdown()
