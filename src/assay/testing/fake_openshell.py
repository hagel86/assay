"""A scripted ``openshell`` CLI for the OpenShell backend's tests (EV19).

It is a ``CliRunner``. Every call is kept in ``calls`` with what it was given on its stdin
in ``stdins``, so that a test can look at all a trial was asked for and not only at what it
was looking for.

What it is not is OpenShell's. A sandbox it is told to make is a record of what it was
told and a dictionary of the files it holds. The backend's own commands in a sandbox (each
starts with ``HELPER_MARK``) are answered from those, and the agent's command is answered
from ``agent``. Nothing runs.

It refuses what the gateway refuses, and what the backend must never ask for: the second
raises, so a test fails at the call and not somewhere after it.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from assay.eval.sandbox.openshell_backend import CliResult
from assay.eval.sandbox.openshell_inside import (
    ERR_FILE,
    GROUPS_LINE,
    HELPER_MARK,
    KILLED_LINE,
    OUT_FILE,
    PLACEHOLDER_LINE,
)

# The most a gateway takes (0.1.11 says so).
_MAX_NAME = 19
_KINDS = ("create", "upload", "exec", "delete")
# A command that did what was asked and had nothing to say.
_OK = CliResult(0, b"", b"", False)


@dataclass
class FakeSandbox:
    """What the fake keeps of a sandbox it made: what it was told, and what it holds."""

    name: str
    image: str
    env: dict[str, str] = field(default_factory=dict)
    providers: list[str] = field(default_factory=list)
    # By absolute path. What an upload put there is under the path it gave.
    files: dict[str, bytes] = field(default_factory=dict)


def _given(args: Sequence[str], *flags: str) -> dict[str, list[str]]:
    """The values each flag was given, in order."""
    given: dict[str, list[str]] = {flag: [] for flag in flags}
    for flag, value in zip(args, args[1:], strict=False):
        if flag in given:
            given[flag].append(value)
    return given


class FakeOpenShell:
    """The ``openshell`` CLI, as the backend's tests give it one. See the module.

    ``log`` is what ``logs <name>`` says of every sandbox. ``placeholder`` is what a
    provider puts in a sandbox's environment in place of a credential, in each variable of
    ``placeholder_variables``, and ``groups`` the process groups that are a sandbox's own.
    ``fail`` makes a command fail: for its kind
    (``create``, ``upload``, ``exec``, ``logs``, ``delete``) it gives the exit code and the
    stderr it answers with. ``agent`` is what the agent's command comes back with, a
    ``CliResult`` or a function of the command. ``tree`` is what the command that hands the
    work tree back answers, in place of the files it holds. ``page_size`` is how many
    sandboxes one ``sandbox list`` says. Every other command succeeds quietly.
    """

    __test__ = False

    def __init__(
        self,
        *,
        log: str = "",
        placeholder: str = "openshell:resolve:env:fake-placeholder-0123456789",
        groups: tuple[int, ...] = (1, 72),
        fail: dict[str, tuple[int, str]] | None = None,
        agent: CliResult | Callable[[Sequence[str]], CliResult] = _OK,
        placeholder_variables: Sequence[str] = (),
        tree: bytes | None = None,
        page_size: int = 1000,
    ) -> None:
        self.calls: list[list[str]] = []
        self.stdins: list[bytes | None] = []
        self.agent_commands: list[list[str]] = []
        self.sandboxes: dict[str, FakeSandbox] = {}
        # What each sandbox was made under: the text of the policy file it was given, read
        # while the call was made, since the file may be gone after it.
        self.policies: dict[str, str] = {}
        self.log = log
        self.placeholder = placeholder
        self.groups = groups
        self.fail = {} if fail is None else fail
        self.agent = agent
        self.placeholder_variables = tuple(placeholder_variables)
        # What the command that hands the tree back answers, in place of the files it holds.
        self.tree = tree
        # How many sandboxes one ``sandbox list`` says, at most.
        self.page_size = page_size
        # The most sandboxes that stood at once.
        self.most_at_once = 0

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        _ = timeout, max_output_bytes
        argv = list(argv)
        self.calls.append(argv)
        self.stdins.append(stdin)
        head, *rest = argv
        if head == "sandbox" and rest[:1] == ["list"]:
            if (failed := self._failing("list")) is not None:
                return failed
            # A page at a time, as the gateway gives it: the token names where the next starts.
            names = list(self.sandboxes)
            after = _given(rest, "--page-token")["--page-token"]
            start = names.index(after[0]) if after else 0
            page, more = names[start : start + self.page_size], names[start + self.page_size :]
            listed = {
                "next_page_token": more[0] if more else "",
                "sandboxes": [{"name": name} for name in page],
            }
            return CliResult(0, json.dumps(listed).encode(), b"", False)
        if head == "sandbox" and rest and rest[0] in _KINDS:
            answer: CliResult = getattr(self, f"_{rest[0]}")(rest[1:])
            return answer
        if head == "logs":
            return self._logs(rest)
        return self._never(argv)

    def _failing(self, kind: str) -> CliResult | None:
        """The answer of a command told to fail, or None when it was not."""
        if kind not in self.fail:
            return None
        code, said = self.fail[kind]
        return CliResult(code, b"", said.encode(), False)

    @staticmethod
    def _never(argv: Sequence[str]) -> CliResult:
        raise AssertionError(f"the backend ran {argv!r}, which is never its to run")

    @staticmethod
    def _no_sandbox(name: str) -> CliResult:
        return CliResult(1, b"", f"Error: no sandbox named {name!r}".encode(), False)

    def _create(self, args: list[str]) -> CliResult:
        if (failed := self._failing("create")) is not None:
            return failed
        asked_auto = (
            "--auto-providers" in args
            or "auto" in _given(args, "--approval-mode")["--approval-mode"]
        )
        if asked_auto:
            self._never(["sandbox", "create", *args])
        # The CLI makes no sandbox without a policy file to make it under.
        given = _given(args, "--name", "--from", "--env", "--provider", "--policy")
        if len(given["--policy"]) != 1 or not Path(given["--policy"][0]).is_file():
            return CliResult(1, b"", b"Error: --policy names no file", False)
        (name,) = given["--name"]
        self.policies[name] = Path(given["--policy"][0]).read_text(encoding="utf-8")
        if len(name) > _MAX_NAME or name in self.sandboxes:
            return CliResult(1, b"", f"Error: the name {name!r} cannot be taken".encode(), False)
        self.sandboxes[name] = FakeSandbox(
            name=name,
            image=given["--from"][0],
            env=dict(value.split("=", 1) for value in given["--env"]),
            providers=given["--provider"],
        )
        self.most_at_once = max(self.most_at_once, len(self.sandboxes))
        return _OK

    def _upload(self, args: list[str]) -> CliResult:
        if (failed := self._failing("upload")) is not None:
            return failed
        if "--no-git-ignore" not in args:
            # Inside a work tree the CLI would apply its ignore rules, and drop files.
            return CliResult(
                1, b"", b"Error: an upload inside a work tree filters by default", False
            )
        _, name, local, *dest = args
        sandbox = self.sandboxes.get(name)
        if sandbox is None:
            return self._no_sandbox(name)
        where = dest[0] if dest else f"/sandbox/{Path(local).name}"
        sandbox.files[where] = Path(local).read_bytes()
        return _OK

    def _exec(self, args: list[str]) -> CliResult:
        if (failed := self._failing("exec")) is not None:
            return failed
        given = _given(args, "-n", "--name")
        name = (given["-n"] or given["--name"])[0]
        sandbox = self.sandboxes.get(name)
        if sandbox is None:
            return self._no_sandbox(name)
        command = args[args.index("--") + 1 :]
        if command[:2] == ["sh", "-c"] and command[2].startswith(HELPER_MARK):
            return self._helper(sandbox, command[2], command[3:])
        self.agent_commands.append(list(command))
        answer = self.agent(command) if callable(self.agent) else self.agent
        return answer

    def _helper(self, sandbox: FakeSandbox, script: str, args: list[str]) -> CliResult:
        """One of the backend's own commands, answered from what the sandbox holds.

        In ``args`` the first is the ``$0`` the script was given.
        """
        what = script.splitlines()[0][len(HELPER_MARK) :].strip()
        if what == "settle":
            # The archive is unpacked where its members say, under the root.
            archive, variable = args[1], args[2]
            # The archive stays where it was put, as a test may want to look at it.
            held = sandbox.files["/" + archive.lstrip("/")]
            with tarfile.open(fileobj=io.BytesIO(held)) as tar:
                for member in tar.getmembers():
                    if member.isfile():
                        source = tar.extractfile(member)
                        assert source is not None
                        sandbox.files["/" + member.name] = source.read()
            said = (
                f"{PLACEHOLDER_LINE}{self._inside(sandbox, variable)}\n"
                f"{GROUPS_LINE}{' '.join(str(group) for group in self.groups)}\n"
            )
            return CliResult(0, said.encode(), b"", False)
        if what == "tree":
            if self.tree is not None:
                return CliResult(0, self.tree, b"", False)
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w") as tar:
                for path, data in sorted(sandbox.files.items()):
                    if path.startswith("/work/"):
                        info = tarfile.TarInfo("./" + path[len("/work/") :])
                        info.size = len(data)
                        tar.addfile(info, io.BytesIO(data))
            return CliResult(0, out.getvalue(), b"", False)
        if what == "kill-left":
            return CliResult(0, f"{KILLED_LINE}\n".encode(), b"", False)
        if what == "run":
            # The agent's command, as the run gives it: after the bound on files.
            asked = args[2:]
            self.agent_commands.append(list(asked))
            answer = self.agent(asked) if callable(self.agent) else self.agent
            # A command the wait ran out on prints nothing; its files keep what they hold.
            if answer.code == 124:
                return answer
            sandbox.files[OUT_FILE] = answer.stdout
            sandbox.files[ERR_FILE] = answer.stderr
            return answer
        if what == "said":
            kept = sandbox.files.get(args[1])
            if kept is None:
                return CliResult(1, b"", f"cat: {args[1]}: No such file".encode(), False)
            return CliResult(0, kept, b"", False)
        raise AssertionError(f"the backend ran a command of its own named {what!r}, unknown here")

    def _inside(self, sandbox: FakeSandbox, variable: str) -> str:
        """What a command in the sandbox reads in ``variable``.

        A provider's variable holds the placeholder of OpenShell's own, whatever was passed
        in with ``--env``. Any other holds what it was set to.
        """
        if variable in self.placeholder_variables:
            return self.placeholder
        return sandbox.env.get(variable, "")

    def _logs(self, args: list[str]) -> CliResult:
        if (failed := self._failing("logs")) is not None:
            return failed
        name = next((arg for arg in args if not arg.startswith("-")), "")
        if name not in self.sandboxes:
            return self._no_sandbox(name)
        return CliResult(0, self.log.encode(), b"", False)

    def _delete(self, args: list[str]) -> CliResult:
        if (failed := self._failing("delete")) is not None:
            return failed
        # What is not there is "already deleted", as the CLI says, and no error.
        for name in args:
            self.sandboxes.pop(name, None)
        return _OK
