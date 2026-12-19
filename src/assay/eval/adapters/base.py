"""Pure HarnessAdapter ABC, types, and shared contract check (EV5)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar

from assay.config.redact import looks_like_credential
from assay.eval.types import HarnessSpec, ToolsSpec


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
    # STUB: read from nowhere.
    tools: ToolsSpec = field(default_factory=ToolsSpec)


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

    def given_tools(
        self, tools: ToolsSpec, input_dir: str
    ) -> tuple[tuple[str, ...], Mapping[str, bytes]]:
        """STUB: an arm's servers and hooks give an invocation nothing."""
        _ = tools, input_dir
        return (), {}

    def refused_tools(self) -> str | None:
        """STUB: no adapter is refused."""
        return None

    def bundle_version(self, bundle: str) -> str | None:
        """The version of the harness in ``bundle``, the path of its bundle directory, where the
        adapter knows where a bundle keeps it; None where it does not, as this default does.

        The one read an adapter makes, and not of a trial: a run asks for it for each arm of a
        harness whose config gives no version, when the run is planned."""
        return None


def check_adapter_contract(adapter: HarnessAdapter, ctx: TrialContext) -> None:
    """Assert determinism, credential hygiene, and resilient report parsing on an adapter."""
    inv1 = adapter.invocation(ctx)
    inv2 = adapter.invocation(ctx)
    assert inv1 == inv2, "adapter.invocation must be deterministic for identical TrialContext"

    placeholder = ctx.vars.get("credential", "")
    for item in inv1.argv:
        if placeholder and item == placeholder:
            continue
        assert not looks_like_credential(item), "adapter.invocation embedded a credential in argv"
    for key, val in inv1.env.items():
        if placeholder and val == placeholder:
            continue
        assert not looks_like_credential(val), (
            f"adapter.invocation embedded a credential in env[{key!r}]"
        )

    for sample in ("", "not json", '{"usage": {"input_tokens": 1'):
        rep = adapter.report(
            ctx,
            AgentProcessResult(
                exit_code=1, timed_out=False, stdout=sample, stderr="err", wall_seconds=0.1
            ),
        )
        assert isinstance(rep, AgentReport)
