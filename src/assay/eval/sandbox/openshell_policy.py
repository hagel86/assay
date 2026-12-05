"""The strict OpenShell policy for a trial's sandbox (EV20)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from assay.eval.sandbox.base import CredentialBinding, EgressRule, SandboxLimits, SandboxSpec

ROOT = Path(__file__).resolve().parents[4]
BOUNDARY = ROOT / "policies" / "boundary.yaml"


def _spec(*rules: EgressRule) -> SandboxSpec:
    binding = CredentialBinding(
        name="sub",
        env_var="CLAUDE_CODE_OAUTH_TOKEN",
        hosts=tuple(dict.fromkeys(rule.host for rule in rules)),
        openshell_provider="claude-subscription",
    )
    return SandboxSpec(
        name="fixture",
        image="sha256:" + "0" * 64,
        work_tree=Path("."),
        input_files={},
        bundle=None,
        env={},
        limits=SandboxLimits(cpus=1.0, memory_mb=512, pids=64, tmp_mb=64, max_tree_mb=50),
        egress=rules,
        credentials=(binding,) if rules else (),
        agent_binary="/opt/harness/bin/agent",
    )


# The specs the boundary is held for, by name.
FIXTURES: Mapping[str, SandboxSpec] = {
    "no-network": _spec(),
    "one-host": _spec(EgressRule("api.anthropic.com", 443)),
}


def build_policy(spec: SandboxSpec) -> str:
    raise NotImplementedError
