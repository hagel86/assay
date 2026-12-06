"""What must hold of every policy the generator writes, held over what Hypothesis draws.

Item 5 of the testing-methods brief. ``test_eval_openshell_policy.py`` pins the policy of two
specs by hand, and the prover holds those against their boundary. Here the spec is whatever
Hypothesis draws: any hosts and ports, in any order, repeated or not, with egress or without:

- the policy is the same for the same spec, and for the same egress in another order or
  repeated: one entry, of the hosts and ports sorted and each once, bound to the harness's
  binary and to nothing else;
- with no egress there is no entry at all, whatever the binary;
- nothing else of the spec is in it: not its name, its image, its files, its environment,
  nor anything of the credential;
- the rest is fixed, and said here rather than read from the module: what may be written,
  what is read-only, the user the workload runs as, Landlock required;
- what no policy can be written for is refused: a host that is not a name or an address,
  and, where egress is asked for, a binary that is not a path.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from test_eval_openshell_policy import _spec

from assay.eval.sandbox.base import BackendUnsupported, EgressRule, SandboxSpec
from assay.eval.sandbox.openshell_policy import build_policy

# A host a policy can be written for: a name, or an address in brackets.
_HOST = st.one_of(
    st.from_regex(r"[a-z](?:[a-z0-9.-]{0,20}[a-z0-9])?", fullmatch=True),
    st.from_regex(r"\[[0-9a-f:.]{2,10}\]", fullmatch=True),
)
_PORT = st.integers(min_value=1, max_value=65535)
_RULE = st.builds(EgressRule, host=_HOST, port=_PORT)
# A harness binary: an absolute path, and nothing a glob would read.
_BINARY = st.from_regex(r"/opt/harness/bin/[A-Za-z0-9_.+-]{1,10}", fullmatch=True)
_NOT_A_HOST = st.sampled_from(
    [
        "",
        "a b",
        "a/b",
        "a:443",
        "*",
        "*.example.com",
        "ex ample.com",
        "[::g]",
        ".a",
        "a.",
        "a\nb",
        "ü.example",
    ]
)
_NOT_A_PATH = st.sampled_from(
    ["agent", "bin/agent", "", "/opt/harness bin/agent", "/a*b", "/x y", "/é", "..", "/harness;rm"]
)

# What the policy says of every trial, whoever's it is (the module's docstring says why).
_WRITABLE = ["/work", "/tmp", "/dev/null", "/sandbox", "/assay/in", "/opt/harness"]
_READ_ONLY = [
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
]
_OF_THE_TRIAL = (
    "trial-zzq",
    "f" * 64,
    "TOKEN_ZZQ",
    "zzq-not-in-the-policy",
    "zzq-input.txt",
    "/tmp/zzq-work",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "claude-subscription",
)


def _trial(*rules: EgressRule, binary: str) -> SandboxSpec:
    """A spec with something of its own in every field a policy could leak."""
    return replace(
        _spec(*rules, binary=binary),
        name="trial-zzq",
        image="sha256:" + "f" * 64,
        env={"TOKEN_ZZQ": "zzq-not-in-the-policy", "PATH": "/usr/bin"},
        input_files={"zzq-input.txt": b"zzq"},
        work_tree=Path("/tmp/zzq-work"),
    )


def _read(spec: SandboxSpec) -> tuple[str, dict[str, Any]]:
    text = build_policy(spec)
    said: dict[str, Any] = yaml.safe_load(text)
    return text, said


@settings(max_examples=60)
@given(rules=st.lists(_RULE, max_size=6), binary=_BINARY)
def test_the_policy_is_one_entry_of_the_hosts_and_ports_sorted_once_and_bound_to_the_binary(
    rules: list[EgressRule], binary: str
) -> None:
    spec = _trial(*rules, binary=binary)
    text, said = _read(spec)
    assert text == build_policy(spec)
    endpoints = sorted({(rule.host, rule.port) for rule in rules})
    if endpoints:
        assert set(said) == {
            "version",
            "filesystem_policy",
            "landlock",
            "process",
            "network_policies",
        }
        assert set(said["network_policies"]) == {"assay"}
        entry = said["network_policies"]["assay"]
        assert set(entry) == {"endpoints", "binaries"}
        assert entry["endpoints"] == [
            {
                "host": host,
                "port": port,
                "protocol": "rest",
                "access": "read-write",
                "enforcement": "enforce",
            }
            for host, port in endpoints
        ]
        assert entry["binaries"] == [{"path": binary}]
    else:
        assert set(said) == {"version", "filesystem_policy", "landlock", "process"}
    # Nothing else of the spec is in it.
    for own in _OF_THE_TRIAL:
        assert own not in text


@given(
    rules=st.lists(_RULE, max_size=6).flatmap(
        lambda rules: st.tuples(st.just(rules), st.permutations(rules))
    ),
    binary=_BINARY,
)
def test_the_policy_follows_the_egress_and_not_its_order_nor_its_repetitions(
    rules: tuple[list[EgressRule], list[EgressRule]], binary: str
) -> None:
    drawn, other = rules
    spec = _trial(*drawn, binary=binary)
    assert build_policy(_trial(*other, binary=binary)) == build_policy(spec)
    assert build_policy(_trial(*drawn, *reversed(drawn), binary=binary)) == build_policy(spec)
    # And the binary is the one thing of the entry that follows the spec's binary.
    if drawn:
        assert build_policy(_trial(*drawn, binary=binary + "x")) != build_policy(spec)


@given(binary=_BINARY | _NOT_A_PATH)
def test_with_no_egress_there_is_no_entry_and_the_binary_is_not_asked_about(binary: str) -> None:
    text, said = _read(_trial(binary=binary))
    assert "network_policies" not in said
    if binary:
        assert binary not in text


@settings(max_examples=60)
@given(rules=st.lists(_RULE, max_size=5), binary=_BINARY)
def test_the_rest_of_the_policy_is_fixed_and_not_the_spec_s(
    rules: list[EgressRule], binary: str
) -> None:
    _, said = _read(_trial(*rules, binary=binary))
    assert said["version"] == 1
    assert said["filesystem_policy"] == {
        "include_workdir": False,
        "read_only": _READ_ONLY,
        "read_write": _WRITABLE,
    }
    assert said["landlock"] == {"compatibility": "hard_requirement"}
    assert said["process"] == {"run_as_user": "1000", "run_as_group": "1000"}


@given(host=_NOT_A_HOST, port=_PORT, good=st.lists(_RULE, max_size=3))
def test_no_policy_is_written_for_a_host_that_is_not_a_name_or_an_address(
    host: str, port: int, good: list[EgressRule]
) -> None:
    try:
        spec = _trial(*good, EgressRule(host, port), binary="/opt/harness/bin/agent")
    except ValueError:
        # The spec itself will not have it (no host, or a wildcard): no policy is asked for.
        return
    with pytest.raises(BackendUnsupported):
        build_policy(spec)


@given(rules=st.lists(_RULE, min_size=1, max_size=3), binary=_NOT_A_PATH)
def test_with_egress_asked_for_the_binary_has_to_be_a_path(
    rules: list[EgressRule], binary: str
) -> None:
    with pytest.raises(BackendUnsupported):
        build_policy(_trial(*rules, binary=binary))
