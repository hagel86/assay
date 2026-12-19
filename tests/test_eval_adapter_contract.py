"""The contract check every harness adapter passes (`check_adapter_contract`), as a check: what
it refuses and what it lets through. It asks an adapter for its invocation twice, and the two
must be equal; no credential may be in the command's words or its environment, but the
placeholder the sandbox gives may; and asked to report on output that is empty, no JSON or half
a JSON, it must answer and not raise. An adapter that breaks any of these is refused with the
words that say which."""

from __future__ import annotations

from typing import ClassVar

import pytest
from test_eval_adapters import _ctx

from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
    Usage,
    check_adapter_contract,
)
from assay.eval.types import HarnessSpec

# A placeholder that looks as a credential does, so that the check's exemption for it is what
# lets it through and not its looks.
_PLACEHOLDER = "sk-ant-oat01-PLACEHOLDER-0123456789abcdef"
_PASTED = "sk-ant-api03-PASTED-0123456789abcdef"
_SURE = AgentReport(usage=Usage(1, 2), events=(), crashed=False)
_DETERMINISTIC = "adapter.invocation must be deterministic for identical TrialContext"
_IN_ARGV = "adapter.invocation embedded a credential in argv"


def _ctx_of(**vars: str) -> TrialContext:
    ctx = _ctx(placeholder=_PLACEHOLDER)
    return TrialContext(
        task_id=ctx.task_id,
        arm_id=ctx.arm_id,
        model=ctx.model,
        params=ctx.params,
        prompt=ctx.prompt,
        workdir=ctx.workdir,
        input_dir=ctx.input_dir,
        vars=vars,
    )


class _Echo(HarnessAdapter):
    """An adapter that puts what it is given where it is asked to."""

    kind: ClassVar[str] = "echo"

    def __init__(
        self,
        spec: HarnessSpec | None = None,
        *,
        argv: tuple[str, ...] = (),
        env: dict[str, str] | None = None,
    ) -> None:
        super().__init__(spec or HarnessSpec(name="echo", adapter="echo"))
        self.argv = argv
        self.env = env or {}
        self.asked: list[tuple[TrialContext, AgentProcessResult]] = []

    def invocation(self, ctx: TrialContext) -> Invocation:
        return Invocation(argv=("/bin/agent", *self.argv), env=dict(self.env), stdin=None, files={})

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        self.asked.append((ctx, result))
        _ = ctx.model
        return _SURE


def _with(ctx: TrialContext, **vars: str) -> TrialContext:
    from dataclasses import replace

    return replace(ctx, vars=vars)


def test_an_adapter_that_puts_the_placeholder_in_its_command_and_its_environment_passes() -> None:
    ctx = _ctx_of(credential=_PLACEHOLDER)
    adapter = _Echo(argv=("{model}", _PLACEHOLDER), env={"TOKEN": _PLACEHOLDER})

    check_adapter_contract(adapter, ctx)


def test_an_adapter_that_puts_a_pasted_credential_in_its_command_is_refused() -> None:
    ctx = _ctx_of(credential=_PLACEHOLDER)

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(_Echo(argv=("--token", _PASTED)), ctx)

    assert str(refused.value) == _IN_ARGV


def test_an_adapter_that_puts_a_pasted_credential_in_its_environment_is_refused() -> None:
    ctx = _ctx_of(credential=_PLACEHOLDER)

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(_Echo(env={"TOKEN": _PASTED}), ctx)

    assert str(refused.value) == "adapter.invocation embedded a credential in env['TOKEN']"


def test_the_placeholder_is_exempt_in_its_command_only_as_the_sandbox_gave_it() -> None:
    # Given no placeholder, or another, an adapter's credential-looking word is a pasted one.
    for ctx in (_ctx_of(), _ctx_of(credential="sk-ant-oat01-OTHER-0123456789abcdef")):
        with pytest.raises(AssertionError) as refused:
            check_adapter_contract(_Echo(argv=(_PLACEHOLDER,)), ctx)

        assert str(refused.value) == _IN_ARGV


def test_the_placeholder_is_exempt_in_its_environment_only_as_the_sandbox_gave_it() -> None:
    for ctx in (_ctx_of(), _ctx_of(credential="sk-ant-oat01-OTHER-0123456789abcdef")):
        with pytest.raises(AssertionError) as refused:
            check_adapter_contract(_Echo(env={"TOKEN": _PLACEHOLDER}), ctx)

        assert str(refused.value) == "adapter.invocation embedded a credential in env['TOKEN']"


def test_every_variable_of_the_environment_is_looked_at_after_the_placeholder() -> None:
    # The placeholder's variable comes first; a pasted one after it is still refused.
    adapter = _Echo(env={"FIRST": _PLACEHOLDER, "SECOND": _PASTED})

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(adapter, _ctx_of(credential=_PLACEHOLDER))

    assert str(refused.value) == "adapter.invocation embedded a credential in env['SECOND']"


def test_every_word_of_the_command_is_looked_at_after_the_placeholder() -> None:
    # The placeholder's word comes first; a pasted one after it is still refused.
    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(
            _Echo(argv=(_PLACEHOLDER, _PASTED)), _ctx_of(credential=_PLACEHOLDER)
        )

    assert str(refused.value) == _IN_ARGV


class _Shifting(_Echo):
    """An adapter that answers each ask for its invocation differently."""

    kind: ClassVar[str] = "shifting"
    asks: int = 0

    def invocation(self, ctx: TrialContext) -> Invocation:
        self.asks += 1
        return Invocation(argv=(f"/bin/agent-{self.asks}",), env={}, stdin=None, files={})


def test_an_adapter_whose_invocation_is_not_always_the_same_is_refused() -> None:
    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(_Shifting(), _ctx_of())

    assert str(refused.value) == _DETERMINISTIC


def test_the_report_is_asked_for_the_context_and_thrice_for_output_that_says_nothing() -> None:
    adapter = _Echo()
    ctx = _ctx_of()

    check_adapter_contract(adapter, ctx)

    # The same context each time; and the result as the check gives it, with a non-zero exit.
    assert [one is ctx for one, _ in adapter.asked] == [True, True, True]
    assert adapter.asked and all(
        one
        == AgentProcessResult(
            exit_code=1,
            timed_out=False,
            stdout=held,
            stderr="err",
            wall_seconds=0.1,
        )
        for (_, one), held in zip(
            adapter.asked, ("", "not json", '{"usage": {"input_tokens": 1'), strict=True
        )
    )


class _Raising(_Echo):
    """An adapter that cannot report on some output, each kind of its own."""

    kind: ClassVar[str] = "raising"

    def __init__(self, on: str) -> None:
        super().__init__()
        self.on = on

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        if result.stdout == self.on:
            raise ValueError(f"cannot read {self.on!r}")
        return _SURE


@pytest.mark.parametrize(
    "on",
    ["", "not json", '{"usage": {"input_tokens": 1'],
    ids=["empty", "no-json", "half-a-json"],
)
def test_an_adapter_that_cannot_report_on_output_that_says_nothing_is_refused(on: str) -> None:
    with pytest.raises(ValueError, match="cannot read"):
        check_adapter_contract(_Raising(on), _ctx_of())


class _Writer(HarnessAdapter):
    """An adapter whose invocation is the echo's, with files of the trial's inputs of its own."""

    kind: ClassVar[str] = "writer"

    def __init__(self, spec: HarnessSpec | None = None, *, files: dict[str, bytes]) -> None:
        super().__init__(spec or HarnessSpec(name="writer", adapter="writer"))
        self.files = files

    def invocation(self, ctx: TrialContext) -> Invocation:
        return Invocation(argv=("/bin/agent",), env={}, stdin=None, files=dict(self.files))

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        return _SURE


def test_an_adapter_that_writes_the_placeholder_into_a_file_of_the_trial_s_inputs_is_refused() -> (
    None
):
    # The files are written before any sandbox is made, so the placeholder is nowhere to be
    # filled there: written into one, the credential's stand-in is kept with the trial.
    ctx = _ctx_of(credential=_PLACEHOLDER)
    said = f'{{"K": "{_PLACEHOLDER}"}}'.encode()
    adapter = _Writer(files={"assay-mcp.json": said})

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(adapter, ctx)

    assert "embedded a credential" in str(refused.value)
    assert "assay-mcp.json" in str(refused.value)


def test_an_adapter_that_leaves_a_sandbox_s_word_unfilled_in_a_file_is_refused() -> None:
    ctx = _ctx_of(credential=_PLACEHOLDER)
    adapter = _Writer(files={"assay-mcp.json": b'{"K": "{credential}"}'})

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(adapter, ctx)

    assert "{credential}" in str(refused.value)


def test_an_adapter_that_leaves_the_address_unfilled_in_a_file_is_refused() -> None:
    ctx = _ctx_of(credential=_PLACEHOLDER)
    adapter = _Writer(files={"assay-mcp.json": b'{"url": "{base_url}"}'})

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(adapter, ctx)

    assert "{base_url}" in str(refused.value)


def test_the_cli_adapter_s_servers_file_is_held_to_the_contract() -> None:
    # A server's environment value naming what a sandbox gives after the trial's inputs are
    # written is refused at the config; built in code it reaches the file, and the contract
    # is what says it.
    from dataclasses import replace as replace_dataclass

    from assay.eval.adapters.cli_adapter import CliAdapter
    from assay.eval.types import McpServer, ToolsSpec

    ctx = _ctx_of(credential=_PLACEHOLDER)
    harness = HarnessSpec(
        name="a",
        adapter="cli",
        command=("/bin/x",),
        mcp_args=("--mcp-config", "{mcp_config}"),
    )
    ctx = replace_dataclass(
        ctx, tools=ToolsSpec(mcp_servers=(McpServer("m", ("x",), (("K", "{credential}"),)),))
    )

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(CliAdapter(harness), ctx)

    assert "assay-mcp.json" in str(refused.value)


def test_the_claude_code_adapter_s_servers_file_is_held_to_the_contract() -> None:
    from dataclasses import replace as replace_dataclass

    from assay.eval.adapters.claude_code import ClaudeCodeAdapter
    from assay.eval.types import McpServer, ToolsSpec

    ctx = _ctx_of(credential=_PLACEHOLDER)
    harness = HarnessSpec(name="cc", adapter="claude_code", command=("/bin/claude", "-p"))
    ctx = replace_dataclass(
        ctx, tools=ToolsSpec(mcp_servers=(McpServer("m", ("x",), (("K", "{credential}"),)),))
    )

    with pytest.raises(AssertionError) as refused:
        check_adapter_contract(ClaudeCodeAdapter(harness), ctx)

    assert "assay-mcp.json" in str(refused.value)


def test_a_file_of_no_encoding_the_checks_read_is_read_all_the_same() -> None:
    # A file of the trial's inputs holds whatever the adapter wrote: bytes of no encoding are
    # read as what they are, and hold no credential and no word unfilled.
    ctx = _ctx_of(credential=_PLACEHOLDER)
    adapter = _Writer(files={"assay-mcp.json": b"\xff\xfe bin \xff"})

    check_adapter_contract(adapter, ctx)
