"""The patch a trial grades where a setup command ran first. The tree the agent left is put
back as the base holds it under the paths the command changed, and then the patch is made as it
always was: what it would have been had the command never run, the agent's edits alone, each
applying to the tree at the base commit. Where nothing is put back, the patch is made as it
always was too — and refused as it was, a link or a nested `.git` under what the command made
being in the tree."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from assay.eval.patch import Extracted, Rejected, extract_patch
from assay.eval.sandbox.base import ExecResult, SandboxError, SandboxLimits, SandboxSpec
from assay.eval.sandbox.changes import as_before, describe
from assay.testing.fake_sandbox import FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend

_LEFT_OUT = ("lock.json", "node_modules", "old.txt", "src/gen", "vendor/x")


def _base(root: Path) -> Path:
    """The tree at the base commit."""
    for name, text in {
        "README.md": "read me\n",
        "app.py": "def add(a, b):\n    return a - b\n",
        "lock.json": '{"locked": false}',
        "old.txt": "to be taken away\n",
        "src/main.go": "package main\n",
        "src/build/g.go": "package build\n",
        "src/gen/a.go": "package gen\n",
        "vendor/x/keep.txt": "kept\n",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _ran_setup(final: Path, *, nested_git: bool = True) -> None:
    """What a setup command does to a copy of the base tree."""
    (final / "node_modules" / "pkg").mkdir(parents=True)
    (final / "node_modules" / "pkg" / "index.js").write_text("module\n", encoding="utf-8")
    (final / "node_modules" / ".bin").mkdir()
    os.symlink("../pkg/index.js", final / "node_modules" / ".bin" / "tool")
    (final / "lock.json").write_text('{"locked": true}', encoding="utf-8")
    (final / "src" / "gen" / "a.go").write_text("package gen // made\n", encoding="utf-8")
    (final / "old.txt").unlink()
    if nested_git:
        (final / "vendor" / "x" / ".git").mkdir()
        (final / "vendor" / "x" / ".git" / "config").write_text("[core]\n", encoding="utf-8")


def _agent_worked(final: Path) -> None:
    (final / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (final / "src" / "new.py").write_text("new = True\n", encoding="utf-8")
    (final / "src" / "build" / "g.go").write_text("package build // fixed\n", encoding="utf-8")


def _tree(tmp_path: Path, name: str, *, setup: bool, agent: bool, nested_git: bool = True) -> Path:
    tree = _base(tmp_path / name)
    if setup:
        _ran_setup(tree, nested_git=nested_git)
    if agent:
        _agent_worked(tree)
    return tree


def _patch_of(base: Path, final: Path, *moved: str, max_kb: int = 1024) -> Extracted | Rejected:
    """The patch a trial grades: the tree put back as the base holds it under ``moved``, and the
    patch of the base against it as it is always made."""
    as_before(base, final, moved)
    return extract_patch(base, final, max_kb=max_kb)


def _applied(base: Path, patch: str, dest: Path) -> Path:
    """The base tree with ``patch`` applied, as the grader applies it."""
    shutil.copytree(base, dest)
    subprocess.run(
        ["git", "init", "--quiet", "--template=", str(dest)], check=True, capture_output=True
    )
    if patch:
        subprocess.run(
            ["git", "-C", str(dest), "apply", "-"],
            input=patch.encode("utf-8"),
            check=True,
            capture_output=True,
        )
    return dest


def _files_in(patch: str) -> list[str]:
    return sorted(
        line[len("diff --git a/") :].split(" b/", 1)[0]
        for line in patch.splitlines()
        if line.startswith("diff --git a/")
    )


def test_what_the_setup_command_did_is_not_in_the_patch_and_the_agent_s_work_is(
    tmp_path: Path,
) -> None:
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=True, agent=True)

    kept = _patch_of(base, final, *_LEFT_OUT)

    assert isinstance(kept, Extracted)
    assert kept.files == ("app.py", "src/build/g.go", "src/new.py")
    assert _files_in(kept.patch) == ["app.py", "src/build/g.go", "src/new.py"]
    # It applies to the tree at the base commit, and gives the agent's work and nothing of the
    # command's.
    graded = _applied(base, kept.patch, tmp_path / "graded")
    assert (graded / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert (graded / "src" / "new.py").is_file()
    assert (graded / "lock.json").read_text(encoding="utf-8") == '{"locked": false}'
    assert (graded / "old.txt").is_file()
    assert not (graded / "node_modules").exists()
    assert not (graded / "src" / "gen" / "a.go").read_text(encoding="utf-8").endswith("made\n")


def test_where_nothing_is_left_out_the_tree_is_refused_as_it_was(tmp_path: Path) -> None:
    # The control: with the command's link in the tree, the patch is refused, whatever the
    # agent did.
    base = _base(tmp_path / "base")
    tree = _tree(tmp_path, "one", setup=True, agent=True, nested_git=False)

    assert extract_patch(base, tree) == Rejected(
        "symlink", "symlink not allowed: node_modules/.bin/tool"
    )
    nested = _tree(tmp_path, "two", setup=True, agent=True, nested_git=True)
    (nested / "node_modules" / ".bin" / "tool").unlink()
    assert extract_patch(base, nested) == Rejected("submodule", "nested .git entry under vendor/x")


def test_what_is_left_out_is_neither_read_for_size_nor_for_what_it_holds(tmp_path: Path) -> None:
    # A generated file past the patch's cap, and a binary one, are nothing to the patch once
    # they are put back.
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "dist").mkdir()
    (final / "dist" / "bundle.js").write_text("x" * 64 * 1024, encoding="utf-8")
    (final / "dist" / "blob.bin").write_bytes(bytes(range(256)) * 64)
    whole = extract_patch(base, final, max_kb=1)

    assert isinstance(whole, Rejected) and whole.code in {"binary_file", "patch_too_large"}
    assert _patch_of(base, final, "dist", max_kb=1) == Extracted(patch="", files=())


def test_a_tracked_file_the_command_took_away_is_not_deleted_by_the_patch(tmp_path: Path) -> None:
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "old.txt").unlink()

    alone = extract_patch(base, final)
    assert isinstance(alone, Extracted) and alone.files == ("old.txt",)
    assert _patch_of(base, final, "old.txt") == Extracted(patch="", files=())


def test_a_tracked_file_the_command_rewrote_is_the_base_one_in_the_patch(tmp_path: Path) -> None:
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "lock.json").write_text('{"locked": true}', encoding="utf-8")

    assert _patch_of(base, final, "lock.json") == Extracted(patch="", files=())


def test_a_mode_the_command_set_on_a_tracked_file_is_not_the_agent_s(tmp_path: Path) -> None:
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "README.md").chmod(0o755)

    alone = extract_patch(base, final)
    assert isinstance(alone, Extracted) and "new mode 100755" in alone.patch
    assert _patch_of(base, final, "README.md") == Extracted(patch="", files=())


def test_what_the_agent_did_beside_what_is_left_out_stays(tmp_path: Path) -> None:
    # The command regenerated a file of `src/gen`; the agent added another there.
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "src" / "gen" / "a.go").write_text("package gen // made\n", encoding="utf-8")
    (final / "src" / "gen" / "new.go").write_text("package gen // new\n", encoding="utf-8")

    kept = _patch_of(base, final, "src/gen/a.go")

    assert isinstance(kept, Extracted) and kept.files == ("src/gen/new.go",)


def test_a_left_out_path_holds_only_what_is_under_it_not_what_its_name_begins_like(
    tmp_path: Path,
) -> None:
    # `src/build/out.o` is left out; `src/build/g.go`, and `src/buildx/other.o`, are not.
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "src" / "build" / "out.o").write_text("object\n", encoding="utf-8")
    (final / "src" / "buildx").mkdir()
    (final / "src" / "buildx" / "other.o").write_text("object\n", encoding="utf-8")
    (final / "src" / "build" / "g.go").write_text("package build // fixed\n", encoding="utf-8")

    kept = _patch_of(base, final, "src/build/out.o")

    assert isinstance(kept, Extracted) and kept.files == ("src/build/g.go", "src/buildx/other.o")
    left_whole = _patch_of(base, final, "src/build")
    assert isinstance(left_whole, Extracted) and left_whole.files == ("src/buildx/other.o",)


def test_a_left_out_path_is_taken_as_it_is_written_however_it_spells_glob_characters(
    tmp_path: Path,
) -> None:
    # The command made `dep[s]/a*b.js`. The agent added `deps/aib.js`, which those glob
    # characters would have named: it is not left out.
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "dep[s]").mkdir()
    (final / "dep[s]" / "a*b.js").write_text("module\n", encoding="utf-8")
    (final / "deps").mkdir()
    (final / "deps" / "aib.js").write_text("new = 1\n", encoding="utf-8")

    kept = _patch_of(base, final, "dep[s]")

    assert isinstance(kept, Extracted) and kept.files == ("deps/aib.js",)


def test_naming_what_is_not_there_makes_the_patch_it_would_have_been(tmp_path: Path) -> None:
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=False, agent=True)

    for nothing in ((), ("gone", "src/nowhere", "app.py/gone")):
        assert _patch_of(base, final, *nothing) == extract_patch(base, final)


def test_a_left_out_path_with_a_name_git_quotes_is_left_out(tmp_path: Path) -> None:
    # A name with a space and with characters outside ASCII, as a tool for one language may
    # make.
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    odd = "déps cache"
    (final / odd).mkdir()
    (final / odd / "a.js").write_text("module\n", encoding="utf-8")

    kept = _patch_of(base, final, odd)

    assert kept == Extracted(patch="", files=())
    assert isinstance(extract_patch(base, final), Extracted)


def test_the_agent_s_mode_on_a_file_beside_what_is_left_out_is_kept(tmp_path: Path) -> None:
    base = _base(tmp_path / "base")
    final = _base(tmp_path / "final")
    (final / "node_modules").mkdir()
    (final / "node_modules" / "i.js").write_text("module\n", encoding="utf-8")
    (final / "app.py").chmod(0o755)

    kept = _patch_of(base, final, "node_modules")

    assert isinstance(kept, Extracted) and "new mode 100755" in kept.patch
    graded = _applied(base, kept.patch, tmp_path / "graded")
    assert bool((graded / "app.py").stat().st_mode & stat.S_IXUSR)
    assert not (graded / "node_modules").exists()


def test_a_link_the_agent_made_is_still_refused_where_only_the_command_s_is_left_out(
    tmp_path: Path,
) -> None:
    # Leaving the command's output out opens nothing for the agent: its own link is refused as
    # it always was.
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=True, agent=True)
    os.symlink("/etc/passwd", final / "src" / "link")

    assert _patch_of(base, final, *_LEFT_OUT) == Rejected(
        "symlink", "symlink not allowed: src/link"
    )


# --- what is put back stays under the tree ----------------------------------------------------


def test_a_link_the_agent_left_above_a_left_out_path_is_not_followed(tmp_path: Path) -> None:
    # The command changed what is under `src/gen`; the agent then replaced `src` by a link to a
    # directory of another tree. The paths left out are read off the sandbox, and the tree is
    # not read for links until the patch is made of it: what is taken away and put back is to
    # reach no directory but the tree's own.
    other = _tree(tmp_path, "other", setup=False, agent=False)
    (other / "src" / "gen" / "a.go").write_text("package other\n", encoding="utf-8")
    held = describe(other)
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=False, agent=True)
    shutil.rmtree(final / "src")
    os.symlink(other / "src", final / "src")

    for moved in (("src/gen/a.go",), ("src/gen",)):
        with pytest.raises(SandboxError, match="cannot put the base back under src/gen"):
            as_before(base, final, moved)

    assert describe(other) == held
    assert (other / "src" / "gen" / "a.go").read_text(encoding="utf-8") == "package other\n"
    assert (final / "src").is_symlink()


@pytest.mark.parametrize(
    "named",
    ["", ".", "..", "../base", "src/../app.py", "src//gen", "src/./gen", "src/gen/"],
)
def test_a_left_out_path_that_is_not_one_under_the_tree_is_refused_and_the_trees_stand(
    tmp_path: Path, named: str
) -> None:
    # Nothing is taken away before the path is read as one under the tree: a path that is the
    # tree, above it, absolute or spelled otherwise would take away what the agent did, or
    # what is not the trial's.
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=True, agent=True)

    for one in (named, str(final / "src")):
        with pytest.raises(SandboxError, match="cannot put the base back under"):
            as_before(base, final, (one,))

    assert (base / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"
    assert (final / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert (final / "node_modules" / "pkg" / "index.js").is_file()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and takes away what others cannot")
def test_a_left_out_directory_that_cannot_be_taken_away_is_the_sandbox_s_own_refusal(
    tmp_path: Path,
) -> None:
    # The command made a directory and left it unreadable. Taking it away is the file system's
    # error, and is said as the sandbox's own, with the path named.
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=False, agent=True)
    (final / "deps" / "pkg").mkdir(parents=True)
    (final / "deps" / "pkg" / "index.js").write_text("module\n", encoding="utf-8")
    (final / "deps").chmod(0)

    with pytest.raises(SandboxError, match="cannot put the base back under deps"):
        as_before(base, final, ("deps",))

    assert describe(final)["deps"] == "u"


def test_a_directory_of_a_left_out_path_that_the_agent_made_a_file_is_passed_over(
    tmp_path: Path,
) -> None:
    # The command's file would be put back under a directory the agent no longer has: the
    # agent's file is not taken away for it, and the base's path is put back nowhere.
    base = _base(tmp_path / "base")
    final = _tree(tmp_path, "final", setup=False, agent=True)
    shutil.rmtree(final / "src" / "gen")
    (final / "src" / "gen").write_text("the agent's file\n", encoding="utf-8")

    as_before(base, final, ("src/gen/a.go",))

    assert (final / "src" / "gen").read_text(encoding="utf-8") == "the agent's file\n"
    assert not (final / "src" / "gen" / "a.go").exists()


# --- from the sandbox to the patch, on the fake backend ----------------------------------------


_DONE = ExecResult(
    exit_code=0, timed_out=False, stdout="", stderr="", truncated=False, wall_seconds=0.0
)
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)


def _spec(work: Path) -> SandboxSpec:
    return SandboxSpec(
        name="one",
        image="sha256:" + "a" * 64,
        work_tree=work,
        input_files={"prompt.txt": b"solve it"},
        bundle=None,
        env={},
        limits=_LIMITS,
    )


def test_from_the_sandbox_to_the_patch_the_agent_s_work_alone_is_graded(tmp_path: Path) -> None:
    # The whole of it, on the fake backend: the command's changes are read off the tree, the
    # tree is copied out without them, the base is put back under them, and the patch is made.
    base = _base(tmp_path / "base")
    work = tmp_path / "work"
    shutil.copytree(base, work)
    backend = FakeSetupBackend(
        script=[
            FakeExecStep(result=_DONE, mutate=lambda tree: _ran_setup(tree, nested_git=False)),
            FakeExecStep(result=_DONE, mutate=_agent_worked),
        ]
    )
    handle = backend.create(_spec(work))
    waited = timedelta(minutes=5)

    _, left_out = backend.setup(
        handle, ["make", "generate"], timeout=waited, max_output_bytes=1 << 16
    )
    backend.exec(handle, ["agent"], stdin="solve", timeout=waited, max_output_bytes=1 << 16)
    out = tmp_path / "out"
    backend.copy_out(handle, out, exclude=left_out)

    assert left_out == ("lock.json", "node_modules", "old.txt", "src/gen/a.go")
    as_before(base, out, left_out)
    kept = extract_patch(base, out)
    assert isinstance(kept, Extracted) and kept.files == ("app.py", "src/build/g.go", "src/new.py")
    graded = _applied(base, kept.patch, tmp_path / "graded")
    assert (graded / "lock.json").read_text(encoding="utf-8") == '{"locked": false}'
    assert (graded / "old.txt").is_file()
    assert not (graded / "node_modules").exists()
