"""Acceptance tests for EV5: adapter interface, registry, CLI adapter, fake adapter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest

from assay.config.errors import ConfigError
from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
    Usage,
    check_adapter_contract,
)
from assay.eval.adapters.cli_adapter import CliAdapter
from assay.eval.adapters.registry import adapter_for, register
from assay.eval.types import HarnessSpec
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep


def _ctx(*, model: str = "sonnet-4", placeholder: str = "tok_placeholder_xyz") -> TrialContext:
    return TrialContext(
        task_id="github:org/repo:1",
        arm_id="arm-a",
        model=model,
        params={"effort": "high"},
        prompt="Fix the bug in app.py",
        workdir="/work",
        input_dir="/assay/in",
        vars={
            "base_url": "http://172.20.0.1:8080",
            "credential": placeholder,
            "bundle_dir": "/opt/harness",
        },
    )


def _cli_spec(**overrides: object) -> HarnessSpec:
    defaults: dict[str, object] = {
        "name": "claude_code",
        "adapter": "cli",
        "command": (
            "{bundle_dir}/bin/agent",
            "--model",
            "{model}",
            "--prompt-file",
            "{prompt_file}",
            "--workdir",
            "{workdir}",
            "--effort",
            "{param.effort}",
        ),
        "stdin": "prompt",
        "env": (
            ("ANTHROPIC_BASE_URL", "{base_url}"),
            ("CLAUDE_CODE_OAUTH_TOKEN", "{credential}"),
            ("STATIC_FLAG", "1"),
        ),
        "usage": "anthropic_json",
    }
    defaults.update(overrides)
    return HarnessSpec(**defaults)  # type: ignore[arg-type]


def test_cli_adapter_substitutes_placeholders_writes_prompt_and_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOST_SECRET_SHOULD_NOT_LEAK", "ghp_HostLeak1234567890")
    adapter = CliAdapter(_cli_spec())
    ctx = _ctx()
    inv = adapter.invocation(ctx)

    assert inv.argv == (
        "/opt/harness/bin/agent",
        "--model",
        "sonnet-4",
        "--prompt-file",
        "/assay/in/prompt.txt",
        "--workdir",
        "/work",
        "--effort",
        "high",
    )
    assert inv.files["prompt.txt"] == b"Fix the bug in app.py"
    assert inv.stdin == "Fix the bug in app.py"
    assert inv.env["ANTHROPIC_BASE_URL"] == "http://172.20.0.1:8080"
    assert inv.env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok_placeholder_xyz"
    assert "HOST_SECRET_SHOULD_NOT_LEAK" not in inv.env
    check_adapter_contract(adapter, ctx)


def test_arms_differing_only_in_model_differ_only_where_model_appears() -> None:
    adapter = CliAdapter(_cli_spec())
    inv1 = adapter.invocation(_ctx(model="model-alpha"))
    inv2 = adapter.invocation(_ctx(model="model-beta"))
    diffs = [(i, a, b) for i, (a, b) in enumerate(zip(inv1.argv, inv2.argv, strict=True)) if a != b]
    assert diffs == [(2, "model-alpha", "model-beta")]


def test_cli_adapter_report_handles_malformed_and_extracts_anthropic_usage() -> None:
    adapter = CliAdapter(_cli_spec(usage="anthropic_json"))
    ctx = _ctx()

    for bad in ("", "not json", '{"usage": {"input_tokens": 10'):
        rep = adapter.report(
            ctx,
            AgentProcessResult(
                exit_code=0, timed_out=False, stdout=bad, stderr="", wall_seconds=1.0
            ),
        )
        # The harness promised usage and printed none that could be read. That is a
        # crash, even though the process exited 0.
        assert rep.crashed is True
        assert rep.usage is None

    good = json.dumps({"result": "ok", "usage": {"input_tokens": 1200, "output_tokens": 345}})
    ok_rep = adapter.report(
        ctx,
        AgentProcessResult(exit_code=0, timed_out=False, stdout=good, stderr="", wall_seconds=2.5),
    )
    assert ok_rep.crashed is False
    assert ok_rep.usage == Usage(input_tokens=1200, output_tokens=345)


def test_registry_resolves_cli_rejects_unknown_and_supports_custom_adapter() -> None:
    assert isinstance(adapter_for(_cli_spec()), CliAdapter)

    with pytest.raises(ConfigError) as exc_info:
        adapter_for(HarnessSpec(name="mystery", adapter="does_not_exist"))
    assert any("does_not_exist" in p for p in exc_info.value.problems)

    class _CustomAdapter(HarnessAdapter):
        kind: ClassVar[str] = "custom_ev5_test"

        def invocation(self, ctx: TrialContext) -> Invocation:
            return Invocation(argv=("/bin/custom", ctx.model), env={}, stdin=None, files={})

        def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
            return AgentReport(usage=None, events=(), crashed=False)

    register(_CustomAdapter)
    loaded = adapter_for(HarnessSpec(name="mine", adapter="custom_ev5_test"))
    assert isinstance(loaded, _CustomAdapter)


def test_contract_check_fails_for_nondeterministic_and_credential_leaking_adapters() -> None:
    class _Nondeterministic(HarnessAdapter):
        kind: ClassVar[str] = "bad_nondet"

        def __init__(self, spec: HarnessSpec) -> None:
            super().__init__(spec)
            self._n = 0

        def invocation(self, ctx: TrialContext) -> Invocation:
            self._n += 1
            return Invocation(argv=("/bin/x", str(self._n)), env={}, stdin=None, files={})

        def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
            return AgentReport(usage=None, events=(), crashed=False)

    class _Leaker(HarnessAdapter):
        kind: ClassVar[str] = "bad_leak"

        def invocation(self, ctx: TrialContext) -> Invocation:
            return Invocation(
                argv=("/bin/x",),
                env={"REAL": "sk-ant-api03-SecretTokenValue123456"},
                stdin=None,
                files={},
            )

        def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
            return AgentReport(usage=None, events=(), crashed=False)

    spec = HarnessSpec(name="bad", adapter="bad")
    with pytest.raises(AssertionError):
        check_adapter_contract(_Nondeterministic(spec), _ctx())
    with pytest.raises(AssertionError):
        check_adapter_contract(_Leaker(spec), _ctx())


def test_fake_adapter_keeps_the_spec_it_was_given_and_has_one_of_its_own() -> None:
    spec = HarnessSpec(name="mine", adapter="cli")
    assert FakeAdapter(spec).spec == spec
    assert FakeAdapter().spec == HarnessSpec(name="fake", adapter="fake")


def test_fake_adapter_scripts_invocations_records_calls_and_fails_on_unscripted() -> None:
    inv = Invocation(argv=("/bin/fake",), env={}, stdin=None, files={})
    rep = AgentReport(usage=Usage(10, 5), events=(), crashed=False)
    fake = FakeAdapter(script=[FakeAdapterStep(invocation=inv, report=rep)])
    ctx = _ctx()
    assert fake.invocation(ctx) == inv
    assert (
        fake.report(
            ctx,
            AgentProcessResult(
                exit_code=0, timed_out=False, stdout="", stderr="", wall_seconds=0.1
            ),
        )
        == rep
    )
    assert len(fake.calls) == 2
    with pytest.raises(AssertionError):
        fake.invocation(ctx)


# --- a version off a bundle: the adapter's to read ------------------------------------------------


def test_an_adapter_reads_no_version_off_a_bundle_unless_it_says_where_one_keeps_it(
    tmp_path: Path,
) -> None:
    """The hook is the adapter's to fill. The default reads no version of any bundle, and the
    generic ``cli`` adapter keeps it, whatever a bundle holds: it knows no harness and so no
    place a version is kept."""
    (tmp_path / "package.json").write_text('{"version": "2.1.3"}', encoding="utf-8")

    assert FakeAdapter().bundle_version(str(tmp_path)) is None
    assert CliAdapter(_cli_spec()).bundle_version(str(tmp_path)) is None
    assert CliAdapter(_cli_spec()).bundle_version(str(tmp_path / "no-such-bundle")) is None
