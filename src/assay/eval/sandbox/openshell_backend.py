"""The OpenShell SandboxBackend: one sandbox per trial, through the ``openshell`` CLI (EV19)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol

from assay.docker import ProcessRunner, streaming_runner_bytes, subprocess_runner
from assay.eval.sandbox.base import (
    EgressDenial,
    ExecResult,
    SandboxHandle,
    SandboxSpec,
)

# The CLI's limit on what it passes a command on stdin.
STDIN_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class CliResult:
    """What one ``openshell`` command came back with."""

    code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool


class CliRunner(Protocol):
    """One ``openshell`` command, each of its streams kept up to ``max_output_bytes``."""

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult: ...


# What an ``openshell`` CLI call is given of the host's environment: where its own config and
# its gateway are found, and nothing that could carry a token. The CLI's variables name a
# gateway, a workspace and how long to wait; none of them is a credential.
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "OPENSHELL_GATEWAY",
    "OPENSHELL_GATEWAY_ENDPOINT",
    "OPENSHELL_GATEWAY_INSECURE",
    "OPENSHELL_WORKSPACE",
    "OPENSHELL_COLOR",
    "OPENSHELL_PROVISION_TIMEOUT",
    "OPENSHELL_CREATE_RETRY_TIMEOUT",
)


def openshell_child_env() -> dict[str, str]:
    """The environment of an ``openshell`` CLI call: the allowlisted variables of the caller's
    environment, when set, and nothing else. No ``ASSAY_*`` variable, no token, no other
    secret reaches the CLI."""
    return {name: value for name in _CHILD_ENV_KEYS if (value := os.environ.get(name)) is not None}


def cli_runner(binary: str = "openshell") -> CliRunner:
    """Run ``binary``, with the allowlisted environment. Its output comes back as bytes.

    A missing binary is the system's error (``OSError``); the caller makes it the sandbox's.
    """

    def run(
        argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        code, out, err, truncated = streaming_runner_bytes(
            [binary, *argv], openshell_child_env(), timeout, stdin, max_output_bytes
        )
        return CliResult(code=code, stdout=out, stderr=err, truncated=truncated)

    return run


@dataclass
class OpenShellHandle:
    """A trial's sandbox while it stands, and what was last read from it after it is gone."""

    spec: SandboxSpec
    name: str
    vars: Mapping[str, str]
    network_enabled: bool
    groups: tuple[int, ...] = ()
    denials: tuple[EgressDenial, ...] = ()
    destroyed: bool = False


class OpenShellBackend:
    """``SandboxBackend`` on OpenShell. See the module."""

    name: ClassVar[str] = "openshell"

    def __init__(
        self,
        *,
        cli: CliRunner,
        policy: Path,
        docker: ProcessRunner = subprocess_runner,
        run: str = "",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        stdin_limit: int = STDIN_LIMIT,
    ) -> None:
        self._cli = cli
        self._policy = Path(policy)
        self._stdin_limit = stdin_limit
        self._prefix = "assay-00000000-"
        self._live: set[str] = set()

    @property
    def prefix(self) -> str:
        """What the name of every sandbox this backend makes begins with."""
        return self._prefix

    @property
    def active_handles(self) -> int:
        return len(self._live)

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
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        raise NotImplementedError

    def destroy(self, handle: SandboxHandle) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        raise NotImplementedError

    def sweep(self) -> list[str]:
        raise NotImplementedError
