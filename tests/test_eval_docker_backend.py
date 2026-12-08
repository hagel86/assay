"""Acceptance tests for EV6b: Docker backend argv, mounts, env allowlist, limits."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from assay.docker import DockerLimits, DockerTestRunner, pinned_ref
from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressRule,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.docker_backend import agent_argv

_DIGEST = "sha256:" + "a" * 64
_LIMITS = SandboxLimits(cpus=2.0, memory_mb=4096, pids=512, tmp_mb=512, max_tree_mb=500)


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


def _spec(tmp_path: Path, **overrides: object) -> SandboxSpec:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    kwargs: dict[str, object] = {
        "name": "assay-eval-1",
        "image": _DIGEST,
        "work_tree": work,
        "input_files": {"prompt.txt": b"fix"},
        "bundle": bundle,
        "env": {"CUSTOM_VAR": "hello"},
        "limits": _LIMITS,
        "egress": (),
        "credentials": (),
    }
    kwargs.update(overrides)
    return SandboxSpec(**kwargs)  # type: ignore[arg-type]


def test_agent_argv_has_hardening_limits_tmpfs_and_exact_mounts(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    argv, _ = agent_argv(spec, in_dir, "assay-eval-test", cmd=("/opt/harness/bin/a", "--go"))

    assert argv[:2] == ("docker", "run")
    assert _flag_values(argv, "--network") == ["none"]
    assert _flag_values(argv, "--cap-drop") == ["ALL"]
    assert _flag_values(argv, "--security-opt") == ["no-new-privileges"]
    assert _flag_values(argv, "--pids-limit") == ["512"]
    assert _flag_values(argv, "--cpus") == ["2.0"]
    assert _flag_values(argv, "--memory") == ["4096m"]
    assert _flag_values(argv, "--memory-swap") == ["4096m"]
    assert _flag_values(argv, "--pull") == ["never"]
    assert _flag_values(argv, "--user") == [f"{os.getuid()}:{os.getgid()}"]
    assert "--init" in argv
    assert any(v.startswith("/tmp:rw,size=512m") for v in _flag_values(argv, "--tmpfs"))
    assert _DIGEST in argv
    assert argv[-2:] == ("/opt/harness/bin/a", "--go")

    mounts = _flag_values(argv, "-v")
    assert mounts == [
        f"{spec.work_tree}:/work:rw",
        f"{in_dir}:/assay/in:ro",
        f"{spec.bundle}:/opt/harness:ro",
    ]


def test_agent_argv_strips_host_secrets_and_scrubs_image_credential_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_FOR_TEST", "top-secret-value")
    spec = _spec(tmp_path, bundle=None)
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    argv, child_env = agent_argv(
        spec,
        in_dir,
        "assay-eval-env",
        image_env={
            "LEAKED_FROM_IMAGE": "sk-ant-api03-ImageSecret987654321",
            "CLAUDE_CODE_OAUTH_TOKEN": "baked-in",
            "SAFE_IMAGE_VAR": "1",
        },
        env_overrides={"CLAUDE_CODE_OAUTH_TOKEN": "placeholder-xyz"},
    )
    assert "SECRET_FOR_TEST" not in child_env
    assert set(child_env).issubset({"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"})
    env_flags = _flag_values(argv, "-e")
    assert all("SECRET_FOR_TEST" not in item for item in env_flags)
    assert "LEAKED_FROM_IMAGE=" in env_flags
    assert "CLAUDE_CODE_OAUTH_TOKEN=placeholder-xyz" in env_flags
    assert "CUSTOM_VAR=hello" in env_flags


def test_egress_is_refused_on_a_container_that_is_given_no_network(tmp_path: Path) -> None:
    # Only a network of the trial's own, with the gateway on it, can carry egress
    # (EV14b); a `docker run` on `--network none` with an egress spec is a mistake.
    spec = _spec(
        tmp_path,
        egress=(EgressRule(host="api.anthropic.com", port=443),),
        credentials=(
            CredentialBinding(
                name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=("api.anthropic.com",)
            ),
        ),
    )
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    with pytest.raises(BackendUnsupported):
        agent_argv(spec, in_dir, "assay-eval-egress")


def test_docker_test_runner_hardening_and_limits_are_opt_in(tmp_path: Path) -> None:
    recorded: list[tuple[list[str], Mapping[str, str]]] = []

    def fake_proc(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = timeout
        recorded.append((list(argv), env))
        return (0, '{"tests": []}', "")

    assert pinned_ref(_DIGEST) == (_DIGEST, _DIGEST)

    default_runner = DockerTestRunner(process=fake_proc)
    default_runner.run(_DIGEST, tmp_path, ("pytest",), timedelta(seconds=10))
    plain_argv = recorded[0][0]
    assert "--cap-drop" not in plain_argv
    assert "--user" not in plain_argv
    assert "--cpus" not in plain_argv

    hardened = DockerTestRunner(
        process=fake_proc,
        harden=True,
        limits=DockerLimits(cpus=2.0, memory_mb=2048, pids=256),
    )
    hardened.run(_DIGEST, tmp_path, ("pytest",), timedelta(seconds=10))
    h_argv = recorded[1][0]
    assert _flag_values(h_argv, "--cap-drop") == ["ALL"]
    assert _flag_values(h_argv, "--security-opt") == ["no-new-privileges"]
    assert _flag_values(h_argv, "--user") == [f"{os.getuid()}:{os.getgid()}"]
    assert _flag_values(h_argv, "--pids-limit") == ["256"]
    assert "--init" in h_argv
    assert _flag_values(h_argv, "--cpus") == ["2.0"]
    assert _flag_values(h_argv, "--memory") == ["2048m"]
    assert _flag_values(h_argv, "--memory-swap") == ["2048m"]


def test_agent_argv_limits_the_tree_to_its_size_in_mebibytes_and_removes_its_container(
    tmp_path: Path,
) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    argv, _ = agent_argv(
        _spec(tmp_path, limits=replace(_LIMITS, max_tree_mb=3)), in_dir, "assay-eval-test"
    )

    assert _flag_values(argv, "--ulimit")[-1] == f"fsize={3 * 1024 * 1024}"
    assert "--rm" in argv
