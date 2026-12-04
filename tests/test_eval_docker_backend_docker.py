"""Opt-in Docker integration tests for EV6c (deselected unless -m integration)."""

from __future__ import annotations

import os
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from assay.eval.sandbox.base import SandboxLimits, SandboxSpec
from assay.eval.sandbox.docker_backend import DockerBackend


@pytest.mark.integration
def test_docker_backend_isolation_no_network_no_host_home_no_root_write(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed")
    image = os.environ.get("ASSAY_TEST_BASE_IMAGE")
    if not image:
        pytest.skip("ASSAY_TEST_BASE_IMAGE (digest-pinned) is not set")

    work = tmp_path / "work"
    work.mkdir()
    sentinel = Path.home() / f".assay_ev6c_sentinel_{os.getpid()}"
    sentinel.write_text("host-only", encoding="utf-8")
    backend = DockerBackend()
    handle = backend.create(
        SandboxSpec(
            name="ev6c-integration",
            image=image,
            work_tree=work,
            input_files={"prompt.txt": b"check"},
            bundle=None,
            env={},
            limits=SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50),
        )
    )
    try:
        script = (
            "import socket, pathlib, sys; "
            "assert sys.stdin.read() == 'hello-stdin'; "
            f"assert not pathlib.Path({str(sentinel)!r}).exists();\n"
            "try:\n"
            "  socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
            "  raise SystemExit(2)\n"
            "except OSError:\n"
            "  pass\n"
            "try:\n"
            "  pathlib.Path('/etc/assay_probe').write_text('no')\n"
            "  raise SystemExit(3)\n"
            "except OSError:\n"
            "  pass\n"
            "pathlib.Path('/work/ok.txt').write_text('ok')\n"
        )
        res = backend.exec(
            handle,
            ["python3", "-c", script],
            stdin="hello-stdin",
            timeout=timedelta(seconds=30),
            max_output_bytes=65536,
        )
        assert res.exit_code == 0, res.stderr
        assert (work / "ok.txt").read_text(encoding="utf-8") == "ok"
    finally:
        backend.destroy(handle)
        sentinel.unlink(missing_ok=True)
