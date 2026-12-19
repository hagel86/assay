"""What a setup command changed in a trial's work tree. The tree is described before the command
runs and once it has ended — on the host, where the backend mounts it, and by a listing a
sandbox writes of its own — and the paths the two descriptions disagree on are what the rest of
the trial keeps out of the patch, of its checks and of the copy back. The outermost of them
stand for all of them: what is under one is left out with it."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.changes import as_before, changed, describe, read_listing, roots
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


def _sh(
    script: str, args: Sequence[str], cwd: Path, *, first: Path | None = None
) -> tuple[int, str]:
    """Run one of the backend's scripts under this machine's ``sh``, as a sandbox runs it. With
    ``first``, the programs in it stand before the system's own on the PATH."""
    given = dict(os.environ)
    if first is not None:
        given["PATH"] = os.pathsep.join([str(first), given["PATH"]])
    done = subprocess.run(
        ["sh", "-c", script, "sh", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=given,
    )
    return done.returncode, done.stdout


def _listed(tree: Path) -> str:
    """What the listing says of ``tree``: run as a sandbox runs it, from where the tree stands
    in place of the sandbox's ``/work``."""
    script = _listing_of(tree)
    code, out = _sh(script, (), tree)
    assert code == 0, out
    return out


def _listing_of(tree: Path) -> str:
    """The listing as a sandbox runs it, from where ``tree`` stands in place of ``/work``."""
    script = LIST.replace("where=/work\n", f"where={tree}\n")
    assert script != LIST
    return script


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


@_A_SKIP
def test_a_tree_whose_root_cannot_be_read_is_refused(tmp_path: Path) -> None:
    # The root is no path under the tree: described, it would be left out as nothing and as
    # everything at once.
    tree = _tree(tmp_path / "work", **{"a.txt": "one\n"})
    tree.chmod(0)

    with pytest.raises(SandboxError) as raised:
        describe(tree)

    assert str(raised.value) == "cannot read the work tree"


@_A_SKIP
def test_an_entry_that_cannot_be_said_what_it_is_is_said_as_that_and_the_rest_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A link whose target cannot be read, and two directories that cannot be: each is one path
    # said to be unreadable, and all that stands beside them is read, whatever order the tree
    # hands them out in — so the first of the two is never the last the description reads.
    tree = _tree(
        tmp_path / "work",
        **{"held-one/x.txt": "one\n", "held-two/y.txt": "two\n", "a/b/c.txt": "three\n"},
    )
    os.symlink("nowhere", tree / "link")
    for held in ("held-one", "held-two"):
        (tree / held).chmod(0)

    def cannot_read(path: object) -> str:
        raise OSError(5, "Input/output error", path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "readlink", cannot_read)
        found = describe(tree)

    assert found == {
        "a": "d",
        "a/b": "d",
        "a/b/c.txt": found["a/b/c.txt"],
        "held-one": "u",
        "held-two": "u",
        "link": "u",
    }
    assert found["a/b/c.txt"].startswith("f-6:")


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


def _written(target: str) -> str:
    """A link's target as the listing writes it: its bytes in hex and the line break `readlink`
    ends them with, so that a tab, a line break or any other character in the target breaks no
    line."""
    return os.fsencode(target).hex() + "0a"


def test_a_listing_is_read_as_a_description() -> None:
    said = (
        "3999136220 3 ./nul.bin\n"
        "d ./a\n"
        "1479881546 3 ./a/b/f.txt\n"
        "1479881546 3 ./a/plain.txt\n"
        "x ./a/b/f.txt\n"
        f"l {_written('../a/b/f.txt')}\t./a/link\n"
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


def test_a_path_with_a_space_in_it_and_a_capital_is_read_as_it_is_named() -> None:
    # The first space of a line says its kind and the rest is the path, whatever the path holds:
    # a space parts nothing on it.
    said = (
        "d ./My Dir\n"
        "1479881546 3 ./My Dir/a file.txt\n"
        "x ./My Dir/a file.txt\n"
        "l 610a\t./My Dir/X link\n"
    )

    assert read_listing(said) == {
        "My Dir": "d",
        "My Dir/a file.txt": "f+3:1479881546",
        "My Dir/X link": "la",
    }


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
        "l 61620a\t./a/with\ttab",
        "l \t./a/no-target",
        "d ",
        "d a/no-dots",
        "o ",
        "d ./../elsewhere",
        "d ./a/../b",
        "o ./a//b",
        "x ./a/./b",
        "d ././a",
        "d ./a/",
        "x ./a\rb",
        "l ../a/b\t./a/link",
        "l 1\t./a/link",
        "l 0a\t./a/link",
        "l 61\t./a/link",
        "l \t./a/link",
    ],
    ids=[
        "no form",
        "crc is no number",
        "size missing",
        "no path",
        "running bit for a file not listed",
        "link without its tab",
        "link with two tabs",
        "a tab in a link's path",
        "link with no target",
        "directory with no path",
        "path not from the work tree",
        "other with no path",
        "a path that climbs out of the tree",
        "a path that climbs inside it",
        "an empty part",
        "a lone dot for a part",
        "a doubled dot at the start",
        "a trailing slash",
        "a return in a path",
        "a link's target not in hex",
        "a link's target of odd length",
        "a link's target of nothing but the line break",
        "a link's line without the line break readlink ends it with",
        "a link's target empty",
    ],
)
def test_a_line_that_is_in_no_form_of_the_listing_is_refused(line: str) -> None:
    with pytest.raises(SandboxError, match="cannot read the listing of the work tree"):
        read_listing("1479881546 3 ./a.txt\n" + line + "\n")


@pytest.mark.parametrize(
    "twice",
    [
        "1479881546 3 ./a.txt\n1479881546 3 ./a.txt\n",
        "d ./a.txt\n1479881546 3 ./a.txt\n",
        "1479881546 3 ./a.txt\nd ./a.txt\n",
        "l 61620a\t./a.txt\nd ./a.txt\n",
        "o ./a.txt\n1479881546 3 ./a.txt\n",
    ],
    ids=[
        "a file twice",
        "a directory, then a file",
        "a file, then a directory",
        "a link, then a directory",
        "another entry, then a file",
    ],
)
def test_a_path_the_listing_names_twice_is_refused(twice: str) -> None:
    # A path is one thing in a tree, and one line says what: a second is a listing of a tree
    # that changed under the passes, or of no tree.
    with pytest.raises(SandboxError, match="cannot read the listing of the work tree"):
        read_listing(twice)


def test_an_empty_line_of_a_listing_is_passed_over_and_what_follows_is_read() -> None:
    assert read_listing("\nd ./a\n\n1479881546 3 ./b.txt\n\n") == {
        "a": "d",
        "b.txt": "f-3:1479881546",
    }


def test_the_refusal_of_a_listing_says_exactly_that() -> None:
    with pytest.raises(SandboxError) as raised:
        read_listing("what is this\n")

    assert str(raised.value) == "cannot read the listing of the work tree"


def test_the_listing_names_itself_as_the_backend_s_commands_do(tmp_path: Path) -> None:
    assert LIST.splitlines()[0] == f"{HELPER_MARK}list"


@_A_SKIP
def test_the_listing_fails_where_a_file_cannot_be_read(tmp_path: Path) -> None:
    # Half a listing would read as a tree of fewer files: none is taken instead.
    kept = _file(tmp_path / "work", "secret.txt", b"hidden")
    kept.chmod(0)

    code, out = _sh(_listing_of(kept.parent), (), kept.parent)

    assert code != 0, out


def _cksum_of(where: Path, body: str) -> Path:
    """A directory whose ``cksum`` is a script of ``body``'s: the system's own is ``$cksum``
    to it. The directory stands first on the PATH."""
    where.mkdir(parents=True, exist_ok=True)
    said = where / "cksum"
    said.write_text(
        "#!/bin/sh\n" + body.replace("$cksum", shutil.which("cksum") or "cksum"),
        encoding="utf-8",
    )
    said.chmod(0o755)
    return where


def test_the_listing_names_a_file_by_its_name_however_cksum_writes_the_name(
    tmp_path: Path,
) -> None:
    # Not every cksum writes a name as it is: uutils' writes one holding a backslash or a line
    # break behind a leading backslash, the backslash doubled. The name a line of the listing
    # carries is the one find gave the file, never the one cksum wrote.
    tree = _tree(
        tmp_path / "work",
        **{"a\\b.txt": "one\n", "back\\slash": "two\n", "plain.txt": "three\n"},
    )
    written = _cksum_of(
        tmp_path / "bin",
        r"""
        for name; do
            sum=$($cksum < "$name")
            case $name in
            *\\*) printf '\\%s %s\n' "$sum" "$(printf '%s' "$name" | sed 's/\\/\\\\/g')" ;;
            *) printf '%s %s\n' "$sum" "$name" ;;
            esac
        done
        """,
    )

    code, out = _sh(_listing_of(tree), (), tree, first=written)

    assert code == 0, out
    assert sorted(read_listing(out)) == ["a\\b.txt", "back\\slash", "plain.txt"]


def test_the_listing_fails_where_cksum_leaves_a_file_out(tmp_path: Path) -> None:
    # A line for every file find named, and no more: one missing would pass the next file's
    # checksum to it, and half a listing would read as a tree of fewer files.
    tree = _tree(tmp_path / "work", a="one\n", b="two\n", c="three\n")
    written = _cksum_of(tmp_path / "bin", "$cksum \"$@\" | sed '$d'" + "\n")

    code, out = _sh(_listing_of(tree), (), tree, first=written)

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


# --- the tree put back as it was ---------------------------------------------------------------


def _left_by_setup(tmp_path: Path) -> tuple[Path, Path]:
    """A base tree, and a copy of it after a setup command wrote over one tracked file, took
    another away, regenerated a third, marked a fourth to run, and made a tree of its own with
    a link in it."""
    base = _tree(
        tmp_path / "base",
        **{
            "README": "read\n",
            "app.py": "def add(a, b):\n    return a + b\n",
            "lock.json": "{}",
            "old.txt": "old\n",
            "src/gen/a.go": "package gen\n",
            "src/build/g.go": "package build\n",
        },
    )
    os.symlink("README", base / "docs")
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    _tree(
        tree,
        **{
            "lock.json": '{"locked": true}',
            "old.txt": None,
            "src/gen/a.go": "package gen // made\n",
            "node_modules/pkg/index.js": "module\n",
            "src/build/out.o": "object\n",
            "vendor/x/.git/config": "[core]\n",
        },
    )
    (tree / "node_modules" / "bin").symlink_to("../pkg/index.js")
    (tree / "README").chmod(0o755)
    return base, tree


_EVERYTHING = (
    "README",
    "docs",
    "lock.json",
    "node_modules",
    "old.txt",
    "src/build/out.o",
    "src/gen/a.go",
    "vendor",
)


def test_what_the_base_held_is_put_back_under_the_paths_a_command_changed(
    tmp_path: Path,
) -> None:
    # After it the tree is the base tree, file by file, link by link and mode by mode.
    base, tree = _left_by_setup(tmp_path)

    as_before(base, tree, _EVERYTHING)

    assert describe(tree) == describe(base)
    assert (tree / "lock.json").read_text(encoding="utf-8") == "{}"
    assert (tree / "old.txt").read_text(encoding="utf-8") == "old\n"
    assert not (tree / "node_modules").exists()
    assert not (tree / "vendor").exists()
    assert (tree / "docs").is_symlink() and os.readlink(tree / "docs") == "README"


def test_what_the_base_never_had_is_gone_and_what_was_not_named_stays(tmp_path: Path) -> None:
    base, tree = _left_by_setup(tmp_path)

    as_before(base, tree, ("node_modules", "src/build/out.o", "vendor"))

    assert not (tree / "node_modules").exists()
    assert not (tree / "src" / "build" / "out.o").exists()
    assert (tree / "src" / "build" / "g.go").read_text(encoding="utf-8") == "package build\n"
    # Not named: left as the command had it.
    assert (tree / "lock.json").read_text(encoding="utf-8") == '{"locked": true}'
    assert not (tree / "old.txt").exists()
    assert bool((tree / "README").stat().st_mode & stat.S_IXUSR)


def test_nothing_named_moves_nothing(tmp_path: Path) -> None:
    _, tree = _left_by_setup(tmp_path)
    before = describe(tree)

    as_before(tree, tree, ())

    assert describe(tree) == before


def test_a_named_path_that_is_not_there_and_the_base_never_had_is_passed_over(
    tmp_path: Path,
) -> None:
    base, tree = _left_by_setup(tmp_path)
    before = describe(tree)

    as_before(base, tree, ("gone/deeper/still", "app.py/not_a_directory", "src/nothing"))

    assert describe(tree) == before


def test_a_link_the_base_held_is_put_back_as_the_link_and_a_link_it_never_had_is_gone(
    tmp_path: Path,
) -> None:
    base = _tree(tmp_path / "base", **{"README": "read\n"})
    os.symlink("README", base / "docs")
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    (tree / "docs").unlink()
    (tree / "docs").mkdir()
    (tree / "docs" / "README").write_text("no longer a link\n", encoding="utf-8")
    (tree / "tool").symlink_to("/usr/bin/env")

    as_before(base, tree, ("docs", "tool"))

    assert os.readlink(tree / "docs") == "README"
    assert not (tree / "tool").exists() and not (tree / "tool").is_symlink()


def test_what_the_base_held_is_put_back_where_the_agent_took_its_directory_away(
    tmp_path: Path,
) -> None:
    # The command changed a file under a directory, and the agent then took the whole
    # directory away: what the base holds there is put back, the directory made again.
    base = _tree(tmp_path / "base", **{"src/gen/a.go": "package gen\n", "README": "read\n"})
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    (tree / "src" / "gen" / "a.go").write_text("package gen // made\n", encoding="utf-8")
    shutil.rmtree(tree / "src")

    as_before(base, tree, ("src/gen/a.go",))

    assert (tree / "src" / "gen" / "a.go").read_text(encoding="utf-8") == "package gen\n"
    assert describe(tree) == describe(base)


def test_a_directory_put_back_keeps_the_links_the_base_held_in_it(tmp_path: Path) -> None:
    base = _tree(tmp_path / "base", **{"vendor/x/keep.txt": "kept\n"})
    os.symlink("keep.txt", base / "vendor" / "x" / "link")
    tree = tmp_path / "tree"
    shutil.copytree(base, tree, symlinks=True)
    (tree / "vendor" / "x" / "link").unlink()
    (tree / "vendor" / "x" / "made.txt").write_text("made\n", encoding="utf-8")

    as_before(base, tree, ("vendor/x",))

    assert os.readlink(tree / "vendor" / "x" / "link") == "keep.txt"
    assert describe(tree) == describe(base)


def test_a_special_file_the_command_made_is_taken_away(tmp_path: Path) -> None:
    # A fifo and a socket are neither a file nor a directory to the tree, and the patch refuses
    # them: what the command made is taken away all the same.
    base = _tree(tmp_path / "base", **{"spool/keep.txt": "kept\n"})
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    os.mkfifo(tree / "spool" / "made.pipe")
    os.mkfifo(tree / "spool" / "made.sock")

    as_before(base, tree, ("spool/made.pipe", "spool/made.sock"))

    assert not os.path.lexists(tree / "spool" / "made.pipe")
    assert not os.path.lexists(tree / "spool" / "made.sock")
    assert describe(tree) == describe(base)


def test_a_directory_the_command_made_is_taken_away_whole_however_deep(tmp_path: Path) -> None:
    base = _tree(tmp_path / "base", **{"README": "read\n"})
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    _tree(tree, **{"made/deeper/deepest/a.js": "module\n", "made/deeper/b.js": "module\n"})

    as_before(base, tree, ("made",))

    assert sorted(one.relative_to(tree).as_posix() for one in tree.rglob("*")) == ["README"]


def test_the_mode_the_base_held_is_what_is_put_back_not_the_command_s(tmp_path: Path) -> None:
    base = _tree(tmp_path / "base", **{"run.sh": "one\n", "plain.sh": "one\n"})
    (base / "run.sh").chmod(0o755)
    tree = tmp_path / "tree"
    shutil.copytree(base, tree)
    (tree / "run.sh").chmod(0o644)
    (tree / "plain.sh").chmod(0o755)

    as_before(base, tree, ("run.sh", "plain.sh"))

    assert (tree / "run.sh").stat().st_mode & stat.S_IXUSR
    assert not (tree / "plain.sh").stat().st_mode & stat.S_IXUSR


def test_a_link_whose_target_holds_a_tab_or_a_line_break_is_listed_with_that_target(
    tmp_path: Path,
) -> None:
    # Pinned from the property below it: a target is written as its bytes in hex, so that
    # neither breaks the line it is written on.
    tree = _tree(tmp_path / "work", **{"a b.txt": "one\n"})
    os.symlink("a\tb.txt", tree / "tabbed")
    os.symlink("a\nb.txt", tree / "broken")

    listed = read_listing(_listed(tree))

    assert listed["tabbed"] == "la\tb.txt"
    assert listed["broken"] == "la\nb.txt"
    assert _same_kind(listed) == _same_kind(describe(tree))
