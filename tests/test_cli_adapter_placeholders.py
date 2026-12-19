"""What the generic `cli` adapter fills a harness's command and environment with. The bundle's
directory is the sandbox's where it says one, and `/opt/harness` where it says none; the
prompt and the run's parameters reach both the command and the environment."""

from __future__ import annotations

from dataclasses import replace

from test_eval_adapters import _cli_spec, _ctx

from assay.eval.adapters import CliAdapter, check_adapter_contract
from assay.eval.adapters.base import TrialContext
from assay.eval.types import HarnessSpec


def _harness(command: tuple[str, ...], env: tuple[tuple[str, str], ...] = ()) -> HarnessSpec:
    return _cli_spec(command=command, env=env)


def test_the_bundle_s_directory_is_what_the_sandbox_says() -> None:
    adapter = CliAdapter(_harness(("{bundle_dir}/bin/agent",)))

    said = adapter.invocation(_cli_ctx(bundle_dir="/opt/other"))

    assert said.argv == ("/opt/other/bin/agent",)


def test_the_bundle_s_directory_is_the_harness_s_own_where_the_sandbox_says_none() -> None:
    adapter = CliAdapter(_harness(("{bundle_dir}/bin/agent",)))

    said = adapter.invocation(_cli_ctx())

    assert said.argv == ("/opt/harness/bin/agent",)


def test_the_prompt_and_a_parameter_reach_the_command_and_the_environment() -> None:
    adapter = CliAdapter(
        _harness(
            ("agent", "{prompt}", "{param.effort}"),
            (("MODE", "{param.effort}"), ("SAID", "{prompt}")),
        )
    )

    said = adapter.invocation(_cli_ctx(bundle_dir="/opt/harness"))

    assert said.argv == ("agent", "Fix the bug in app.py", "high")
    assert said.env == {"MODE": "high", "SAID": "Fix the bug in app.py"}
    check_adapter_contract(adapter, _cli_ctx(bundle_dir="/opt/harness"))


def _cli_ctx(**vars: str) -> TrialContext:
    """The context with only ``vars`` from the sandbox: none of its own, where none is given."""
    return replace(_ctx(), vars=vars)
