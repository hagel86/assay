"""What the gateway's container is handed to run with: this package and what it imports (EV14b)."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

import assay
from assay.eval.gateway_serve import CONTROL_HOST
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.gateway_payload import (
    PAYLOAD_DIR,
    THIRD_PARTY_IMPORTS,
    stage_gateway_payload,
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
# How the container runs the entry point. ``-S`` leaves site-packages out, so the payload
# on ``PYTHONPATH`` and the standard library are all there is to import from.
_RUN = ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")
_PATH = {"PATH": os.environ.get("PATH", "")}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((CONTROL_HOST, 0))
        return int(probe.getsockname()[1])


def _control(port: int, method: str, body: object = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    conn = http.client.HTTPConnection(CONTROL_HOST, port, timeout=10)
    try:
        conn.request(method, "/session", body=data, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        reply = response.read()
        return response.status, json.loads(reply) if reply else None
    finally:
        conn.close()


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


def test_the_payload_is_this_package_and_what_it_imports_as_source(tmp_path: Path) -> None:
    payload = stage_gateway_payload(tmp_path / "stage")
    assert payload == tmp_path / "stage" / PAYLOAD_DIR
    for source in (
        "assay/eval/gateway_serve.py",
        "assay/eval/gateway_service.py",
        "assay/eval/gateway.py",
        "assay/config/redact.py",
    ):
        assert (payload / source).is_file(), source
    for name in THIRD_PARTY_IMPORTS:
        assert (payload / name / "__init__.py").is_file(), name
    assert sorted(path.name for path in payload.iterdir()) == [
        "assay",
        *sorted(THIRD_PARTY_IMPORTS),
    ]
    # Source only. Compiled files are built for the harness's host, not for the container.
    assert not list(payload.rglob("__pycache__"))
    assert not list(payload.rglob("*.pyc"))
    assert not list(payload.rglob("*.so"))
    assert not list(payload.rglob("*.pyd"))


def test_the_payload_is_staged_from_where_the_package_says_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `assay.__file__` is the one place staging looks for the package. conftest leans on
    # that under mutmut (see serve_the_unmutated_package), so it is said here.
    elsewhere = tmp_path / "elsewhere" / "assay" / "__init__.py"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("VERSION = 'elsewhere'\n", encoding="utf-8")
    monkeypatch.setattr(assay, "__file__", str(elsewhere))

    payload = stage_gateway_payload(tmp_path / "stage")

    assert (payload / "assay" / "__init__.py").read_text(encoding="utf-8") == (
        "VERSION = 'elsewhere'\n"
    )


def test_staging_never_merges_into_a_payload_that_is_already_there(tmp_path: Path) -> None:
    stage_gateway_payload(tmp_path / "stage")
    stale = tmp_path / "stage" / PAYLOAD_DIR / "assay" / "eval" / "left_over.py"
    stale.write_text("raise ImportError('a file from an earlier payload')\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        stage_gateway_payload(tmp_path / "stage")
    assert stale.read_text(encoding="utf-8").startswith("raise ImportError")


def test_nothing_third_party_but_what_is_declared_is_what_the_entry_point_imports() -> None:
    # Asked of a fresh interpreter, so that nothing the test session imported counts. Only
    # modules that are source files count: the payload has no compiled files, and a module
    # that exists only inside one of those never loads in the container.
    asked = (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "import assay.eval.gateway_serve\n"
        "loaded = [[name, getattr(sys.modules[name], '__file__', None) or '']\n"
        "         for name in set(sys.modules) - before]\n"
        "print(json.dumps(loaded))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", asked],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env=_PATH,
    )
    roots = {
        name.partition(".")[0] for name, file in json.loads(done.stdout) if file.endswith(".py")
    }
    third_party = roots - set(sys.stdlib_module_names) - {"assay"}
    # If this fails, a module the gateway now imports is missing from THIRD_PARTY_IMPORTS,
    # and the container would start without it.
    assert third_party == set(THIRD_PARTY_IMPORTS) == {"yaml"}


def test_a_stock_python_runs_the_entry_point_from_the_payload_and_nothing_else(
    tmp_path: Path,
) -> None:
    payload = stage_gateway_payload(tmp_path / "stage")
    port = _free_port()
    env = {
        **_PATH,
        "PYTHONPATH": str(payload),
        CONFIG_ENV: json.dumps({**_CONFIG, "control_port": port}),
    }
    process = subprocess.Popen(
        [sys.executable, *_RUN],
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
                    pytest.fail("the entry point never answered from the payload")
                time.sleep(0.05)
        # The proxy is up where asked and refuses a request with no credential, as itself.
        assert _proxy_status(opened["base_url"], None) == 401
        status, state = _control(port, "GET")
        assert status == 200 and state["open"] is True
        assert [(d["status"], d["reason"]) for d in state["denials"]] == [(401, "bad_credential")]
    finally:
        process.terminate()
        out, err = process.communicate(timeout=10)
    assert "No module named" not in out + err
    assert _TOKEN not in out + err

    # That it is the payload doing it: with nothing on the path, the same command cannot
    # so much as find the package.
    empty = tmp_path / "empty"
    empty.mkdir()
    refused = subprocess.run(
        [sys.executable, *_RUN],
        env={**_PATH, "PYTHONPATH": str(empty), CONFIG_ENV: json.dumps(_CONFIG)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert refused.returncode != 0
    assert "No module named 'assay'" in refused.stderr
