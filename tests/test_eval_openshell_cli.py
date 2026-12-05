"""The runner the OpenShell backend drives the CLI with, and the CLI's double, each checked alone.

So that a failure in the backend's tests can be taken as the backend's.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
import time
from pathlib import Path

import pytest

from assay.eval.sandbox.openshell_backend import (
    CliResult,
    cli_runner,
    openshell_child_env,
)
from assay.eval.sandbox.openshell_inside import (
    GROUPS_LINE,
    HELPER_MARK,
    KILLED_LINE,
    PLACEHOLDER_LINE,
)
from assay.testing.fake_openshell import FakeOpenShell

_CANARY = "sk-ant-oat01-CANARY-REAL-TOKEN-0123456789abcdef"
_IMAGE = "sha256:" + "a" * 64
_NAME = "assay-run1-abcd"
_PLACEHOLDER = "openshell:resolve:env:fake-placeholder-0123456789"
_DENIED = (
    "[1796453081.427] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
    " /usr/local/bin/python3.12(111) -> example.com:443 [reason:transparent_tcp_policy_denied]\n"
)


def _run(
    *code: str, stdin: bytes | None = None, timeout: float = 30.0, cap: int = 1 << 20
) -> CliResult:
    """A Python command, through the runner."""
    return cli_runner(sys.executable)(
        ["-c", "\n".join(code)], stdin=stdin, timeout=timeout, max_output_bytes=cap
    )


# --- The runner -----------------------------------------------------------------------------


def test_the_runner_gives_back_what_the_command_wrote_as_it_was_written() -> None:
    # The bytes are made by the command, not handed to it: Linux caps one argument at 128 KiB,
    # and their text is more than twice that.
    out = bytes(range(256)) * 300
    ran = _run(
        "import sys",
        "assert sys.stdin.buffer.read() == b'feed me\\n'",
        "sys.stdout.buffer.write(bytes(range(256)) * 300)",
        r"sys.stderr.buffer.write(b'warn\x00')",
        "sys.exit(7)",
        stdin=b"feed me\n",
    )
    assert ran == CliResult(code=7, stdout=out, stderr=b"warn\x00", truncated=False)


def test_over_the_cap_a_stream_is_cut_and_flagged() -> None:
    ran = _run("import sys", "sys.stdout.buffer.write(b'x' * 5000)", cap=100)
    assert (ran.code, len(ran.stdout), ran.truncated) == (0, 100, True)


def test_a_command_that_outlives_the_wait_leaves_the_code_unset_and_nothing_running(
    tmp_path: Path,
) -> None:
    # Written by a grandchild a second after the wait ends, if anything were left to write it.
    late = tmp_path / "late"
    inner = f"import time; time.sleep(1); open({str(late)!r}, 'w').close()"
    ran = _run(
        "import subprocess, sys, time",
        f"subprocess.Popen([sys.executable, '-c', {inner!r}])",
        "time.sleep(30)",
        timeout=0.5,
    )
    assert (ran.code, ran.stdout) == (None, b"")
    time.sleep(2.0)
    assert not late.exists()


def test_a_binary_that_is_not_there_raises_the_system_s_error() -> None:
    with pytest.raises(OSError):
        cli_runner("/nowhere/openshell")(["status"], stdin=None, timeout=5, max_output_bytes=100)


def test_the_cli_is_given_an_allowlisted_environment_and_no_token_of_ours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ASSAY_CLAUDE_TOKEN", _CANARY)
    monkeypatch.setenv("OPENAI_API_KEY", _CANARY)
    monkeypatch.setenv("OPENSHELL_WORKSPACE", "assay")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    env = openshell_child_env()
    assert env["OPENSHELL_WORKSPACE"] == "assay" and env["LC_ALL"] == "C.UTF-8"
    assert env["PATH"] == os.environ["PATH"] and env["HOME"] == os.environ["HOME"]
    assert _CANARY not in repr(env)
    assert "ASSAY_CLAUDE_TOKEN" not in env and "OPENAI_API_KEY" not in env
    # It is what the CLI process gets, and nothing more. The workspace is the one the runner
    # was told (the config's), in place of whatever the host says.
    printed = "sys.stdout.buffer.write(json.dumps(dict(os.environ)).encode())"
    ran = _run("import json, os, sys", printed)
    given = json.loads(ran.stdout)
    # macOS puts this in every process it starts, whoever asks for the process.
    given.pop("__CF_USER_TEXT_ENCODING", None)
    assert given == {**env, "OPENSHELL_WORKSPACE": "default"}


# --- The double ------------------------------------------------------------------------------


def _write_tar(path: Path, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _read_tar(stream: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(stream)) as tar:
        out: dict[str, bytes] = {}
        for member in tar.getmembers():
            if member.isfile():
                source = tar.extractfile(member)
                assert source is not None
                out[member.name] = source.read()
        return out


def _call(cli: FakeOpenShell, *argv: str, stdin: bytes | None = None) -> CliResult:
    return cli(list(argv), stdin=stdin, timeout=5, max_output_bytes=1 << 20)


def _helper(cli: FakeOpenShell, what: str, *after: str) -> CliResult:
    """One of the backend's own commands, as it runs them: ``sh -c``, a marked first line."""
    script = f"{HELPER_MARK}{what}\ntrue"
    return _call(
        cli,
        "sandbox",
        "exec",
        "-n",
        _NAME,
        "--no-login-shell",
        "--",
        "sh",
        "-c",
        script,
        "sh",
        *after,
    )


def test_the_fake_answers_what_the_backend_will_ask_and_keeps_all_of_it(tmp_path: Path) -> None:
    # OpenShell replaces a placeholder passed in with --env by one of its own (EV18).
    cli = FakeOpenShell(log=_DENIED, placeholder_variables=("TOKEN",))
    policy = tmp_path / "strict.yaml"
    policy.write_text("version: 1\n", encoding="utf-8")
    made = _call(
        cli,
        "sandbox",
        "create",
        "--from",
        _IMAGE,
        "--name",
        _NAME,
        "--detach",
        "--policy",
        str(policy),
        "--provider",
        "sub",
        "--provider",
        "sub2",
        "--env",
        "TOKEN=mine",
        "--env",
        "A=1",
        "--no-auto-providers",
        "--approval-mode",
        "manual",
    )
    assert made == CliResult(0, b"", b"", False)
    sandbox = cli.sandboxes[_NAME]
    assert (sandbox.image, sandbox.providers, sandbox.env) == (
        _IMAGE,
        ["sub", "sub2"],
        {"TOKEN": "mine", "A": "1"},
    )
    # What it was made under is kept, read while the call was made.
    assert cli.policies == {_NAME: "version: 1\n"}

    archive = tmp_path / "tree.tar"
    _write_tar(archive, {"work/seed.txt": b"seed", "assay/in/prompt.txt": b"hi"})
    _call(cli, "sandbox", "upload", "--no-git-ignore", _NAME, str(archive), "/tmp/assay-tree.tar")

    settled = _helper(cli, "settle", "/tmp/assay-tree.tar", "TOKEN")
    assert settled.stdout == f"{PLACEHOLDER_LINE}{_PLACEHOLDER}\n{GROUPS_LINE}1 72\n".encode()
    # The archive stays where it was put, as a test may want to look at it.
    assert sandbox.files == {
        "/work/seed.txt": b"seed",
        "/assay/in/prompt.txt": b"hi",
        "/tmp/assay-tree.tar": archive.read_bytes(),
    }
    # A variable no provider gives reads as it was set.
    archive = tmp_path / "again.tar"
    _write_tar(archive, {"work/seed.txt": b"seed"})
    sandbox.files["/tmp/assay-tree.tar"] = archive.read_bytes()
    assert _helper(cli, "settle", "/tmp/assay-tree.tar", "A").stdout.startswith(
        f"{PLACEHOLDER_LINE}1\n".encode()
    )

    cli.agent = CliResult(3, b"out", b"err", False)
    ran = _call(
        cli,
        "sandbox",
        "exec",
        "-n",
        _NAME,
        "--no-login-shell",
        "--workdir",
        "/work",
        "--timeout",
        "5",
        "--env",
        "A=2",
        "--",
        "/bin/agent",
        "-x",
        stdin=b"the prompt",
    )
    assert ran == CliResult(3, b"out", b"err", False)
    assert cli.agent_commands == [["/bin/agent", "-x"]]

    assert _read_tar(_helper(cli, "tree").stdout) == {"./seed.txt": b"seed"}
    assert _helper(cli, "kill-left", "1", "72").stdout == f"{KILLED_LINE}\n".encode()
    assert _call(cli, "logs", _NAME, "--source", "sandbox", "-n", "100000").stdout == (
        _DENIED.encode()
    )

    assert _call(cli, "sandbox", "delete", _NAME).code == 0
    assert _NAME not in cli.sandboxes
    # Deleting what is not there is no error, as the CLI has it.
    assert _call(cli, "sandbox", "delete", "assay-never-made").code == 0
    assert _call(cli, "sandbox", "exec", "-n", _NAME, "--no-login-shell", "--", "true").code == 1
    # Every call is kept, in order, with what it was given on its stdin.
    assert [call[:2] for call in cli.calls] == [
        ["sandbox", "create"],
        ["sandbox", "upload"],
        ["sandbox", "exec"],
        ["sandbox", "exec"],
        ["sandbox", "exec"],
        ["sandbox", "exec"],
        ["sandbox", "exec"],
        ["logs", _NAME],
        ["sandbox", "delete"],
        ["sandbox", "delete"],
        ["sandbox", "exec"],
    ]
    assert [stdin for stdin in cli.stdins if stdin is not None] == [b"the prompt"]


def test_the_fake_refuses_what_the_gateway_would_and_what_the_backend_must_never_ask(
    tmp_path: Path,
) -> None:
    cli = FakeOpenShell()
    # The CLI's own refusals: no policy file, or one that is not there.
    policy = tmp_path / "strict.yaml"
    policy.write_text("version: 1\n", encoding="utf-8")
    made = ["sandbox", "create", "--from", _IMAGE, "--name", _NAME, "--policy", str(policy)]
    assert _call(cli, *made[:-2]).code == 1 and _call(cli, *made[:-1]).code == 1
    assert _call(cli, *made).code == 0
    # The gateway's refusals: a name it has already, one over 19 characters, a sandbox that
    # is not there, and an upload that would let a work tree's ignore rules drop files.
    assert _call(cli, *made).code == 1
    assert (
        _call(
            cli,
            "sandbox",
            "create",
            "--from",
            _IMAGE,
            "--name",
            "assay-0123456789abcdef01",
            "--policy",
            str(policy),
        ).code
        == 1
    )
    assert _call(cli, "sandbox", "exec", "-n", "assay-none", "--", "true").code == 1
    (archive := tmp_path / "tree.tar").write_bytes(b"not read")
    assert _call(cli, "sandbox", "upload", _NAME, str(archive), "/tmp/x").code == 1
    # What the backend must never ask for: a policy changed, a provider made from what the
    # host has, a proposal approved, approval set to automatic.
    for never in (
        ["policy", "set", "x"],
        ["policy", "update", "x"],
        ["provider", "create", "x"],
        ["sandbox", "create", "--from", _IMAGE, "--name", "assay-x", "--auto-providers"],
        ["sandbox", "create", "--from", _IMAGE, "--name", "assay-x", "--approval-mode", "auto"],
    ):
        with pytest.raises(AssertionError, match="never"):
            _call(cli, *never)
    assert len(cli.sandboxes) == 1


def test_the_fake_fails_where_it_is_told() -> None:
    cli = FakeOpenShell(fail={"create": (1, "gateway said no"), "logs": (1, "logs unavailable")})
    made = _call(cli, "sandbox", "create", "--from", _IMAGE, "--name", _NAME)
    assert made == CliResult(1, b"", b"gateway said no", False)
    assert cli.sandboxes == {}
    assert _call(cli, "logs", _NAME) == CliResult(1, b"", b"logs unavailable", False)
