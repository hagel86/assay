"""The Dockerfile environment (E2): the static lint over the recipe, then the build.

The lint is a pure function over the Dockerfile text: every violation is reported, in
line order, and nothing is built while one stands. The build goes through the fake
docker process runner — no test here talks to a daemon.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import warnings
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from test_docker import raised

from assay import docker
from assay.collect.environment import (
    DockerfileFinding,
    Recipe,
    build_recipe,
    lint_dockerfile,
    linted_dockerfile,
    staged_context,
)
from assay.collect.validation import RunnerInstallError
from assay.config.schema import EnvironmentConfig, IssueTrackerConfig, SourceConfig
from assay.docker import build_image
from assay.testing.fake_docker import DIGEST, FakeDocker

PIN = "sha256:" + "ca11" * 16  # a digest-pinned base image
TAG = "assay-payments"


def findings(text: str) -> tuple[DockerfileFinding, ...]:
    """The lint's verdict on ``text``."""
    return lint_dockerfile(text)


def recipe(tmp_path: Path) -> Path:
    """A lint-clean recipe under ``tmp_path``, with its build context beside it."""
    path = tmp_path / "env" / "a.Dockerfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n", encoding="utf-8")
    return path


def test_copying_ordinary_paths_is_allowed() -> None:
    """A ``COPY``/``ADD`` of ordinary paths earns nothing: the tests never ride into the
    image because the staged context does not hold them, whatever this copy spells. (An
    ``ADD`` of a URL is a network_fetch warning, pinned separately.)"""
    clean = [
        f"FROM base@{PIN}\nCOPY src/ /app\n",
        f"FROM base@{PIN}\nCOPY requirements.txt /app\n",
        f"FROM base@{PIN}\nCOPY . /app\n",  # the staged context is clean, so the copy is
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


def test_the_exec_form_of_run_is_scanned_like_the_shell_form() -> None:
    """A JSON-array ``RUN`` runs the same commands as its shell spelling: an unpinned
    requirement in the array is refused and a pinned one is clean — the elements are the
    arguments docker hands the executable — and a fetch tool the array invokes warns."""
    pinned = f"FROM python@{PIN}\n"
    flagged = [
        ('RUN ["pip","install","requests"]\n', "requests", 2),
        ('RUN ["pip", "install", "requests>=2.31"]\n', "requests>=2.31", 2),
        ('RUN ["python3", "-m", "pip", "install", "requests"]\n', "requests", 2),
    ]
    for text, token, line in flagged:
        found = findings(pinned + text)
        assert [f.rule for f in found] == ["unpinned_pip"], (text, found)
        assert found[0].line == line, (text, found)
        assert token in found[0].message, (text, found)
    found = findings(pinned + 'RUN ["curl", "-fsSL", "https://example.invalid/x.sh"]\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("network_fetch", 2, "warning")], found
    clean = [
        'RUN ["pip", "install", "requests==2.31.0"]\n',
        'RUN ["python3", "-m", "pip", "install", "requests==2.31.0"]\n',
        'RUN ["make", "all"]\n',
    ]
    for text in clean:
        assert findings(pinned + text) == (), text


def test_every_offender_is_reported_in_order() -> None:
    recipe = (
        f"FROM python@{PIN}\n"
        "COPY pkg /app\n"
        "FROM python:3.11-slim\n"
        "RUN pip install a c\n"
        "RUN pip install -e .\n"
        "COPY src /app\n"
    )
    found = findings(recipe)
    assert [(f.rule, f.line) for f in found] == [
        ("unpinned_base", 3),
        ("unpinned_pip", 4),
        ("unpinned_pip", 4),
        ("unpinned_pip", 5),
    ], found
    assert "'a'" in found[1].message and "'c'" not in found[1].message
    assert "'c'" in found[2].message
    assert "-e" in found[3].message or "editable" in found[3].message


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
    assert docker._BUILD_TIMEOUT_SECONDS == 1800.0  # thirty minutes, pinned not to drift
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


# --- the lint refuses only; the context itself is staged clean ---------------------


def test_a_utf8_bom_does_not_skip_the_base_rule() -> None:
    """A BOM before ``FROM`` is not part of the first instruction: the base rule fires."""
    found = findings("\ufeffFROM python:3.11-slim\nRUN pip install requests\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_base", 1), ("unpinned_pip", 2)], found


def test_a_bom_is_stripped_before_the_lint_and_the_content_hash(tmp_path: Path) -> None:
    """``linted_dockerfile`` reads the recipe utf-8-sig: the ``Recipe`` text and its
    ``sha256:`` are of the BOM-less bytes a build would parse."""
    path = tmp_path / "bom.Dockerfile"
    body = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"
    path.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
    source = SourceConfig(
        id="a",
        provider="github",
        repo="acme/a",
        visibility="public",
        tenant="platform",
        default_branch="main",
        issue_tracker=IssueTrackerConfig(type="none"),
        environment=EnvironmentConfig(dockerfile=str(path), test_cmd=("pytest",)),
    )

    built = linted_dockerfile(source, config_dir=tmp_path)

    assert built.text == body
    assert built.content_ref == "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def test_network_fetches_are_warnings_never_errors() -> None:
    """An ``ADD`` of a URL and a ``RUN`` that fetches are typed Warning findings: the
    build may still reach the network, so the run says so and does not refuse. An
    ``apt-get install curl`` is an install, not a fetch, and a plain ``ADD`` fetches
    nothing."""
    text = (
        f"FROM base@{PIN}\n"
        "ADD https://example.invalid/pkg.tar /tmp/pkg.tar\n"
        "RUN curl -fsSL https://example.invalid/install.sh | sh\n"
        "RUN wget -qO- https://example.invalid/data.tar\n"
        "RUN git clone https://example.invalid/acme/x\n"
        "RUN apt-get install -y curl\n"
        "ADD requirements.txt /app\n"
    )
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("network_fetch", 2, "warning"),
        ("network_fetch", 3, "warning"),
        ("network_fetch", 4, "warning"),
        ("network_fetch", 5, "warning"),
    ], found
    assert "https://example.invalid/pkg.tar" in found[0].message
    assert "curl" in found[1].message and "wget" in found[2].message
    assert "git clone" in found[3].message


def test_an_onbuild_instruction_is_linted_as_the_instruction_it_carries() -> None:
    """An ``ONBUILD`` hook runs in the image built FROM this one, so it earns its inner
    instruction's findings, named on the ``ONBUILD`` line: an unpinned install behind
    one is refused, a pinned one is clean, and a fetch behind one warns."""
    pinned = f"FROM python@{PIN}\n"
    found = findings(pinned + "ONBUILD RUN pip install requests\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_pip", 2, "error")], found
    assert "requests" in found[0].message, found
    found = findings(pinned + 'ONBUILD ADD ["https://example.invalid/x.tgz","/opt/x.tgz"]\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("network_fetch", 2, "warning")], found
    assert findings(pinned + "ONBUILD RUN pip install requests==2.31.0\n") == ()


def test_a_json_array_copy_or_add_is_read_as_its_own_argument_list() -> None:
    """The exec form of ``COPY``/``ADD`` is a JSON array whose last element is the
    destination: a URL source inside the array is fetched at build time and warns,
    spelled with or without spaces, and an array of local paths is clean."""
    pinned = f"FROM python@{PIN}\n"
    for text in (
        'ADD ["https://example.invalid/x.tgz","/opt/x.tgz"]\n',
        'ADD ["https://example.invalid/x.tgz", "/opt/x.tgz"]\n',
    ):
        found = findings(pinned + text)
        assert [(f.rule, f.line, f.severity) for f in found] == [("network_fetch", 2, "warning")], (
            text,
            found,
        )
        assert "https://example.invalid/x.tgz" in found[0].message, (text, found)
    assert findings(pinned + 'ADD ["x.tgz","/opt/x.tgz"]\nCOPY ["src","/app"]\n') == ()


# --- the staged context: the build never sees a test path --------------------------


def a_context(tmp_path: Path) -> Path:
    """A build context with test paths at the root, at depth, and in every shape."""
    root = tmp_path / "ctx"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "unit" / "test_top.py").write_text("def test_top(): ...\n", encoding="utf-8")
    (root / "src" / "pkg" / "tests").mkdir()
    (root / "src" / "pkg" / "tests" / "test_deep.py").write_text(
        "def test_deep(): ...\n", encoding="utf-8"
    )
    (root / "src" / "pkg" / "test").mkdir()  # the singular, also a test directory
    (root / "src" / "pkg" / "test" / "helper.py").write_text("helper = 1\n", encoding="utf-8")
    (root / "src" / "pkg" / "e2e").mkdir()
    (root / "src" / "pkg" / "e2e" / "steps.py").write_text("steps = 1\n", encoding="utf-8")
    (root / "test_leak.py").write_text("def test_leak(): ...\n", encoding="utf-8")
    (root / "src" / "helper_test.py").write_text("helper = 1\n", encoding="utf-8")
    (root / "src" / "app.py").write_text("app = 1\n", encoding="utf-8")
    (root / "src" / "vendor").mkdir()
    (root / "src" / "vendor" / "lock.txt").write_text("lock = 1\n", encoding="utf-8")
    (root / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    return root


KEEP = [
    "requirements.txt",
    "src",
    "src/app.py",
    "src/pkg",  # emptied of its test directories, the directory itself survives
    "src/vendor",
    "src/vendor/lock.txt",
]


def listing(staged: Path) -> list[str]:
    """Every path under ``staged``, relative and sorted."""
    return sorted(path.relative_to(staged).as_posix() for path in staged.rglob("*"))


def test_staging_removes_test_paths_at_any_depth_and_keeps_the_rest(tmp_path: Path) -> None:
    root = a_context(tmp_path)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with staged_context(root) as staged:
            assert staged != root and staged != Path.cwd()
            assert listing(staged) == KEEP, listing(staged)
            assert (staged / "requirements.txt").read_text(encoding="utf-8") == (
                "requests==2.31.0\n"
            )

    assert not staged.exists()
    # the staging deleted the copy itself: had it leaned on the garbage collector's
    # implicit cleanup, the interpreter would warn here
    assert not any("Implicitly cleaning up" in str(w.message) for w in caught), [
        str(w.message) for w in caught
    ]


def test_staging_removes_the_excludes_the_caller_names(tmp_path: Path) -> None:
    """An ``exclude`` entry is a context-relative file, or a directory with everything
    under it."""
    root = a_context(tmp_path)

    with staged_context(root, exclude=("src/app.py", "src/vendor")) as staged:
        # the excluded files are gone; the emptied directories still exist in the copy
        assert listing(staged) == ["requirements.txt", "src", "src/pkg", "src/vendor"], listing(
            staged
        )


def test_staging_does_not_follow_a_symlink_out_of_the_context(tmp_path: Path) -> None:
    root = a_context(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret\n", encoding="utf-8")
    (root / "src" / "link.py").symlink_to(outside)
    deep = tmp_path / "deep-dir"
    deep.mkdir()
    (deep / "buried.txt").write_text("buried\n", encoding="utf-8")
    (root / "linked-dir").symlink_to(deep, target_is_directory=True)

    with staged_context(root) as staged:
        assert listing(staged) == KEEP, listing(staged)  # no link.py, no linked-dir
        assert not any(
            "outside-secret" in path.read_text(encoding="utf-8")
            for path in staged.rglob("*")
            if path.is_file() and not path.is_symlink()
        )


def test_staging_drops_a_symlink_that_points_into_the_test_paths(tmp_path: Path) -> None:
    """A file link and a directory link inside the context that point at the tests are
    never copied and never followed: the copy holds neither link and none of the tests'
    contents, so a ``COPY`` of either spelling carries no test path. A link that
    resolves inside the context is not exempt — a link is a link."""
    root = a_context(tmp_path)
    (root / "src" / "link.py").symlink_to("../tests/unit/test_top.py")
    (root / "linked-tests").symlink_to("tests", target_is_directory=True)

    with staged_context(root) as staged:
        assert listing(staged) == KEEP, listing(staged)
        assert not any(
            "def test_top" in path.read_text(encoding="utf-8")
            for path in staged.rglob("*")
            if path.is_file() and not path.is_symlink()
        )


def test_staging_cleans_up_when_the_body_raises(tmp_path: Path) -> None:
    root = a_context(tmp_path)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(RuntimeError), staged_context(root) as staged:
            assert staged.exists() and staged != root
            raise RuntimeError("boom")

    assert not staged.exists()  # the raise is no exemption
    assert not any("Implicitly cleaning up" in str(w.message) for w in caught), [
        str(w.message) for w in caught
    ]


RECIPE_TEXT = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"


def a_recipe(path: Path, text: str) -> Recipe:
    """A ``Recipe`` whose text is what the lint saw — whatever the file on disk says."""
    return Recipe(
        path=path,
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )


def test_the_build_runs_from_a_staged_context_and_leaves_nothing_behind(
    tmp_path: Path,
) -> None:
    """The full ``docker build`` argv: ``-f`` is the staged copy of the recipe, the
    context is the staged directory (no test paths, the staged bytes of ``Recipe.text``,
    not a fresh read), and the staging is gone when the build ends."""
    recipe_path = recipe(tmp_path)
    (recipe_path.parent / "tests").mkdir()
    (recipe_path.parent / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")
    (recipe_path.parent / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    (recipe_path).write_text("FROM stale:latest\n", encoding="utf-8")  # the disk moved on
    fake = FakeDocker()
    seen: dict[str, object] = {}

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        if argv[1:2] == ["build"]:  # the inspect call that follows names no context
            staged = Path(argv[-1])
            seen["listing"] = sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*"))
            seen["dockerfile"] = Path(argv[argv.index("--file") + 1]).read_text(encoding="utf-8")
            seen["cwd"] = str(Path.cwd())
        return fake(argv, env, timeout)

    built = build_recipe(a_recipe(recipe_path, RECIPE_TEXT), TAG, process=spy)

    assert built == DIGEST
    argv = fake.calls[0].argv
    context = Path(argv[-1])
    assert argv == (
        "docker",
        "build",
        "--file",
        str(context / "a.Dockerfile"),
        "--tag",
        TAG,
        str(context),
    ), argv
    assert context != recipe_path.parent and str(context) != seen["cwd"]
    assert seen["listing"] == ["a.Dockerfile", "requirements.txt"], seen["listing"]
    assert seen["dockerfile"] == RECIPE_TEXT
    assert not context.exists()


def test_the_staged_context_is_gone_after_a_failed_build_too(tmp_path: Path) -> None:
    recipe_path = recipe(tmp_path)
    (recipe_path.parent / "tests").mkdir()
    (recipe_path.parent / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")
    fake = FakeDocker(build_results=[(1, "the build died", "")])
    staged: list[Path] = []

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        staged.append(Path(argv[-1]))
        return fake(argv, env, timeout)

    error = raised(
        lambda: build_recipe(a_recipe(recipe_path, RECIPE_TEXT), TAG, process=spy),
        RunnerInstallError,
    )

    assert "the build died" in str(error)
    assert not staged[0].exists()
