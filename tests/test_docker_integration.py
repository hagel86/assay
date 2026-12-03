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

import hashlib
import json
import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from assay.collect.environment import Recipe, build_recipe, lint_dockerfile
from assay.docker import DockerTestRunner, resolve_image_digest

IMAGE_TAG = "python:3.11-slim"
TIMEOUT = timedelta(minutes=5)
BASE_IMAGE_ENV = "ASSAY_TEST_BASE_IMAGE"  # e.g. busybox@sha256:<64 hex digits>; needs a shell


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


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
@pytest.mark.skipif(
    os.environ.get(BASE_IMAGE_ENV) is None,
    reason=f"{BASE_IMAGE_ENV} (a digest-pinned image with a shell) is not set",
)
def test_a_staged_context_builds_an_image_that_holds_no_test_file(tmp_path: Path) -> None:
    """The build context a run hands docker is the staged copy: a top-level ``tests`` and
    a nested ``pkg/tests`` are gone, every other file is kept. The recipe lists the
    context from inside the build into ``/seen.txt``; the built image must hold no test
    file."""
    root = tmp_path / "env"
    root.mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")
    (root / "pkg" / "tests").mkdir(parents=True)
    (root / "pkg" / "tests" / "test_y.py").write_text("def test_y(): ...\n", encoding="utf-8")
    (root / "keep.txt").write_text("kept\n", encoding="utf-8")
    text = (
        f"FROM {os.environ[BASE_IMAGE_ENV]}\n"
        "COPY . .\n"
        "RUN --mount=type=bind,source=.,target=/ctx ls -R /ctx > /seen.txt\n"
    )
    assert [f.rule for f in lint_dockerfile(text) if f.severity != "warning"] == [], text
    recipe = Recipe(
        path=root / "env.Dockerfile",
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )

    digest = build_recipe(recipe, "assay-staged-context")

    code, log = DockerTestRunner().run(digest, tmp_path, ["cat", "/seen.txt"], TIMEOUT)
    assert code == 0, log
    assert "keep.txt" in log
    assert "test_x" not in log and "test_y" not in log, log
