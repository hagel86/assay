"""The gold side's binary fetch (E5): entries read at the head commit, caps, refusals."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import cast

import pytest
from conftest import GitRepo

from assay.collect.binary_gold import (
    DEFAULT_BLOB_CAP,
    DEFAULT_TOTAL_CAP,
    Fetched,
    Refused,
    fetch_gold_binaries,
    materialize,
)
from assay.sources.base import PatchFile

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
ICON = b"\x00\x01\x02\x03icon"


def write_binaries(repo: GitRepo, files: dict[str, bytes | None]) -> str:
    """Commit ``files`` (None deletes) into ``repo`` and return the new head commit."""
    for name, data in files.items():
        target = repo.path / name
        if data is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "binaries")
    return repo.git("rev-parse", "HEAD").strip()


def gold(path: str, status: str = "added") -> PatchFile:
    """A gold-side binary the host reports without patch text."""
    return PatchFile(
        path,
        cast(object, status),  # type: ignore[arg-type]
        "0" * 40,
        "1" * 40,
        True,
        None,
    )


def entries_of(result: tuple[Fetched, ...] | Refused) -> tuple[Fetched, ...]:
    assert not isinstance(result, Refused), result
    return result


def refusal_of(result: tuple[Fetched, ...] | Refused) -> str:
    assert isinstance(result, Refused), result
    return result.code


# --- entries ------------------------------------------------------------------------------------


def test_an_added_binary_is_fetched_whole_from_the_head_commit(git_repo: GitRepo) -> None:
    head = write_binaries(git_repo, {"assets/logo.png": PNG})

    entries = entries_of(fetch_gold_binaries(git_repo.path, head, [gold("assets/logo.png")]))

    assert [(entry.path, entry.mode, entry.status) for entry in entries] == [
        ("assets/logo.png", "100644", "added")
    ]
    assert entries[0].data == PNG


def test_a_modified_binary_is_fetched_at_the_head_commit_not_the_base(git_repo: GitRepo) -> None:
    write_binaries(git_repo, {"assets/logo.png": ICON})
    head = write_binaries(git_repo, {"assets/logo.png": PNG})

    entries = entries_of(
        fetch_gold_binaries(git_repo.path, head, [gold("assets/logo.png", "modified")])
    )

    assert entries[0].data == PNG  # the bytes the change produced, not the bytes it replaced
    assert entries[0].status == "modified"


def test_a_removed_binary_is_a_deleted_entry_without_a_blob_or_a_git_call(
    tmp_path: Path,
) -> None:
    # No repository is passed at all: a deleted file has no head content, so the fetch
    # must not so much as look at the tree.
    entries = entries_of(
        fetch_gold_binaries(tmp_path, "0" * 40, [gold("assets/icon.bin", "removed")])
    )

    assert [(entry.path, entry.mode, entry.status, entry.data) for entry in entries] == [
        ("assets/icon.bin", "", "deleted", b"")
    ]


def test_an_executable_binary_is_fetched_with_its_mode(git_repo: GitRepo) -> None:
    head = write_binaries(git_repo, {"assets/tool.bin": PNG})
    (git_repo.path / "assets/tool.bin").chmod(0o755)
    git_repo.git("add", "-A")
    git_repo.git("commit", "-q", "--amend", "--no-edit")
    head = git_repo.git("rev-parse", "HEAD").strip()

    entries = entries_of(fetch_gold_binaries(git_repo.path, head, [gold("assets/tool.bin")]))

    assert entries[0].mode == "100755"


def test_the_first_refusal_answers_for_the_whole_pull_so_no_partial_list_comes_back(
    git_repo: GitRepo,
) -> None:
    head = write_binaries(git_repo, {"assets/logo.png": PNG, "assets/huge.bin": PNG})

    result = fetch_gold_binaries(
        git_repo.path,
        head,
        [gold("assets/logo.png"), gold("assets/huge.bin", "modified")],
        total_cap=len(PNG) + len(PNG) - 1,  # both together are one byte over the record's cap
    )

    assert refusal_of(result) == "gold_too_large"


def test_a_symlink_is_refused_as_binary_gold_patch_not_fetched(git_repo: GitRepo) -> None:
    head = write_binaries(git_repo, {"assets/logo.png": PNG})
    (git_repo.path / "assets/link.png").symlink_to("logo.png")
    git_repo.git("add", "-A")
    git_repo.git("commit", "-q", "-m", "link")
    head = git_repo.git("rev-parse", "HEAD").strip()

    result = fetch_gold_binaries(git_repo.path, head, [gold("assets/link.png")])

    assert refusal_of(result) == "binary_gold_patch"


def test_a_submodule_is_refused_as_binary_gold_patch_not_fetched(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    child = tmp_path / "child"
    child.mkdir()
    (child / "c.txt").write_text("c\n")
    git_repo.commit({"src/a.py": "one\n"}, "base")
    for args in (
        ["git", "init", "-q", "-b", "main", str(child)],
        ["git", "-C", str(child), "add", "-A"],
        ["git", "-C", str(child), "commit", "-q", "-m", "c"],
        [
            "git",
            "-C",
            str(git_repo.path),
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(child),
            "vendor/child",
        ],
    ):
        subprocess.run(args, check=True, capture_output=True)
    git_repo.git("commit", "-q", "-m", "submodule")
    head = git_repo.git("rev-parse", "HEAD").strip()

    result = fetch_gold_binaries(git_repo.path, head, [gold("vendor/child")])

    assert refusal_of(result) == "binary_gold_patch"


def test_an_added_binary_the_head_tree_does_not_have_is_a_git_error(git_repo: GitRepo) -> None:
    head = write_binaries(git_repo, {"assets/logo.png": PNG})

    result = fetch_gold_binaries(git_repo.path, head, [gold("assets/gone.png")])

    assert refusal_of(result) == "git_error"


def test_a_renamed_binary_is_refused_as_no_patch_text_without_a_git_call(tmp_path: Path) -> None:
    renamed = PatchFile(
        "assets/logo.png", "renamed", "0" * 40, "1" * 40, True, None, "assets/old.png"
    )

    result = fetch_gold_binaries(tmp_path, "0" * 40, [renamed])

    assert refusal_of(result) == "no_patch_text"


def test_an_empty_added_file_is_refused_as_no_patch_text(git_repo: GitRepo) -> None:
    head = write_binaries(git_repo, {"assets/empty.bin": b""})

    result = fetch_gold_binaries(git_repo.path, head, [gold("assets/empty.bin")])

    assert refusal_of(result) == "no_patch_text"


@pytest.mark.parametrize("path", ["../escape.png", "/etc/escape.png", "assets/../../escape.png"])
def test_a_diff_path_that_could_leave_the_tree_is_refused_without_a_git_call(path: str) -> None:
    result = fetch_gold_binaries(Path("/nonexistent-repo"), "0" * 40, [gold(path)])

    assert refusal_of(result) == "unsafe_binary_path"


# --- caps ---------------------------------------------------------------------------------------


def test_a_blob_of_exactly_the_cap_is_fetched_and_one_byte_more_is_refused(
    git_repo: GitRepo,
) -> None:
    at_cap = write_binaries(git_repo, {"assets/logo.png": b"\0" * DEFAULT_BLOB_CAP})
    over = write_binaries(git_repo, {"assets/big.png": b"\0" * (DEFAULT_BLOB_CAP + 1)})

    fetched = entries_of(fetch_gold_binaries(git_repo.path, at_cap, [gold("assets/logo.png")]))
    refused = fetch_gold_binaries(git_repo.path, over, [gold("assets/big.png")])

    assert len(fetched[0].data) == DEFAULT_BLOB_CAP
    assert refusal_of(refused) == "gold_too_large"


def test_the_record_cap_takes_every_entry_together_at_the_real_defaults(git_repo: GitRepo) -> None:
    names = [f"assets/piece{index}.bin" for index in range(4)]
    head = write_binaries(git_repo, {name: b"\0" * DEFAULT_BLOB_CAP for name in names})

    exact = fetch_gold_binaries(git_repo.path, head, [gold(name) for name in names])
    over = fetch_gold_binaries(
        git_repo.path,
        head,
        [gold(name) for name in names],
        total_cap=DEFAULT_TOTAL_CAP - 1,
    )

    assert not isinstance(exact, Refused)
    assert sum(len(entry.data) for entry in exact) == DEFAULT_TOTAL_CAP
    assert refusal_of(over) == "gold_too_large"


# --- rebuilding a tree --------------------------------------------------------------------------


def test_materialize_writes_an_added_binary_with_its_mode(tmp_path: Path) -> None:
    materialize(tmp_path, [Fetched("assets/logo.png", "100644", "added", PNG)])

    target = tmp_path / "assets/logo.png"
    assert target.exists()
    assert target.read_bytes() == PNG
    assert target.stat().st_mode & 0o222  # owner-writable, like git


def test_materialize_writes_an_executable_mode(tmp_path: Path) -> None:
    materialize(tmp_path, [Fetched("assets/tool.bin", "100755", "added", PNG)])

    target = tmp_path / "assets/tool.bin"
    assert target.exists()
    assert target.stat().st_mode & 0o111


def test_materialize_replaces_a_modified_binary_and_demotes_its_mode(tmp_path: Path) -> None:
    target = tmp_path / "assets/logo.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(ICON)
    target.chmod(0o755)

    materialize(tmp_path, [Fetched("assets/logo.png", "100644", "modified", PNG)])

    assert target.read_bytes() == PNG
    assert not target.stat().st_mode & 0o111  # the head tree's mode, not the base tree's


def test_materialize_removes_a_deleted_binary(tmp_path: Path) -> None:
    target = tmp_path / "assets/icon.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(ICON)

    materialize(tmp_path, [Fetched("assets/icon.bin", "", "deleted", b"")])

    assert not target.exists()


def test_materialize_refuses_a_path_that_could_leave_the_tree(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="escape"):
        materialize(tmp_path, [Fetched("../escape.png", "100644", "added", PNG)])
    assert not (tmp_path.parent / "escape.png").exists()
