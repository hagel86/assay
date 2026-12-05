"""The OpenShell backend, on the CLI's double (EV19): a sandbox made, run in, read back and
ended.

Nothing here talks to a gateway but the two tests marked for it. What the real system does is
what the double was told, each fact from the EV18 spike or from the gateway on 5 Dec 2026.
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressDenial,
    EgressRule,
    ExecResult,
    SandboxBackend,
    SandboxError,
    SandboxLimits,
    SandboxSpec,
    check_backend_contract,
)
from assay.eval.sandbox.openshell_backend import (
    STDIN_LIMIT,
    CliResult,
    CliRunner,
    OpenShellBackend,
    OpenShellHandle,
    cli_runner,
)
from assay.eval.sandbox.openshell_inside import ERR_FILE, HELPER_MARK, OUT_FILE
from assay.eval.sandbox.openshell_policy import build_policy
from assay.testing.fake_openshell import FakeOpenShell, FakeSandbox

_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_CANARY = "sk-ant-oat01-CANARY-REAL-TOKEN-0123456789abcdef"
_HOST = "api.anthropic.com"
_DIGEST = "sha256:" + "a" * 64
_DERIVED = "sha256:" + "b" * 64
_PLACEHOLDER = "openshell:resolve:env:fake-placeholder-0123456789"
_BINARY = "/opt/harness/bin/agent"
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_BINDING = CredentialBinding(
    name="sub",
    env_var="CLAUDE_CODE_OAUTH_TOKEN",
    hosts=(_HOST,),
    source_env=_TOKEN_ENV,
    openshell_provider="claude-subscription",
)
_AGENT = ["/opt/harness/bin/agent", "-p"]
# Lines as the gateway logged them on 5 Dec 2026: a refused name, a refused connection, and
# what was allowed.
_DENIED = (
    "[1796453081.426] [sandbox] [OCSF ] [ocsf] NET:REFUSE [MED] DENIED example.com"
    " [reason:policy_dns_ineligible]\n"
    "[1796453081.427] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
    " /usr/local/bin/python3.12(111) -> example.com:443"
    " [reason:transparent_tcp_policy_denied]\n"
    "[1796453090.100] [sandbox] [OCSF ] [ocsf] NET:OPEN [INFO] ALLOWED"
    " /usr/bin/curl(64) -> api.anthropic.com:443\n"
)
_READ = (
    EgressDenial(
        datetime(2026, 12, 5, 6, 44, 41, 426000, tzinfo=UTC),
        "example.com",
        0,
        "policy_dns_ineligible",
    ),
    EgressDenial(
        datetime(2026, 12, 5, 6, 44, 41, 427000, tzinfo=UTC),
        "example.com",
        443,
        "transparent_tcp_policy_denied",
    ),
)
# A policy with nothing in it but the filesystem: no network is named, so none is allowed. It
# is this test's own; the generator's is EV20's.
_STRICT = """\
version: 1
filesystem_policy:
  include_workdir: false
  read_only:
    - /usr
    - /bin
    - /sbin
    - /lib
    - /lib64
    - /etc
    - /opt
    - /app
    - /var
    - /home
    - /root
    - /proc
    - /sys
    - /dev/urandom
  read_write:
    - /work
    - /assay/in
    - /opt/harness
    - /tmp
    - /dev/null
    - /sandbox
landlock:
  compatibility: hard_requirement
"""


# The file the backend was given before it generated its own: a real one, as the CLI reads it.
_POLICY = Path(tempfile.mkdtemp(prefix="assay-strict-")) / "strict.yaml"
_POLICY.write_text(_STRICT, encoding="utf-8")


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


def _backend(cli: CliRunner, docker: _Docker | None = None, **what: Any) -> OpenShellBackend:
    return OpenShellBackend(cli=cli, policy=_POLICY, docker=docker or _Docker(), **what)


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


def _run(
    backend: OpenShellBackend,
    handle: OpenShellHandle,
    argv: Sequence[str] = _AGENT,
    **what: Any,
) -> ExecResult:
    """The agent's command in the sandbox, as a trial runs it."""
    asked = {"stdin": None, "timeout": timedelta(seconds=20), "max_output_bytes": 1 << 20}
    return backend.exec(handle, argv, **{**asked, **what})


def _answer(
    code: int | None, out: bytes = b"", err: bytes = b"", truncated: bool = False
) -> CliResult:
    """What the CLI comes back with for the agent's command."""
    return CliResult(code, out, err, truncated)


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
    assert _values(made, "--policy") == [str(_POLICY)]
    assert _values(made, "--provider") == []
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


# -- The policy -------------------------------------------------------------------------------


def test_a_sandbox_is_made_under_the_policy_its_spec_generates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    cli = FakeOpenShell()
    backend = _backend(cli)
    plain = _made(backend, _spec(tmp_path / "a"))
    credentialed = _made(backend, _credentialed(tmp_path / "b"))
    try:
        # What each sandbox is made under is what its own spec generates and nothing else.
        assert cli.policies[plain.name] == build_policy(plain.spec)
        assert cli.policies[credentialed.name] == build_policy(credentialed.spec)
        assert "network_policies" not in cli.policies[plain.name]
        (entry,) = yaml.safe_load(cli.policies[credentialed.name])["network_policies"].values()
        assert entry["binaries"] == [{"path": _BINARY}]
        # The file is the backend's own, in the scratch directory, and gone once the call is over.
        for made in [call for call in cli.calls if call[:2] == ["sandbox", "create"]]:
            (policy,) = _values(made, "--policy")
            assert Path(policy).parent == scratch and not Path(policy).exists()
    finally:
        backend.destroy(plain)
        backend.destroy(credentialed)


def test_no_policy_file_is_left_behind_by_a_create_that_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    cli = FakeOpenShell(fail={"create": (1, "the name cannot be taken")})
    backend = _backend(cli)
    with pytest.raises(SandboxError, match="cannot be taken"):
        backend.create(_credentialed(tmp_path / "w"))
    assert list(scratch.iterdir()) == []


def test_a_harness_binary_no_policy_can_name_makes_nothing(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    for binary in ("", "agent", "/opt/harness/*"):
        with pytest.raises(BackendUnsupported, match="binary"):
            backend.create(_credentialed(tmp_path / "w", agent_binary=binary))
    assert cli.calls == [] and backend.active_handles == 0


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


# -- Running in a sandbox ---------------------------------------------------------------------


def _execs(cli: FakeOpenShell) -> list[list[str]]:
    """Every ``sandbox exec`` call, in order: the backend's own and the agent's."""
    return [call for call in cli.calls if call[:2] == ["sandbox", "exec"]]


def _command_of(call: Sequence[str]) -> list[str]:
    """What an exec call asked to have run."""
    return list(call[call.index("--") + 1 :])


def _asked_for(call: Sequence[str]) -> list[str]:
    """The agent's command an exec call asked for. The backend runs it through its own script,
    so what the call asked to have run is that script and the command after it."""
    command = _command_of(call)
    if command[:2] == ["sh", "-c"] and command[2].startswith(f"{HELPER_MARK}run"):
        return command[5:]
    return command


def _marks(cli: FakeOpenShell) -> list[str]:
    """The backend's own commands among the exec calls, by name, in order."""
    return [
        arg.splitlines()[0][len(HELPER_MARK) :]
        for call in _execs(cli)
        for arg in call
        if arg.startswith(HELPER_MARK)
    ]


def test_the_agent_s_command_is_run_as_asked_and_comes_back_as_it_answered(tmp_path: Path) -> None:
    cli = FakeOpenShell(agent=_answer(137, b"out\n", b"killed", truncated=True))
    backend = _backend(cli, clock=lambda: 0.0)
    handle = _made(backend, _spec(tmp_path / "w"))
    ran = _run(backend, handle, stdin="say this\n")
    assert (ran.exit_code, ran.timed_out) == (137, False)
    assert (ran.stdout, ran.stderr, ran.truncated, ran.wall_seconds) == (
        "out\n",
        "killed",
        True,
        0.0,
    )
    # By the sandbox's name, in /work, with no login shell and nothing on its environment:
    # what the spec gave went in at the create and is the sandbox's.
    asked = _execs(cli)[1]
    assert asked[:4] == ["sandbox", "exec", "-n", handle.name]
    assert asked[asked.index("--workdir") + 1] == "/work" and "--no-login-shell" in asked
    assert asked[asked.index("--timeout") + 1] == "20"
    assert _asked_for(asked) == _AGENT and _values(asked, "--env") == []
    assert cli.stdins[cli.calls.index(asked)] == b"say this\n"


def test_a_timed_out_command_is_told_from_a_124_of_the_agent_s_own(tmp_path: Path) -> None:
    now: list[float] = [0.0]
    cli = FakeOpenShell()
    backend = _backend(cli, clock=lambda: now[0])
    handle = _made(backend, _spec(tmp_path / "w"))
    # A 124 of the agent's own, at once: an exit code, not a timeout.
    cli.agent = _answer(124)
    ran = _run(backend, handle)
    assert (ran.exit_code, ran.timed_out, ran.wall_seconds) == (124, False, 0.0)

    # OpenShell's 124: the CLI's wait ran out after the limit (EV18). The command may be
    # running still.
    def outlasted(command: Sequence[str]) -> CliResult:
        now[0] += 20.3
        return _answer(124)

    cli.agent = outlasted
    ran = _run(backend, handle)
    assert (ran.exit_code, ran.timed_out, ran.wall_seconds) == (None, True, 20.3)
    # A CLI that did not come back at all is a timeout too, whatever the clock says.
    now[0] = 0.0
    cli.agent = _answer(None)
    ran = _run(backend, handle)
    assert (ran.exit_code, ran.timed_out) == (None, True)
    # The wait is the timeout rounded up, and a second at least.
    cli.agent = _answer(0)
    assert _run(backend, handle, timeout=timedelta(milliseconds=500)).exit_code == 0
    assert _run(backend, handle, timeout=timedelta(seconds=20.2)).exit_code == 0
    agents = [call for call in _execs(cli) if _asked_for(call) == _AGENT]
    assert [call[call.index("--timeout") + 1] for call in agents] == ["20", "20", "20", "1", "21"]


def test_after_the_agent_s_command_what_it_may_have_left_is_killed(tmp_path: Path) -> None:
    cli = FakeOpenShell(groups=(1, 55, 74))
    backend = _backend(cli)
    handle = _made(backend, _spec(tmp_path / "w"))
    assert handle.groups == (1, 55, 74)
    _run(backend, handle)
    _run(backend, handle)
    # A sandbox outlives its commands: what one leaves is reparented to its init (measured on
    # the gateway, 5 Dec 2026). After each of the agent's commands, everything outside the
    # sandbox's own groups and the killer's own is killed, one pid at a time since a sandbox
    # refuses a kill by group.
    killers = [call for call in _execs(cli) if f"{HELPER_MARK}kill-left" in _command_of(call)[2]]
    assert len(killers) == 2
    for command in map(_command_of, killers):
        assert command[3:] == ["sh", "1", "55", "74"]
    assert _kinds(cli.calls) == ["sandbox create", "sandbox upload"] + ["sandbox exec"] * 5


def test_a_kill_the_sandbox_refuses_is_a_warning_and_the_command_s_result_stands(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    said = FakeOpenShell(agent=_answer(0, b"done"))

    def refusing(argv: Sequence[str], **what: Any) -> CliResult:
        if any(arg.startswith(f"{HELPER_MARK}kill-left") for arg in argv):
            return _answer(1, err=b"kill: Operation not permitted")
        return said(argv, **what)

    backend = _backend(refusing)
    handle = _made(backend, _spec(tmp_path / "w"))
    with caplog.at_level(logging.WARNING, logger="assay.eval.sandbox.openshell_backend"):
        ran = _run(backend, handle)
    assert (ran.exit_code, ran.stdout) == (0, "done") and handle.destroyed is False
    assert f"sandbox {handle.name}: cannot make sure nothing is left running" in caplog.text


def test_a_stdin_over_what_openshell_passes_is_refused_before_any_call(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli, stdin_limit=16)
    assert STDIN_LIMIT == 4 * 1024 * 1024
    handle = _made(backend, _spec(tmp_path / "w"))
    calls = len(cli.calls)
    # The limit is on what is sent, in bytes.
    for said in ("x" * 17, "é" * 9):
        with pytest.raises(SandboxError, match="goes in a file under /assay/in"):
            _run(backend, handle, stdin=said)
    assert len(cli.calls) == calls and backend.active_handles == 1
    _run(backend, handle, stdin="é" * 8)
    assert cli.stdins[-2] == bytes([0xC3, 0xA9]) * 8


def test_when_the_cli_cannot_run_a_command_the_sandbox_is_destroyed_once(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    handle = _made(backend, _spec(tmp_path / "w"))

    # What raises is the CLI failing to run the command at all. A command's own exit code,
    # however it exited, is its result.
    def blew_up(command: Sequence[str]) -> CliResult:
        raise OSError("the openshell CLI went away")

    cli.agent = blew_up
    with pytest.raises(SandboxError, match="cannot run the openshell CLI: .*went away"):
        _run(backend, handle)
    assert handle.destroyed is True and backend.active_handles == 0
    assert cli.sandboxes == {} and _kinds(cli.calls)[-1] == "sandbox delete"
    backend.destroy(handle)
    assert _kinds(cli.calls).count("sandbox delete") == 1
    with pytest.raises(SandboxError, match="gone"):
        _run(backend, handle)


def test_what_an_invocation_is_given_goes_in_at_exec_never_under_the_credential_s_variable(
    tmp_path: Path,
) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    handle = _made(backend, _credentialed(tmp_path / "w"))
    _run(
        backend,
        handle,
        env={"ASSAY_TRIAL": "t-1", _BINDING.env_var: "the caller's own", "EMPTY": ""},
    )
    # The sandbox's variable is the provider's placeholder, read back at the settle. What the
    # caller passes under that name is dropped, not passed in again.
    assert _values(cli.calls[-2], "--env") == ["ASSAY_TRIAL=t-1", "EMPTY="]
    calls = len(cli.calls)
    with pytest.raises(BackendUnsupported, match="newline"):
        _run(backend, handle, env={"SAYS": "two\nlines"})
    assert len(cli.calls) == calls


# -- What the agent's command said -------------------------------------------------------------


def test_the_agent_s_command_is_run_through_the_backend_s_own_script_with_its_files_bounded(
    tmp_path: Path,
) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    handle = _made(backend, _spec(tmp_path / "w"))
    _run(backend, handle)
    (run,) = [call for call in _execs(cli) if _asked_for(call) == _AGENT]
    # The command, after the most one of its files may hold: max_tree_mb, as Docker bounds it,
    # in the blocks of 512 bytes that dash counts. Nothing else about the call changes.
    command = _command_of(run)
    assert command[:2] == ["sh", "-c"] and command[2].startswith(f"{HELPER_MARK}run")
    assert command[3:5] == ["sh", str(_LIMITS.max_tree_mb * 1024 * 1024 // 512)]
    assert _marks(cli) == ["settle", "run", "kill-left"]


def test_what_a_command_wrote_before_its_wait_ran_out_comes_back_from_its_files(
    tmp_path: Path,
) -> None:
    now: list[float] = [0.0]
    cli = FakeOpenShell()
    backend = _backend(cli, clock=lambda: now[0])
    handle = _made(backend, _spec(tmp_path / "w"))

    def outlasted(command: Sequence[str]) -> CliResult:
        # The CLI's wait ran out (EV18): nothing is printed, and the command may be writing still.
        now[0] += 20.3
        return _answer(124)

    cli.agent = outlasted
    cli.sandboxes[handle.name].files.update({OUT_FILE: b"late\n", ERR_FILE: b"woes\n"})
    ran = _run(backend, handle)
    assert (ran.exit_code, ran.timed_out) == (None, True)
    # What it wrote first is kept, as it is on Docker.
    assert (ran.stdout, ran.stderr, ran.truncated) == ("late\n", "woes\n", False)
    # Only once what it left is killed, so that nothing writes on: each file, in its turn.
    assert _marks(cli) == ["settle", "run", "kill-left", "said", "said"]
    said = [
        _command_of(call)[-1]
        for call in _execs(cli)
        if f"{HELPER_MARK}said" in _command_of(call)[2]
    ]
    assert said == [OUT_FILE, ERR_FILE]
    # A 124 of the agent's own, at once, is an exit code: no file is read for it.
    cli.agent = _answer(124)
    assert _run(backend, handle).exit_code == 124
    assert _marks(cli)[-2:] == ["run", "kill-left"]


@pytest.mark.openshell
def test_on_a_real_gateway_a_command_is_run_as_the_backend_means_it(tmp_path: Path) -> None:
    """Make a sandbox with a tree in it, run in it, time out, take what was written back. With
    ASSAY_TEST_OPENSHELL_IMAGE, a task image pinned by digest."""
    image = os.environ.get("ASSAY_TEST_OPENSHELL_IMAGE", "")
    if not image or shutil.which("openshell") is None:
        pytest.skip("needs ASSAY_TEST_OPENSHELL_IMAGE and the openshell CLI")
    policy = tmp_path / "strict.yaml"
    policy.write_text(_STRICT, encoding="utf-8")
    backend = OpenShellBackend(cli=cli_runner(), policy=policy, run="ev19r")
    work = tmp_path / "tree"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "mod.py").write_text("x = 1\n")
    handle = _made(backend, _spec(work, image=image, input_files={"prompt.txt": b"do it\n"}))
    # Every process's group and name, one to a line.
    table = [
        "sh",
        "-c",
        "for d in /proc/[0-9]*; do s=$(cat $d/stat) || continue; set -- ${s##*) };"
        ' echo "$3 $(cat $d/comm)"; done',
    ]

    def run(argv: Sequence[str], seconds: float = 120, **what: Any) -> ExecResult:
        asked = {"stdin": None, "timeout": timedelta(seconds=seconds), "max_output_bytes": 1 << 20}
        return backend.exec(handle, argv, **{**asked, **what})

    def running() -> str:
        return run(table).stdout

    try:
        # The groups the settle read are the sandbox's own: each has a member still, now that
        # the settle's own command is gone.
        rows = [line.split(" ", 1) for line in running().splitlines()]
        own = next(group for group, comm in rows if comm == "sh")
        assert set(handle.groups) <= {int(group) for group, _ in rows} - {int(own)}
        ran = run(["sh", "-c", "cat /assay/in/prompt.txt; cat /work/pkg/mod.py; echo hello"])
        assert (ran.exit_code, ran.stdout) == (0, "do it\nx = 1\nhello\n"), ran.stderr
        ran = run(["sh", "-c", 'echo "[$ASSAY_TRIAL]"'], env={"ASSAY_TRIAL": "t-1"})
        assert ran.stdout == "[t-1]\n"
        assert run(["cat"], stdin="piped\n").stdout == "piped\n"
        # A command that ends and leaves a child holding its output: at once, with its own code.
        ran = run(["sh", "-c", "sleep 300 & echo started"])
        assert (ran.exit_code, ran.stdout) == (0, "started\n"), ran.stderr
        assert ran.wall_seconds < 10 and "sleep 300" not in running()
        # A command that outlasts its wait: it is None and timed out, what it wrote first comes
        # back, and nothing of it is left.
        ran = run(["sh", "-c", "echo early; sleep 300"], seconds=5)
        assert ran.timed_out and ran.exit_code is None
        assert (ran.stdout, 4.0 <= ran.wall_seconds <= 30) == ("early\n", True)
        assert "sleep 300" not in running()
        # No file of the command's holds more than max_tree_mb: the writer is stopped, as a
        # writer is on Docker.
        bound = _LIMITS.max_tree_mb * 1024 * 1024
        ran = run(
            [
                "sh",
                "-c",
                f"head -c {bound + 2097152} /dev/urandom | base64 > /tmp/toobig; "
                "echo writer=$?; wc -c < /tmp/toobig",
            ]
        )
        assert ran.exit_code == 0 and ran.stdout == f"writer=153\n{bound}\n", (
            ran.stdout + ran.stderr
        )
    finally:
        backend.destroy(handle)


# -- What comes back, and what a crashed run left ---------------------------------------------


def _helper_calls(cli: FakeOpenShell, what: str) -> list[list[str]]:
    """The commands of the backend's own, named ``what``, as they were asked for."""
    return [
        _command_of(call)
        for call in _execs(cli)
        if any(arg.startswith(f"{HELPER_MARK}{what}") for arg in call)
    ]


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def test_the_backend_keeps_the_contract_every_backend_must(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)

    def inexpressible(work: Path) -> SandboxSpec:
        # A host no policy can be written for: it constructs, and the backend refuses it.
        binding = replace(_BINDING, hosts=("in valid",))
        return _spec(work, egress=(EgressRule(host="in valid"),), credentials=(binding,))

    def live(made: SandboxBackend) -> int:
        assert isinstance(made, OpenShellBackend)
        return made.active_handles

    check_backend_contract(
        lambda: backend, tmp_path / "contract", active_count=live, failing_spec=inexpressible
    )
    assert backend.active_handles == 0
    # In the whole of it, failure paths too, the backend asks for these five and nothing else:
    # no policy is changed, no proposal approved, no provider made out of what the host has.
    assert sorted(set(_kinds(cli.calls))) == [
        "logs",
        "sandbox create",
        "sandbox delete",
        "sandbox exec",
        "sandbox upload",
    ]


def test_denials_are_read_from_the_sandbox_s_log_once_it_has_settled(tmp_path: Path) -> None:
    now: list[float] = [0.0]
    slept: list[float] = []
    cli = FakeOpenShell(log=_DENIED)
    backend = _backend(cli, clock=lambda: now[0], sleep=slept.append)
    handle = _made(backend, _spec(tmp_path / "w"))
    now[0] = 50.0
    _run(backend, handle)
    # The log lags what it logs by about half a second. After the last command it is let to
    # settle, then read once, in full.
    assert backend.denials(handle) == _READ
    assert slept == [1.0]
    assert [call for call in cli.calls if call[0] == "logs"] == [
        ["logs", handle.name, "--source", "sandbox", "-n", "100000"]
    ]
    # Asked again while the sandbox stands, the log is read again, with nothing to wait for:
    # it may have refused more. What was read is kept, each denial once. After the sandbox is
    # gone it is what was last read.
    assert backend.denials(handle) == _READ and slept == [1.0]
    assert len([call for call in cli.calls if call[0] == "logs"]) == 2
    backend.destroy(handle)
    assert backend.denials(handle) == _READ
    assert len([call for call in cli.calls if call[0] == "logs"]) == 2
    # A log the gateway will not give is the sandbox's error.
    cli.fail["logs"] = (1, "the gateway would not say")
    later = _made(backend, _spec(tmp_path / "x"))
    with pytest.raises(SandboxError, match="cannot read the sandbox's log: the gateway would"):
        backend.denials(later)


def test_the_tree_comes_back_as_the_agent_left_it_through_the_safe_filter(tmp_path: Path) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    handle = _made(backend, _spec(tmp_path / "w", input_files={"prompt.txt": b"do it\n"}))

    def agent(command: Sequence[str]) -> CliResult:
        cli.sandboxes[handle.name].files["/work/solved.py"] = b"print('ok')\n"
        return _answer(0)

    cli.agent = agent
    assert _run(backend, handle).exit_code == 0
    out = tmp_path / "out"
    (out / "old").mkdir(parents=True)
    (out / "old" / "stale.txt").write_text("stale\n")
    backend.copy_out(handle, out)
    assert _files(out) == ["solved.py"]
    assert (out / "solved.py").read_bytes() == b"print('ok')\n"
    # The tree is asked for as one archive on stdout, after the agent's command, and nothing
    # is killed for it.
    (taken,) = _helper_calls(cli, "tree")
    assert taken[:2] == ["sh", "-c"] and taken[2].startswith(f"{HELPER_MARK}tree")
    assert _kinds(cli.calls) == ["sandbox create", "sandbox upload"] + ["sandbox exec"] * 4


def _refusing(kind: str) -> bytes:
    """An archive of two members, the second one what the safe filter refuses."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        kept = tarfile.TarInfo("./keep.txt")
        kept.size = 4
        tar.addfile(kept, io.BytesIO(b"keep"))
        bad = tarfile.TarInfo("../x" if kind == "../x" else "./bad")
        if kind == "symlink":
            bad.type = tarfile.SYMTYPE
            bad.linkname = "/etc/passwd"
        elif kind == "device":
            bad.type = tarfile.CHRTYPE
            bad.devmajor, bad.devminor = 1, 3
        tar.addfile(bad)
    return out.getvalue()


@pytest.mark.parametrize("kind", ["../x", "symlink", "device"])
def test_a_tree_with_what_the_filter_refuses_is_not_unpacked_and_the_destination_stands(
    tmp_path: Path, kind: str
) -> None:
    cli = FakeOpenShell()
    backend = _backend(cli)
    handle = _made(backend, _spec(tmp_path / "w"))
    cli.tree = _refusing(kind)
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("old\n")
    with pytest.raises(SandboxError, match="not unpacked"):
        backend.copy_out(handle, out)
    assert [(path.name, path.read_text()) for path in out.iterdir()] == [("keep.txt", "old\n")]
    # Nothing was left beside it.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out", "w"]


def test_a_tree_too_big_to_be_taken_back_whole_is_not_unpacked(tmp_path: Path) -> None:
    said = FakeOpenShell()

    def cut_off(argv: Sequence[str], **what: Any) -> CliResult:
        answer = said(argv, **what)
        over = any(arg.startswith(f"{HELPER_MARK}tree") for arg in argv)
        return CliResult(answer.code, answer.stdout, answer.stderr, True) if over else answer

    backend = _backend(cut_off)
    handle = _made(backend, _spec(tmp_path / "w"))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SandboxError, match="too much to take back"):
        backend.copy_out(handle, out)
    assert list(out.iterdir()) == [] and sorted(path.name for path in tmp_path.iterdir()) == [
        "out",
        "w",
    ]


def test_what_a_crashed_run_left_is_swept_by_its_name_and_nothing_else_is(tmp_path: Path) -> None:
    cli = FakeOpenShell(page_size=3)
    crashed = _backend(cli, run="run-1")
    left = [_made(crashed, _spec(tmp_path / f"w{i}")) for i in range(4)]
    other = _backend(cli, run="run-2")
    kept = _made(other, _spec(tmp_path / "w9"))
    cli.sandboxes["someone-elses"] = FakeSandbox(name="someone-elses", image=_DIGEST)
    # The first backend is gone with its handles. A resume makes another for the run, which
    # sweeps before the first trial: every sandbox named for the run, and none of its own.
    resumed = _backend(cli, run="run-1")
    mine = _made(resumed, _spec(tmp_path / "w5"))
    calls = len(cli.calls)
    assert resumed.sweep() == sorted(handle.name for handle in left)
    listed = [call for call in cli.calls[calls:] if call[:2] == ["sandbox", "list"]]
    # Page after page: the token says where the next one starts.
    assert [call[2:] for call in listed] == [
        ["--output", "json"],
        ["--output", "json", "--page-token", left[3].name],
        ["--output", "json", "--page-token", mine.name],
    ]
    assert _kinds(cli.calls[calls:]).count("sandbox delete") == 4
    assert sorted(cli.sandboxes) == sorted([kept.name, mine.name, "someone-elses"])
    assert resumed.active_handles == 1
    # One sandbox by its name, whichever run left it.
    resumed.delete(kept.name)
    assert sorted(cli.sandboxes) == sorted([mine.name, "someone-elses"])


def test_a_name_a_live_sandbox_has_is_never_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draws = iter(["a" * 32, "a" * 32, "b" * 32])
    monkeypatch.setattr("uuid.uuid4", lambda: SimpleNamespace(hex=next(draws)))
    cli = FakeOpenShell()
    backend = _backend(cli, run="run-1")
    first = _made(backend, _spec(tmp_path / "a"))
    second = _made(backend, _spec(tmp_path / "b"))
    # The second draw is the first sandbox's name. It is not asked for: a create refused for
    # a taken name would take the first sandbox away with it.
    assert (first.name[-4:], second.name[-4:]) == ("aaaa", "bbbb")
    assert sorted(cli.sandboxes) == sorted([first.name, second.name])
    assert "sandbox delete" not in _kinds(cli.calls)


@pytest.mark.openshell
def test_on_a_real_gateway_what_comes_back_comes_back_as_it_was_left(tmp_path: Path) -> None:
    """A denied connection is among the denials; the tree comes out as it was left, after a
    command that outlasted its wait too; nothing is left to sweep. With
    ASSAY_TEST_OPENSHELL_IMAGE, a task image pinned by digest."""
    image = os.environ.get("ASSAY_TEST_OPENSHELL_IMAGE", "")
    if not image or shutil.which("openshell") is None:
        pytest.skip("needs ASSAY_TEST_OPENSHELL_IMAGE and the openshell CLI")
    policy = tmp_path / "strict.yaml"
    policy.write_text(_STRICT, encoding="utf-8")
    backend = OpenShellBackend(cli=cli_runner(), policy=policy, run="ev19b")
    work = tmp_path / "tree"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "mod.py").write_text("x = 1\n")
    handle = _made(backend, _spec(work, image=image, input_files={"prompt.txt": b"do it\n"}))
    try:
        # A connection the policy does not name is denied, and the log says so.
        backend.exec(
            handle,
            [
                "python3",
                "-c",
                "import socket\nsocket.create_connection(('example.com', 443), timeout=10)",
            ],
            stdin=None,
            timeout=timedelta(seconds=60),
            max_output_bytes=4096,
        )
        found = backend.denials(handle)
        assert found and {denial.host for denial in found} == {"example.com"}, found
        # The tree comes out as it was left, after a command that outlasted its wait.
        ran = backend.exec(
            handle,
            ["sh", "-c", "echo late > /work/late.txt; sleep 300"],
            stdin=None,
            timeout=timedelta(seconds=5),
            max_output_bytes=4096,
        )
        assert ran.timed_out
        out = tmp_path / "out"
        backend.copy_out(handle, out)
        assert _files(out) == ["late.txt", "pkg/mod.py"]
        assert (out / "pkg" / "mod.py").read_text() == "x = 1\n"
        assert backend.denials(handle) == found
    finally:
        backend.destroy(handle)
    assert backend.sweep() == []
    listed = cli_runner()(["sandbox", "list"], stdin=None, timeout=60, max_output_bytes=1 << 20)
    assert handle.name not in listed.stdout.decode()
