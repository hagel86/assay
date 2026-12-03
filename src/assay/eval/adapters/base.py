"""Pure HarnessAdapter ABC, types, and shared contract check (EV5)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from assay.eval.types import HarnessSpec


@dataclass(frozen=True)
class TrialContext:
    task_id: str
    arm_id: str
    model: str
    params: Mapping[str, str]
    prompt: str
    workdir: str
    input_dir: str
    vars: Mapping[str, str]


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    stdin: str | None
    files: Mapping[str, bytes]


@dataclass(frozen=True)
class AgentProcessResult:
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    wall_seconds: float


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ReplayEvent:
    seq: int
    kind: str
    text: str


@dataclass(frozen=True)
class AgentReport:
    usage: Usage | None
    events: tuple[ReplayEvent, ...]
    crashed: bool


class HarnessAdapter(ABC):
    """Pure adapter: builds the command and parses process output without I/O."""

    kind: ClassVar[str]

    def __init__(self, spec: HarnessSpec) -> None:
        self.spec = spec

    @abstractmethod
    def invocation(self, ctx: TrialContext) -> Invocation: ...

    @abstractmethod
    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport: ...


def check_adapter_contract(adapter: HarnessAdapter, ctx: TrialContext) -> None:
    raise NotImplementedError
