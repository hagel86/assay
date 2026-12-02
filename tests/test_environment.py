"""The Dockerfile environment (E2): the static lint over the recipe, then the build.

The lint is a pure function over the Dockerfile text: every violation is reported, in
line order, and nothing is built while one stands. The build goes through the fake
docker process runner — no test here talks to a daemon.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_docker import raised

from assay import docker
from assay.collect.environment import DockerfileFinding, lint_dockerfile
from assay.collect.validation import RunnerInstallError
from assay.docker import build_image
from assay.testing.fake_docker import DIGEST, FakeDocker

PIN = "sha256:" + "ca11" * 16  # a digest-pinned base image
TAG = "assay-payments"


def findings(text: str, *, context_has_tests: bool = False) -> tuple[DockerfileFinding, ...]:
    """The lint's verdict on ``text``."""
    return lint_dockerfile(text, context_has_tests=context_has_tests)


def recipe(tmp_path: Path) -> Path:
    """A lint-clean recipe under ``tmp_path``, with its build context beside it."""
    path = tmp_path / "env" / "a.Dockerfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n", encoding="utf-8")
    return path


# --- the tests rule: no COPY/ADD of tests reaches the agent image -----------------


def test_copying_tests_is_refused_in_every_spelling() -> None:
    cases = [
        ("COPY tests /app\n", "tests", 2),
        ("COPY tests/ /app\n", "tests/", 2),
        ("COPY ./tests/ /app\n", "./tests/", 2),
        ("COPY ./tests/helpers /app\n", "./tests/helpers", 2),
        ("ADD tests/fixtures/small.tar /fixtures\n", "tests/fixtures/small.tar", 2),
        ("COPY --chown=1000:1000 tests /app\n", "tests", 2),
        ("COPY --from=builder tests /out\n", "tests", 2),
        ('COPY ["tests", "/app"]\n', "tests", 2),
        ('ADD ["tests/pkg", "/pkg"]\n', "tests/pkg", 2),
        ("COPY pkg \\\n     tests \\\n     /app\n", "tests", 3),
        ("copy tests /app\n", "tests", 2),
        ("ONBUILD COPY tests /app\n", "tests", 2),
        ("COPY foo/../tests /app\n", "foo/../tests", 2),
        ("COPY tests\n", "tests", 2),
    ]
    for text, token, line in cases:
        found = findings(f"FROM base@{PIN}\n{text}")
        assert [f.rule for f in found] == ["copy_tests"], (text, found)
        assert found[0].line == line, (text, found)
        assert token in found[0].message, (text, found)


def test_only_the_test_sources_are_named_on_a_multi_source_line() -> None:
    found = findings(f"FROM base@{PIN}\nCOPY src/ tests helpers/ /app\n")
    assert [(f.rule, f.line) for f in found] == [("copy_tests", 2)]
    assert "tests" in found[0].message


def test_copying_ordinary_paths_is_allowed() -> None:
    clean = [
        f"FROM base@{PIN}\nCOPY src/ /app\n",
        f"FROM base@{PIN}\nCOPY requirements.txt /app\n",
        f"FROM base@{PIN}\nADD https://example.com/pkg.tar /tmp/pkg.tar\n",
        f"FROM base@{PIN}\nCOPY --chown=1000:1000 src/ /app\n",
        f"FROM base@{PIN}\nCOPY --from=builder /out /app\n",
        f"FROM base@{PIN}\nCOPY /app tests\n",  # tests named as the destination, not a source
        f"FROM base@{PIN}\nCOPY Tests /app\n",  # paths are matched as written, case-sensitively
        f"# syntax=docker/dockerfile:1\nFROM base@{PIN}\n# COPY tests /app\nCOPY src /app\n",
        "",
        "\n\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_copying_the_whole_context_is_refused_only_when_it_holds_tests() -> None:
    recipe = f"FROM base@{PIN}\nCOPY . /app\n"
    assert findings(recipe) == (), recipe
    found = findings(recipe, context_has_tests=True)
    assert [(f.rule, f.line) for f in found] == [("copy_context", 2)]
    assert found[0].message, recipe
    found = findings(f"FROM base@{PIN}\nADD ./ /app\n", context_has_tests=True)
    assert [(f.rule, f.line) for f in found] == [("copy_context", 2)]


# --- the base rule: every FROM pins its image by digest ---------------------------


def test_an_unpinned_base_image_is_refused() -> None:
    cases = [
        ("FROM python:3.11-slim\n", "python:3.11-slim", 1),
        ("FROM python\n", "python", 1),
        ("FROM python:3.11\n", "python:3.11", 1),
        (f"FROM python@sha256:{'AB12' * 16}\n", None, 1),  # the hex is uppercase
        (f"FROM python@sha256:{'ab12' * 8}\n", None, 1),  # half the digest is missing
        ("FROM $BASE_IMAGE\n", "$BASE_IMAGE", 1),  # an ARG-substituted name proves nothing
        ("FROM ${BASE_IMAGE}\n", "${BASE_IMAGE}", 1),
        ("FROM python:3.11-slim AS build\n", "python:3.11-slim", 1),
        ("from python:3.11-slim\n", "python:3.11-slim", 1),
    ]
    for text, token, line in cases:
        found = findings(text)
        assert [f.rule for f in found] == ["unpinned_base"], (text, found)
        assert found[0].line == line, (text, found)
        if token is not None:
            assert token in found[0].message, (text, found)


def test_a_digest_pinned_base_is_allowed_in_every_spelling() -> None:
    clean = [
        f"FROM python@{PIN}\n",
        f"FROM python:3.11@{PIN}\n",  # a tag beside the digest: the digest wins
        f"FROM registry.example.com/acme/python@{PIN}\n",
        f"FROM --platform=linux/amd64 python@{PIN}\n",
        f"from python@{PIN}\n",  # the keyword is matched case-insensitively
        f"FROM python@{PIN} AS build\n",
        "FROM scratch\n",
        f"FROM {PIN}\n",  # a bare digest, no name
    ]
    for text in clean:
        assert findings(text) == (), text


def test_a_reference_to_an_earlier_stage_is_allowed_and_stage_names_are_exact() -> None:
    both = f"FROM python@{PIN} AS builder\nFROM builder AS inner\nCOPY --from=inner /out /app\n"
    assert findings(both) == (), both
    # stage names are matched as written: a case difference is not the stage
    assert [f.rule for f in findings(f"FROM python@{PIN} AS builder\nFROM Builder\n")] == [
        "unpinned_base"
    ]
    # a stage only counts once it has been declared
    assert [f.rule for f in findings("FROM builder\n")] == ["unpinned_base"]


# --- the pip rule: every installed requirement is pinned exactly -------------------


def test_an_unpinned_pip_requirement_is_refused() -> None:
    cases = [
        ("RUN pip install requests\n", "requests", 2),
        ("RUN python -m pip install requests\n", "requests", 2),
        ("RUN python3 -m pip install requests\n", "requests", 2),
        ("RUN pip3 install requests\n", "requests", 2),
        ("RUN pip install --no-cache-dir -U requests\n", "requests", 2),
        ("RUN pip install --upgrade pip\n", "pip", 2),
        ("RUN pip install requests>=2.31\n", "requests>=2.31", 2),
        ("RUN pip install requests~=2.31.0\n", "requests~=2.31.0", 2),
        ("RUN pip install requests==2.*\n", None, 2),  # a wildcard is not an exact pin
        ("RUN pip install git+https://github.com/acme/x\n", None, 2),
        ("RUN pip install https://example.com/x.whl\n", None, 2),
        ("RUN pip install .\n", None, 2),
        ("RUN pip install -e .\n", None, 2),
        ("RUN pip install -r requirements.txt\n", "requirements.txt", 2),
        ("RUN pip install --requirement requirements.txt\n", "requirements.txt", 2),
        ('RUN sh -c "pip install requests"\n', "requests", 2),
        ("RUN apt-get update && pip install requests\n", "requests", 2),
        ("RUN pip install \\\n    requests\n", "requests", 3),
    ]
    for text, token, line in cases:
        found = findings(f"FROM python@{PIN}\n{text}")
        assert [f.rule for f in found] == ["unpinned_pip"], (text, found)
        assert found[0].line == line, (text, found)
        if token is not None:
            assert token in found[0].message, (text, found)


def test_an_exactly_pinned_requirement_and_hash_lockfiles_are_allowed() -> None:
    clean = [
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n",
        f"FROM python@{PIN}\nRUN pip install --no-cache-dir requests==2.31.0\n",
        f"FROM python@{PIN}\nRUN pip install 'requests[security]==2.31.0'\n",
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0 --hash=sha256:{PIN[7:]}\n",
        f"FROM python@{PIN}\nRUN python -m pip install a==1.0 b==2.0\n",
        f"FROM python@{PIN}\nRUN pip install --require-hashes -r requirements.txt\n",
        f"FROM python@{PIN}\nRUN pip install -r requirements.txt --require-hashes\n",
        f"FROM python@{PIN}\nRUN apt-get install -y curl\n",
        f"FROM python@{PIN}\nRUN pip --version\n",
        f"FROM python@{PIN}\nRUN pip install --index-url https://pypi.invalid/simple x==1.0\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_every_offender_is_reported_in_order() -> None:
    recipe = (
        f"FROM python@{PIN}\n"
        "COPY tests /app\n"
        "FROM python:3.11-slim\n"
        "RUN pip install a c\n"
        "RUN pip install -e .\n"
        "COPY pkg /app\n"
    )
    found = findings(recipe)
    assert [(f.rule, f.line) for f in found] == [
        ("copy_tests", 2),
        ("unpinned_base", 3),
        ("unpinned_pip", 4),
        ("unpinned_pip", 4),
        ("unpinned_pip", 5),
    ], found
    assert "'a'" in found[2].message and "'c'" not in found[2].message
    assert "'c'" in found[3].message
    assert "-e" in found[4].message or "editable" in found[4].message


# --- the build: docker build, then the digest read back and pinned -----------------


def test_a_built_image_is_pinned_by_the_digest_read_back_from_the_daemon(
    tmp_path: Path,
) -> None:
    fake = FakeDocker()

    digest = build_image(recipe(tmp_path), tmp_path / "env", TAG, process=fake)

    assert digest == DIGEST
    assert len(fake.calls) == 2, f"expected a build and an inspect, got {fake.calls}"
    assert fake.calls[0].argv == (
        "docker",
        "build",
        "--file",
        str(tmp_path / "env" / "a.Dockerfile"),
        "--tag",
        TAG,
        str(tmp_path / "env"),
    )
    assert fake.calls[1].argv == ("docker", "image", "inspect", TAG)


def test_the_build_gets_the_scrubbed_child_env_and_its_own_time_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_TOKEN_A", "ghp_build-secret-value")
    fake = FakeDocker()

    build_image(recipe(tmp_path), tmp_path / "env", TAG, process=fake)

    assert len(fake.calls) == 2, f"expected a build and an inspect, got {fake.calls}"
    call = fake.calls[0]
    assert call.timeout == docker._BUILD_TIMEOUT_SECONDS
    assert set(call.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}
    assert not any(name.startswith("ASSAY_") for name in call.env)
    assert "ghp_build-secret-value" not in json.dumps(call.env)


def test_a_failed_build_raises_env_install_with_the_tail_of_the_log(tmp_path: Path) -> None:
    lines = [f"step {number}: compiled" for number in range(1, 61)]
    fake = FakeDocker(build_results=[(1, "\n".join(lines), "the command exited 1")])

    error = raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=fake),
        RunnerInstallError,
    )

    message = str(error)
    assert "the command exited 1" in message
    # the 40-line tail counts the merged log, stderr's last line included
    assert "step 22: compiled" in message and "step 60: compiled" in message
    assert "step 21: compiled" not in message, message[:200]
    # no inspect after a failed build
    assert [call.argv[1] for call in fake.calls] == ["build"]


def test_a_very_long_tail_is_bounded_in_characters_too(tmp_path: Path) -> None:
    lines = [f"head-{number}-" + "x" * 993 for number in range(1, 11)]  # 10 KiB of log
    fake = FakeDocker(build_results=[(1, "\n".join(lines), "")])

    error = raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=fake),
        RunnerInstallError,
    )

    message = str(error)
    assert "head-1-" not in message, len(message)  # the head of the tail was cut away
    assert lines[-1][-50:] in message


def test_a_secret_in_the_build_log_is_scrubbed_from_the_failure(tmp_path: Path) -> None:
    fake = FakeDocker(
        build_results=[(1, "RUN echo ghp_build-secret-value", "error: ghp_build-secret-value")]
    )

    error = raised(
        lambda: build_image(
            recipe(tmp_path),
            tmp_path / "env",
            TAG,
            process=fake,
            secrets=("ghp_build-secret-value",),
        ),
        RunnerInstallError,
    )

    assert "ghp_build-secret-value" not in str(error)
    assert "***" in str(error)


def test_a_build_that_runs_out_of_time_or_cannot_start_is_env_install(tmp_path: Path) -> None:
    timeout = FakeDocker(build_results=[subprocess.TimeoutExpired(cmd="docker", timeout=1.0)])
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=timeout),
        RunnerInstallError,
    )
    dead = FakeDocker(build_results=[OSError("no such executable")])
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=dead),
        RunnerInstallError,
    )


def test_an_inspect_that_answers_nothing_usable_refuses_the_build(tmp_path: Path) -> None:
    failed = FakeDocker(inspect_results=[(1, "", "no such image: assay-payments")])
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=failed),
        RunnerInstallError,
    )
    gibberish = FakeDocker(inspect_results=[(0, "not json at all", "")])
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=gibberish),
        RunnerInstallError,
    )
    no_id = FakeDocker(
        inspect_results=[
            (0, json.dumps([{"RepoDigests": [f"registry.invalid/x@{DIGEST}"]}]), ""),
        ]
    )
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=no_id),
        RunnerInstallError,
    )
    unpinned = FakeDocker(inspect_id=TAG)  # an Id that is not a sha256 digest
    raised(
        lambda: build_image(recipe(tmp_path), tmp_path / "env", TAG, process=unpinned),
        RunnerInstallError,
    )


def test_a_digest_with_trailing_garbage_is_not_a_pin() -> None:
    assert [f.rule for f in findings(f"FROM python@{PIN}extra\n")] == ["unpinned_base"]
    assert [f.rule for f in findings(f"FROM python@sha256:{PIN[7:]}zz\n")] == ["unpinned_base"]


def test_a_stage_declared_with_a_lowercase_as_is_a_stage() -> None:
    assert findings(f"FROM python@{PIN} as builder\nFROM builder\n") == ()


def test_commands_after_the_install_are_not_requirements() -> None:
    clean = [
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0 && apt-get install -y curl\n",
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0 || echo fallen\n",
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0; pip install numpy==2.1.0\n",
    ]
    for text in clean:
        assert findings(text) == (), text
