"""A setup command on the OpenShell backend, where the work tree is the sandbox's own and not
mounted: what the command changed is read from two listings of the tree, the one before it ran
and the one after; and what a trial then names is held out of the archive the tree comes back
as. The two scripts are run here under this machine's ``sh`` too, on a tree of their own, since
on the double nothing runs."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_eval_openshell_backend import _backend, _spec

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.openshell_backend import CliResult
from assay.eval.sandbox.openshell_inside import HELPER_MARK, KILL_LEFT, LIST, RUN, TREE, TREE_HELD
from assay.eval.sandbox.unpack import unpack
from assay.testing.fake_openshell import FakeOpenShell

_TIMEOUT = timedelta(seconds=30)
_A_SKIP = pytest.mark.skipif(os.geteuid() == 0, reason="root moves what others cannot")

# The listing of a tree before a setup command, and after: the command made the owner of
# `app.py` able to run it, wrote `lock.json` over, and made `node_modules`, with a file and a
# link under it.
_BEFORE = "111 3 ./app.py\nd ./src\n222 4 ./src/main.go\n"
_AFTER = (
    "111 3 ./app.py\n"
    "x ./app.py\n"
    "333 5 ./lock.json\n"
    "d ./node_modules\n"
    "d ./node_modules/pkg\n"
    "444 6 ./node_modules/pkg/index.js\n"
    f"l {os.fsencode('../pkg/index.js').hex() + '0a'}\t./node_modules/bin\n"
    "d ./src\n"
    "222 4 ./src/main.go\n"
)


class _Double(FakeOpenShell):
    """The CLI's double, answering the listing with the next of ``listings`` and the held tree
    with what ``tree`` holds, and keeping what it was asked to hold."""

    def __init__(
        self, listings: Sequence[CliResult | str], held_answer: CliResult | None = None, **what: Any
    ) -> None:
        super().__init__(**what)
        self.held_answer = held_answer
        self.listings = [
            one if isinstance(one, CliResult) else CliResult(0, one.encode(), b"", False)
            for one in listings
        ]
        self.held: list[list[str]] = []
        # Of each of the backend's own commands: its name, the time and the most it was let to
        # answer.
        self.asked: list[tuple[str, float, int]] = []

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        command = argv[argv.index("--") + 1 :] if "--" in argv else []
        if command[:2] == ["sh", "-c"] and command[2].startswith(HELPER_MARK):
            self.asked.append(
                (
                    command[2].splitlines()[0][len(HELPER_MARK) :].strip(),
                    timeout,
                    max_output_bytes,
                )
            )
        return super().__call__(
            argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes
        )

    def _helper(self, sandbox: Any, script: str, args: list[str]) -> CliResult:
        what = script.splitlines()[0][len(HELPER_MARK) :].strip()
        if what == "list":
            return self.listings.pop(0)
        if what == "tree-held":
            self.held.append(args[1:])
            # The double runs no script: what it hands back is the whole tree, as the other
            # command would give it.
            return self.held_answer or super()._helper(sandbox, TREE, args)
        return super()._helper(sandbox, script, args)


def _answers(cli: FakeOpenShell) -> list[str]:
    """What each of the backend's commands in a sandbox was, by the script's name."""
    said = []
    for argv in cli.calls:
        if argv[:2] == ["sandbox", "exec"] and "--" in argv:
            command = argv[argv.index("--") + 1 :]
            if command[:2] == ["sh", "-c"] and command[2].startswith(HELPER_MARK):
                said.append(command[2].splitlines()[0][len(HELPER_MARK) :].strip())
    return said


def _archive_names(archive: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {member.name for member in tar.getmembers()}


def _held_tree(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    for name, text in {
        "README": "read\n",
        "node_modules/a/f.js": "module\n",
        "packages/app/node_modules/f.js": "module\n",
        "packages/app/keep.txt": "kept\n",
        "src/build/g.go": "package build\n",
        "a/x": "a\n",
        "b/x": "b\n",
    }.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    os.symlink("../README", work / "node_modules" / "link")
    return work


# --- on the double ------------------------------------------------------------------------------


def test_what_the_command_changed_comes_back_with_how_its_run_ended(tmp_path: Path) -> None:
    cli = _Double([_BEFORE, _AFTER], agent=CliResult(0, b"set up", b"warn", False))
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    result, moved = backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert (result.exit_code, result.timed_out, result.stdout, result.stderr, result.truncated) == (
        0,
        False,
        "set up",
        "warn",
        False,
    )
    assert moved == ("app.py", "lock.json", "node_modules")


def test_the_tree_is_listed_the_command_run_and_the_tree_listed_again_in_that_order(
    tmp_path: Path,
) -> None:
    cli = _Double([_BEFORE, _AFTER])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert _answers(cli)[-4:] == ["list", "run", "kill-left", "list"]
    assert cli.listings == []


def test_the_command_is_run_as_the_agent_s_is_in_the_work_tree_and_given_no_credential(
    tmp_path: Path,
) -> None:
    cli = _Double([_BEFORE, _AFTER])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w", env={"TOOL": "1"}))

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    argv = next(one for one in cli.calls if _run_of(one) is not None)
    assert argv[argv.index("--workdir") + 1] == "/work"
    assert argv[argv.index("--timeout") + 1] == "30"
    assert "--env" not in argv
    assert _run_of(argv) == ["make", "deps"]
    assert cli.agent_commands == [["make", "deps"]]


def _run_of(argv: Sequence[str]) -> list[str] | None:
    """The command a `sandbox exec` runs when it is the backend's `run` script: after the
    bound on files. None for any other call."""
    if argv[:2] != ["sandbox", "exec"] or "--" not in argv:
        return None
    command = list(argv[argv.index("--") + 1 :])
    if command[:3] == ["sh", "-c", RUN]:
        return command[5:]
    return None


def test_the_command_may_say_no_more_than_the_trial_lets_it(tmp_path: Path) -> None:
    cli = _Double([_BEFORE, _AFTER])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    # Thirty seconds, and the half a minute the CLI is let to come back by itself.
    assert [one for one in cli.asked if one[0] == "run"] == [("run", 60.0, 4096)]


def test_each_listing_is_let_five_minutes_and_sixty_four_mebibytes(tmp_path: Path) -> None:
    # The time the backend gives the listing, with the half a minute the CLI is let to come
    # back by itself; and the most the listing may be, before the command and after it.
    cli = _Double([_BEFORE, _AFTER])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert [one for one in cli.asked if one[0] == "list"] == [("list", 330.0, 64 * 1024 * 1024)] * 2


def test_a_run_that_was_cut_off_comes_back_as_one(tmp_path: Path) -> None:
    cli = _Double([_BEFORE, _AFTER], agent=CliResult(None, b"", b"", False))
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    result, _ = backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert (result.exit_code, result.timed_out) == (None, True)


@pytest.mark.parametrize(
    "answer",
    [
        CliResult(1, b"", b"find: cannot read ./x: Permission denied", False),
        CliResult(0, b"1479881546 3 ./a.txt\nand then something else\n", b"", False),
        CliResult(0, b"x ./a.txt\n", b"", False),
        CliResult(0, b"1479881546 3 ./caf\xe9\n", b"", False),
    ],
    ids=[
        "the listing failed",
        "a line in no form",
        "a path the listing does not name",
        "a name that is no text",
    ],
)
def test_a_listing_that_cannot_be_read_is_the_sandbox_s_own_failure(
    tmp_path: Path, answer: CliResult
) -> None:
    # Before the command: nothing runs. After it: the agent does not, for what the command
    # changed is then unknown.
    failing = _backend(_Double([answer]))
    before = failing.create(_spec(tmp_path / "one"))
    with pytest.raises(SandboxError, match="cannot (list|read the listing of) the work tree"):
        failing.setup(before, ["make"], timeout=_TIMEOUT, max_output_bytes=1)

    cli = _Double([_BEFORE, answer])
    after_backend = _backend(cli)
    after = after_backend.create(_spec(tmp_path / "two"))
    with pytest.raises(SandboxError, match="cannot (list|read the listing of) the work tree"):
        after_backend.setup(after, ["make"], timeout=_TIMEOUT, max_output_bytes=1)
    assert cli.agent_commands == [["make"]]


def test_a_listing_cut_off_before_it_was_all_taken_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    # Not read: half a listing would read as a tree of fewer files.
    cut = CliResult(0, b"1479881546 3 ./a", b"", True)
    said = (
        "the listing of the work tree came back as more than 67108864 bytes: too much to take back"
    )
    before = _backend(_Double([cut]))
    with pytest.raises(SandboxError) as raised:
        before.setup(
            before.create(_spec(tmp_path / "one")), ["make"], timeout=_TIMEOUT, max_output_bytes=1
        )

    assert str(raised.value) == said

    cli = _Double([_BEFORE, cut])
    after = _backend(cli)
    with pytest.raises(SandboxError) as raised:
        after.setup(
            after.create(_spec(tmp_path / "two")), ["make"], timeout=_TIMEOUT, max_output_bytes=1
        )

    assert str(raised.value) == said
    assert cli.agent_commands == [["make"]]


def test_a_listing_whose_bytes_are_no_text_is_refused_in_these_words(tmp_path: Path) -> None:
    # Read with a mark in place of what is no text, it would name a path that is not the file's.
    cli = _Double([CliResult(0, b"1479881546 3 ./caf\xe9\n", b"", False)])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    with pytest.raises(SandboxError) as raised:
        backend.setup(handle, ["make"], timeout=_TIMEOUT, max_output_bytes=1)

    assert str(raised.value) == "cannot read the listing of the work tree"
    assert cli.agent_commands == []


def test_what_the_trial_names_is_held_out_of_the_tree_that_comes_back(tmp_path: Path) -> None:
    cli = _Double([])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.copy_out(handle, tmp_path / "out", exclude=("lock.json", "node_modules"))

    ((hold, *named),) = cli.held
    assert named == ["./lock.json", "./node_modules"]
    # Asked as the whole tree is: ten minutes and the half a minute the CLI is let to come
    # back by itself, and four times the tree's bound of 50 MiB and 64 MiB more.
    assert _held_ask(cli) == (630.0, 276_824_064)
    assert hold.startswith("./.assay-held-") and len(hold) == len("./.assay-held-") + 12
    assert all(one in "0123456789abcdef" for one in hold[-12:])
    assert _answers(cli)[-1:] == ["tree-held"]


def _held_ask(cli: _Double) -> tuple[float, int]:
    ((_, seconds, capture),) = [one for one in cli.asked if one[0] == "tree-held"]
    return seconds, capture


def test_a_held_tree_that_the_sandbox_cannot_hand_back_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    cli = _Double(
        [],
        held_answer=CliResult(74, b"", b"Error: exec output could not be delivered intact", False),
    )
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    with pytest.raises(SandboxError) as raised:
        backend.copy_out(handle, tmp_path / "out", exclude=("node_modules",))

    assert str(raised.value) == (
        "cannot take the trial's tree out of the sandbox:"
        " Error: exec output could not be delivered intact"
    )
    assert not (tmp_path / "out").exists()


def test_a_held_archive_cut_off_before_it_was_all_taken_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    # Not unpacked: half a tree would read as one where the rest had been deleted.
    cli = _Double([], held_answer=CliResult(0, b"half of an archive", b"", True))
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    with pytest.raises(SandboxError) as raised:
        backend.copy_out(handle, tmp_path / "out", exclude=("node_modules",))

    assert str(raised.value) == (
        "the trial's tree came back as more than 276824064 bytes of archive: too much to take back"
    )
    assert not (tmp_path / "out").exists()


def test_each_holding_is_under_a_name_of_its_own(tmp_path: Path) -> None:
    cli = _Double([])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.copy_out(handle, tmp_path / "one", exclude=("a",))
    backend.copy_out(handle, tmp_path / "two", exclude=("a",))

    (first, _), (second, _) = cli.held
    assert first != second


def test_what_is_held_out_is_gone_with_the_copy_and_no_holding_stays_in_the_tree(
    tmp_path: Path,
) -> None:
    # The tree is gone with the sandbox, and what was left out goes with the copy: a copy
    # taken again, holding nothing or holding others, hands back neither it nor the holding it
    # was moved under.
    work = _held_tree(tmp_path)
    code, _, _ = _sh(TREE_HELD, (_HOLD, "./node_modules"), work)
    assert code == 0

    code, again, _ = _sh(TREE_HELD, ("./.assay-held-ba9876543210",), work)
    names = _archive_names(again)
    assert code == 0 and {"./README", "./a/x"} <= names
    assert not [name for name in names if ".assay-held-" in name]
    assert not [name for name in names if name.startswith("./node_modules")]

    code, again, _ = _sh(TREE_HELD, ("./.assay-held-fedcba987654", "./a"), work)
    names = _archive_names(again)
    assert code == 0 and {"./README", "./b/x"} <= names
    assert "./a/x" not in names
    assert not [name for name in names if ".assay-held-" in name]
    assert not [name for name in names if name.startswith("./node_modules")]
    assert not list(work.glob(".assay-held-*")) and not (work / "node_modules").exists()


def test_a_holding_already_in_the_tree_ends_the_command_before_anything_is_moved(
    tmp_path: Path,
) -> None:
    # Not one of this command's: the tree is handed back by nothing and moved by nothing.
    work = _held_tree(tmp_path)
    (work / ".assay-held-0123456789ab").mkdir()

    code, archive, _ = _sh(TREE_HELD, ("./.assay-held-fedcba987654", "./a"), work)

    assert code != 0
    assert archive == b""
    assert (work / "a" / "x").is_file()
    assert [path.name for path in work.glob(".assay-held-*")] == [".assay-held-0123456789ab"]


def test_where_nothing_is_named_the_tree_comes_back_as_it_did(tmp_path: Path) -> None:
    cli = _Double([])
    backend = _backend(cli)
    handle = backend.create(_spec(tmp_path / "w"))

    backend.copy_out(handle, tmp_path / "out")
    backend.copy_out(handle, tmp_path / "again", exclude=())

    assert cli.held == [] and _answers(cli)[-2:] == ["tree", "tree"]


# --- the scripts, run under sh ------------------------------------------------------------------


def _sh(script: str, args: Sequence[str], cwd: Path) -> tuple[int, bytes, str]:
    """Run one of the backend's scripts under this machine's ``sh``, on the tree at ``cwd``
    in place of the sandbox's ``/work``; its exit code, what it wrote and what it said."""
    done = subprocess.run(
        ["sh", "-c", script.replace("where=/work\n", f"where={cwd}\n"), "sh", *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")


_HOLD = "./.assay-held-0123456789ab"
_KEPT = {
    ".",
    "./README",
    "./a",
    "./a/x",
    "./b",
    "./b/x",
    "./packages",
    "./packages/app",
    "./packages/app/keep.txt",
    "./src",
    "./src/build",
    "./src/build/g.go",
}


def test_the_held_tree_comes_back_without_what_is_named_and_with_all_else(tmp_path: Path) -> None:
    work = _held_tree(tmp_path)

    code, archive, said = _sh(
        TREE_HELD, (_HOLD, "./node_modules", "./packages/app/node_modules"), work
    )

    assert (code, said) == (0, "")
    assert _archive_names(archive) == _KEPT
    dest = tmp_path / "out"
    unpack(archive, dest)
    assert (dest / "README").read_text(encoding="utf-8") == "read\n"
    assert not (dest / "node_modules").exists()
    assert not (dest / ".assay-held-0123456789ab").exists()
    # What was named is gone from the tree, with the holding it was moved under.
    assert not list(work.glob(".assay-held-*"))
    assert not (work / "node_modules").exists()
    assert not (work / "packages" / "app" / "node_modules").exists()
    assert (work / "packages" / "app" / "keep.txt").is_file()


def test_where_nothing_is_named_the_tree_comes_back_whole(tmp_path: Path) -> None:
    work = _held_tree(tmp_path)
    whole = _names_of(work)

    code, held, said = _sh(TREE_HELD, (_HOLD,), work)

    assert (code, said) == (0, "")
    assert _archive_names(held) == whole


def test_a_named_path_that_is_not_there_is_passed_over(tmp_path: Path) -> None:
    work = _held_tree(tmp_path)
    whole = _names_of(work)

    code, archive, said = _sh(TREE_HELD, (_HOLD, "./gone", "./node_modules/nothing.js"), work)

    assert (code, said) == (0, "")
    assert _archive_names(archive) == whole


def _names_of(work: Path) -> set[str]:
    """Every path of a tree as `tar` names the members of an archive of it: the root itself,
    and each path under it after `./`, a directory with no slash of its own. Taken before the
    command runs: the holding it makes is not one of the tree's."""
    return {"."} | {"./" + one.relative_to(work).as_posix() for one in work.rglob("*")}


def test_two_named_paths_of_one_name_are_both_left_out(tmp_path: Path) -> None:
    # Moved under the holding one by one, each to a name of its own: the second does not land
    # on the first, and the command does not fail on it.
    work = _held_tree(tmp_path)
    whole = _names_of(work)

    code, archive, said = _sh(TREE_HELD, (_HOLD, "./a/x", "./b/x"), work)

    assert (code, said) == (0, "")
    assert _archive_names(archive) == whole - {"./a/x", "./b/x"}
    assert _names_of(work) == whole - {"./a/x", "./b/x"}


def test_a_link_that_is_named_is_gone_and_the_tree_about_it_comes_back(tmp_path: Path) -> None:
    work = _held_tree(tmp_path)
    whole = _names_of(work)

    code, archive, said = _sh(TREE_HELD, (_HOLD, "./node_modules/link"), work)

    assert (code, said) == (0, "")
    assert _archive_names(archive) == whole - {"./node_modules/link"}
    assert _names_of(work) == whole - {"./node_modules/link"}


def test_the_order_the_paths_are_named_in_is_not_kept_of_them(tmp_path: Path) -> None:
    # The outermost and one under it: the outer is left out, and the other with it.
    work = _held_tree(tmp_path)
    whole = _names_of(work)

    code, archive, said = _sh(TREE_HELD, (_HOLD, "./node_modules/a", "./node_modules"), work)

    assert (code, said) == (0, "")
    assert _archive_names(archive) == whole - {
        name for name in whole if name.startswith("./node_modules")
    }


def test_a_holding_that_cannot_be_made_ends_the_command(tmp_path: Path) -> None:
    work = _held_tree(tmp_path)
    (work / _HOLD).mkdir()

    code, archive, _ = _sh(TREE_HELD, (_HOLD, "./node_modules"), work)

    assert code != 0 and archive == b""
    assert (work / "node_modules").is_dir()


@_A_SKIP
def test_a_named_path_that_cannot_be_moved_ends_the_command(tmp_path: Path) -> None:
    # Half a tree handed back would read as one where the rest was deleted: none is.
    work = _held_tree(tmp_path)
    (work / "a").chmod(0o500)

    code, archive, _ = _sh(TREE_HELD, (_HOLD, "./a/x"), work)

    assert code != 0 and archive == b""


def test_the_scripts_name_themselves_as_the_backend_s_commands_do() -> None:
    assert TREE_HELD.splitlines()[0] == f"{HELPER_MARK}tree-held"
    assert LIST.splitlines()[0] == f"{HELPER_MARK}list"
    assert KILL_LEFT.splitlines()[0] == f"{HELPER_MARK}kill-left"
