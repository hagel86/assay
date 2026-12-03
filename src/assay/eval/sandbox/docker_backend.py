"""Docker SandboxBackend: argv builder and backend skeleton (EV6b; execution in EV6c)."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

from assay.config.redact import looks_like_credential
from assay.docker import (
    ProcessRunner,
    StreamingRunner,
    docker_child_env,
    pinned_ref,
    streaming_runner,
    subprocess_runner,
)
from assay.eval.sandbox.base import (
    BackendUnsupported,
    EgressDenial,
    ExecResult,
    SandboxHandle,
    SandboxSpec,
)

_DEFAULT_CONTAINER_ENV: Mapping[str, str] = {
    "HOME": "/tmp/home",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}


def _check_mount(path: Path, label: str) -> str:
    text = str(path)
    if not path.is_absolute() or ":" in text:
        raise ValueError(f"{label} mount {text!r} must be an absolute path without ':'")
    return text


def agent_argv(
    spec: SandboxSpec,
    input_dir: Path,
    name: str,
    *,
    cmd: Sequence[str] = (),
    user: str = "host",
    image_env: Mapping[str, str] | None = None,
    env_overrides: Mapping[str, str] | None = None,
    network: str = "none",
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Build the hardened ``docker run`` argv and scrubbed CLI child environment."""
    if spec.egress and network == "none":
        raise BackendUnsupported(
            "docker backend egress is not yet supported (implemented in EV14b)"
        )
    ref, _ = pinned_ref(spec.image)
    work_src = _check_mount(spec.work_tree, "work_tree")
    in_src = _check_mount(input_dir, "input_dir")
    user_flag = f"{os.getuid()}:{os.getgid()}" if user == "host" else user
    mem = f"{spec.limits.memory_mb}m"
    fsize = spec.limits.max_tree_mb * 1024 * 1024

    argv: list[str] = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--pull",
        "never",
        "--network",
        network,
        "--user",
        user_flag,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--init",
        "--cpus",
        str(spec.limits.cpus),
        "--memory",
        mem,
        "--memory-swap",
        mem,
        "--pids-limit",
        str(spec.limits.pids),
        "--ulimit",
        "nofile=1024:1024",
        "--ulimit",
        f"fsize={fsize}",
        "--tmpfs",
        f"/tmp:rw,size={spec.limits.tmp_mb}m,exec",
        "-v",
        f"{work_src}:/work:rw",
        "-v",
        f"{in_src}:/assay/in:ro",
    ]
    if spec.bundle is not None:
        bundle_src = _check_mount(spec.bundle, "bundle")
        argv.extend(["-v", f"{bundle_src}:/opt/harness:ro"])
    argv.extend(["-w", "/work"])

    cred_vars = {c.env_var for c in spec.credentials}
    container_env: dict[str, str] = dict(_DEFAULT_CONTAINER_ENV)
    for k, val in (image_env or {}).items():
        if k in cred_vars or looks_like_credential(val):
            container_env[k] = ""
    container_env.update(spec.env)
    if env_overrides:
        container_env.update(env_overrides)
    for k in sorted(container_env):
        argv.extend(["-e", f"{k}={container_env[k]}"])

    argv.append(ref)
    argv.extend(cmd)
    return tuple(argv), docker_child_env()


class DockerBackend:
    name: ClassVar[str] = "docker"

    def __init__(
        self,
        *,
        stream: StreamingRunner = streaming_runner,
        process: ProcessRunner = subprocess_runner,
        clock: Callable[[], float] | None = None,
        user: str = "host",
        setup_network: Callable[[SandboxSpec], str | None] | None = None,
    ) -> None:
        self._stream = stream
        self._process = process
        self._clock = clock
        self._user = user
        self._setup_network = setup_network
        self._active: set[str] = set()

    @property
    def active_handles(self) -> int:
        return len(self._active)

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        raise NotImplementedError

    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> ExecResult:
        raise NotImplementedError

    def copy_out(self, handle: SandboxHandle, dest: Path) -> None:
        raise NotImplementedError

    def denials(self, handle: SandboxHandle) -> tuple[EgressDenial, ...]:
        raise NotImplementedError

    def destroy(self, handle: SandboxHandle) -> None:
        raise NotImplementedError
