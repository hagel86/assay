"""Docker SandboxBackend: argv builder and container lifecycle (EV6b + EV6c)."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar

from assay.config.redact import looks_like_credential
from assay.docker import (
    INSPECT_TIMEOUT_SECONDS,
    ProcessRunner,
    StreamingRunner,
    docker_child_env,
    pinned_ref,
    streaming_runner,
    subprocess_runner,
)
from assay.eval.gateway import GatewayConfig, https_connection
from assay.eval.sandbox.base import (
    BackendUnsupported,
    EgressDenial,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
)
from assay.eval.types import UpstreamSpec

_CLEANUP_TIMEOUT_SECONDS = 10.0
# `docker image inspect --format` taking the image's Config.Env, as a JSON list of
# "KEY=VALUE" strings. An image's ENV reaches the container through the image, never
# through SandboxSpec, so the spec's own check cannot see it; this reads it to scrub it.
_IMAGE_ENV_FORMAT = "{{json .Config.Env}}"


def _parse_image_env(stdout: str, ref: str) -> dict[str, str]:
    """The image's environment from ``docker image inspect``'s JSON list of ``KEY=VALUE``.

    A list of strings is the environment. Null is an empty one: it is how the format
    reports an image whose config has no ``Env`` at all. Anything else is refused, since
    an environment that cannot be read cannot be scrubbed, and an unreadable one is
    treated as one that may hold anything.
    """
    try:
        entries = json.loads(stdout)
    except ValueError as exc:
        raise SandboxError(f"cannot read the environment of image {ref}: {exc}") from None
    if entries is None:
        return {}
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise SandboxError(f"cannot read the environment of image {ref}: not a list of strings")
    env: dict[str, str] = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if sep and key:
            env[key] = value
    return env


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


def _write_input_files(root: Path, files: Mapping[str, bytes]) -> None:
    resolved_root = root.resolve()
    for rel, data in files.items():
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            raise SandboxError(f"unsafe input file path: {rel!r}")
        dest = (root / rel).resolve()
        if resolved_root not in dest.parents:
            raise SandboxError(f"input file escapes input_dir: {rel!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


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
        "-i",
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


@dataclass
class DockerHandle:
    spec: SandboxSpec
    container_name: str
    input_dir: Path
    network_name: str | None = None
    vars: Mapping[str, str] = field(default_factory=dict)
    destroyed: bool = False
    started: bool = False
    denial_snapshot: tuple[EgressDenial, ...] = ()
    network_enabled: bool = False
    # What the image bakes in with ENV, read at create so exec can scrub it.
    image_env: Mapping[str, str] = field(default_factory=dict)


class DockerBackend:
    """Default SandboxBackend using hardened plain Docker containers."""

    name: ClassVar[str] = "docker"

    def __init__(
        self,
        *,
        stream: StreamingRunner = streaming_runner,
        process: ProcessRunner = subprocess_runner,
        clock: Callable[[], float] | None = None,
        user: str = "host",
        setup_network: Callable[[SandboxSpec], str | None] | None = None,
        upstreams: Sequence[UpstreamSpec] = (),
        environ: Mapping[str, str] | None = None,
        gateway_factory: Callable[[GatewayConfig], Any] | None = None,
        gateway_connection_factory: Callable[[str, int, float], http.client.HTTPConnection] = (
            https_connection
        ),
    ) -> None:
        self._stream = stream
        self._process = process
        self._clock = clock or time.monotonic
        self._user = user
        self._setup_network = setup_network
        self._upstreams = tuple(upstreams)
        self._environ = environ
        self._gateway_factory = gateway_factory
        self._gateway_connection_factory = gateway_connection_factory
        self._active: set[str] = set()
        # The environment of each image read so far, by its pinned reference.
        self._image_envs: dict[str, dict[str, str]] = {}

    @property
    def active_handles(self) -> int:
        return len(self._active)

    def _remove_container(self, name: str, env: Mapping[str, str]) -> None:
        for argv in (["docker", "kill", name], ["docker", "rm", "-f", name]):
            with contextlib.suppress(BaseException):
                self._process(argv, env, _CLEANUP_TIMEOUT_SECONDS)

    def _remove_network(self, network_name: str, env: Mapping[str, str]) -> None:
        with contextlib.suppress(BaseException):
            self._process(["docker", "network", "rm", network_name], env, _CLEANUP_TIMEOUT_SECONDS)

    def _read_image_env(self, ref: str, env: Mapping[str, str]) -> dict[str, str]:
        """The environment the image bakes in, read once per image.

        Fails closed. An environment that cannot be read cannot be scrubbed, and whether
        it holds a credential is then unknown, so the read refusing is the sandbox
        refusing: running on would be running unscrubbed.
        """
        cached = self._image_envs.get(ref)
        if cached is not None:
            return cached
        try:
            code, stdout, stderr = self._process(
                ["docker", "image", "inspect", "--format", _IMAGE_ENV_FORMAT, ref],
                dict(env),
                INSPECT_TIMEOUT_SECONDS,
            )
        except OSError as exc:
            raise SandboxError(f"cannot read the environment of image {ref}: {exc}") from None
        except subprocess.TimeoutExpired:
            raise SandboxError(
                f"cannot read the environment of image {ref}: docker image inspect went over"
                " its time box"
            ) from None
        if code != 0:
            # stderr is docker's own complaint about an image reference; the child env
            # it ran under is the allowlisted one, so nothing secret can be in it.
            raise SandboxError(
                f"cannot read the environment of image {ref}: {stderr.strip()[:200]}"
            )
        found = _parse_image_env(stdout, ref)
        self._image_envs[ref] = found
        return found

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        if spec.egress:
            raise NotImplementedError("docker backend egress (EV14b)")
        container_name = f"assay-eval-{uuid.uuid4()}"
        input_dir = Path(tempfile.mkdtemp(prefix="assay-in-"))
        network_name: str | None = None
        env = docker_child_env()
        try:
            # Read first: when the image's environment cannot be read the sandbox refuses,
            # and a refusal before anything is created leaves nothing to remove.
            image_env = self._read_image_env(pinned_ref(spec.image)[0], env)
            if self._setup_network is not None:
                network_name = self._setup_network(spec)
            _write_input_files(input_dir, spec.input_files)
            self._active.add(container_name)
        except BaseException:
            if network_name is not None:
                self._remove_network(network_name, env)
            shutil.rmtree(input_dir, ignore_errors=True)
            self._active.discard(container_name)
            raise
        return DockerHandle(
            spec=spec,
            container_name=container_name,
            input_dir=input_dir,
            network_name=network_name,
            vars={"bundle_dir": "/opt/harness"},
            network_enabled=network_name is not None,
            image_env=image_env,
        )

    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> ExecResult:
        assert isinstance(handle, DockerHandle)
        if handle.destroyed:
            raise SandboxError("cannot exec on destroyed docker sandbox")
        network = handle.network_name or "none"
        docker_argv, child_env = agent_argv(
            handle.spec,
            handle.input_dir,
            handle.container_name,
            cmd=argv,
            user=self._user,
            image_env=handle.image_env,
            network=network,
        )
        handle.started = True
        start = self._clock()
        try:
            code, stdout, stderr, truncated = self._stream(
                docker_argv, child_env, timeout.total_seconds(), stdin, max_output_bytes
            )
        except OSError as exc:
            self._remove_container(handle.container_name, child_env)
            raise SandboxError(f"failed to start docker: {exc}") from None
        except BaseException:
            self._remove_container(handle.container_name, child_env)
            raise
        wall = max(0.0, self._clock() - start)
        timed_out = code is None
        if timed_out:
            self._remove_container(handle.container_name, child_env)
        handle.denial_snapshot = ()
        return ExecResult(
            exit_code=code,
            timed_out=timed_out,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            wall_seconds=wall,
        )

    def copy_out(self, handle: SandboxHandle, dest: Path) -> None:
        assert isinstance(handle, DockerHandle)
        if handle.destroyed:
            raise SandboxError("cannot copy_out from destroyed docker sandbox")
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(handle.spec.work_tree, dest, symlinks=True)

    def denials(self, handle: SandboxHandle) -> tuple[EgressDenial, ...]:
        assert isinstance(handle, DockerHandle)
        return handle.denial_snapshot

    def destroy(self, handle: SandboxHandle) -> None:
        assert isinstance(handle, DockerHandle)
        if handle.destroyed:
            return
        env = docker_child_env()
        try:
            if handle.started:
                self._remove_container(handle.container_name, env)
            if handle.network_name is not None:
                self._remove_network(handle.network_name, env)
            shutil.rmtree(handle.input_dir, ignore_errors=True)
        finally:
            handle.destroyed = True
            self._active.discard(handle.container_name)
