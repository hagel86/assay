"""Docker SandboxBackend: argv builder and backend skeleton (EV6b; run in EV6c)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

from assay.eval.sandbox.base import (
    EgressDenial,
    ExecResult,
    SandboxHandle,
    SandboxSpec,
)


def agent_argv(
    spec: SandboxSpec,
    input_dir: Path,
    name: str,
    *,
    cmd: Sequence[str] = (),
    user: str = "host",
    image_env: Mapping[str, str] = (),
    env_overrides: Mapping[str, str] = (),
) -> tuple[tuple[str, ...], dict[str, str]]:
    raise NotImplementedError


class DockerBackend:
    name: ClassVar[str] = "docker"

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
