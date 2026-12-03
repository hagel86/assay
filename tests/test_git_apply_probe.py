"""A pull's diff, split and applied to a real clone, must rebuild the merge commit's tree.

Each scenario builds a real base and head commit, reads the head diff the way GitHub's files
listing reports it (hunks only, no final newline, no patch for a pure rename, an empty file or
a mode-only change), splits it, applies both patches to a fresh clone at the base with
``assay.git``, and compares the result to the head tree. Adapted from Gauntlet's
``apply_probe.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
from conftest import GitRepo

from assay import git
from assay.collect.binary_gold import Refused, fetch_gold_binaries, materialize
from assay.collect.diffsplit import Rejected, Split, split_diff
from assay.sources.base import PatchFile

LINES = b"".join(b"line %d\n" % i for i in range(1, 12))
Write = tuple[str, bytes, int | None]
STATUS = {"A": "added", "D": "removed", "M": "modified", "R": "renamed"}


@dataclass(frozen=True)
class Scenario:
    base: tuple[Write, ...]
    head: tuple[tuple[Any, ...], ...]
    expected: str  # "matches", "rejected <code>" or "mismatch <path>"


def write(root: Path, rel: str, data: bytes, mode: int | None = None) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mode is not None:
        path.chmod(mode)


def commit_all(repo: GitRepo, message: str) -> str:
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", message)
    return repo.git("rev-parse", "HEAD").strip()


def github_files(repo: GitRepo, base: str) -> list[PatchFile]:
    """The files of ``base..HEAD`` as GitHub's pull files listing would report them."""
    raw = repo.git(
        "-c", "core.quotepath=false", "diff", "--raw", "-z", "-M", "--no-abbrev", base, "HEAD"
    )
    words = raw.split("\0")
    files: list[PatchFile] = []
    index = 0
    while index < len(words) and words[index]:
        old_mode, new_mode, *_, code = words[index].lstrip(":").split()
        old = new = words[index + 1]
        index += 2
        if code[0] == "R":
            new = words[index]
            index += 1
        text = repo.git("-c", "core.quotepath=false", "diff", "-M", base, "HEAD", "--", old, new)
        at = text.find("\n@@")
        patch = text[at + 1 :].removesuffix("\n") if at >= 0 else None
        status: Literal["added", "modified", "removed", "renamed", "changed"]
        mode_only = code == "M" and patch is None and old_mode != new_mode
        status = "changed" if mode_only else STATUS[code[0]]  # type: ignore[assignment]
        files.append(
            PatchFile(
                new,
                status,
                "",
                "0" * 40,
                patch is None,
                patch,
                old if status == "renamed" else None,
            )
        )
    return files


def outcome(repo: GitRepo, scenario: Scenario, tmp_path: Path) -> str:
    for rel, data, mode in scenario.base:
        write(repo.path, rel, data, mode)
    base = commit_all(repo, "base")
    for op in scenario.head:
        kind = op[0]
        if kind == "w":
            write(repo.path, op[1], op[2], op[3] if len(op) > 3 else None)
        elif kind == "rm":
            repo.git("rm", "-q", op[1])
        elif kind == "mv":
            (repo.path / op[2]).parent.mkdir(parents=True, exist_ok=True)
            repo.git("mv", op[1], op[2])
        elif kind == "chmod":
            (repo.path / op[1]).chmod(op[2])
    head = commit_all(repo, "head")

    try:
        files = github_files(repo, base)
    except ValueError as error:  # a PatchFile the host reports but the type cannot hold
        return f"unbuildable: {error}"
    result = split_diff(files)
    if isinstance(result, Rejected):
        return f"rejected {result.code}"
    assert isinstance(result, Split)
    clone = tmp_path / "clone"
    git.clone(str(repo.path), clone)
    git.checkout(clone, base)
    fetched = fetch_gold_binaries(clone, head, result.gold_binaries)
    if isinstance(fetched, Refused):
        return f"rejected {fetched.code}"
    for patch in (result.gold_patch, result.test_patch):
        if not patch:
            continue  # a gold side of binaries only carries no text to apply
        assert git.apply_check(clone, patch) == (True, ""), patch
        git.apply(clone, patch)
    materialize(clone, fetched)
    mismatch = git.tree_mismatch(clone, head)
    if not mismatch:
        return "matches"
    paths = [line.split("\t")[-1] for line in mismatch.splitlines()]
    return f"mismatch {' '.join(paths)}"


def edit(text: bytes, old: bytes, new: bytes) -> bytes:
    assert old in text
    return text.replace(old, new)


SCENARIOS = {
    "every status, no final newline, CRLF, spaces and non-ASCII names": Scenario(
        base=(
            ("src/mod.py", LINES, None),
            ("src/del.py", LINES, None),
            ("src/old.py", LINES, None),
            ("src/noeol.py", b"a\nb\nc", None),
            ("src/crlf.py", b"a\r\nb\r\nc\r\n", None),
            ("src/my file.py", LINES, None),
            ("src/caf\u00e9.py", LINES, None),
            ("tests/test_a.py", LINES, None),
            ("tests/test sp.py", LINES, None),
        ),
        head=(
            ("w", "src/mod.py", edit(LINES, b"line 5", b"LINE 5")),
            ("w", "src/new.py", b"x = 1\n"),
            ("rm", "src/del.py"),
            ("mv", "src/old.py", "src/renamed.py"),
            ("w", "src/renamed.py", edit(LINES, b"line 2\n", b"line two\n")),
            ("w", "src/noeol.py", b"a\nB\nc"),
            ("w", "src/crlf.py", b"a\r\nB\r\nc\r\n"),
            ("w", "src/my file.py", edit(LINES, b"line 3", b"LINE 3")),
            ("w", "src/caf\u00e9.py", edit(LINES, b"line 4", b"LINE 4")),
            ("w", "tests/test_a.py", LINES + b"extra\n"),
            ("w", "tests/test_new.py", b"def test(): pass\n"),
            ("w", "tests/test sp.py", edit(LINES, b"line 1\n", b"")),
        ),
        expected="matches",
    ),
    "a file gains a final newline": Scenario(
        base=(("src/a.py", b"a", None), ("tests/test_a.py", LINES, None)),
        head=(("w", "src/a.py", b"a\n"), ("w", "tests/test_a.py", LINES + b"z")),
        expected="matches",
    ),
    "a pure rename carries no patch": Scenario(
        base=(
            ("src/old.py", LINES, None),
            ("src/m.py", LINES, None),
            ("tests/test_a.py", LINES, None),
        ),
        head=(
            ("mv", "src/old.py", "src/new.py"),
            ("w", "src/m.py", LINES + b"q\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        # E5: the split hands the rename to the head fetch, which refuses it as
        # no_patch_text — C11's own code for a rename no patch could carry, now reached
        # through the fetch because the host marks the file binary.
        expected="rejected no_patch_text",
    ),
    "an empty file added carries no patch": Scenario(
        base=(("src/m.py", LINES, None), ("tests/test_a.py", LINES, None)),
        head=(
            ("w", "src/__init__.py", b""),
            ("w", "src/m.py", LINES + b"q\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="rejected no_patch_text",
    ),
    "a rename from src into tests": Scenario(
        base=(("src/helper.py", LINES, None), ("src/m.py", LINES, None)),
        head=(
            ("mv", "src/helper.py", "tests/helper.py"),
            ("w", "tests/helper.py", LINES + b"t\n"),
            ("w", "src/m.py", LINES + b"q\n"),
        ),
        expected="matches",
    ),
    "a rename from tests into src": Scenario(
        base=(("tests/fixture.py", LINES, None), ("tests/test_a.py", LINES, None)),
        head=(
            ("mv", "tests/fixture.py", "src/fixture.py"),
            ("w", "src/fixture.py", LINES + b"g\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="matches",
    ),
    "an executable script is added: its mode is lost": Scenario(
        base=(("src/m.py", LINES, None), ("tests/test_a.py", LINES, None)),
        head=(
            ("w", "tests/run.sh", b"#!/bin/sh\necho hi\n", 0o755),
            ("w", "src/m.py", LINES + b"q\n"),
        ),
        expected="mismatch tests/run.sh",
    ),
    "an executable script is deleted": Scenario(
        base=(("src/tool.sh", b"#!/bin/sh\necho hi\n", 0o755), ("tests/test_a.py", LINES, None)),
        head=(("rm", "src/tool.sh"), ("w", "tests/test_a.py", LINES + b"q\n")),
        expected="matches",
    ),
    "an executable script is edited and keeps its mode": Scenario(
        base=(("src/tool.sh", b"#!/bin/sh\necho hi\n", 0o755), ("tests/test_a.py", LINES, None)),
        head=(
            ("w", "src/tool.sh", b"#!/bin/sh\necho bye\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="matches",
    ),
    "a mode-only change beside other edits": Scenario(
        base=(
            ("src/tool.sh", b"#!/bin/sh\n", None),
            ("src/m.py", LINES, None),
            ("tests/test_a.py", LINES, None),
        ),
        head=(
            ("chmod", "src/tool.sh", 0o755),
            ("w", "src/m.py", LINES + b"q\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="rejected mode_change",
    ),
    "a mode change together with a content edit: the mode is lost": Scenario(
        base=(("src/tool.sh", b"#!/bin/sh\necho a\n", None), ("tests/test_a.py", LINES, None)),
        head=(
            ("w", "src/tool.sh", b"#!/bin/sh\necho b\n", 0o755),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="mismatch src/tool.sh",
    ),
    "a double quote in a name": Scenario(
        base=(('src/a"b.py', LINES, None), ("tests/test_a.py", LINES, None)),
        head=(("w", 'src/a"b.py', LINES + b"q\n"), ("w", "tests/test_a.py", LINES + b"q\n")),
        expected="matches",
    ),
    "a tab and a backslash in names": Scenario(
        base=(
            ("src/a\tb.py", LINES, None),
            ("src/c\\d.py", LINES, None),
            ("tests/test_a.py", LINES, None),
        ),
        head=(
            ("w", "src/a\tb.py", LINES + b"q\n"),
            ("w", "src/c\\d.py", LINES + b"q\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="matches",
    ),
    "spaces in added, deleted and renamed names": Scenario(
        base=(
            ("src/old file.py", LINES, None),
            ("src/old name.py", LINES, None),
            ("tests/test_a.py", LINES, None),
        ),
        head=(
            ("w", "src/new file.py", b"x\n"),
            ("rm", "src/old file.py"),
            ("mv", "src/old name.py", "src/new name.py"),
            ("w", "src/new name.py", LINES + b"q\n"),
            ("w", "tests/test new.py", b"y\n"),
            ("w", "tests/test_a.py", LINES + b"q\n"),
        ),
        expected="matches",
    ),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_the_split_patches_rebuild_the_merge_commits_tree_or_the_pull_is_rejected(
    git_repo: GitRepo, tmp_path: Path, name: str
) -> None:
    scenario = SCENARIOS[name]

    assert outcome(git_repo, scenario, tmp_path) == scenario.expected
