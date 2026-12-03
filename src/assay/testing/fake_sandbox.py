"""Scripted FakeBackend implementing SandboxBackend for unit tests (EV6a)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

from assay.eval.sandbox.base import (
    EgressDenial,
    ExecResult,
    SandboxHandle,
    SandboxSpec,
)


@dataclass
class FakeHandle:
    spec: SandboxSpec
    vars: Mapping[str, str] = field(default_factory=dict)
    destroyed: bool = False
    denial_snapshot: tuple[EgressDenial, ...] = ()
    network_enabled: bool = False


@dataclass(frozen=True)
class FakeExecStep:
    result: ExecResult
    mutate: Callable[[Path], None] | None = None
    denials: tuple[EgressDenial, ...] = ()
    raise_error: Exception | None = None


class FakeBackend:
    __test__ = False
    name: ClassVar[str] = "fake"

    def __init__(
        self,
        *,
        script: Sequence[FakeExecStep] = (),
        fail_create_names: frozenset[str] = frozenset(),
    ) -> None:
        self._script = list(script)
        self._fail_create_names = fail_create_names
        self._idx = 0
        self.calls: list[tuple[str, object]] = []
        self.specs: list[SandboxSpec] = []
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
