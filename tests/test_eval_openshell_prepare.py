"""A trial's setup command before any sandbox of the agent's is made, on the OpenShell
backend, where the work tree is the sandbox's own. ``prepare`` makes a sandbox from the spec's
image, limits and work tree alone — no provider, so no credential variable, and a policy with
no network in it — uploads the tree, runs the command, and hands the tree back to the host in
place of the one uploaded. A setup command run in a sandbox that has a provider is refused: on
this backend such a command could reach the provider."""

from __future__ import annotations

import io
import tarfile
from collections.abc import Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_eval_openshell_backend import _DERIVED, _backend, _credentialed

from assay.eval.sandbox.base import ExecResult, SandboxError, SandboxSpec
from assay.eval.sandbox.openshell_backend import CliResult
from assay.eval.sandbox.openshell_inside import HELPER_MARK, RUN
from assay.eval.sandbox.setup import TreeNotBroughtBack
from assay.testing.fake_openshell import FakeOpenShell, FakeSandbox

_TIMEOUT = timedelta(seconds=30)
# The listing of a tree before a setup command, and after: the command wrote `lock.json` over
# and made `deps`, with a file under it.
_BEFORE = "111 3 ./app.py\nd ./src\n222 4 ./src/main.go\n"
_AFTER = (
    "111 3 ./app.py\n"
    "333 5 ./lock.json\n"
    "d ./deps\n"
    "444 6 ./deps/index.js\n"
    "d ./src\n"
    "222 4 ./src/main.go\n"
)


def _installs(sandbox: FakeSandbox) -> None:
    """What a package manager does to a sandbox's tree."""
    sandbox.files["/work/deps/index.js"] = b"module\n"
    sandbox.files["/work/lock.json"] = b'{"locked": true}'


class _Double(FakeOpenShell):
    """The CLI's double, answering each listing with the next of ``listings``; the command does
    ``does`` to the sandbox's files; and the command that hands the tree back answering
    ``hand_back``, where one is given, in place of the files it holds. Each archive uploaded is
    kept in ``uploads``."""

    def __init__(
        self,
        listings: Sequence[CliResult | str] = (),
        *,
        does: Callable[[FakeSandbox], None] | None = None,
        hand_back: CliResult | None = None,
        **what: Any,
    ) -> None:
        super().__init__(**what)
        self.listings = [
            one if isinstance(one, CliResult) else CliResult(0, one.encode(), b"", False)
            for one in listings
        ]
        self.does = does
        self.hand_back = hand_back
        self.uploads: list[bytes] = []
        # The most each command was let to answer.
        self.caps: list[int] = []

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        command = argv[argv.index("--") + 1 :] if "--" in argv else []
        if command[:3] == ["sh", "-c", RUN]:
            self.caps.append(max_output_bytes)
        return super().__call__(
            argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes
        )

    def _upload(self, args: list[str]) -> CliResult:
        self.uploads.append(Path(args[2]).read_bytes())
        return super()._upload(args)

    def _helper(self, sandbox: FakeSandbox, script: str, args: list[str]) -> CliResult:
        what = script.splitlines()[0][len(HELPER_MARK) :].strip()
        if what == "list":
            return self.listings.pop(0)
        if what == "tree" and self.hand_back is not None:
            return self.hand_back
        if what == "run" and self.does is not None:
            self.does(sandbox)
        return super()._helper(sandbox, script, args)


def _said(cli: FakeOpenShell) -> list[str]:
    """What the backend asked for, in order: by the script's name for its own command in a
    sandbox, and by the CLI's subcommand for the rest."""
    said = []
    for argv in cli.calls:
        command = argv[argv.index("--") + 1 :] if "--" in argv else []
        if command[:2] == ["sh", "-c"] and command[2].startswith(HELPER_MARK):
            said.append(command[2].splitlines()[0][len(HELPER_MARK) :].strip())
        else:
            said.append(argv[1])
    return said


def _run_of(argv: Sequence[str]) -> list[str] | None:
    """The command a `sandbox exec` runs when it is the backend's `run` script: after the bound
    on files. None for any other call."""
    command = (
        list(argv[argv.index("--") + 1 :])
        if argv[:2] == ["sandbox", "exec"] and "--" in argv
        else []
    )
    if command[:3] != ["sh", "-c", RUN]:
        return None
    return command[5:]


def _tree(work: Path) -> Path:
    for name, text in {"app.py": "app\n", "src/main.go": "main\n"}.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return work


def _loaded(work: Path) -> SandboxSpec:
    """A spec carrying every thing a trial's sandbox is given on this backend."""
    bundle = work.parent / "harness"
    bundle.mkdir(exist_ok=True)
    return _credentialed(
        work,
        input_files={"prompt.txt": b"solve it"},
        bundle=bundle,
        env={"MODE": "eval"},
        allowed_models=("m1",),
        token_budget=1000,
    )


def test_the_sandbox_is_made_from_the_image_the_limits_and_the_tree_alone(tmp_path: Path) -> None:
    # No provider, so no credential variable and nothing to reach: a policy with no network in
    # it refuses every connection, as it does for a trial without egress. None of the
    # harness's environment, inputs or bundle is sent.
    cli = _Double([_BEFORE, _AFTER], does=_installs)
    backend = _backend(cli)

    backend.prepare(
        _loaded(_tree(tmp_path / "w")), ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096
    )

    (made,) = [one for one in cli.calls if one[:2] == ["sandbox", "create"]]
    assert "--provider" not in made
    # The credential's variable goes in empty: over anything the image bakes in under its name.
    assert [one for one in made if one.startswith("CLAUDE_CODE_OAUTH_TOKEN")] == [
        "CLAUDE_CODE_OAUTH_TOKEN="
    ]
    assert made.count("--env") == 1
    assert made[made.index("--cpu") + 1] == "1"
    assert made[made.index("--memory") + 1] == "512Mi"
    assert made[made.index("--from") + 1] == _DERIVED
    (policy,) = cli.policies.values()
    assert "network_policies" not in policy
    # The tree goes in, and neither the inputs nor the bundle with it.
    (uploaded,) = cli.uploads
    with tarfile.open(fileobj=io.BytesIO(uploaded)) as tar:
        tops = {member.name.split("/")[0] for member in tar.getmembers()}
    assert "work" in tops and not {"assay", "opt"} & tops


def test_the_tree_goes_in_the_command_runs_and_the_tree_comes_back_out(tmp_path: Path) -> None:
    cli = _Double([_BEFORE, _AFTER], does=_installs)
    backend = _backend(cli)

    backend.prepare(
        _loaded(tmp_path / "w"), ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096
    )

    assert _said(cli) == [
        "create",
        "upload",
        "settle",
        "list",
        "run",
        "kill-left",
        "list",
        "tree",
        "delete",
    ]


def test_the_tree_the_sandbox_hands_back_stands_on_the_host_in_place_of_the_one_sent(
    tmp_path: Path,
) -> None:
    cli = _Double([_BEFORE, _AFTER], does=_installs)
    backend = _backend(cli)
    spec = _loaded(_tree(tmp_path / "w"))

    backend.prepare(spec, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert (spec.work_tree / "deps" / "index.js").read_bytes() == b"module\n"
    assert (spec.work_tree / "lock.json").read_bytes() == b'{"locked": true}'
    assert (spec.work_tree / "app.py").read_text(encoding="utf-8") == "app\n"
    assert not list(spec.work_tree.parent.glob(".work.assay-incoming"))


def test_the_command_is_run_in_the_work_tree_as_it_was_given_it(tmp_path: Path) -> None:
    cli = _Double([_BEFORE, _AFTER], agent=CliResult(0, b"set up", b"warn", False))
    backend = _backend(cli)

    result, moved = backend.prepare(
        _loaded(tmp_path / "w"), ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096
    )

    (ran,) = [one for one in cli.calls if _run_of(one) is not None]
    assert ran[ran.index("--workdir") + 1] == "/work"
    assert ran[ran.index("--timeout") + 1] == "30"
    assert "--env" not in ran
    assert _run_of(ran) == ["make", "deps"]
    # Let say no more than the trial gave for it.
    assert cli.caps == [4096]
    # The backend judges nothing: how the run ended is the trial's to read.
    assert (result.exit_code, result.timed_out, result.stdout, result.stderr) == (
        0,
        False,
        "set up",
        "warn",
    )
    assert moved == ("deps", "lock.json")


def test_how_the_run_ended_comes_back_as_it_did(tmp_path: Path) -> None:
    cut = _Double([_BEFORE, _AFTER], agent=CliResult(None, b"", b"", False))
    result, _ = _backend(cut).prepare(
        _loaded(tmp_path / "one"), ["make"], timeout=_TIMEOUT, max_output_bytes=4096
    )
    assert (result.exit_code, result.timed_out) == (None, True)

    failing = _Double([_BEFORE, _AFTER], agent=CliResult(1, b"", b"no such package", False))
    result, _ = _backend(failing).prepare(
        _loaded(tmp_path / "two"), ["make"], timeout=_TIMEOUT, max_output_bytes=4096
    )
    assert (result.exit_code, result.stderr) == (1, "no such package")


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(CliResult(0, b"set up", b"", False), id="the command did what it was asked"),
        pytest.param(CliResult(1, b"", b"no such package", False), id="the command failed"),
        pytest.param(CliResult(None, b"", b"", False), id="the command's wait ran out"),
    ],
)
def test_the_sandbox_is_deleted_whatever_came_of_the_command(
    tmp_path: Path, answer: CliResult
) -> None:
    cli = _Double([_BEFORE, _AFTER], agent=answer)

    _backend(cli).prepare(
        _loaded(tmp_path / "w"), ["make"], timeout=_TIMEOUT, max_output_bytes=4096
    )

    assert _said(cli)[-1] == "delete"
    assert cli.sandboxes == {}


@pytest.mark.parametrize(
    "listings",
    [
        pytest.param([CliResult(1, b"", b"find: cannot read ./x", False)], id="before"),
        pytest.param(
            [_BEFORE, CliResult(0, b"1479881546 3 ./a\nand then something else\n", b"", False)],
            id="after",
        ),
    ],
)
def test_a_tree_that_cannot_be_listed_is_the_sandbox_s_own_failure_and_the_sandbox_is_gone(
    tmp_path: Path, listings: Sequence[CliResult | str]
) -> None:
    cli = _Double(listings)
    backend = _backend(cli)

    with pytest.raises(SandboxError, match="cannot (list|read the listing of) the work tree"):
        backend.prepare(_loaded(tmp_path / "w"), ["make"], timeout=_TIMEOUT, max_output_bytes=1)

    assert _said(cli)[-1] == "delete"
    assert cli.sandboxes == {}


def test_where_the_listing_after_the_command_cannot_be_read_the_command_is_said_to_have_run(
    tmp_path: Path,
) -> None:
    # The command ran and ended well; the tree it left cannot be listed to say what it
    # changed. How the command ended goes back with the refusal, for the trial keeps the
    # command's time; and the sandbox is gone.
    cli = _Double([_BEFORE, CliResult(1, b"", b"find: cannot read ./x", False)])

    with pytest.raises(SandboxError, match="cannot list the work tree") as refused:
        _backend(cli).prepare(
            _loaded(_tree(tmp_path / "w")), ["make"], timeout=_TIMEOUT, max_output_bytes=4096
        )

    assert isinstance(refused.value, TreeNotBroughtBack)
    assert (refused.value.result.exit_code, refused.value.result.timed_out) == (0, False)
    assert _said(cli)[-1] == "delete"
    assert cli.sandboxes == {}


def _archive_with_link() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo("./app.py")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"app\n"))
        link = tarfile.TarInfo("./latest")
        link.type = tarfile.SYMTYPE
        link.linkname = "app.py"
        tar.addfile(link)
    return out.getvalue()


@pytest.mark.parametrize(
    ("hand_back", "words"),
    [
        pytest.param(
            CliResult(0, b"half of an archive", b"", True),
            "too much to take back",
            id="cut-off",
        ),
        pytest.param(
            CliResult(0, _archive_with_link(), b"", False),
            "'./latest' is a link",
            id="holding-a-link",
        ),
        pytest.param(
            CliResult(74, b"", b"Error: exec output could not be delivered intact", False),
            "cannot take the trial's tree out of the sandbox",
            id="not-handed-back",
        ),
    ],
)
def test_a_tree_that_cannot_be_brought_back_leaves_the_host_s_tree_as_it_was(
    tmp_path: Path, hand_back: CliResult, words: str
) -> None:
    cli = _Double([_BEFORE, _AFTER], does=_installs, hand_back=hand_back)
    backend = _backend(cli)
    spec = _loaded(_tree(tmp_path / "w"))

    with pytest.raises(SandboxError, match=words):
        backend.prepare(spec, ["make"], timeout=_TIMEOUT, max_output_bytes=4096)

    # The tree the host has is the one it had, and nothing of the staging is left beside it.
    assert (spec.work_tree / "app.py").read_text(encoding="utf-8") == "app\n"
    assert not (spec.work_tree / "deps").exists()
    assert [one.name for one in spec.work_tree.parent.iterdir() if one.name != "harness"] == ["w"]
    assert _said(cli)[-1] == "delete"
    assert cli.sandboxes == {}


def _how_it_ended(refusal: SandboxError) -> ExecResult | None:
    """How the command ended, where the refusal carries it: the backend's own refusal of a
    tree it could not bring back, and no other."""
    return refusal.result if isinstance(refusal, TreeNotBroughtBack) else None


def test_where_the_command_ran_and_its_tree_cannot_be_brought_back_how_it_ended_comes_with_it(
    tmp_path: Path,
) -> None:
    # The command ran and ended well, and made a link as a virtual environment does. The tree
    # is refused on its way out; the trial is told the command ran, and how it ended.
    cli = _Double(
        [_BEFORE, _AFTER], does=_installs, hand_back=CliResult(0, _archive_with_link(), b"", False)
    )
    backend = _backend(cli)

    with pytest.raises(SandboxError, match="'./latest' is a link") as refused:
        backend.prepare(
            _loaded(_tree(tmp_path / "w")), ["make"], timeout=_TIMEOUT, max_output_bytes=4096
        )

    ended = _how_it_ended(refused.value)
    assert ended is not None and (ended.exit_code, ended.timed_out) == (0, False)


def test_a_setup_command_is_refused_in_a_sandbox_that_has_a_provider(tmp_path: Path) -> None:
    # In such a sandbox the command could reach the credential's host, and the sandbox's
    # credential variable would be in its environment. Nothing runs.
    cli = _Double([_BEFORE, _AFTER])
    backend = _backend(cli)
    handle = backend.create(_credentialed(tmp_path / "one"))

    with pytest.raises(SandboxError) as raised:
        backend.setup(handle, ["make"], timeout=_TIMEOUT, max_output_bytes=1)

    assert str(raised.value) == (
        "a setup command runs in a sandbox with no provider and no network policy: this one has"
        " a provider"
    )
    assert cli.agent_commands == []
    assert _said(cli) == ["create", "upload", "settle"]
