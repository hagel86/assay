"""Scripted FakeBackend implementing SandboxBackend for unit tests (EV6a)."""

from __future__ import annotations

import shutil
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

from assay.eval.sandbox.base import (
    EgressDenial,
    EgressDenials,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
)


@dataclass
class FakeHandle:
    spec: SandboxSpec
    vars: Mapping[str, str] = field(default_factory=dict)
    destroyed: bool = False
    denial_snapshot: EgressDenials = EgressDenials()
    network_enabled: bool = False


@dataclass(frozen=True)
class FakeExecStep:
    result: ExecResult
    mutate: Callable[[Path], object] | None = None
    denials: tuple[EgressDenial, ...] = ()
    raise_error: BaseException | None = None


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
        # Each exec takes its step under this: a run with workers calls exec from several.
        self._lock = threading.Lock()
        self.calls: list[tuple[str, object]] = []
        self.specs: list[SandboxSpec] = []
        # What each `exec` was given as the agent's environment, in order.
        self.exec_envs: list[dict[str, str]] = []
        self._active: set[str] = set()

    @property
    def active_handles(self) -> int:
        return len(self._active)

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        self.calls.append(("create", spec))
        self.specs.append(spec)
        if spec.name in self._fail_create_names:
            raise SandboxError(f"scripted create failure for {spec.name}")
        self._active.add(spec.name)
        vars_map: dict[str, str] = {"bundle_dir": "/opt/harness"}
        if spec.egress:
            vars_map["base_url"] = f"https://{spec.egress[0].host}"
        if spec.credentials:
            vars_map["credential"] = f"fake-placeholder-{spec.name}"
        return FakeHandle(spec=spec, vars=vars_map, network_enabled=bool(spec.egress))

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
        assert isinstance(handle, FakeHandle)
        if handle.destroyed:
            raise SandboxError("cannot exec on destroyed sandbox")
        self.calls.append(("exec", (tuple(argv), stdin, timeout, max_output_bytes)))
        self.exec_envs.append(dict(env) if env is not None else {})
        with self._lock:
            if self._idx >= len(self._script):
                raise AssertionError(f"unscripted FakeBackend.exec call #{self._idx + 1}")
            step = self._script[self._idx]
            self._idx += 1
        # As the step gave them: with the count of all, where it gave an EgressDenials.
        handle.denial_snapshot = (
            step.denials if isinstance(step.denials, EgressDenials) else EgressDenials(step.denials)
        )
        if step.raise_error is not None:
            raise step.raise_error
        if step.mutate is not None:
            step.mutate(handle.spec.work_tree)
        return step.result

    def copy_out(self, handle: SandboxHandle, dest: Path) -> None:
        assert isinstance(handle, FakeHandle)
        if handle.destroyed:
            raise SandboxError("cannot copy_out from destroyed sandbox")
        self.calls.append(("copy_out", dest))
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(handle.spec.work_tree, dest, symlinks=True)

    def denials(self, handle: SandboxHandle) -> EgressDenials:
        assert isinstance(handle, FakeHandle)
        return handle.denial_snapshot

    def destroy(self, handle: SandboxHandle) -> None:
        assert isinstance(handle, FakeHandle)
        self.calls.append(("destroy", handle.spec.name))
        handle.destroyed = True
        self._active.discard(handle.spec.name)
