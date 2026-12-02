"""The docker ``TestRunner`` against a real daemon (COLLECTOR 5.4).

Skipped unless the docker CLI can reach its daemon: this is the one opt-in
integration test of the runner, marked ``integration`` so the default suite
(``addopts -m "not integration"``) never needs docker.

There is no literal ``python:3.11-slim@sha256:…`` pinned here: this test was
written on a machine without docker, so no digest could be recorded. The pin is
taken from the daemon itself instead — ``docker image inspect`` after a
best-effort pull — and everything after that point runs strictly by that digest,
which is what Assay pins anyway.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from assay.docker import DockerTestRunner, resolve_image_digest

IMAGE_TAG = "python:3.11-slim"
TIMEOUT = timedelta(minutes=5)


def docker_ready() -> bool:
    """Whether the docker CLI can reach its daemon."""
    if shutil.which("docker") is None:
        return False
    done = subprocess.run(["docker", "info", "--quiet"], capture_output=True, check=False)
    return done.returncode == 0


def pinned_reference() -> str:
    """``python@sha256:<manifest digest>`` as the daemon itself reports it."""
    subprocess.run(["docker", "pull", "--quiet", IMAGE_TAG], capture_output=True, check=False)
    done = subprocess.run(
        ["docker", "image", "inspect", IMAGE_TAG], capture_output=True, check=True
    )
    record = json.loads(done.stdout.decode())[0]
    digests = [entry.rpartition("@")[2] for entry in record.get("RepoDigests", [])]
    digests = [digest for digest in digests if digest.startswith("sha256:")]
    assert digests, f"the daemon reports no repo digest for {IMAGE_TAG}: {record}"
    return f"python@{digests[0]}"


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_pinned_python_image_runs_a_command_and_the_recorded_digest_matches_the_daemon(
    tmp_path: Path,
) -> None:
    reference = pinned_reference()
    digest = reference.rpartition("@")[2]

    assert resolve_image_digest(reference) == digest

    code, log = DockerTestRunner().run(reference, tmp_path, ["python", "-c", "print(1)"], TIMEOUT)
    assert code == 0, log
    assert "1" in log
