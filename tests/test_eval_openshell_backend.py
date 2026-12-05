"""The OpenShell backend: a sandbox made and ended, on the CLI's double (EV19).

Nothing here talks to a gateway. What the real system does is what the double was told, each
fact from the EV18 spike or from the gateway on 5 Dec 2026.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressRule,
    SandboxError,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.openshell_backend import (
    OpenShellBackend,
    OpenShellHandle,
)
from assay.testing.fake_openshell import FakeOpenShell

_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_CANARY = "sk-ant-oat01-CANARY-REAL-TOKEN-0123456789abcdef"
_HOST = "api.anthropic.com"
_DIGEST = "sha256:" + "a" * 64
_DERIVED = "sha256:" + "b" * 64
_PLACEHOLDER = "openshell:resolve:env:fake-placeholder-0123456789"
_POLICY = "/policies/strict.yaml"
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_BINDING = CredentialBinding(
    name="sub",
    env_var="CLAUDE_CODE_OAUTH_TOKEN",
    hosts=(_HOST,),
    source_env=_TOKEN_ENV,
    openshell_provider="claude-subscription",
)
_AGENT = ["/opt/harness/bin/agent", "-p"]


class _Docker:
    """The docker the gateway uses, as far as a sandbox's image goes: no image kept, a build
    that says one."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        if argv[1] == "image":
            return (1, "", "Error response from daemon: No such image")
        if argv[1] == "build":
            Path(argv[argv.index("--iidfile") + 1]).write_text(_DERIVED + "\n", encoding="utf-8")
        return (0, "", "")


def _backend(cli: FakeOpenShell, docker: _Docker | None = None, **what: Any) -> OpenShellBackend:
    return OpenShellBackend(cli=cli, policy=Path(_POLICY), docker=docker or _Docker(), **what)


def _spec(work: Path, **what: Any) -> SandboxSpec:
    work.mkdir(parents=True, exist_ok=True)
    base: dict[str, Any] = {
        "name": "t1",
        "image": _DIGEST,
        "work_tree": work,
        "input_files": {},
        "bundle": None,
        "env": {},
        "limits": _LIMITS,
    }
    return SandboxSpec(**{**base, **what})


def _credentialed(work: Path, **what: Any) -> SandboxSpec:
    egress = (EgressRule(host=_HOST, port=443),)
    return _spec(work, egress=egress, credentials=(_BINDING,), **what)


def _made(backend: OpenShellBackend, spec: SandboxSpec) -> OpenShellHandle:
    handle = backend.create(spec)
    assert isinstance(handle, OpenShellHandle)
    return handle


def _values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


def _kinds(calls: Sequence[Sequence[str]]) -> list[str]:
    return [" ".join(call[:2]) if call[0] == "sandbox" else call[0] for call in calls]


def test_a_sandbox_is_made_from_the_task_image_under_the_policy_with_its_files_in_it(
    tmp_path: Path,
) -> None:
    cli, docker = FakeOpenShell(), _Docker()
    work = tmp_path / "tree"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "mod.py").write_text("x = 1\n")
    backend = _backend(cli, docker=docker, run="run-1")
    handle = _made(
        backend,
        _spec(work, input_files={"prompt.txt": b"do it\n"}, env={"A": "1", "LANG": "C.UTF-8"}),
    )
    name = handle.name
    assert name.startswith("assay-") and len(name) <= 19 and name.startswith(backend.prefix)
    # The image is the task image with its layer, by the ID the build gave. The policy is the
    # file the backend was given. No provider is asked for, and none is made from the host.
    (made,) = [call for call in cli.calls if call[:2] == ["sandbox", "create"]]
    assert made[made.index("--from") + 1] == _DERIVED
    assert made[made.index("--name") + 1] == name
    assert _values(made, "--policy") == [_POLICY] and _values(made, "--provider") == []
    assert "--no-auto-providers" in made and _values(made, "--approval-mode") == ["manual"]
    # What the agent's harness asked for at create, and the limits.
    assert _values(made, "--env") == ["A=1", "LANG=C.UTF-8"]
    assert _values(made, "--cpu") == ["1"] and _values(made, "--memory") == ["512Mi"]
    assert [call[:2] for call in docker.calls] == [
        ["docker", "image"],
        ["docker", "tag"],
        [
            "docker",
            "build",
        ],
    ]
    # The tree and the inputs went in as one archive, which the sandbox was asked to unpack.
    (sent,) = [call for call in cli.calls if call[:2] == ["sandbox", "upload"]]
    assert "--no-git-ignore" in sent and sent[-1] == "/tmp/assay-tree.tar"
    held = cli.sandboxes[name].files
    assert {path: data for path, data in held.items() if path != "/tmp/assay-tree.tar"} == {
        "/work/pkg/mod.py": b"x = 1\n",
        "/assay/in/prompt.txt": b"do it\n",
    }
    assert (handle.vars, handle.network_enabled) == ({"bundle_dir": "/opt/harness"}, False)
    assert _kinds(cli.calls) == ["sandbox create", "sandbox upload", "sandbox exec"]


def test_the_credential_is_the_provider_s_and_the_backend_never_reads_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_TOKEN_ENV, _CANARY)
    # OpenShell puts its own placeholder in place of one passed in with --env (EV18).
    cli = FakeOpenShell(placeholder_variables=("CLAUDE_CODE_OAUTH_TOKEN",))
    backend = _backend(cli, run="run-1")
    first = _made(backend, _credentialed(tmp_path / "a"))
    second = _made(backend, _credentialed(tmp_path / "b"))
    try:
        assert first.name != second.name
        made, other = [call for call in cli.calls if call[:2] == ["sandbox", "create"]]
        assert _values(made, "--provider") == ["claude-subscription"]
        # A placeholder of the backend's own minting is passed in, a different one a trial.
        minted = dict(value.split("=", 1) for value in _values(made, "--env"))
        again = dict(value.split("=", 1) for value in _values(other, "--env"))
        placeholder = minted["CLAUDE_CODE_OAUTH_TOKEN"]
        assert placeholder.startswith("assay-placeholder-") and len(placeholder) > 40
        assert again["CLAUDE_CODE_OAUTH_TOKEN"] != placeholder
        # What the agent is given is what the sandbox has: OpenShell's own, read back from it.
        assert first.vars == {
            "bundle_dir": "/opt/harness",
            "base_url": "https://api.anthropic.com",
            "credential": _PLACEHOLDER,
        }
        assert first.network_enabled is True
        # The token is nowhere the backend said or wrote: it never looked for it.
        assert _CANARY not in repr(cli.calls) + repr(cli.stdins)
        assert _TOKEN_ENV not in repr(cli.calls)
    finally:
        backend.destroy(first)
        backend.destroy(second)
    # Every call made for the two trials: none changes a policy, approves anything, or makes
    # a provider out of what the host has.
    assert sorted(set(_kinds(cli.calls))) == [
        "sandbox create",
        "sandbox delete",
        "sandbox exec",
        "sandbox upload",
    ]


def test_a_create_that_fails_takes_its_sandbox_away(
    tmp_path: Path,
) -> None:
    cli = FakeOpenShell(fail={"upload": (1, "the upload was refused")})
    backend = _backend(cli)
    with pytest.raises(SandboxError, match="the upload was refused"):
        backend.create(_spec(tmp_path / "w"))
    assert cli.sandboxes == {} and backend.active_handles == 0
    assert _kinds(cli.calls) == ["sandbox create", "sandbox upload", "sandbox delete"]


def test_what_this_backend_cannot_serve_is_refused_before_anything_is_made(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    rule = EgressRule(host=_HOST, port=443)
    cases = [
        (_spec(tmp_path / "1", egress=(rule,), credentials=()), "egress needs a credential"),
        (
            _spec(
                tmp_path / "2",
                egress=(EgressRule(host="api/anthropic.com"),),
                credentials=(replace(_BINDING, hosts=("api/anthropic.com",)),),
            ),
            "no policy can be written",
        ),
        (
            _spec(
                tmp_path / "3",
                egress=(rule,),
                credentials=(replace(_BINDING, openshell_provider=None),),
            ),
            "openshell_provider",
        ),
        (_spec(tmp_path / "4", env={"A": "two\nlines"}), "newline"),
    ]
    for spec, why in cases:
        with pytest.raises(BackendUnsupported, match=why):
            backend.create(spec)
    assert cli.calls == []
    # And a work tree that is not on the host is the sandbox's error, not an empty tree: the
    # sandbox is made first, nothing is put in it, and it is taken away.
    missing = _spec(tmp_path / "5")
    shutil.rmtree(tmp_path / "5")
    with pytest.raises(SandboxError, match="the work tree is not a directory"):
        backend.create(missing)
    assert _kinds(cli.calls) == ["sandbox create", "sandbox delete"]
    assert backend.active_handles == 0
