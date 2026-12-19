"""An arm's tools: the MCP servers, the hooks and the extra arguments the eval config names for
it, given to its harness by the harness's adapter. The config describes them as any harness
takes them, and the adapter translates: the core of assay names no harness's flag and no MCP
product. An adapter that knows no way to pass servers or hooks refuses them, and a run with
such an arm is refused before any trial.

A trial runs through :func:`execute_trial`, which puts the arm's tools into every context the
harness's adapter is asked of and then is `assay.eval.setup.execute_trial`. Where an arm names
no tools the adapter is the one it was given. What each arm named is kept with the run
(:func:`recorded`) and said by a report (:func:`said_of`, :func:`tools_line`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

from assay.eval import setup
from assay.eval.adapters.base import AgentProcessResult, HarnessAdapter, Invocation, TrialContext
from assay.eval.grader import Grader
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.store import EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeCache
from assay.eval.types import ArmSpec, EvalConfig, canonical_json

NO_TOOLS = "none"


def unsupported(adapters: Mapping[str, HarnessAdapter], arms: Sequence[ArmSpec]) -> str | None:
    """Why a run cannot give each of its arms its tools, or None where it can: the first arm
    that names an MCP server or a hook and whose harness's adapter has no way to give them,
    named with the arm and its harness. Arguments alone are every command's to give."""
    for arm in arms:
        if not arm.tools.named:
            continue
        adapter = adapters.get(arm.harness)
        if adapter is None:
            continue
        refused = adapter.refused_tools()
        if refused is not None:
            return f"arm {arm.id}: {refused} (harness {arm.harness})"
    return None


class _OfArm:
    """A harness's adapter as a trial of one arm has it: the arm's tools are in every context
    the adapter is asked of. Everything else is the adapter's own."""

    def __init__(self, adapter: HarnessAdapter, tools: object) -> None:
        self.spec = adapter.spec
        self.kind = adapter.kind
        self._adapter = adapter
        self._tools = tools

    def _of(self, ctx: TrialContext) -> TrialContext:
        return replace(ctx, tools=cast(Any, self._tools))

    def invocation(self, ctx: TrialContext) -> Invocation:
        return self._adapter.invocation(self._of(ctx))

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> Any:
        return self._adapter.report(self._of(ctx), result)

    def refused_tools(self) -> str | None:
        return self._adapter.refused_tools()

    def bundle_version(self, bundle: str) -> str | None:
        return self._adapter.bundle_version(bundle)


def execute_trial(
    trial: EvalTrial,
    task: EvalTask,
    arm: ArmSpec,
    adapter: HarnessAdapter,
    sandbox: SandboxBackend,
    trees: TreeCache,
    grader: Grader,
    config: EvalConfig,
    **what: Any,
) -> Any:
    """`assay.eval.setup.execute_trial` for a trial whose arm names tools: the harness's
    adapter is given the arm's tools in every context it is asked of. Where the arm names none
    it is that, with the adapter as it was given."""
    if arm.tools.named or arm.tools.args:
        adapter = cast(HarnessAdapter, _OfArm(adapter, arm.tools))
    return setup.execute_trial(trial, task, arm, adapter, sandbox, trees, grader, config, **what)


def recorded(arms: Sequence[ArmSpec]) -> dict[str, str]:
    """What a run keeps of its arms' tools, by arm id: the tools in their canonical form, or
    :data:`NO_TOOLS` where an arm named none."""
    return {
        arm.id: canonical_json(arm.tools) if arm.tools.named or arm.tools.args else NO_TOOLS
        for arm in arms
    }


def said_of(recorded: str | None) -> object:
    """An arm's recorded tools as a report says them: None where none is recorded,
    :data:`NO_TOOLS` where the arm named none, and else what was named by name and by count —
    the servers' names, how many hooks and how many arguments. A record that cannot be read is
    none recorded."""
    if recorded is None:
        return None
    if recorded == NO_TOOLS:
        return NO_TOOLS
    try:
        held = json.loads(recorded)
        return {
            "mcp_servers": [one["name"] for one in held["mcp_servers"]],
            "hooks": len(held["hooks"]),
            "args": len(held["args"]),
        }
    except (ValueError, KeyError, TypeError):
        return None


def tools_line(said: object) -> str:
    """An arm's tools as a line says them."""
    if said is None:
        return "  tools: not recorded"
    if said == NO_TOOLS:
        return "  tools: none"
    named = cast(dict[str, Any], said)
    servers = ",".join(named["mcp_servers"]) or NO_TOOLS
    return f"  tools: mcp_servers={servers}  hooks={named['hooks']}  args={named['args']}"
