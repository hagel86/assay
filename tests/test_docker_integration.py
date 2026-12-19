"""The docker ``TestRunner`` against a real daemon (COLLECTOR 5.4).

Skipped unless the docker CLI can reach its daemon: these are the opt-in
integration tests of the runner, marked ``integration`` so the default suite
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
from assay.docker import DockerTestRunner, freeze_output, overlay_install, resolve_image_digest

IMAGE_TAG = "python:3.11-slim"
TIMEOUT = timedelta(minutes=5)
BASE_IMAGE_ENV = "ASSAY_TEST_BASE_IMAGE"  # e.g. busybox@sha256:<64 hex digits>; needs a shell


def docker_ready() -> bool:
    """Whether the docker CLI can reach its daemon."""
    if shutil.which("docker") is None:
        return False
    # A call every docker CLI has, which exits 0 when the daemon answers and not when it does
    # not. (`docker info --quiet` is no call at all: unknown flag, exit 125.)
    done = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        check=False,
    )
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


# A docker CLI on the PATH of the test's process: one that answers `version`, and refuses
# every other call as the real one refuses a flag it does not have (29.8.2: `docker info
# --quiet` is "unknown flag: --quiet", exit 125), or one that answers nothing.
_ANSWERING = """\
#!/bin/sh
case "$1 $2" in
  "version --format") echo "29.8.2"; exit 0;;
esac
echo "docker: '$2' is not a docker command. See 'docker --help'" >&2
exit 125
"""
_SILENT = "#!/bin/sh\nexit 1\n"


def _docker_on_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str) -> None:
    bin = tmp_path / "bin"
    bin.mkdir(exist_ok=True)
    (bin / "docker").write_text(script, encoding="utf-8")
    (bin / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin))


def test_docker_is_there_when_a_cli_on_the_path_answers_for_its_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Written on a machine without docker, the readiness check asked for `docker info --quiet`,
    # which no docker CLI has: on every daemon it said "docker is not available", and neither
    # test below could ever run.
    _docker_on_the_path(monkeypatch, tmp_path, _ANSWERING)

    assert docker_ready() is True


def test_docker_is_not_there_when_the_cli_answers_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _docker_on_the_path(monkeypatch, tmp_path, _SILENT)

    assert docker_ready() is False


def test_docker_is_not_there_when_no_cli_is_on_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    assert docker_ready() is False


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


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
@pytest.mark.skipif(
    os.environ.get(BASE_IMAGE_ENV) is None,
    reason=f"{BASE_IMAGE_ENV} (a digest-pinned image with a shell) is not set",
)
def test_a_setup_container_is_committed_and_a_container_of_the_committed_digest_reads_its_file(
    tmp_path: Path,
) -> None:
    """A staged recipe is built, a setup in a container of the built digest writes a file
    outside the mounted tree, the container is committed, and a second container of the
    committed digest — run by digest — reads it. The overlay container is gone after."""
    before = subprocess.run(
        ["docker", "ps", "-a", "-q"], capture_output=True, text=True, check=False
    ).stdout
    text = f"FROM {os.environ[BASE_IMAGE_ENV]}\nRUN true\n"
    assert [f.rule for f in lint_dockerfile(text) if f.severity != "warning"] == [], text
    recipe = Recipe(
        path=tmp_path / "env" / "env.Dockerfile",
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )

    built = build_recipe(recipe, "assay-overlay-integration")
    assert built.startswith("sha256:")

    committed = overlay_install(
        built,
        tmp_path,
        ["sh", "-c", "printf from-setup > /made-by-setup.txt"],
        "assay-overlay-committed",
        timeout=TIMEOUT,
    )

    assert committed.startswith("sha256:") and committed != built
    runner = DockerTestRunner()
    code, log = runner.run(committed, tmp_path, ["cat", "/made-by-setup.txt"], TIMEOUT)
    assert code == 0, log
    assert "from-setup" in log
    after = subprocess.run(
        ["docker", "ps", "-a", "-q"], capture_output=True, text=True, check=False
    ).stdout
    assert after == before, "the overlay container outlived the call"


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
@pytest.mark.skipif(
    os.environ.get(BASE_IMAGE_ENV) is None,
    reason=f"{BASE_IMAGE_ENV} (a digest-pinned image with a shell) is not set",
)
def test_a_build_with_a_mirror_passes_the_prefix_and_the_image_holds_it(tmp_path: Path) -> None:
    text = (
        f"FROM {os.environ[BASE_IMAGE_ENV]}\n"
        "ARG ASSAY_MIRROR\n"
        "RUN printf \"$ASSAY_MIRROR\" > /mirror.txt\n"
    )
    assert [f.rule for f in lint_dockerfile(text) if f.severity != "warning"] == [], text
    recipe = Recipe(
        path=tmp_path / "env" / "env.Dockerfile",
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )
    mirror = "https://mirror.example.invalid/"

    built = build_recipe(recipe, "assay-mirror-integration", mirror=mirror)

    code, log = DockerTestRunner().run(built, tmp_path, ["cat", "/mirror.txt"], TIMEOUT)
    assert code == 0, log
    assert mirror in log, log


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
@pytest.mark.skipif(
    os.environ.get(BASE_IMAGE_ENV) is None,
    reason=f"{BASE_IMAGE_ENV} (a digest-pinned image with a shell) is not set",
)
def test_a_freeze_command_s_output_is_what_the_call_answers(tmp_path: Path) -> None:
    text = f"FROM {os.environ[BASE_IMAGE_ENV]}\nRUN true\n"
    assert [f.rule for f in lint_dockerfile(text) if f.severity != "warning"] == [], text
    recipe = Recipe(
        path=tmp_path / "env" / "env.Dockerfile",
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )
    built = build_recipe(recipe, "assay-freeze-integration")

    code, stdout = freeze_output(
        built, tmp_path, ["sh", "-c", "printf frozen-lock-bytes"], timeout=TIMEOUT
    )

    assert code == 0
    assert stdout == "frozen-lock-bytes"
