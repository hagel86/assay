"""The strict OpenShell policy generated from a SandboxSpec, and the boundary it stays within
(EV20).

Nothing here talks to a gateway or runs the prover: the policy is read back from its text and
held against the boundary's shape. Each fact it encodes was measured on the gateway.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressRule,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.openshell_policy import BOUNDARY, FIXTURES, build_policy

_ROOT = Path(__file__).resolve().parents[1]
_BINARY = "/opt/harness/bin/agent"
_HOST = EgressRule("api.anthropic.com", 443)
# The fields the schema names for an endpoint, copied from the policy schema reference
# (docs.nvidia.com/openshell, how-it-works/policies/schema, 5 Dec 2026).
_ENDPOINT_FIELDS = {
    "host",
    "port",
    "ports",
    "path",
    "allowed_ips",
    "protocol",
    "enforcement",
    "access",
    "rules",
    "deny_rules",
    "tls",
    "allow_encoded_slash",
    "credential_binding",
    "request_body_credential_rewrite",
    "websocket_credential_rewrite",
    "allow_uninspected_credentials",
    "credential_signing",
    "signing_service",
    "signing_region",
    "persisted_queries",
    "graphql_persisted_queries",
    "graphql_max_body_bytes",
    "mcp",
    "json_rpc",
}


def _spec(*rules: EgressRule, binary: str = _BINARY) -> SandboxSpec:
    binding = CredentialBinding(
        name="sub",
        env_var="CLAUDE_CODE_OAUTH_TOKEN",
        hosts=tuple(dict.fromkeys(rule.host for rule in rules)) or ("api.anthropic.com",),
        openshell_provider="claude-subscription",
    )
    return SandboxSpec(
        name="t",
        image="sha256:" + "0" * 64,
        work_tree=Path("."),
        input_files={},
        bundle=None,
        env={},
        limits=SandboxLimits(cpus=1.0, memory_mb=512, pids=64, tmp_mb=64, max_tree_mb=50),
        egress=rules,
        credentials=(binding,) if rules else (),
        agent_binary=binary,
    )


def _policy(spec: SandboxSpec) -> dict[str, Any]:
    said: dict[str, Any] = yaml.safe_load(build_policy(spec))
    return said


def test_one_egress_host_makes_one_entry_bound_to_the_harness_binary() -> None:
    (entry,) = _policy(_spec(_HOST))["network_policies"].values()
    assert entry["endpoints"] == [
        {
            "host": "api.anthropic.com",
            "port": 443,
            "protocol": "rest",
            "access": "read-write",
            "enforcement": "enforce",
        }
    ]
    assert entry["binaries"] == [{"path": _BINARY}]
    assert "network_policies" not in _policy(_spec())


def test_nothing_in_it_is_wider_than_the_trial_needs() -> None:
    text = build_policy(_spec(_HOST, EgressRule("api.anthropic.com", 8443)))
    assert "*" not in text
    policy = yaml.safe_load(text)
    files = policy["filesystem_policy"]
    # The inputs and the harness are writable, where the acceptance says read-only. A sandbox
    # has no mounts, and what the agent is to read is unpacked into it after it is made, by
    # the user the agent runs as. OpenShell refuses an upload into a read-only path, at
    # create too (the gateway, 5 Dec 2026).
    assert files["read_write"] == [
        "/work",
        "/tmp",
        "/dev/null",
        "/sandbox",
        "/assay/in",
        "/opt/harness",
    ]
    assert files["include_workdir"] is False
    assert not set(files["read_write"]) & set(files["read_only"])
    paths = files["read_only"] + files["read_write"]
    assert all(path.startswith("/") and ".." not in path for path in paths)
    assert len(paths) <= 256
    assert policy["landlock"] == {"compatibility": "hard_requirement"}
    # The workload runs as uid 1000, the user OpenShell runs a sandbox as when no policy says
    # (EV18), and never as root. A name is refused unless the image has that user.
    assert policy["process"] == {"run_as_user": "1000", "run_as_group": "1000"}
    assert policy["version"] == 1


def test_it_has_no_field_the_schema_does_not_name() -> None:
    policy = _policy(_spec(_HOST))
    assert set(policy) <= {
        "version",
        "filesystem_policy",
        "landlock",
        "process",
        "network_policies",
        "network_middlewares",
    }
    assert set(policy["filesystem_policy"]) <= {"include_workdir", "read_only", "read_write"}
    assert set(policy["landlock"]) <= {"compatibility"}
    assert set(policy["process"]) <= {"run_as_user", "run_as_group"}
    for entry in policy.get("network_policies", {}).values():
        assert set(entry) <= {"name", "endpoints", "binaries"}
        for endpoint in entry["endpoints"]:
            assert set(endpoint) <= _ENDPOINT_FIELDS
        for binary in entry["binaries"]:
            assert set(binary) <= {"path"}


def test_it_is_deterministic_and_follows_the_egress_host() -> None:
    assert build_policy(_spec(_HOST)) == build_policy(_spec(_HOST))
    other = _spec(EgressRule("api.openai.com", 443))
    assert build_policy(_spec(_HOST)) != build_policy(other)
    # The same two rules, named in either order, make the same policy.
    two = (EgressRule("api.anthropic.com", 443), EgressRule("api.anthropic.com", 8443))
    assert build_policy(_spec(*two)) == build_policy(_spec(*reversed(two)))


def test_what_no_policy_can_be_written_for_is_refused() -> None:
    for host in ("api/anthropic.com", "in valid", "api.anthropic.com/**"):
        with pytest.raises((ValueError, BackendUnsupported)):
            build_policy(_spec(EgressRule(host, 443)))
    # Egress with no harness binary to bind it to, or a pattern where a path should be.
    with pytest.raises(BackendUnsupported, match="binary"):
        build_policy(_spec(_HOST, binary=""))
    with pytest.raises(BackendUnsupported, match="binary"):
        build_policy(replace(_spec(_HOST), agent_binary="/opt/harness/*"))


def test_the_boundary_holds_every_policy_a_fixture_generates() -> None:
    assert BOUNDARY == _ROOT / "policies" / "boundary.yaml"
    text = BOUNDARY.read_text(encoding="utf-8")
    assert "*" not in text
    boundary = yaml.safe_load(text)
    for name, spec in FIXTURES.items():
        policy = _policy(spec)
        for section in ("version", "filesystem_policy", "landlock", "process"):
            assert policy[section] == boundary[section], name
        for key, entry in policy.get("network_policies", {}).items():
            assert entry["endpoints"] == boundary["network_policies"][key]["endpoints"], name
