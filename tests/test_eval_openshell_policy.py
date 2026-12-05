"""The strict OpenShell policy generated from a SandboxSpec, and its check in CI with the
standalone prover (EV20).

Nothing here talks to a gateway. The prover itself is run by one test, marked for a machine
that has it; the rest give the check a stand-in that answers as the prover does.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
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
from assay.eval.sandbox.openshell_policy import (
    BOUNDARY,
    FIXTURES,
    LOCK,
    WIDENED_SPEC,
    WORKFLOW,
    build_policy,
    check,
    load_lock,
)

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
_WITHIN = {"result": "within_boundary", "exit_code": 0}
_EXCEEDS = {"result": "exceeds_boundary", "exit_code": 1}
_OUTSIDE = {
    "result": "unsupported",
    "exit_code": 3,
    "reason_code": "unsupported_policy_shape",
    "reason": "candidate policy uses network middleware controls",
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


def _fake_prover(where: Path, answers: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """A stand-in for the prover, answering by the name of the candidate file it is given."""
    answers_file = where / "answers.json"
    answers_file.write_text(json.dumps(answers), encoding="utf-8")
    script = where / "fake_prover.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        "    print('fake-prover 0.0.0'); sys.exit(0)\n"
        "answers = json.loads(Path(sys.argv[1]).read_text())\n"
        "name = Path(sys.argv[sys.argv.index('check') + 1]).stem\n"
        "answer = answers[name]\n"
        "print(json.dumps({'prover_version': '0.0.0', **answer}))\n"
        "sys.exit(answer['exit_code'])\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script), str(answers_file)]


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
    # Egress with no harness binary to bind it to.
    with pytest.raises(BackendUnsupported, match="binary"):
        build_policy(_spec(_HOST, binary=""))
    with pytest.raises(BackendUnsupported, match="binary"):
        build_policy(replace(_spec(_HOST), agent_binary="/opt/harness/*"))


def test_the_lock_pins_the_prover_and_the_workflow_names_the_same() -> None:
    assert (LOCK, BOUNDARY, WORKFLOW) == (
        _ROOT / "policies" / "openshell-prover.lock",
        _ROOT / "policies" / "boundary.yaml",
        _ROOT / ".github" / "workflows" / "openshell-prover.yml",
    )
    lock = load_lock(LOCK)
    assert re.fullmatch(r"\d+\.\d+\.\d+", lock["version"])
    assert lock["release"] == (
        f"https://github.com/ai-openshell/openshell/releases/download/v{lock['version']}"
    )
    linux = "openshell-prover-x86_64-unknown-linux-musl.tar.gz"
    assert set(lock["sha256"]) == {
        linux,
        "openshell-prover-aarch64-unknown-linux-musl.tar.gz",
    }
    assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in lock["sha256"].values())
    assert lock["outside_model_allowlist"] == []
    workflow = WORKFLOW.read_text(encoding="utf-8")
    (url,) = re.findall(
        r"https://github\.com/ai-openshell/openshell/releases/download/\S+", workflow
    )
    assert url == f"{lock['release']}/{linux}"
    assert f"{lock['sha256'][linux]}  " in workflow
    assert "sha256sum --check" in workflow and "curl --fail" in workflow
    assert "openshell_policy --prover" in workflow


def test_the_workflow_is_one_github_can_read_and_its_steps_do_what_it_says() -> None:
    lock = load_lock(LOCK)
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    (job,) = workflow["jobs"].values()
    assert job["runs-on"] == "ubuntu-latest"
    assert [step["uses"] for step in job["steps"] if "uses" in step] == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v6",
    ]
    # What the steps run, in order: each one line of shell that does one thing.
    ran = [step["run"] for step in job["steps"] if "run" in step]
    assert ran[0] == "uv sync --all-groups --locked"
    linux = "openshell-prover-x86_64-unknown-linux-musl.tar.gz"
    assert f"{lock['release']}/{linux}" in ran[1] and "--fail" in ran[1]
    assert f"{lock['sha256'][linux]}  " in ran[2] and "sha256sum --check --strict" in ran[2]
    assert "tar -xzf" in ran[3] and "--version" in ran[4]
    assert ran[5].endswith('openshell_policy --prover "$RUNNER_TEMP/openshell-prover"'), ran[5]


def test_the_boundary_holds_every_policy_a_fixture_generates_and_not_the_widened_one() -> None:
    boundary = yaml.safe_load(BOUNDARY.read_text(encoding="utf-8"))
    assert "*" not in BOUNDARY.read_text(encoding="utf-8")
    for name, spec in FIXTURES.items():
        policy = _policy(spec)
        for section in ("version", "filesystem_policy", "landlock", "process"):
            assert policy[section] == boundary[section], name
        for key, entry in policy.get("network_policies", {}).items():
            assert entry["endpoints"] == boundary["network_policies"][key]["endpoints"], name
    widened = _policy(WIDENED_SPEC)
    (entry,) = widened["network_policies"].values()
    assert entry["endpoints"][-1] not in boundary["network_policies"]["assay"]["endpoints"]


def test_the_check_passes_only_what_is_within_the_boundary_and_refuses_the_widened_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(labels: Mapping[str, Mapping[str, Any]], allow: Sequence[str] = ()) -> int:
        capsys.readouterr()
        return check(_fake_prover(tmp_path, labels), allow=allow)

    assert run({"no-network": _WITHIN, "one-host": _WITHIN, "widened": _EXCEEDS}) == 0
    # A fixture the prover does not pass.
    assert run({"no-network": _WITHIN, "one-host": _EXCEEDS, "widened": _EXCEEDS}) == 1
    # The widened one passed: the check would prove nothing. Nor is one the prover cannot
    # rule on a refusal of it.
    assert run({"no-network": _WITHIN, "one-host": _WITHIN, "widened": _WITHIN}) == 1
    assert run({"no-network": _WITHIN, "one-host": _WITHIN, "widened": _OUTSIDE}) == 1
    # A feature the prover's model does not cover is refused, and said.
    assert run({"no-network": _WITHIN, "one-host": _OUTSIDE, "widened": _EXCEEDS}) == 1
    said = capsys.readouterr().out
    assert "prover: fake-prover 0.0.0" in said and "outside the prover's model" in said
    assert "uses network middleware controls" in said and "unsupported_policy_shape" in said
    assert "not allowed" in said
    # Unless the lock allows that one by name.
    assert (
        run(
            {"no-network": _WITHIN, "one-host": _OUTSIDE, "widened": _EXCEEDS},
            allow=["unsupported_policy_shape"],
        )
        == 0
    )
    assert "allowed by the lock" in capsys.readouterr().out
    # A binary that is not the prover is no pass.
    assert check(["/usr/bin/true"]) == 1
    assert "error (exit 0): it printed nothing" in capsys.readouterr().out


@pytest.mark.openshell
def test_the_prover_passes_what_is_generated_and_fails_what_is_widened(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prover = shutil.which("openshell-prover")
    if prover is None:
        pytest.skip("openshell-prover is not on the PATH")
    version = subprocess.run(
        [prover, "--version"], capture_output=True, text=True, check=False
    ).stdout.strip()
    if load_lock(LOCK)["version"] not in version:
        pytest.skip(f"the prover on the PATH is of another version: {version}")
    assert check([prover], out=tmp_path) == 0
    said = capsys.readouterr().out.splitlines()
    assert said == [
        f"prover: {version}",
        "no-network: within_boundary",
        "one-host: within_boundary",
        "widened: exceeds_boundary",
    ]
    assert (tmp_path / "one-host.yaml").read_text(encoding="utf-8") == build_policy(
        FIXTURES["one-host"]
    )
