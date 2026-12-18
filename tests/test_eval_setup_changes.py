"""What a setup command changed in a trial's work tree. The tree is described before the command
runs and once it has ended — on the host, where the backend mounts it, and by a listing a
sandbox writes of its own — and the paths the two descriptions disagree on are what the rest of
the trial keeps out of the patch, of its checks and of the copy back. The outermost of them
stand for all of them: what is under one is left out with it."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.changes import changed, describe, read_listing, roots
from assay.eval.sandbox.openshell_inside import HELPER_MARK, LIST

_A_SKIP = pytest.mark.skipif(os.geteuid() == 0, reason="root reads and runs what others cannot")


def _tree(root: Path, **files: str | None) -> Path:
    """Write ``files`` under ``root``; ``None`` removes one."""
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    return root


def _file(root: Path, name: str, data: bytes, mode: int = 0o644) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)
    return path


def _sh(script: str, args: Sequence[str], cwd: Path) -> tuple[int, str]:
    """Run one of the backend's scripts under this machine's ``sh``, as a sandbox runs it."""
    done = subprocess.run(
        ["sh", "-c", script, "sh", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout


def _listed(tree: Path) -> str:
    """What the listing says of ``tree``: run as a sandbox runs it, from where the tree stands
    in place of the sandbox's ``/work``."""
    script = LIST.replace("where=/work\n", f"where={tree}\n")
    assert script != LIST
    code, out = _sh(script, (), tree)
    assert code == 0, out
    return out


def _same_kind(described: dict[str, str]) -> dict[str, str]:
    """Each description without its digest: the kind, the execution and the size, or a link's
    target."""
    return {
        path: value if value[0] != "f" else value.rsplit(":", 1)[0]
        for path, value in described.items()
    }


# --- a tree as the host sees it ----------------------------------------------------------------


def test_a_tree_is_its_files_by_what_each_holds_and_its_links_by_where_they_point(
    tmp_path: Path,
) -> None:
    tree = _tree(
        tmp_path / "work",
        **{"a.txt": "one\n", "d/b.txt": "two\n", "d/c.txt": "one\n", "run.sh": "one\n"},
    )
    (tree / "run.sh").chmod(0o755)
    (tree / "empty").mkdir()
    os.symlink("a.txt", tree / "link")
    os.symlink("d/b.txt", tree / "d/link")

    described = describe(tree)

    # Files, links and directories, by their paths from the tree's root; a directory says that
    # it is one and nothing more.
    assert set(described) == {
        "a.txt",
        "d",
        "d/b.txt",
        "d/c.txt",
        "d/link",
        "empty",
        "link",
        "run.sh",
    }
    assert described["d"] == described["empty"] == "d"
    assert described["a.txt"] == described["d/c.txt"], "one text is one description"
    assert described["a.txt"] != described["d/b.txt"], "another text is another"
    # A file says whether its owner may run it: the same text is another description when it may.
    assert _same_kind(described)["run.sh"] != _same_kind(described)["a.txt"]
    # A link says where it points and nothing of what it points at.
    assert described["link"] == "la.txt"
    assert described["d/link"] == "ld/b.txt"
    assert described["link"] != described["a.txt"]


def test_what_a_file_says_of_running_is_the_bit_git_reads_the_owner_s(tmp_path: Path) -> None:
    # git gives a file the mode 100755 when its owner's execution bit is set, and 100644
    # otherwise, whoever else's is set: the description follows git, as the patch does.
    plain = _file(tmp_path / "one", "f", b"same")
    running = _file(tmp_path / "two", "f", b"same", 0o755)
    owner_only = _file(tmp_path / "three", "f", b"same", 0o700)
    others_only = _file(tmp_path / "four", "f", b"same", 0o644 | 0o011)

    said = [describe(path.parent)["f"] for path in (plain, running, owner_only, others_only)]

    assert said[1].startswith("f+4:") and said[0].startswith("f-4:")
    assert said[0] == said[3]
    assert said[1] == said[2]
    assert said[1] != said[0]


def test_an_empty_tree_is_described_as_nothing(tmp_path: Path) -> None:
    assert describe(tmp_path) == {}


def test_the_top_level_git_directory_is_not_described_and_a_nested_one_is(tmp_path: Path) -> None:
    # As the patch's own vetting reads a tree: only the top-level `.git` is left alone.
    tree = _tree(
        tmp_path / "work", **{".git/HEAD": "ref: refs/heads/main\n", "vendor/pkg/.git/config": ""}
    )

    assert set(describe(tree)) == {
        "vendor",
        "vendor/pkg",
        "vendor/pkg/.git",
        "vendor/pkg/.git/config",
    }


def test_a_directory_made_is_a_change_as_a_file_made_is(tmp_path: Path) -> None:
    # What a setup command made under a directory of its own is left out by that directory.
    tree = _tree(tmp_path / "work", **{"a.txt": "one\n"})
    before = describe(tree)

    (tree / "new").mkdir()
    assert changed(before, describe(tree)) == ("new",)
    (tree / "new" / "b.txt").write_text("two\n", encoding="utf-8")
    assert changed(before, describe(tree)) == ("new", "new/b.txt")
    assert roots(changed(before, describe(tree))) == ("new",)


@_A_SKIP
def test_a_file_that_cannot_be_read_says_so_and_is_another_description_than_what_it_held(
    tmp_path: Path,
) -> None:
    kept = _file(tmp_path / "work", "secret.txt", b"hidden")
    before = describe(kept.parent)

    kept.chmod(0)
    after = describe(kept.parent)

    assert after["secret.txt"] == "u"
    assert changed(before, after) == ("secret.txt",)
    assert changed(after, describe(kept.parent)) == ()


@_A_SKIP
def test_a_directory_that_cannot_be_read_says_so_too(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "work", **{"held/a.txt": "one\n"})
    before = describe(tree)

    (tree / "held").chmod(0)

    # What it held is no longer said: it is gone from the description, and the directory is
    # one path to leave out for the both of them.
    assert describe(tree)["held"] == "u"
    assert changed(before, describe(tree)) == ("held", "held/a.txt")
    assert roots(changed(before, describe(tree))) == ("held",)


def test_a_special_file_is_said_to_be_one_and_no_file(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "work", **{"pipe": "text\n"})
    before = describe(tree)
    (tree / "pipe").unlink()
    os.mkfifo(tree / "pipe")

    after = describe(tree)

    assert after["pipe"] == "o"
    assert before["pipe"] != after["pipe"]


# --- what two descriptions disagree on ----------------------------------------------------------


def test_changed_names_each_path_the_two_disagree_on_and_nothing_else(tmp_path: Path) -> None:
    # What a setup command does: makes files, writes over one, marks one to run, points a
    # link elsewhere and takes one away.
    tree = _tree(
        tmp_path / "work", **{"old.txt": "gone\n", "lock.json": "{}", "same.txt": "same\n"}
    )
    os.symlink("old.txt", tree / "link")
    before = describe(tree)
    _tree(
        tree,
        **{
            "old.txt": None,
            "lock.json": '{"locked": true}',
            "same.txt": "same\n",
            "deps/a/b.js": "module\n",
            "run.sh": "same\n",
        },
    )
    (tree / "run.sh").chmod(0o755)
    (tree / "link").unlink()
    os.symlink("lock.json", tree / "link")

    assert changed(before, describe(tree)) == (
        "deps",
        "deps/a",
        "deps/a/b.js",
        "link",
        "lock.json",
        "old.txt",
        "run.sh",
    )


def test_changed_is_empty_where_nothing_moved_and_sorted_where_something_did() -> None:
    assert changed({}, {}) == ()
    assert changed({"a": "1", "b": "2"}, {"b": "2", "a": "1"}) == ()
    assert changed({"z": "1"}, {"a": "1", "z": "1", "m": "9"}) == ("a", "m")
    assert changed({"z": "1", "a": "1"}, {}) == ("a", "z")


# --- the outermost of the paths ----------------------------------------------------------------


def test_roots_keeps_a_path_no_ancestor_of_which_is_among_them() -> None:
    assert roots(["a/b/c", "a/b", "x/y", "z", "a/b"]) == ("a/b", "x/y", "z")
    assert roots(["p/q/r/s", "p/q/t"]) == ("p/q/r/s", "p/q/t")
    assert roots(["deep/er/est"]) == ("deep/er/est",)
    assert roots([]) == ()


def test_a_name_that_begins_with_another_s_is_not_under_it() -> None:
    # "ab" begins with "a" and "a-b" with "a": neither is under it, as "a/b" is.
    assert roots(["a", "ab", "a/b", "a-b/c", "a-b"]) == ("a", "a-b", "ab")
    assert roots(["a", "ab/c"]) == ("a", "ab/c")


def test_what_a_setup_command_made_is_left_out_by_its_outermost_paths(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path / "work",
        **{
            "README": "read\n",
            "lock.json": "{}",
            "old.txt": "o\n",
            "packages/app/keep.txt": "kept\n",
        },
    )
    before = describe(tree)
    _tree(
        tree,
        **{
            "old.txt": None,
            "lock.json": '{"locked": true}',
            "node_modules/a/b.js": "module\n",
            "packages/app/node_modules/x.js": "module\n",
        },
    )
    os.symlink("../a/b.js", tree / "node_modules" / "link.js")

    moved = changed(before, describe(tree))

    assert set(moved) == {
        "lock.json",
        "node_modules",
        "node_modules/a",
        "node_modules/a/b.js",
        "node_modules/link.js",
        "old.txt",
        "packages/app/node_modules",
        "packages/app/node_modules/x.js",
    }
    assert roots(moved) == ("lock.json", "node_modules", "old.txt", "packages/app/node_modules")


# --- a tree as a sandbox lists it ---------------------------------------------------------------


def test_a_listing_is_read_as_a_description() -> None:
    said = (
        "3999136220 3 ./nul.bin\n"
        "d ./a\n"
        "1479881546 3 ./a/b/f.txt\n"
        "1479881546 3 ./a/plain.txt\n"
        "x ./a/b/f.txt\n"
        "l ../a/b/f.txt\t./a/link\n"
        "o ./a/fifo\n"
    )

    assert read_listing(said) == {
        "a": "d",
        "a/b/f.txt": "f+3:1479881546",
        "a/plain.txt": "f-3:1479881546",
        "a/link": "l../a/b/f.txt",
        "a/fifo": "o",
        "nul.bin": "f-3:3999136220",
    }
    assert read_listing("") == {}


@pytest.mark.parametrize(
    "line",
    [
        "what is this",
        "crc 3 ./a.txt",
        "1479881546 ./a/size-missing",
        "1479881546 3 ",
        "x ./a/not-a-file.txt",
        "l ./a/tab-missing",
        "l a\tb\t./a/two-tabs",
        "l \t./a/no-target",
        "d ",
        "d a/no-dots",
        "o ",
    ],
    ids=[
        "no form",
        "crc is no number",
        "size missing",
        "no path",
        "running bit for a file not listed",
        "link without its tab",
        "link with two tabs",
        "link with no target",
        "directory with no path",
        "path not from the work tree",
        "other with no path",
    ],
)
def test_a_line_that_is_in_no_form_of_the_listing_is_refused(line: str) -> None:
    with pytest.raises(SandboxError, match="cannot read the listing of the work tree"):
        read_listing("1479881546 3 ./a.txt\n" + line + "\n")


def test_the_listing_names_itself_as_the_backend_s_commands_do(tmp_path: Path) -> None:
    assert LIST.splitlines()[0] == f"{HELPER_MARK}list"


@_A_SKIP
def test_the_listing_fails_where_a_file_cannot_be_read(tmp_path: Path) -> None:
    # Half a listing would read as a tree of fewer files: none is taken instead.
    kept = _file(tmp_path / "work", "secret.txt", b"hidden")
    kept.chmod(0)

    code, out = _sh(LIST.replace("where=/work\n", f"where={kept.parent}\n"), (), kept.parent)

    assert code != 0, out


def test_a_listing_names_the_same_tree_as_the_host_does(tmp_path: Path) -> None:
    # The listing a sandbox writes and the description made on the host of the same tree agree
    # on every path, on what each holds and on whether its owner may run it. The digests are
    # each tool's own, and are not compared.
    tree = _tree(
        tmp_path / "work",
        **{
            "a.txt": "one\n",
            "d/b.txt": "two\n",
            "d/c.txt": "one\n",
            "run.sh": "one\n",
            "with space.txt": "one\n",
            "owner.sh": "one\n",
            ".git/HEAD": "ref\n",
        },
    )
    (tree / "run.sh").chmod(0o755)
    (tree / "owner.sh").chmod(0o700)
    os.symlink("d/b.txt", tree / "link")

    listed = read_listing(_listed(tree))

    assert _same_kind(listed) == _same_kind(describe(tree))
    assert listed["link"] == "ld/b.txt"
