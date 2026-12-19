"""Pure HarnessAdapter ABC, types, and shared contract check (EV5)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar

from assay.config.errors import ConfigError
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
    # The MCP servers, the hooks and the extra arguments the arm gives its harness: what the
    # adapter is to give it beyond the harness's own command.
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


# Tools that name nothing: what :meth:`HarnessAdapter.refused_tools` is asked of where a
# caller asks of none. The one value a frozen dataclass can stand in for as a default.
NO_TOOLS_NAMED = ToolsSpec()


class HarnessAdapter(ABC):
    """Pure adapter: builds the command and parses process output without I/O."""

    kind: ClassVar[str]

    # Whether this adapter reads a harness's ``mcp_args``, the words that name the servers'
    # file on the command: what a harness that names them is to be refused for where it does
    # not, before any trial.
    reads_mcp_args: ClassVar[bool] = False

    def __init__(self, spec: HarnessSpec) -> None:
        self.spec = spec

    @abstractmethod
    def invocation(self, ctx: TrialContext) -> Invocation: ...

    @abstractmethod
    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport: ...

    def refused_tools(self, tools: ToolsSpec = NO_TOOLS_NAMED) -> str | None:
        """Why this adapter cannot give *these* tools to its harness, or None where it can. An
        adapter that knows no way to pass them says so here; an arm naming any is refused
        before a trial runs, and again at its invocation. Tools that name nothing ask for
        nothing, and are refused nowhere."""
        if not tools.named:
            return None
        return f"the {self.kind} adapter has no way to give a harness MCP servers or hooks"

    def given_tools(
        self, tools: ToolsSpec, render: Callable[[str], str], input_dir: str
    ) -> tuple[tuple[str, ...], Mapping[str, bytes]]:
        """What an invocation is given for the tools its arm names: arguments added to the
        harness's command, and files written among the trial's inputs under ``input_dir``.
        ``render`` fills a word's placeholders as the command's are filled.

        The arguments are the command's own to take (:meth:`gives_arguments`). An MCP server and
        a hook are given as
        the adapter knows its harness takes them: here there is no way, and an arm naming any
        is refused, naming its harness. Nothing is silently left out."""
        refused = self.refused_tools(tools)
        if refused is not None:
            raise ConfigError([f"harnesses.{self.spec.name}: {refused}"])
        return (), {}

    def gives_arguments(self) -> bool:
        """Whether this adapter gives an arm's extra arguments to its harness's command. The
        generic ``cli`` adapter does, and each built on it. One that does not has no way to pass
        them, and a run with an arm that names any on it is refused before a trial."""
        return False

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
    # The files are written among the trial's inputs before any sandbox is made, so the
    # placeholder is nowhere to be filled there: written into one, the credential's stand-in
    # is kept with the trial, and so is a word nothing will fill.
    for name, held in inv1.files.items():
        said = held.decode("utf-8", errors="replace")
        if placeholder and placeholder in said:
            raise AssertionError(f"adapter.invocation embedded a credential in {name!r}")
        for word in ("{credential}", "{base_url}"):
            if word in said:
                raise AssertionError(f"adapter.invocation left {word} unfilled in {name!r}")

    for sample in ("", "not json", '{"usage": {"input_tokens": 1'):
        rep = adapter.report(
            ctx,
            AgentProcessResult(
                exit_code=1, timed_out=False, stdout=sample, stderr="err", wall_seconds=0.1
            ),
        )
        assert isinstance(rep, AgentReport)
