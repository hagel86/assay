"""The strict OpenShell policy for a trial's sandbox, built from a SandboxSpec (EV20).

``build_policy`` writes the policy the OpenShell backend makes a sandbox under. It is
deterministic, and what it writes is held against ``policies/boundary.yaml`` in CI by the
prover (this PR's second half).

Three things here are not what the spec's acceptance says, each for something the gateway does
(5 Dec 2026, OpenShell 0.1.11), and each measured before it was written:

- ``/assay/in`` and ``/opt/harness`` are writable. A sandbox has no mounts: what the agent is
  to read is unpacked into it after it is made, by the user the agent runs as. OpenShell
  refuses an upload into a read-only path, at create too.
- The workload runs as uid 1000, given as a number: it is the user OpenShell runs a sandbox as
  when no policy says. A name is one the image must have: ``sandbox`` was refused.
- HOME is ``/sandbox``, which is where OpenShell puts that user's home.

**What a network entry's binary is.** OpenShell names the process behind a connection by the
executable the kernel runs, every link in its path resolved (``/bin/bash`` is
``/usr/bin/bash``, ``python3`` is ``python3.12``; a script's is its interpreter's), and lets a
connection through only when the entry names that path. So the spec's binary must be the
executable file itself: named by a link to it, the connection is denied and the sandbox's log
says ``DENIED <the executable>(<pid>) -> <host>:<port>``. An executable at the named path is
admitted whoever owns it, and ``/opt/harness`` is the agent's to write: the binding keeps the
agent's own processes from the credential's hosts, and is no bar to one that replaces the
harness first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressRule,
    SandboxLimits,
    SandboxSpec,
)

ROOT = Path(__file__).resolve().parents[4]
BOUNDARY = ROOT / "policies" / "boundary.yaml"
LOCK = ROOT / "policies" / "openshell-prover.lock"
WORKFLOW = ROOT / ".github" / "workflows" / "openshell-prover.yml"

# Where the workload runs, scratch, the null device, HOME, and the two the agent only reads
# but a sandbox cannot make read-only.
HOME_DIR = "/sandbox"
READ_WRITE = ("/work", "/tmp", "/dev/null", HOME_DIR, "/assay/in", "/opt/harness")
# Read-only: the system's directories, wherever the image has them.
READ_ONLY = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc",
    "/opt",
    "/app",
    "/var",
    "/home",
    "/root",
    "/proc",
    "/sys",
    "/dev/urandom",
)
# The workload's identity, and the one network entry's name.
USER = "1000"
POLICY = "assay"
# A host a policy can be written for: a name, or an address in brackets.
EXPRESSIBLE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\]")
# A harness binary: an absolute path, and nothing a glob would read.
_A_PATH = re.compile(r"/[A-Za-z0-9_./+-]+")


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


# The specs a generated policy is held against the boundary for, by name.
FIXTURES: Mapping[str, SandboxSpec] = {
    "no-network": _spec(),
    "one-host": _spec(EgressRule("api.anthropic.com", 443)),
}


# The control for the check in CI: the one-host fixture with one host more, which the
# boundary must refuse, or the check proves nothing.
WIDENED = "widened"
WIDENED_SPEC = _spec(EgressRule("api.anthropic.com", 443), EgressRule("example.com", 443))


def build_policy(spec: SandboxSpec) -> str:
    """The policy for a trial's sandbox under ``spec``, as YAML. Deterministic.

    One network entry, holding the credential's hosts and ports and the harness's binary and
    nothing else; no network policy when the spec asks for no egress. What no policy can be
    written for is refused.
    """
    endpoints = sorted({(rule.host, rule.port) for rule in spec.egress})
    for host, _ in endpoints:
        if EXPRESSIBLE.fullmatch(host) is None:
            raise BackendUnsupported(f"no policy can be written for the egress host {host!r}")
    policy: dict[str, Any] = {
        "version": 1,
        "filesystem_policy": {
            "include_workdir": False,
            "read_only": list(READ_ONLY),
            "read_write": list(READ_WRITE),
        },
        "landlock": {"compatibility": "hard_requirement"},
        "process": {"run_as_user": USER, "run_as_group": USER},
    }
    if endpoints:
        if _A_PATH.fullmatch(spec.agent_binary) is None:
            raise BackendUnsupported(
                f"egress is asked for and the harness binary is not a path: {spec.agent_binary!r}"
            )
        policy["network_policies"] = {
            POLICY: {
                "endpoints": [
                    {
                        "host": host,
                        "port": port,
                        "protocol": "rest",
                        "access": "read-write",
                        "enforcement": "enforce",
                    }
                    for host, port in endpoints
                ],
                "binaries": [{"path": spec.agent_binary}],
            }
        }
    return yaml.safe_dump(policy, sort_keys=False, default_flow_style=False)


def load_lock(where: Path = LOCK) -> dict[str, Any]:
    """What the lock pins: the prover's version, its release, each asset's SHA-256, and what a
    generated policy may use all the same though the prover's model does not cover it."""
    raise NotImplementedError


def check(
    prover: Sequence[str],
    *,
    boundary: Path = BOUNDARY,
    allow: Sequence[str] = (),
    out: Path | None = None,
) -> int:
    """What CI runs: each fixture's policy and the widened one, held against the boundary.

    Says the prover's version and what it said of each. Returns 0 only when every fixture's is
    found within the boundary, none uses what the prover's model does not cover unless the lock
    allows that by name, and the widened one is found beyond it.
    """
    raise NotImplementedError
