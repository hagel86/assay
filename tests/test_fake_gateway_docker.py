"""The docker CLI the gateway container's tests run against, checked against the real entry point.

Its gateway containers are real processes running the real entry point. This is where that
is shown to hold, so that a failure in the launcher's tests can be taken as the launcher's.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.gateway_serve import CONTROL_HOST
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.gateway_control import (
    ControlError,
    control_argv,
    control_stdin,
    read_control,
)
from assay.eval.sandbox.gateway_payload import stage_gateway_payload
from assay.testing import fake_gateway_docker
from assay.testing.fake_gateway_docker import FakeGatewayDocker

_NAME = "assay-eval-gw-test"
_SECOND = "assay-eval-gw-more"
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


def _create(docker: FakeGatewayDocker, config: str, name: str = _NAME) -> None:
    (code, _, err) = docker(
        [
            "docker",
            "create",
            "--name",
            name,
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


def _state_answer(docker: FakeGatewayDocker, name: str, control_port: int) -> tuple[int, Any]:
    """What the container's control endpoint says to a GET, once it answers at all."""
    deadline = time.monotonic() + 30
    while True:
        code, out, err, _ = docker.stream(
            control_argv(name, control_port, "GET"), _ENV, 10.0, None, 65536
        )
        if code == 0:
            return read_control(code, out, err)
        if time.monotonic() > deadline:
            raise AssertionError(f"the entry point never answered: {err} {docker.logs(name)}")
        time.sleep(0.05)


def test_a_second_container_given_the_same_ports_is_given_ports_of_its_own() -> None:
    # On a real host each container is on a network of its own, and two can listen on the
    # same port. Here both have this host's loopback, so the second is given ports of its
    # own, and the call that names the configured port is made on them.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        docker(["docker", "network", "create", "--internal", _TRIAL], _ENV, 10.0)
        for name in (_NAME, _SECOND):
            _create(docker, config, name)
            with tempfile.TemporaryDirectory() as scratch:
                payload = stage_gateway_payload(Path(scratch))
                docker(["docker", "cp", str(payload), f"{name}:/"], _ENV, 30.0)
            docker(["docker", "start", name], _ENV, 30.0)
        first, second = docker.containers[_NAME], docker.containers[_SECOND]
        assert (first.proxy_port, first.control_port) == (proxy_port, control_port)
        assert {second.proxy_port, second.control_port}.isdisjoint({proxy_port, control_port})
        for name in (_NAME, _SECOND):
            assert _state_answer(docker, name, control_port) == (200, {"open": False})
        # What each said is kept apart, and says the port it has.
        assert f"listening on {CONTROL_HOST}:{control_port}" in docker.logs(_NAME)
        assert f"listening on {CONTROL_HOST}:{second.control_port}" in docker.logs(_SECOND)
        assert f":{second.control_port}" not in docker.logs(_NAME)
        # A session opened on the second says where its proxy listens: on the port it has here.
        code, out, err, _ = docker.stream(
            control_argv(_SECOND, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        status, opened = read_control(code, out, err)
        assert status == 200
        assert opened["base_url"] == f"http://{CONTROL_HOST}:{second.proxy_port}"
    finally:
        docker.shutdown()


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
        assert _state_answer(docker, _NAME, control_port) == (200, {"open": False})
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


def test_docker_start_answers_once_the_entry_point_listens() -> None:
    # The launcher takes `docker start` answering for a container that serves, and asks its
    # control endpoint at once. A double that answered while the entry point was still
    # starting would have it ask one that is not there yet. The control endpoint is what
    # the entry point binds as it starts: its proxy takes its own port when a session opens.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        _create(docker, config)
        with tempfile.TemporaryDirectory() as scratch:
            payload = stage_gateway_payload(Path(scratch))
            docker(["docker", "cp", str(payload), f"{_NAME}:/"], _ENV, 30.0)
        docker(["docker", "start", _NAME], _ENV, 30.0)
        # Nobody can bind the control port now: the entry point listens on it.
        with socket.socket() as probe:
            with pytest.raises(OSError, match="already in use"):
                probe.bind((CONTROL_HOST, control_port))
        # So the first control call is answered, not refused and asked again.
        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "GET"), _ENV, 10.0, None, 65536
        )
        assert read_control(code, out, err) == (200, {"open": False})
    finally:
        docker.shutdown()


def test_a_container_whose_port_another_process_takes_as_it_starts_listens_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Tests run side by side on one host, each starting its gateway on the config's ports
    # when they look free, and the look is not the bind: between the two another process
    # can take a port, and the entry point then stops at once. That is not a container
    # that cannot serve: it is one that lost a port, and like a second container given
    # the same ports it is started on ports of its own.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    # Another process on this host: from the moment the entry point is launched it serves
    # the control port, and it stops only once the container is found to serve elsewhere.
    holder = socket.socket()
    launch = subprocess.Popen
    taken = False

    def launch_then_take(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal taken
        process = launch(*args, **kwargs)
        if not taken:
            holder.bind((CONTROL_HOST, control_port))
            holder.listen(1)
            taken = True
        return process

    monkeypatch.setattr(subprocess, "Popen", launch_then_take)
    try:
        _create(docker, config)
        with tempfile.TemporaryDirectory() as scratch:
            payload = stage_gateway_payload(Path(scratch))
            docker(["docker", "cp", str(payload), f"{_NAME}:/"], _ENV, 30.0)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert docker.alive(_NAME)
        container = docker.containers[_NAME]
        assert {container.proxy_port, container.control_port}.isdisjoint({proxy_port, control_port})
        assert _state_answer(docker, _NAME, container.control_port) == (200, {"open": False})
        assert (
            f"gateway control endpoint listening on {CONTROL_HOST}:{container.control_port}"
            in docker.logs(_NAME)
        )
    finally:
        docker.shutdown()
        holder.close()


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


def test_it_keeps_to_the_output_cap_the_streamed_runner_keeps_to() -> None:
    # The harness reads a control call's answer under a cap. A double that printed all of
    # it whatever the cap would have a reply too large for that cap look readable.
    docker = FakeGatewayDocker(live=False)
    try:
        docker(["docker", "network", "create", _TRIAL], _ENV, 10.0)
        _create(docker, json.dumps({**_CONFIG, "proxy_port": 8080}))
        with tempfile.TemporaryDirectory() as scratch:
            assert docker(["docker", "cp", scratch, f"{_NAME}:/"], _ENV, 30.0) == (0, "", "")
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        docker.state_reply = {"open": False, "padding": "x" * 100_000}
        code, out, err, truncated = docker.stream(
            control_argv(_NAME, 8090, "GET"), _ENV, 10.0, None, 4096
        )
        assert truncated is True
        assert err == ""
        with pytest.raises(ControlError, match="not JSON"):
            read_control(code, out, err)
        assert len(out.encode()) <= 4096

        # Within the cap: all of it, and not said to be cut.
        docker.state_reply = {"open": False}
        assert docker.stream(control_argv(_NAME, 8090, "GET"), _ENV, 10.0, None, 4096) == (
            0,
            '200\n{"open": false}',
            "",
            False,
        )
    finally:
        docker.shutdown()


class _Silent:
    """A started process that neither stops nor says anything."""

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        return

    def kill(self) -> None:
        return

    def wait(self, timeout: float | None = None) -> int:
        return 0


class _Stopped(_Silent):
    """A started process that stopped, with ``code``."""

    def __init__(self, code: int) -> None:
        self.code = code

    def poll(self) -> int | None:
        return self.code


def _started(docker: FakeGatewayDocker, config: str) -> None:
    """A container made and given what it runs on, not started yet."""
    _create(docker, config)
    with tempfile.TemporaryDirectory() as scratch:
        payload = stage_gateway_payload(Path(scratch))
        docker(["docker", "cp", str(payload), f"{_NAME}:/"], _ENV, 30.0)


def test_docker_start_is_answered_as_soon_as_the_entry_point_says_it_listens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What it waits for is the entry point's own words, since another process holding the
    # port is the case and it says nothing of the kind. So a container is answered for as
    # soon as they come, and not when the wait is up.
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 5.0)
    control_port = _free_port()
    said = f"INFO:__main__:gateway control endpoint listening on {CONTROL_HOST}:{control_port}\n"

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        kwargs["stdout"].write(said.encode())
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": control_port}))
        began = time.monotonic()
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert time.monotonic() - began < 5.0
    finally:
        docker.shutdown()


def test_a_container_whose_entry_point_says_nothing_is_answered_for_all_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The wait is a courtesy and not a hold on the answer. An entry point that neither stops
    # nor says it listens, as one whose words a mutant changed, is answered for once the
    # wait is up, and the launcher asks its endpoint as it did before.
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 0.2)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: _Silent())
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        began = time.monotonic()
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert time.monotonic() - began >= 0.2
        assert docker.alive(_NAME)
    finally:
        docker.shutdown()


def test_a_container_that_stopped_for_another_reason_is_not_started_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A lost port is the one reason to start a container again. One that stopped for its
    # own is left as it stopped, with what it said, as a container told to die is.
    launches = 0

    def launch(command: list[str], **kwargs: Any) -> _Stopped:
        nonlocal launches
        launches += 1
        kwargs["stdout"].write(b"ValueError: not a port's fault\n")
        return _Stopped(1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert launches == 1
        assert not docker.alive(_NAME)
        assert docker.logs(_NAME) == "ValueError: not a port's fault\n"
    finally:
        docker.shutdown()


def test_a_container_that_loses_its_port_every_time_is_started_three_times_and_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The starting again is not to go on for as long as the host keeps the port.
    control_port = _free_port()
    holders: list[socket.socket] = []
    launches = 0
    launch_for_real = subprocess.Popen

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal launches
        launches += 1
        process = launch_for_real(command, **kwargs)
        # Another process on this host serves whatever control port the container is given.
        port = json.loads(kwargs["env"][CONFIG_ENV])["control_port"]
        holder = socket.socket()
        holder.bind((CONTROL_HOST, port))
        holder.listen(1)
        holders.append(holder)
        return process

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": control_port}))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert launches == 3
        assert not docker.alive(_NAME)
    finally:
        docker.shutdown()
        for holder in holders:
            holder.close()


def test_a_container_that_says_its_port_was_taken_and_runs_on_is_not_started_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only one that stopped for its port is started again. The entry point as it is stops
    # at once; one that went on is left to serve, whatever it said.
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 0.05)
    launches = 0

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        nonlocal launches
        launches += 1
        kwargs["stdout"].write(b"OSError: [Errno 48] Address already in use\n")
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert launches == 1
        assert docker.alive(_NAME)
    finally:
        docker.shutdown()


def test_what_a_container_said_is_read_whatever_bytes_it_said_it_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Words that are not text are read as the characters that are not, and do not stop the
    # reading.
    def launch(command: list[str], **kwargs: Any) -> _Stopped:
        kwargs["stdout"].write(b"said \xff\xfe and stopped\n")
        return _Stopped(1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert docker.logs(_NAME) == "said \ufffd\ufffd and stopped\n"
    finally:
        docker.shutdown()


def test_what_a_container_that_was_never_started_said_is_nothing() -> None:
    docker = FakeGatewayDocker()
    try:
        _create(docker, json.dumps(_CONFIG))
        assert docker.logs(_NAME) == ""
    finally:
        docker.shutdown()
