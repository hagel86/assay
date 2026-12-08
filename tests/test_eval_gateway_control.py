"""How the harness talks to the control endpoint of a gateway container (EV14b, option B).

The script is the one the harness runs in the container. Here it is run by this interpreter,
against the real endpoint started beside it, so that what is tested is what the harness
will run, not a copy of it.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

import pytest

from assay.eval.gateway_serve import CONTROL_HOST, serve
from assay.eval.gateway_service import parse_config
from assay.eval.sandbox.gateway_control import (
    ControlError,
    control_argv,
    control_stdin,
    read_control,
)

_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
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
_PATH = {"PATH": os.environ.get("PATH", "")}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((CONTROL_HOST, 0))
        return int(probe.getsockname()[1])


def _call(
    port: int,
    method: str,
    *,
    path: str = "/session",
    body: object | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """One control call, as the harness makes it in the container: the same argv after ``-c``."""
    argv = control_argv("assay-eval-gw-test", port, method, path=path)
    return subprocess.run(
        [sys.executable, *argv[argv.index("-c") :]],
        input=control_stdin(body),
        capture_output=True,
        text=True,
        env=_PATH if env is None else env,
        timeout=60,
        check=False,
    )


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


def test_the_script_makes_the_call_and_says_what_came_back() -> None:
    running = serve(parse_config(_CONFIG))
    port = int(running.server_address[1])
    try:
        done = _call(port, "GET")
        assert done.returncode == 0, done.stderr
        assert read_control(done.returncode, done.stdout, done.stderr) == (200, {"open": False})

        done = _call(port, "POST", body=_OPEN)
        status, opened = read_control(done.returncode, done.stdout, done.stderr)
        assert status == 200
        assert set(opened) == {"base_url", "placeholder"}
        assert _proxy_status(opened["base_url"], None) == 401

        done = _call(port, "GET")
        status, state = read_control(done.returncode, done.stdout, done.stderr)
        assert status == 200 and state["open"] is True
        assert [(d["status"], d["reason"]) for d in state["denials"]] == [(401, "bad_credential")]

        done = _call(port, "POST", body=_OPEN)
        assert read_control(done.returncode, done.stdout, done.stderr)[0] == 409
        done = _call(port, "GET", path="/nowhere")
        assert read_control(done.returncode, done.stdout, done.stderr)[0] == 404
    finally:
        running.shutdown()
        running.server_close()


def test_the_call_carries_its_token_on_stdin_and_in_no_argv() -> None:
    argv = control_argv("assay-eval-gw-1", 8090, "POST")
    assert argv[:5] == ["docker", "exec", "-i", "assay-eval-gw-1", "python"]
    assert argv[5:9] == ["-P", "-s", "-B", "-c"]
    assert _TOKEN not in " ".join(argv)
    assert json.loads(control_stdin(_OPEN) or "") == _OPEN
    assert _TOKEN in (control_stdin(_OPEN) or "")
    assert control_stdin(None) is None


def test_no_proxy_comes_between_whatever_the_environment_says() -> None:
    running = serve(parse_config(_CONFIG))
    port = int(running.server_address[1])
    dead = "http://127.0.0.1:9"
    env = {
        **_PATH,
        "http_proxy": dead,
        "HTTP_PROXY": dead,
        "all_proxy": dead,
        "ALL_PROXY": dead,
    }
    try:
        # The proof that this environment is one a proxy-honouring request would fail in.
        honoured_request = (
            "import urllib.request\n"
            f"urllib.request.urlopen('http://127.0.0.1:{port}/session', timeout=10)\n"
        )
        honoured = subprocess.run(
            [sys.executable, "-c", honoured_request],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert honoured.returncode != 0
        assert "URLError" in honoured.stderr
        done = _call(port, "GET", env=env)
        assert done.returncode == 0, done.stderr
        assert read_control(done.returncode, done.stdout, done.stderr) == (200, {"open": False})
    finally:
        running.shutdown()
        running.server_close()


def test_an_endpoint_that_is_not_there_is_said_so() -> None:
    done = _call(_free_port(), "GET")
    assert done.returncode == 3
    assert done.stdout == ""
    assert "cannot reach the gateway's control endpoint" in done.stderr
    with pytest.raises(ControlError, match="cannot reach the gateway's control endpoint"):
        read_control(done.returncode, done.stdout, done.stderr)


def test_read_control_believes_only_a_script_that_finished_and_said_a_status() -> None:
    placeholder = "a-placeholder-that-must-not-be-repeated-0123456789"
    assert read_control(0, "200\n" + json.dumps({"open": False}), "") == (200, {"open": False})
    assert read_control(0, '500\n{"error": "no token"}', "") == (500, {"error": "no token"})
    # Nothing came back that can be read: said so, and the stdout is never repeated.
    for code, out, err, why in [
        (None, "", "", "time box"),
        (125, "", "docker: Error response from daemon: container is not running", "not running"),
        (0, "not a status\n", "", "no status"),
        (0, "", "", "no status"),
        (0, "200\nnot json", "", "not JSON"),
        (0, "garbage " + placeholder, "", "no status"),
    ]:
        with pytest.raises(ControlError, match=why) as caught:
            read_control(code, out, err)
        assert placeholder not in str(caught.value)


def test_a_call_that_ran_out_of_its_time_box_is_raised_as_a_class_of_its_own() -> None:
    # The harness asks again for a read that ran out of its time box, and for nothing else
    # that came back wrongly. So that one is raised as a class of its own, under the rest: a
    # container that is not running, or a reply that cannot be read, is final.
    with pytest.raises(ControlError, match="time box") as over:
        read_control(None, "", "")
    assert type(over.value) is not ControlError, type(over.value)
    for code, out, err in [
        (125, "", "docker: Error response from daemon: container is not running"),
        (0, "not a status\n", ""),
        (0, "200\nnot json", ""),
    ]:
        with pytest.raises(ControlError) as caught:
            read_control(code, out, err)
        assert type(caught.value) is ControlError, (code, out, type(caught.value))
