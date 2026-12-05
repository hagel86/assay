"""The strict OpenShell policy for a trial's sandbox, and its check in CI with the prover (EV20).

``build_policy`` writes the policy the OpenShell backend makes a sandbox under, from a
``SandboxSpec``. ``check`` is what CI runs: the policy of each fixture's spec against
``policies/boundary.yaml``, with the standalone ``openshell-prover`` that
``policies/openshell-prover.lock`` pins.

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

Nothing else here is a guess: the policy a fixture generates is proved within the boundary by
the prover, and the same text makes a sandbox on the gateway that runs as uid 1000, with
``/work``, the inputs and the harness writable and nothing else that was tried.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
# The one network entry's name.
POLICY = "assay"
# The workload's identity: 1000, the user OpenShell runs a sandbox as when no policy says
# (EV18). It is given as a number, since a name is one the image must have, and never 0.
USER = "1000"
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


# The specs CI checks the generated policy for, by name.
FIXTURES: Mapping[str, SandboxSpec] = {
    "no-network": _spec(),
    "one-host": _spec(EgressRule("api.anthropic.com", 443)),
}
# The control: a host no credential names. The prover must refuse it, or the check proves
# nothing.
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
    said = yaml.safe_load(where.read_text(encoding="utf-8"))
    if not isinstance(said, dict) or set(said) != {
        "version",
        "release",
        "sha256",
        "outside_model_allowlist",
    }:
        raise ValueError(f"{where} is not a lock: it names version, release, sha256 and allowlist")
    return said


@dataclass(frozen=True)
class Verdict:
    """What the prover said of one candidate: its result, its exit code, and why."""

    result: str
    exit_code: int
    reason_code: str = ""
    reason: str = ""


def _prove(prover: Sequence[str], candidate: Path, boundary: Path) -> Verdict:
    """The prover's verdict on one candidate policy, held against the boundary."""
    ran = subprocess.run(
        [
            *prover,
            "check",
            str(candidate),
            "--boundary",
            str(boundary),
            "--output",
            "json",
            "--timeout",
            "60s",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        said = json.loads(ran.stdout)
    except ValueError:
        said = None
    if not isinstance(said, dict) or "result" not in said:
        # Not the prover's answer: say what it printed instead.
        printed = (ran.stderr or ran.stdout).strip()[-300:]
        return Verdict("error", ran.returncode, "", printed or "it printed nothing")
    return Verdict(
        str(said["result"]),
        ran.returncode,
        str(said.get("reason_code") or ""),
        str(said.get("reason") or ""),
    )


def _version(prover: Sequence[str]) -> str:
    return subprocess.run(
        [*prover, "--version"], capture_output=True, text=True, check=False
    ).stdout.strip()


def _judged(verdict: Verdict, *, control: bool, allow: Sequence[str]) -> tuple[bool, str]:
    """Whether one verdict is as the check needs it, and what else to say of it.

    ``control`` says the verdict is of the widened one, which has to be found beyond the
    boundary: were it passed, nothing here would prove anything.
    """
    if control:
        ok = verdict.result == "exceeds_boundary"
        return ok, "" if ok else f" (exit {verdict.exit_code}): the control was not refused"
    if verdict.result == "within_boundary":
        return verdict.exit_code == 0, ""
    if verdict.result == "unsupported":
        ok = verdict.reason_code in allow
        return ok, (
            f": outside the prover's model: {verdict.reason} [{verdict.reason_code}]: "
            + ("allowed by the lock" if ok else "not allowed")
        )
    return False, f" (exit {verdict.exit_code}): {verdict.reason}"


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
    if out is None:
        with tempfile.TemporaryDirectory(prefix="assay-policy-") as scratch:
            return check(prover, boundary=boundary, allow=allow, out=Path(scratch))
    print(f"prover: {_version(prover)}", flush=True)
    good = True
    for name, spec in {**FIXTURES, WIDENED: WIDENED_SPEC}.items():
        candidate = out / f"{name}.yaml"
        candidate.write_text(build_policy(spec), encoding="utf-8")
        verdict = _prove(prover, candidate, boundary)
        ok, said = _judged(verdict, control=name == WIDENED, allow=allow)
        good = good and ok
        print(f"{name}: {verdict.result}{said}", flush=True)
    return 0 if good else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hold the generated OpenShell policies against their boundary."
    )
    parser.add_argument("--prover", required=True, help="the openshell-prover binary")
    parser.add_argument("--boundary", type=Path, default=BOUNDARY)
    parser.add_argument("--lock", type=Path, default=LOCK)
    args = parser.parse_args(argv)
    return check(
        [args.prover], boundary=args.boundary, allow=load_lock(args.lock)["outside_model_allowlist"]
    )


if __name__ == "__main__":
    sys.exit(main())
