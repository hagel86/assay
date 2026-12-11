"""The docker CLI the gateway container's tests run against, checked against the real entry point.

Its gateway containers are real processes running the real entry point. This is where that
is shown to hold, so that a failure in the launcher's tests can be taken as the launcher's.
"""

from __future__ import annotations

import errno
import http.client
import json
import locale
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.gateway_serve import CONTROL_HOST
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.gateway_control import (
    SCRIPT,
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
_THIRD = "assay-eval-gw-last"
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


def _held_port() -> socket.socket:
    """A port this test holds, as another process on the host holds one."""
    holder = socket.socket()
    holder.bind((CONTROL_HOST, 0))
    holder.listen(1)
    return holder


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


def test_every_container_starts_on_the_first_try_though_another_process_holds_the_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Tests run side by side on one host, and a port that looks free can be taken before the
    # entry point binds it. A container is started on a port as it binds it, whichever they
    # are: three started where another process holds the ports all of them would have.
    docker = FakeGatewayDocker()
    holders = [_held_port(), _held_port()]
    would_pick = tuple(holder.getsockname()[1] for holder in holders)
    monkeypatch.setattr(fake_gateway_docker, "_free_ports", lambda: would_pick)
    launches = 0
    launch_for_real = subprocess.Popen

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal launches
        if "-m" in command:  # the entry point, and not a control call's script
            launches += 1
        return launch_for_real(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    config = json.dumps({**_CONFIG, "proxy_port": would_pick[0], "control_port": would_pick[1]})
    names = (_NAME, _SECOND, _THIRD)
    try:
        for name in names:
            _started(docker, config, name)
            assert docker(["docker", "start", name], _ENV, 30.0) == (0, name, "")
        assert {name for name in names if docker.alive(name)} == set(names)
        assert launches == len(names)
        ports = set()
        for name in names:
            port = docker.containers[name].control_port
            # A port of its own, which its entry point really listens on.
            assert port not in would_pick
            with socket.socket() as probe, pytest.raises(OSError, match="already in use"):
                probe.bind((CONTROL_HOST, port))
            # And the call naming the configured port is answered there.
            assert _state_answer(docker, name, would_pick[1]) == (200, {"open": False})
            ports.add(port)
        assert len(ports) == len(names)
    finally:
        docker.shutdown()
        for holder in holders:
            holder.close()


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


def test_a_container_whose_proxy_port_is_taken_before_a_session_opens_serves_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The entry point binds its control port as it starts, and its proxy's only when a
    # session is opened: between `docker start` answering and the call that opens one,
    # another process on this host can take that port, and the gateway then cannot listen.
    # That is not a container that cannot serve: as one that lost its port as it started,
    # it is started on ports of its own and the call is made again, once.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    launch_for_real = subprocess.Popen
    launches = 0

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal launches
        if "-m" in command:  # the entry point, and not a control call's script
            launches += 1
        return launch_for_real(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    # Another process on this host, holding the proxy's port from when it takes it.
    holder = socket.socket()
    try:
        _create(docker, config)
        with tempfile.TemporaryDirectory() as scratch:
            payload = stage_gateway_payload(Path(scratch))
            docker(["docker", "cp", str(payload), f"{_NAME}:/"], _ENV, 30.0)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert (docker.containers[_NAME].proxy_port, control_port) == (proxy_port, control_port)
        assert _state_answer(docker, _NAME, control_port) == (200, {"open": False})
        assert launches == 1
        # The container serves, nobody listens on the proxy's port, and the other process
        # takes it before the call that opens a session.
        holder.bind((CONTROL_HOST, proxy_port))
        holder.listen(1)

        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        status, opened = read_control(code, out, err)
        assert status == 200, opened
        container = docker.containers[_NAME]
        assert container.proxy_port != proxy_port
        assert opened["base_url"] == f"http://{CONTROL_HOST}:{container.proxy_port}"
        assert _proxy_status(opened["base_url"], None) == 401
        # The entry point was started again for it, and what it says now is where it listens.
        assert launches == 2
        assert docker.alive(_NAME)
        assert (
            f"gateway control endpoint listening on {CONTROL_HOST}:{container.control_port}"
            in docker.logs(_NAME)
        )
        assert _state_answer(docker, _NAME, control_port)[1]["open"] is True
        # The call is the harness's one call: the asking again is the double's own.
        methods = [call[-3] for call in docker.starting("docker", "exec")]
        assert methods.count("POST") == 1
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
        self.returncode = code

    def poll(self) -> int | None:
        return self.code


def _started(docker: FakeGatewayDocker, config: str, name: str = _NAME) -> None:
    """A container made and given what it runs on, not started yet."""
    _create(docker, config, name)
    with tempfile.TemporaryDirectory() as scratch:
        payload = stage_gateway_payload(Path(scratch))
        docker(["docker", "cp", str(payload), f"{name}:/"], _ENV, 30.0)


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


def _launching_silently(
    monkeypatch: pytest.MonkeyPatch,
    launches: list[dict[str, Any]],
    sinks: list[Path] | None = None,
) -> None:
    """An entry point that says at once that it listens on the port it was given, and never
    stops: each launch is kept with the config it was given and, where ``sinks`` is given,
    with the file it was to say its words in."""

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        config = json.loads(kwargs["env"][CONFIG_ENV])
        launches.append(config)
        if sinks is not None:
            sinks.append(Path(kwargs["stdout"].name))
        listening = f"gateway control endpoint listening on {CONTROL_HOST}:{config['control_port']}"
        kwargs["stdout"].write(f"INFO:__main__:{listening}\n".encode())
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)


def _printing(
    monkeypatch: pytest.MonkeyPatch, stdout: str, code: int = 0, stderr: str = ""
) -> list[int]:
    """A control endpoint whose every call finishes with ``code``, printing ``stdout`` and
    saying ``stderr``. The ports the calls were made on are kept, and returned."""
    ports: list[int] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ports.append(int(argv[-4]))  # the port, before the method, the path and the time
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    return ports


def _answering(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, Any]) -> list[int]:
    """A control endpoint that answers every call with ``answer``."""
    status, body = answer
    return _printing(monkeypatch, f"{status}\n" + json.dumps(body))


def _refused(port: int) -> tuple[int, dict[str, Any]]:
    """What the gateway answers when this host will not give it its proxy's port."""
    taken = os.strerror(errno.EADDRINUSE)
    return 500, {"error": f"cannot listen on {CONTROL_HOST}:{port}: {taken}"}


def test_a_container_whose_proxy_port_is_taken_every_time_a_session_opens_is_asked_three_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The asking again is not to go on for as long as the host keeps the port: the third
    # refusal is the answer the harness is given.
    proxy_port, control_port = _free_port(), _free_port()
    launches: list[dict[str, Any]] = []
    _launching_silently(monkeypatch, launches)
    first = _refused(proxy_port)
    ports = _answering(monkeypatch, first)
    docker = FakeGatewayDocker()
    try:
        _started(
            docker, json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
        )
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert len(launches) == 1
        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        asked = [launch["proxy_port"] for launch in launches]
        assert read_control(code, out, err) == first
        assert len(ports) == 3
        # Started at `docker start`, and again after each refusal but the last, each time on
        # ports of its own.
        assert len(launches) == 3
        assert len(set(asked)) == 3
        assert ports == [control_port, launches[1]["control_port"], launches[2]["control_port"]]
        assert docker.alive(_NAME)
    finally:
        docker.shutdown()


def test_a_session_the_gateway_refuses_for_another_reason_is_asked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a gateway that could not have its port is started again. One that refused the
    # call for a reason of its own meant its answer, and the harness has it as it stands.
    proxy_port, control_port = _free_port(), _free_port()
    launches: list[dict[str, Any]] = []
    _launching_silently(monkeypatch, launches)
    already = (409, {"error": "a session is already open: this gateway serves one trial"})
    ports = _answering(monkeypatch, already)
    docker = FakeGatewayDocker()
    try:
        _started(
            docker, json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
        )
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        assert read_control(code, out, err) == already
        assert ports == [control_port]
        assert len(launches) == 1
        assert docker.alive(_NAME)
    finally:
        docker.shutdown()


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


# -- What it answers, to the letter ---------------------------------------------------------------


_STATE = "{{.State.Status}} {{.State.ExitCode}}"
_NONE = "assay-eval-gw-none"
_NO_SUCH = f"Error response from daemon: No such container: {_NONE}"


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        (["docker", "start", _NONE], (1, "", _NO_SUCH)),
        (["docker", "kill", _NONE], (1, "", _NO_SUCH)),
        (["docker", "rm", "-f", _NONE], (1, "", _NO_SUCH)),
        (["docker", "inspect", "--format", _STATE, _NONE], (1, "", _NO_SUCH)),
        (["docker", "network", "connect", _TRIAL, _NONE], (1, "", _NO_SUCH)),
        (["docker", "cp", "/nowhere", f"{_NONE}:/"], (1, "", _NO_SUCH + ":/")),
    ],
)
def test_a_container_there_is_none_of_is_refused_as_docker_refuses_one(
    call: list[str], answer: tuple[int, str, str]
) -> None:
    # As docker refuses one: its exit code 1, the words on its stderr and nothing on its
    # stdout. The launcher reads them where docker puts them, and a test that matched the
    # words alone would let them stand on either stream.
    docker = FakeGatewayDocker()
    try:
        assert docker(call, _ENV, 10.0) == answer
    finally:
        docker.shutdown()


def test_where_it_is_told_to_fail_it_fails_with_the_words_on_stderr_and_nothing_else() -> None:
    # Each is docker's own failure as the double tells it: its exit code, nothing on its
    # stdout, and its words on its stderr.
    docker = FakeGatewayDocker(fail=("create",))
    try:
        assert docker(["docker", "create", "--name", _NAME, _IMAGE, "python"], _ENV, 10.0) == (
            1,
            "",
            "docker create failed",
        )
        docker.fail = ("network create", "network connect", "network rm")
        for call, failed in (
            (["docker", "network", "create", "--internal", _TRIAL], "network create"),
            (["docker", "network", "connect", _TRIAL, _NAME], "network connect"),
            (["docker", "network", "rm", _TRIAL], "network rm"),
        ):
            assert docker(call, _ENV, 10.0) == (1, "", f"docker {failed} failed")
        docker.fail = ()
        docker(["docker", "network", "create", _TRIAL], _ENV, 10.0)
        _create(docker, json.dumps(_CONFIG))
        with tempfile.TemporaryDirectory() as scratch:
            docker(["docker", "cp", scratch, f"{_NAME}:/"], _ENV, 30.0)
        docker.fail = ("cp", "start", "logs")
        assert docker(["docker", "cp", "/nowhere", f"{_NAME}:/"], _ENV, 10.0) == (
            1,
            "",
            "docker cp failed",
        )
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (1, "", "docker start failed")
        assert docker(["docker", "logs", _NAME], _ENV, 10.0) == (1, "", "docker logs failed")
    finally:
        docker.shutdown()


def test_what_it_knows_nothing_of_it_answers_as_done_and_says_nothing() -> None:
    # Docker is asked for more than the gateway needs. None of that is the double's to fail.
    docker = FakeGatewayDocker()
    try:
        assert docker(["docker", "version", "--format", "{{.Server.Version}}"], _ENV, 10.0) == (
            0,
            "",
            "",
        )
        assert docker(["docker", "network", "disconnect", _TRIAL, _NAME], _ENV, 10.0) == (
            0,
            "",
            "",
        )
        assert docker(["docker", "image", "ls"], _ENV, 10.0) == (0, "[]", "")
    finally:
        docker.shutdown()


def test_a_network_it_is_asked_about_is_refused_or_given_an_address_as_docker_would() -> None:
    docker = FakeGatewayDocker()
    try:
        assert docker(["docker", "network", "rm", "assay-eval-out-none"], _ENV, 10.0) == (
            1,
            "",
            "Error response from daemon: network assay-eval-out-none not found",
        )
        assert docker(["docker", "network", "inspect", _TRIAL], _ENV, 10.0) == (
            0,
            "192.168.97.1\n",
            "",
        )
    finally:
        docker.shutdown()


def test_what_docker_makes_it_names_with_an_id_as_docker_prints_one() -> None:
    # An id is thirty-two hex characters and a newline, on stdout, with nothing on stderr.
    docker = FakeGatewayDocker()
    try:
        for call in (
            ["docker", "network", "create", "--internal", _TRIAL],
            ["docker", "create", "--name", _NAME, "--network", _TRIAL, _IMAGE, "python"],
        ):
            code, out, err = docker(call, _ENV, 10.0)
            assert (code, err) == (0, "")
            assert re.fullmatch(r"[0-9a-f]{32}\n", out), out
    finally:
        docker.shutdown()


def test_a_name_a_container_has_already_is_refused_as_docker_refuses_it() -> None:
    docker = FakeGatewayDocker()
    try:
        _create(docker, json.dumps(_CONFIG))
        assert docker(["docker", "create", "--name", _NAME, _IMAGE, "python"], _ENV, 10.0) == (
            1,
            "",
            f"Error response from daemon: The container name {_NAME!r} is already in use",
        )
    finally:
        docker.shutdown()


def test_an_environment_variable_is_read_wherever_it_stands_and_to_its_first_equals_sign() -> None:
    # By `--env` and by its short form alike; a value may hold an equals sign of its own; and
    # a pair given last is read as one given in the middle is.
    docker = FakeGatewayDocker()
    try:
        docker(
            [
                "docker",
                "create",
                "--name",
                _NAME,
                "--network",
                _TRIAL,
                "--env",
                "PYTHONPATH=/a=b",
                "-e",
                "EXTRA=1",
                "--env",
                "LAST=x=y",
            ],
            _ENV,
            10.0,
        )
        assert docker.containers[_NAME].env == {
            "PYTHONPATH": "/a=b",
            "EXTRA": "1",
            "LAST": "x=y",
        }
    finally:
        docker.shutdown()


def test_docker_inspect_says_of_a_container_what_docker_would_created_running_or_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Created, it has not run; running, it has not stopped; and one whose process stopped is
    # said to have exited with its code, whatever else is known of it. Nothing on stderr.
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 0.0)
    processes: list[_Silent] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: processes.pop(0))
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        ask = ["docker", "inspect", "--format", _STATE, _NAME]
        assert docker(ask, _ENV, 10.0) == (0, "created 0\n", "")
        for process, said in ((_Silent(), "running 0\n"), (_Stopped(7), "exited 7\n")):
            processes.append(process)
            assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
            assert docker(ask, _ENV, 10.0) == (0, said, "")
    finally:
        docker.shutdown()


def test_docker_kill_stops_a_container_and_docker_exec_is_refused_afterwards() -> None:
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        _started(docker, config)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert _state_answer(docker, _NAME, control_port)[0] == 200
        code, _, err = docker(["docker", "logs", _NAME], _ENV, 10.0)
        assert (code, err) == (0, "")
        assert docker(["docker", "kill", _NAME], _ENV, 10.0) == (0, _NAME, "")
        assert not docker.alive(_NAME)
        assert docker.stream(control_argv(_NAME, control_port, "GET"), _ENV, 10.0, None, 4096)[
            :3
        ] == (1, "", f"Error response from daemon: Container {_NAME} is not running")
    finally:
        docker.shutdown()


def test_what_docker_cp_is_told_to_copy_into_is_read_to_the_first_colon_and_no_further() -> None:
    # A container's path may hold colons of its own. The container is what stands before the
    # first, and what is copied is kept for it under its name.
    docker = FakeGatewayDocker()
    try:
        _create(docker, json.dumps(_CONFIG))
        with tempfile.TemporaryDirectory() as scratch:
            assert docker(["docker", "cp", scratch, f"{_NAME}:/tmp/a:b"], _ENV, 30.0) == (
                0,
                "",
                "",
            )
        payload = docker.containers[_NAME].payload
        assert payload is not None
        assert payload == docker._scratch / f"{_NAME}-payload"
        assert payload.is_dir()
        assert docker(["docker", "cp", "/nowhere", f"{_NAME}:/"], _ENV, 10.0) == (
            1,
            "",
            "Could not find the file /nowhere in this host",
        )
    finally:
        docker.shutdown()


def test_deaf_it_answers_as_the_control_call_s_script_does_where_no_endpoint_is() -> None:
    # The launcher gives a gateway up by these words and this exit code. They are the
    # script's own, so the double's answer is read against the script's: run here by the
    # command the double runs, against a port nothing listens on.
    port = _free_port()
    real = subprocess.run(
        [sys.executable, "-P", "-s", "-B", "-c", SCRIPT, str(port), "GET", "/session", "10"],
        input="",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert real.returncode != 0
    docker = FakeGatewayDocker(live=False, deaf=True)
    try:
        assert docker.stream(control_argv(_NAME, port, "GET"), _ENV, 10.0, None, 65536) == (
            real.returncode,
            real.stdout,
            real.stderr,
            False,
        )
    finally:
        docker.shutdown()


# -- What it keeps, and how it starts and asks -----------------------------------------------------


class _Saying(FakeGatewayDocker):
    """A double whose every call is answered with ``said``, whatever the call."""

    def __init__(self, said: tuple[int, str, str]) -> None:
        super().__init__()
        self._said = said

    def _answer(self, argv: list[str], *, stdin: str | None = None) -> tuple[int, str, str]:
        return self._said


@pytest.mark.parametrize(
    ("cap", "kept"),
    [
        (-1, ("", "", True)),
        (0, ("", "", True)),
        (1, ("a", "", True)),
        (2, ("ab", "", True)),
        (4, ("ab", "cd", True)),
        (5, ("ab", "cde", False)),
        (9, ("ab", "cde", False)),
    ],
)
def test_streamed_what_is_kept_of_two_streams_is_no_more_than_the_cap_stdout_first(
    cap: int, kept: tuple[str, str, bool]
) -> None:
    # The harness reads a control call's answer under a cap, over both its streams at once.
    # Stdout is kept first; what is past the cap is not kept; and the call is said to have
    # been cut only if something was.
    docker = _Saying((0, "ab", "cde"))
    try:
        assert docker.stream(["docker", "logs", _NAME], _ENV, 10.0, None, cap) == (0, *kept)
    finally:
        docker.shutdown()


def test_streamed_half_a_character_left_by_the_cap_is_read_as_one_that_is_not_there() -> None:
    # The cap is on bytes, and a character may stand across it. The half of one is not text,
    # and does not stop the reading of what was kept.
    docker = _Saying((0, "é", "é"))
    try:
        assert docker.stream(["docker", "logs", _NAME], _ENV, 10.0, None, 1) == (
            0,
            "\ufffd",
            "",
            True,
        )
        assert docker.stream(["docker", "logs", _NAME], _ENV, 10.0, None, 3) == (
            0,
            "é",
            "\ufffd",
            True,
        )
    finally:
        docker.shutdown()


def test_scripted_a_call_with_no_body_is_recorded_as_none_and_says_nothing_on_stderr() -> None:
    docker = FakeGatewayDocker(live=False)
    try:
        _started(docker, json.dumps({**_CONFIG, "proxy_port": 8080}))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert docker.stream(control_argv(_NAME, 8090, "POST"), _ENV, 10.0, None, 4096) == (
            0,
            "200\n"
            + '{"base_url": "http://127.0.0.1:8080", '
            + '"placeholder": "fake-placeholder-0123456789abcdefghijklmnop"}',
            "",
            False,
        )
        assert docker.opened == [None]
        code, out, err, _ = docker.stream(control_argv(_NAME, 8090, "GET"), _ENV, 10.0, None, 4096)
        assert (code, err) == (0, "")
        assert read_control(code, out, err) == (200, {"open": False})
    finally:
        docker.shutdown()


def test_its_scratch_is_a_directory_of_its_own_under_the_temporary_directory() -> None:
    # What a container said, and what it was given to run, are kept there among whatever else
    # the host's tests keep: named for the double, they are told from the rest.
    docker = FakeGatewayDocker()
    try:
        assert docker._scratch.parent == Path(tempfile.gettempdir())
        assert docker._scratch.name.startswith("assay-fake-docker-")
    finally:
        docker.shutdown()


def test_the_entry_point_is_started_as_a_container_is_with_no_stdin_and_this_host_s_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A container's process reads nothing of the test's. Were it given this process's stdin,
    # a run with its input piped could be drained by it. What it says goes into a file named
    # for the container, its errors among it. And it is given this host's PATH, or none
    # where the host has none.
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 0.0)
    given: list[tuple[list[str], dict[str, Any]]] = []

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        given.append((command, kwargs))
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = {**_CONFIG, "proxy_port": proxy_port, "control_port": control_port}
    try:
        _started(docker, json.dumps(config))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        command, started = given[0]
        assert command == [
            sys.executable,
            "-P",
            "-s",
            "-S",
            "-B",
            "-u",
            "-m",
            "assay.eval.gateway_serve",
        ]
        assert started["stdin"] == subprocess.DEVNULL
        assert started["stderr"] == subprocess.STDOUT
        assert started["stdout"].name == str(docker._scratch / f"{_NAME}.log")
        assert started["env"] == {
            "PYTHONPATH": str(docker.containers[_NAME].payload),
            "PATH": os.environ["PATH"],
            CONFIG_ENV: json.dumps(config),
        }

        monkeypatch.delenv("PATH")
        _started(docker, json.dumps(config), _SECOND)
        assert docker(["docker", "start", _SECOND], _ENV, 30.0) == (0, _SECOND, "")
        assert given[1][1]["env"]["PATH"] == ""
    finally:
        docker.shutdown()


def _recording_calls(
    monkeypatch: pytest.MonkeyPatch, given: list[tuple[list[str], dict[str, Any]]]
) -> None:
    """A control endpoint whose every call finishes well: the command it was asked by, and
    how, are kept in ``given``."""

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        given.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "200\n{}", "")

    monkeypatch.setattr(subprocess, "run", run)


def test_a_control_call_is_run_as_the_harness_makes_it_by_this_interpreter_within_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `docker exec` asks for `python -P -s -B -c <script> <port> <method> <path> <timeout>`.
    # The double runs that, with this interpreter where the container has `python`, against
    # the port the container has. And within a minute: a script that hung would hang the
    # test with it.
    given: list[tuple[list[str], dict[str, Any]]] = []
    _recording_calls(monkeypatch, given)
    _launching_silently(monkeypatch, [])
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": 8090}))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        call = control_argv(_NAME, 8090, "GET", path="/state", timeout=4.0)
        assert docker.stream(call, _ENV, 10.0, None, 4096)[:3] == (0, "200\n{}", "")
        assert len(given) == 1
        argv, asked = given[0]
        # With this interpreter where the container has `python`, and on the port the
        # container has, which is the call's where this host still gives it.
        port = str(docker.containers[_NAME].control_port)
        assert argv == [sys.executable, *call[5:10], port, *call[11:]]
        assert asked["timeout"] == 60
        assert asked["input"] is None
    finally:
        docker.shutdown()


class _Stubborn(_Silent):
    """A started process that stops by itself only when waited for longer than ``seconds``,
    and at once when killed. The bound of each wait on it is kept."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.waits: list[float | None] = []
        self.killed = False
        self.ended = False

    def poll(self) -> int | None:
        return 0 if self.ended else None

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.killed or timeout is None or timeout > self.seconds:
            self.ended = True
            return 0
        raise subprocess.TimeoutExpired("python", timeout)

    def kill(self) -> None:
        self.killed = True
        self.ended = True


def test_a_process_that_has_not_stopped_ten_seconds_after_it_was_told_to_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `docker kill` and `docker rm -f` end a container at once. The double tells its process
    # to stop, waits ten seconds for it, kills it if it is still there, and waits for that
    # too.
    stubborn = _Stubborn(seconds=10.5)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: stubborn)
    monkeypatch.setattr(fake_gateway_docker, "_LISTEN_SECONDS", 0.0)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert stubborn.waits == []
        assert docker(["docker", "kill", _NAME], _ENV, 10.0) == (0, _NAME, "")
        assert stubborn.killed is True
        assert stubborn.waits == [10, 10]
    finally:
        docker.shutdown()


class _Clock:
    """Time that moves only when slept in. An entry point that says at ``says_at`` that it
    listens is answered for by the sleeps that take the clock there."""

    def __init__(self, says_at: float, said: str, output: Path) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.says_at, self.said, self.output = says_at, said, output

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now = round(self.now + seconds, 10)
        if self.now >= self.says_at:
            self.output.write_text(self.said, encoding="utf-8")


def test_the_wait_for_the_entry_point_s_words_looks_for_them_every_hundredth_of_a_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An entry point that says it listens a moment after it was started is answered for a
    # moment later: the wait looks often, and does not sleep the moment away.
    control_port = _free_port()
    said = f"INFO:__main__:gateway control endpoint listening on {CONTROL_HOST}:{control_port}\n"
    clocks: list[_Clock] = []

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        clocks.append(_Clock(0.1, said, Path(kwargs["stdout"].name)))
        monkeypatch.setattr(fake_gateway_docker, "time", clocks[-1])
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": control_port}))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert len(clocks) == 1
        assert len(clocks[0].sleeps) >= 10
        assert clocks[0].now < 0.2
    finally:
        docker.shutdown()


# -- Ports, the shutdown, and the asking again ----------------------------------------------------


def test_the_shutdown_stops_what_it_started() -> None:
    # Every test ends with it. A container it left running would hold its ports for as long
    # as the process lived, which is past the test.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        _started(docker, config)
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert docker.alive(_NAME)
        docker.shutdown()
        assert not docker.alive(_NAME)
    finally:
        docker.shutdown()
        process = docker.containers[_NAME].process
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_a_scratch_it_cannot_take_away_does_not_stop_the_shutdown() -> None:
    # What is left behind is not worth failing a test over. The shutdown's work, the
    # stopping of the containers, is done whether or not it could take away its scratch.
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("root takes away anything")
    docker = FakeGatewayDocker(live=False)
    locked = docker._scratch / "locked"
    locked.mkdir()
    (locked / "kept").write_text("kept", encoding="utf-8")
    locked.chmod(0o500)
    try:
        _started(docker, json.dumps(_CONFIG))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        docker.shutdown()
        assert (locked / "kept").is_file()
    finally:
        locked.chmod(0o700)
        shutil.rmtree(docker._scratch, ignore_errors=True)


def test_a_proxy_port_another_process_holds_before_the_start_is_not_given_to_the_container() -> (
    None
):
    # The look at the ports before the start is for this: a container is not started on a
    # port this host will not give it, and is given ports of its own instead, both of them.
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    holder = socket.socket()
    holder.bind((CONTROL_HOST, proxy_port))
    holder.listen(1)
    try:
        _started(docker, config)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        container = docker.containers[_NAME]
        assert {container.proxy_port, container.control_port}.isdisjoint({proxy_port, control_port})
        assert _state_answer(docker, _NAME, container.control_port) == (200, {"open": False})
    finally:
        docker.shutdown()
        holder.close()


def test_a_control_port_held_by_another_process_before_the_start_is_seen_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both ports are looked at. The control port is the one the entry point binds as it
    # starts, so one that is held would have it stop at once and be started again.
    launches = 0
    launch_for_real = subprocess.Popen

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal launches
        if "-m" in command:  # the entry point, and not a control call's script
            launches += 1
        return launch_for_real(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    holder = socket.socket()
    holder.bind((CONTROL_HOST, control_port))
    holder.listen(1)
    try:
        _started(docker, config)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        container = docker.containers[_NAME]
        assert launches == 1
        assert (container.proxy_port, container.control_port) != (proxy_port, control_port)
        assert container.control_port != control_port
        assert _state_answer(docker, _NAME, container.control_port) == (200, {"open": False})
    finally:
        docker.shutdown()
        holder.close()


def test_a_port_a_running_container_was_given_is_not_given_to_another_however_free_it_looks() -> (
    None
):
    # A proxy's port is bound only while a session is open. With none open nothing on this
    # host holds the first container's, and the second, given the same port, would be started
    # on it: the two after one port at the first session.
    docker = FakeGatewayDocker()
    proxy_port, first_control, second_control = _free_port(), _free_port(), _free_port()
    try:
        _started(
            docker, json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": first_control})
        )
        docker(["docker", "start", _NAME], _ENV, 30.0)
        with socket.socket() as probe:  # so nothing holds the proxy's port now
            probe.bind((CONTROL_HOST, proxy_port))
        _started(
            docker,
            json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": second_control}),
            _SECOND,
        )
        assert docker(["docker", "start", _SECOND], _ENV, 30.0) == (0, _SECOND, "")
        second = docker.containers[_SECOND]
        assert second.proxy_port != proxy_port
    finally:
        docker.shutdown()


def test_a_state_call_answered_with_the_port_words_is_not_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the call that opens a session is read for a port the gateway could not have. The
    # words in answer to any other call mean what they say, and the call is not made again.
    launches: list[dict[str, Any]] = []
    _launching_silently(monkeypatch, launches)
    proxy_port, control_port = _free_port(), _free_port()
    ports = _answering(monkeypatch, _refused(proxy_port))
    docker = FakeGatewayDocker()
    try:
        _started(
            docker, json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
        )
        docker(["docker", "start", _NAME], _ENV, 30.0)
        docker.stream(control_argv(_NAME, control_port, "GET"), _ENV, 10.0, None, 65536)
        assert ports == [control_port]
        assert len(launches) == 1
    finally:
        docker.shutdown()


def _asked_once_with(monkeypatch: pytest.MonkeyPatch, printed: str) -> tuple[list[int], int]:
    """A session call made on a started container whose control endpoint finishes every
    call having printed ``printed``: the ports the calls were made on, and how many times
    the entry point was started."""
    launches: list[dict[str, Any]] = []
    _launching_silently(monkeypatch, launches)
    ports = _printing(monkeypatch, printed)
    docker = FakeGatewayDocker()
    control_port = _free_port()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": control_port}))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        code, out, err, _ = docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
    finally:
        docker.shutdown()
    assert (code, out, err) == (0, printed, "")
    return ports, len(launches)


def test_a_control_call_that_printed_no_status_is_handed_back_as_it_came(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reading of an answer is the harness's. One the double cannot read is not taken for
    # a lost port, and the harness has it as it came.
    ports, launches = _asked_once_with(monkeypatch, "neither a status nor a body")
    assert (len(ports), launches) == (1, 1)


def test_an_answer_that_is_no_object_is_handed_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    ports, launches = _asked_once_with(monkeypatch, "500\n[1, 2]")
    assert (len(ports), launches) == (1, 1)


def test_a_call_the_gateway_answered_with_success_is_never_taken_for_a_lost_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Whatever else such an answer says: a session was opened.
    taken = os.strerror(errno.EADDRINUSE)
    printed = "200\n" + json.dumps({"error": f"cannot listen on {CONTROL_HOST}:8080: {taken}"})
    ports, launches = _asked_once_with(monkeypatch, printed)
    assert (len(ports), launches) == (1, 1)


def test_a_container_started_again_says_what_it_says_where_it_said_it_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What a container says is kept in a file named for it. Started again, it goes on saying
    # there: a file named for none would be one that every container started again said in.
    launches: list[dict[str, Any]] = []
    sinks: list[Path] = []
    _launching_silently(monkeypatch, launches, sinks)
    proxy_port, control_port = _free_port(), _free_port()
    _answering(monkeypatch, _refused(proxy_port))
    docker = FakeGatewayDocker()
    try:
        _started(
            docker, json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
        )
        docker(["docker", "start", _NAME], _ENV, 30.0)
        docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        )
        assert len(launches) == 3
        assert sinks == [docker._scratch / f"{_NAME}.log"] * 3
    finally:
        docker.shutdown()


def test_what_a_container_told_to_die_says_is_kept_in_a_file_named_for_it_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinks: list[Path] = []

    def launch(command: list[str], **kwargs: Any) -> _Stopped:
        sinks.append(Path(kwargs["stdout"].name))
        return _Stopped(1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker(die_with="ValueError: told to die")
    try:
        _started(docker, json.dumps(_CONFIG))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert sinks == [docker._scratch / f"{_NAME}.log"]
    finally:
        docker.shutdown()


def test_a_control_call_whose_script_did_not_finish_is_handed_back_and_not_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gateway's refusal of a port it could not have comes from a call that finished. One
    # whose script did not finish, as against an endpoint that is not there, is the harness's
    # to read, and is not asked again.
    launches: list[dict[str, Any]] = []
    _launching_silently(monkeypatch, launches)
    complaint = "cannot reach the gateway's control endpoint: URLError\n"
    ports = _printing(monkeypatch, "", code=3, stderr=complaint)
    docker = FakeGatewayDocker()
    control_port = _free_port()
    try:
        _started(docker, json.dumps({**_CONFIG, "control_port": control_port}))
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert docker.stream(
            control_argv(_NAME, control_port, "POST"), _ENV, 10.0, control_stdin(_OPEN), 65536
        ) == (3, "", complaint, False)
    finally:
        docker.shutdown()
    assert ports == [control_port]
    assert len(launches) == 1


def test_what_a_container_said_is_read_as_utf8_whatever_the_host_s_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What an unnamed encoding is, the host's locale decides: under the C locale it is ASCII,
    # and UTF-8 text read as that turns into characters that are not there.
    if sys.flags.utf8_mode:
        pytest.skip("in UTF-8 mode an unnamed encoding is UTF-8")

    def launch(command: list[str], **kwargs: Any) -> _Stopped:
        kwargs["stdout"].write("é\n".encode())
        return _Stopped(1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    locale_was = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "C")
        docker = FakeGatewayDocker()
        try:
            _started(docker, json.dumps(_CONFIG))
            docker(["docker", "start", _NAME], _ENV, 30.0)
            assert docker.logs(_NAME) == "é\n"
        finally:
            docker.shutdown()
    finally:
        locale.setlocale(locale.LC_CTYPE, locale_was)


def test_the_wait_for_the_entry_point_s_words_is_up_at_its_fifth_second_and_not_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An entry point that never says it listens is answered for when the wait is up: at five
    # seconds, and not one look past them.
    clocks: list[_Clock] = []

    def launch(command: list[str], **kwargs: Any) -> _Silent:
        clock = _Clock(float("inf"), "", Path(kwargs["stdout"].name))
        clocks.append(clock)
        monkeypatch.setattr(fake_gateway_docker, "time", clock)
        return _Silent()

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    try:
        _started(docker, json.dumps(_CONFIG))
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert docker.alive(_NAME)
        assert clocks[0].now == 5.0
        assert len(clocks[0].sleeps) == 500
    finally:
        docker.shutdown()


def test_a_container_whose_process_stopped_is_given_its_ports_again_by_docker_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A port is looked at against the other containers. One whose process stopped, started
    # again by `docker start`, has the ports of its config again where nothing else has them:
    # a container restarted by docker keeps its own.
    launches: list[dict[str, Any]] = []

    def launch(command: list[str], **kwargs: Any) -> _Stopped:
        # The entry point stops at once, saying nothing: not for its port, so it is not
        # started again there, and its ports are nobody's again.
        launches.append(json.loads(kwargs["env"][CONFIG_ENV]))
        return _Stopped(1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    docker = FakeGatewayDocker()
    proxy_port, control_port = _free_port(), _free_port()
    config = json.dumps({**_CONFIG, "proxy_port": proxy_port, "control_port": control_port})
    try:
        _started(docker, config)
        docker(["docker", "start", _NAME], _ENV, 30.0)
        assert (launches[0]["proxy_port"], launches[0]["control_port"]) == (
            proxy_port,
            control_port,
        )
        assert not docker.alive(_NAME)
        assert docker(["docker", "start", _NAME], _ENV, 30.0) == (0, _NAME, "")
        assert len(launches) == 2
        assert (launches[1]["proxy_port"], launches[1]["control_port"]) == (
            proxy_port,
            control_port,
        )
    finally:
        docker.shutdown()


def test_every_call_is_kept_with_the_environment_it_was_given_and_its_stdin() -> None:
    # The tests read back what the harness asked for: the calls, the environment each was
    # given, and what each was given on its stdin, which is where a control call's body, and
    # so the token, travels.
    docker = FakeGatewayDocker(live=False)
    try:
        _started(docker, json.dumps(_CONFIG))
        env = {"PATH": "/the/harness's/path"}
        before = len(docker.calls)  # past the calls that made the container
        docker(["docker", "start", _NAME], env, 30.0)
        docker.stream(control_argv(_NAME, 8090, "POST"), env, 10.0, control_stdin(_OPEN), 4096)
        docker.stream(control_argv(_NAME, 8090, "GET"), env, 10.0, None, 4096)
        assert docker.calls[before:] == [
            ["docker", "start", _NAME],
            control_argv(_NAME, 8090, "POST"),
            control_argv(_NAME, 8090, "GET"),
        ]
        assert docker.call_envs[before:] == [env, env, env]
        assert docker.stdins[before:] == [None, control_stdin(_OPEN), None]
    finally:
        docker.shutdown()
