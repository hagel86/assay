"""SandboxBackend protocol, validated SandboxSpec, bundle_digest, and contract check (EV6a)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Protocol


class BackendUnsupported(Exception):
    """Raised when a sandbox backend cannot enforce a requested spec."""


class SandboxError(Exception):
    """Raised on sandbox infrastructure failure or invalid lifecycle calls."""


@dataclass(frozen=True)
class EgressRule:
    host: str
    port: int = 443


@dataclass(frozen=True)
class CredentialBinding:
    name: str
    env_var: str
    hosts: tuple[str, ...]
    shape: str = "anthropic"
    source_env: str | None = None
    openshell_provider: str | None = None
    placeholder_prefix: str = ""


@dataclass(frozen=True)
class SandboxLimits:
    cpus: float
    memory_mb: int
    pids: int
    tmp_mb: int
    max_tree_mb: int


@dataclass(frozen=True)
class SandboxSpec:
    name: str
    image: str
    work_tree: Path
    input_files: Mapping[str, bytes]
    bundle: Path | None
    env: Mapping[str, str]
    limits: SandboxLimits
    egress: tuple[EgressRule, ...] = ()
    credentials: tuple[CredentialBinding, ...] = ()

    def __post_init__(self) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class UsageMeter:
    input_tokens: int
    output_tokens: int
    known: bool


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    truncated: bool
    wall_seconds: float
    usage: UsageMeter | None = None
    provider_signal: str | None = None


@dataclass(frozen=True)
class EgressDenial:
    time: datetime
    host: str
    port: int
    reason: str


class SandboxHandle(Protocol):
    vars: Mapping[str, str]


class SandboxBackend(Protocol):
    name: ClassVar[str]

    def create(self, spec: SandboxSpec) -> SandboxHandle: ...
    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> ExecResult: ...
    def copy_out(self, handle: SandboxHandle, dest: Path) -> None: ...
    def denials(self, handle: SandboxHandle) -> tuple[EgressDenial, ...]: ...
    def destroy(self, handle: SandboxHandle) -> None: ...


def bundle_digest(path: Path) -> str:
    raise NotImplementedError


def check_backend_contract(
    backend_factory: Callable[[], SandboxBackend],
    tmp_path: Path,
    *,
    active_count: Callable[[SandboxBackend], int] | None = None,
    failing_spec: Callable[[Path], SandboxSpec] | None = None,
) -> None:
    raise NotImplementedError
