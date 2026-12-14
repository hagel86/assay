"""Git operations against real temporary repositories (COLLECTOR 5.2)."""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import GitRepo

from assay import git
from assay.collect.diffsplit import Split, split_diff
from assay.git import GitError
from assay.sources.base import PatchFile

GOOD_PATCH = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-one\n+two\n"
STALE_PATCH = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-nope\n+two\n"


FULL_40 = "0123456789abcdef0123456789abcdef01234567"
FULL_64 = FULL_40 + "89abcdef0123456789abcdef"
SHORT_OR_ODD = [
    "beef",
    "0123456789abcdef",
    FULL_40[:39],
    FULL_40 + "0",
    FULL_64[:63],
    FULL_64 + "0",
]


def base_and_later(repo: GitRepo) -> tuple[str, str]:
    """A base commit with ``a.py`` and a later commit that adds ``later.py``."""
    base = repo.commit({"a.py": "one\n", "pkg/b.py": "bee\n"}, "base")
    later = repo.commit({"later.py": "late\n", "a.py": "three\n"}, "later")
    return base, later


def files_under(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def head(repo: GitRepo) -> str:
    return repo.git("rev-parse", "HEAD").strip()


def raised(call: Callable[[], object], kind: type[Exception]) -> Exception:
    """The exception ``call`` raises, so a missing raise is an assertion failure, not a crash."""
    try:
        call()
    except Exception as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


# checkout


def test_checkout_leaves_the_files_as_of_that_commit_and_a_later_file_absent(
    git_repo: GitRepo,
) -> None:
    base, later = base_and_later(git_repo)
    assert (git_repo.path / "later.py").exists()

    git.checkout(git_repo.path, base)

    assert head(git_repo) == base
    assert files_under(git_repo.path) == {"a.py": "one\n", "pkg/b.py": "bee\n"}
    assert not (git_repo.path / "later.py").exists()
    assert later != base


@pytest.mark.parametrize(
    "sha", ["", "abc", "main", "HEAD", "--orphan", "-b", "zzzz1234", *SHORT_OR_ODD]
)
def test_checkout_refuses_a_ref_that_is_not_a_commit_sha(git_repo: GitRepo, sha: str) -> None:
    base, _ = base_and_later(git_repo)

    error = raised(lambda: git.checkout(git_repo.path, sha), ValueError)

    assert repr(sha) in str(error)
    assert head(git_repo) != base


def test_checkout_of_a_sha_the_repository_lacks_is_a_git_error(git_repo: GitRepo) -> None:
    base, _ = base_and_later(git_repo)

    error = raised(lambda: git.checkout(git_repo.path, FULL_40), GitError)

    assert isinstance(error, GitError)
    assert error.returncode != 0
    assert error.stderr
    assert "checkout" in str(error)
    assert head(git_repo) != base


# apply_check and apply


def test_apply_check_is_true_for_a_patch_that_applies_and_leaves_the_tree_alone(
    git_repo: GitRepo,
) -> None:
    git_repo.commit({"a.py": "one\n"})

    assert git.apply_check(git_repo.path, GOOD_PATCH) == (True, "")

    assert files_under(git_repo.path) == {"a.py": "one\n"}


def test_apply_check_is_false_with_gits_message_for_a_patch_that_does_not_apply(
    git_repo: GitRepo,
) -> None:
    git_repo.commit({"a.py": "one\n"})

    ok, message = git.apply_check(git_repo.path, STALE_PATCH)

    assert ok is False
    assert "a.py" in message
    assert "does not apply" in message
    assert files_under(git_repo.path) == {"a.py": "one\n"}


def test_apply_check_that_fails_with_no_word_from_git_says_nothing(
    tmp_path: Path, fake_git: Callable[..., Path]
) -> None:
    # What is said of a patch git refuses is what git said. A git that refuses without a
    # word has nothing said for it: no message is made up.
    fake_git("exit 1")

    assert git.apply_check(tmp_path / "repo", GOOD_PATCH) == (False, "")


def test_apply_check_is_false_with_a_message_for_text_that_is_not_a_patch(
    git_repo: GitRepo,
) -> None:
    git_repo.commit({"a.py": "one\n"})

    ok, message = git.apply_check(git_repo.path, "not a patch\n")

    assert ok is False
    assert message


def test_apply_changes_the_tree(git_repo: GitRepo) -> None:
    git_repo.commit({"a.py": "one\n"})

    git.apply(git_repo.path, GOOD_PATCH)

    assert files_under(git_repo.path) == {"a.py": "two\n"}


def test_apply_of_a_patch_that_does_not_apply_is_a_git_error_and_changes_nothing(
    git_repo: GitRepo,
) -> None:
    git_repo.commit({"a.py": "one\n"})

    error = raised(lambda: git.apply(git_repo.path, STALE_PATCH), GitError)

    assert isinstance(error, GitError)
    assert "does not apply" in error.stderr
    assert "apply" in str(error)
    assert files_under(git_repo.path) == {"a.py": "one\n"}


def test_apply_does_not_stage_or_commit(git_repo: GitRepo) -> None:
    sha = git_repo.commit({"a.py": "one\n"})

    git.apply(git_repo.path, GOOD_PATCH)

    assert head(git_repo) == sha
    assert git_repo.git("diff", "--cached", "--name-only") == ""


def file(path: str, status: str, diff: str, **extra: object) -> PatchFile:
    fields: dict[str, Any] = {
        "path": path,
        "status": status,
        "before_blob": "41ab" * 5,
        "after_blob": "7d10" * 5,
        "is_binary": False,
        "diff": diff,
    }
    fields.update(extra)
    return PatchFile(**fields)


def test_every_header_split_diff_writes_is_accepted_by_git_apply(git_repo: GitRepo) -> None:
    git_repo.commit(
        {
            "src/a.py": "a\n",
            "src/gone.py": "bye\n",
            "src/old.py": "x\ny\n",
            "tests/test_a.py": "t\n",
            "tests/test_gone.py": "bye\n",
            "tests/test_old.py": "x\ny\n",
        }
    )
    files = [
        file("src/a.py", "modified", "@@ -1 +1 @@\n-a\n+b\n"),
        file("src/new.py", "added", "@@ -0,0 +1 @@\n+hi\n"),
        file("src/gone.py", "removed", "@@ -1 +0,0 @@\n-bye\n"),
        file(
            "src/moved.py",
            "renamed",
            "@@ -1,2 +1,2 @@\n x\n-y\n+z\n",
            previous_filename="src/old.py",
        ),
        file("tests/test_a.py", "modified", "@@ -1 +1 @@\n-t\n+u\n"),
        file("tests/test_new.py", "added", "@@ -0,0 +1 @@\n+hi\n"),
        file("tests/test_gone.py", "removed", "@@ -1 +0,0 @@\n-bye\n"),
        file(
            "tests/test_moved.py",
            "renamed",
            "@@ -1,2 +1,2 @@\n x\n-y\n+z\n",
            previous_filename="tests/test_old.py",
        ),
    ]
    split = split_diff(files)
    assert isinstance(split, Split), split

    assert git.apply_check(git_repo.path, split.gold_patch) == (True, "")
    assert git.apply_check(git_repo.path, split.test_patch) == (True, "")
    git.apply(git_repo.path, split.gold_patch)
    git.apply(git_repo.path, split.test_patch)

    assert files_under(git_repo.path) == {
        "src/a.py": "b\n",
        "src/new.py": "hi\n",
        "src/moved.py": "x\nz\n",
        "tests/test_a.py": "u\n",
        "tests/test_new.py": "hi\n",
        "tests/test_moved.py": "x\nz\n",
    }


# export_tree


def test_export_tree_has_no_git_directory_and_matches_the_tree_at_the_base(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    base, _ = base_and_later(git_repo)
    git.checkout(git_repo.path, base)
    dest = tmp_path / "snapshot"

    git.export_tree(git_repo.path, dest)

    assert not (dest / ".git").exists()
    listed = git_repo.git("ls-tree", "-r", "--name-only", base).split()
    assert sorted(files_under(dest)) == sorted(listed) == ["a.py", "pkg/b.py"]
    assert files_under(dest) == {"a.py": "one\n", "pkg/b.py": "bee\n"}
    assert not [path for path in dest.rglob("*") if path.name == ".git"]


def test_export_tree_keeps_a_file_that_gitattributes_would_leave_out_of_an_archive(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    git_repo.commit({".gitattributes": "skipped.txt export-ignore\n", "skipped.txt": "kept\n"})
    dest = tmp_path / "snapshot"

    git.export_tree(git_repo.path, dest)

    assert files_under(dest) == {
        ".gitattributes": "skipped.txt export-ignore\n",
        "skipped.txt": "kept\n",
    }


def test_export_tree_is_the_committed_tree_not_the_working_tree(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    git_repo.commit({"a.py": "one\n", "staged.txt": "committed\n"})
    git.apply(git_repo.path, GOOD_PATCH)
    (git_repo.path / "scratch.txt").write_text("untracked\n")
    (git_repo.path / "staged.txt").write_text("staged\n")
    git_repo.git("add", "staged.txt")
    status = git_repo.git("status", "--porcelain")
    assert "M  staged.txt" in status
    dest = tmp_path / "snapshot"

    git.export_tree(git_repo.path, dest)

    assert files_under(dest) == {"a.py": "one\n", "staged.txt": "committed\n"}
    assert git_repo.git("status", "--porcelain") == status


def test_export_tree_creates_missing_parents_and_leaves_the_repository_alone(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    git_repo.commit({"a.py": "one\n"})
    before = git_repo.git("status", "--porcelain=v1", "--ignored")
    dest = tmp_path / "deep" / "er" / "snapshot"

    git.export_tree(git_repo.path, dest)

    assert files_under(dest) == {"a.py": "one\n"}
    assert git_repo.git("status", "--porcelain=v1", "--ignored") == before
    assert not (git_repo.path / ".git" / "index.lock").exists()
    assert sorted(path.name for path in git_repo.path.iterdir()) == [".git", "a.py"]


def test_export_tree_refuses_a_destination_that_already_has_files(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    git_repo.commit({"a.py": "one\n"})
    dest = tmp_path / "snapshot"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine\n")

    error = raised(lambda: git.export_tree(git_repo.path, dest), FileExistsError)

    assert str(dest) in str(error)
    assert files_under(dest) == {"keep.txt": "mine\n"}


def test_export_tree_exports_into_an_empty_directory_that_is_there_already(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    # What is refused is a destination that holds files. An empty one — made by a harness
    # for this export — is where the tree goes.
    git_repo.commit({"a.py": "one\n"})
    dest = tmp_path / "snapshot"
    dest.mkdir()

    git.export_tree(git_repo.path, dest)

    assert files_under(dest) == {"a.py": "one\n"}


# export_history


def probe(dest: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """A read-only git command inside an export, answered whatever it fails — the
    assertions describe the repository through git itself, not through the module."""
    return subprocess.run(["git", "-C", str(dest), *args], check=False, capture_output=True)


def probed(dest: Path, *args: str) -> str:
    return probe(dest, *args).stdout.decode("utf-8", "replace").strip()


def holds(dest: Path, *args: str) -> bool:
    """Could git answer the command inside ``dest``? A refusal is an answer too."""
    return probe(dest, *args).returncode == 0


def repo_with_future(repo: GitRepo) -> dict[str, str]:
    """A repository whose main line runs past ``base``: a descendant, a tag at the tip,
    a tag at ``base``, a second branch forked after ``base``, and a config leak the
    export must not carry into the snapshot."""
    base = repo.commit({"a.py": "one\n", "pkg/b.py": "bee\n"}, "base")
    later = repo.commit({"later.py": "late\n", "a.py": "three\n"}, "later")
    tip = repo.commit({"tip.py": "tip\n"}, "tip")
    repo.git("tag", "at-the-tip")
    repo.git("tag", "at-the-base", base)
    repo.git("checkout", "-q", "-b", "fork", later)
    forked = repo.commit({"forked.py": "fork\n"}, "forked")
    repo.git("checkout", "-q", "main")
    repo.git("config", "user.name", "Host User")
    repo.git("config", "assay.leak", "host-config")
    return {"base": base, "later": later, "tip": tip, "forked": forked}


def test_export_history_refuses_a_destination_that_already_has_files(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    base, _ = base_and_later(git_repo)
    dest = tmp_path / "snapshot"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine\n")

    error = raised(lambda: git.export_history(git_repo.path, dest, base), FileExistsError)

    assert str(dest) in str(error)
    assert files_under(dest) == {"keep.txt": "mine\n"}


def test_export_history_detaches_head_at_the_base_and_checks_out_its_tree(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "--is-inside-work-tree") == "true"
    assert probed(dest, "rev-parse", "HEAD") == marks["base"]
    assert holds(dest, "symbolic-ref", "-q", "HEAD") is False  # HEAD is detached
    assert files_under(dest) == {"a.py": "one\n", "pkg/b.py": "bee\n"}
    assert (
        probe(dest, "status", "--porcelain").returncode,
        probed(dest, "status", "--porcelain"),
    ) == (0, "")


def test_export_history_carries_no_commit_after_the_base(git_repo: GitRepo, tmp_path: Path) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]  # the positive control
    assert probed(dest, "rev-list", "--all") == marks["base"]
    assert probed(dest, "log", "--all", "--format=%H") == marks["base"]
    targets = probed(dest, "for-each-ref", "--format=%(objectname)").split()
    assert set(targets) <= {marks["base"]}  # no ref names a descendant


def test_export_history_leaves_no_object_of_a_future_commit(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]
    for future in (marks["later"], marks["tip"], marks["forked"]):
        assert holds(dest, "cat-file", "-e", future) is False
    listed = probed(dest, "rev-list", "--all", "--objects").split()
    assert not {marks["later"], marks["tip"], marks["forked"]} & set(listed)
    checked = probe(dest, "fsck", "--lost-found")
    assert checked.returncode == 0
    assert b"dangling" not in checked.stdout and b"missing" not in checked.stdout
    assert not list((dest / ".git").rglob("lost-found/*"))


def test_export_history_names_no_remote_and_leaks_no_remote_config(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]
    assert probed(dest, "remote") == ""
    assert holds(dest, "config", "--local", "--get-regexp", r"^remote\.") is False
    assert holds(dest, "config", "--local", "--get-regexp", r"^branch\.") is False
    assert holds(dest, "config", "--local", "--get-regexp", r"^url") is False
    assert "url" not in (dest / ".git" / "config").read_text()


def test_export_history_leaves_no_reflog_no_stash_and_no_fetch_head(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]
    assert probed(dest, "reflog") == ""
    assert probed(dest, "stash", "list") == ""
    assert not (dest / ".git" / "FETCH_HEAD").exists()
    assert not (dest / ".git" / "ORIG_HEAD").exists()
    assert not list((dest / ".git" / "logs").rglob("*"))


def test_export_history_at_depth_one_keeps_only_the_base_commit(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    root = git_repo.commit({"root.py": "r\n"}, "root")
    mid = git_repo.commit({"mid.py": "m\n"}, "mid")
    base = git_repo.commit({"base.py": "b\n"}, "base")
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, base)

    assert probed(dest, "rev-parse", "HEAD") == base
    assert probed(dest, "rev-list", "--all") == base
    assert holds(dest, "cat-file", "-e", root) is False
    assert holds(dest, "cat-file", "-e", mid) is False


def test_export_history_depth_keeps_the_ancestors_within_the_depth(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    root = git_repo.commit({"root.py": "r\n"}, "root")
    mid = git_repo.commit({"mid.py": "m\n"}, "mid")
    base = git_repo.commit({"base.py": "b\n"}, "base")
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, base, depth=2)

    assert probed(dest, "rev-parse", "HEAD") == base
    assert set(probed(dest, "rev-list", "--all").split()) == {base, mid}
    assert root not in probed(dest, "rev-list", "--all", "--objects")
    assert holds(dest, "cat-file", "-e", mid) is True
    assert holds(dest, "cat-file", "-e", root) is False


def test_export_history_keeps_the_base_commit_untouched(git_repo: GitRepo, tmp_path: Path) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]  # the very commit object
    fields = "--format=%T%n%an%n%ae%n%cn%n%ce%n%s"
    there = git_repo.git("log", "-1", fields, marks["base"]).strip()
    assert probed(dest, "log", "-1", fields) == there


def test_export_history_refuses_a_base_that_is_not_a_commit_in_the_source(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    blob = git_repo.git("hash-object", "-w", str(git_repo.path / "a.py")).strip()

    missing = raised(lambda: git.export_history(git_repo.path, tmp_path / "s1", FULL_40), GitError)
    assert "cat-file" in str(missing)
    not_a_commit = raised(
        lambda: git.export_history(git_repo.path, tmp_path / "s2", blob), GitError
    )
    assert "cat-file" in str(not_a_commit)
    branch_name = raised(
        lambda: git.export_history(git_repo.path, tmp_path / "s3", "main"), ValueError
    )
    assert repr("main") in str(branch_name)
    abbreviation = raised(
        lambda: git.export_history(git_repo.path, tmp_path / "s4", "beef"), ValueError
    )
    assert repr("beef") in str(abbreviation)
    # The refusal happens before anything is built: no destination was touched.
    for name in ("s1", "s2", "s3", "s4"):
        assert not (tmp_path / name).exists()
    assert holds(git_repo.path, "cat-file", "-e", marks["base"])  # the helper's own sanity


def test_export_history_refuses_a_depth_below_one(git_repo: GitRepo, tmp_path: Path) -> None:
    base, _ = base_and_later(git_repo)

    zero = raised(
        lambda: git.export_history(git_repo.path, tmp_path / "s0", base, depth=0), ValueError
    )
    assert repr(0) in str(zero)
    negative = raised(
        lambda: git.export_history(git_repo.path, tmp_path / "s-neg", base, depth=-3), ValueError
    )
    assert repr(-3) in str(negative)
    # Refused before anything is built: no destination was touched.
    assert not (tmp_path / "s0").exists()
    assert not (tmp_path / "s-neg").exists()


def test_export_history_runs_no_hook_and_leaks_no_source_config(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    dest = tmp_path / "snapshot"

    git.export_history(git_repo.path, dest, marks["base"])

    assert probed(dest, "rev-parse", "HEAD") == marks["base"]
    assert not list((dest / ".git" / "hooks").rglob("*"))  # no hook, not even a sample
    assert holds(dest, "config", "--local", "user.name") is False
    assert holds(dest, "config", "--local", "user.email") is False
    assert holds(dest, "config", "--local", "assay.leak") is False


def test_export_history_working_tree_equals_the_exported_tree(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    marks = repo_with_future(git_repo)
    plain = tmp_path / "plain"
    dest = tmp_path / "snapshot"

    git.checkout(git_repo.path, marks["base"])
    git.export_tree(git_repo.path, plain)
    git.export_history(git_repo.path, dest, marks["base"])

    assert files_under(plain) == files_under(dest)


# clone


@pytest.mark.parametrize("scheme", ["", "file://"])
def test_clone_copies_the_repository_with_its_history(
    git_repo: GitRepo, tmp_path: Path, scheme: str
) -> None:
    base, later = base_and_later(git_repo)
    dest = tmp_path / "clone"

    git.clone(f"{scheme}{git_repo.path}", dest)

    assert (dest / ".git").is_dir()
    assert files_under(dest) == files_under(git_repo.path)
    assert subprocess.run(
        ["git", "-C", str(dest), "rev-list", "--all"], capture_output=True, text=True, check=True
    ).stdout.split() == [later, base]


def test_clone_of_a_repository_that_does_not_exist_is_a_git_error(tmp_path: Path) -> None:
    dest = tmp_path / "clone"

    error = raised(lambda: git.clone(str(tmp_path / "missing"), dest), GitError)

    assert isinstance(error, GitError)
    assert error.returncode != 0
    assert error.stderr
    assert "clone" in str(error)


def test_clone_treats_a_url_that_starts_with_a_dash_as_a_repository(
    git_repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_repo.commit({"a.py": "one\n"})
    (tmp_path / "repo").rename(tmp_path / "-source")
    monkeypatch.chdir(tmp_path)

    git.clone("-source", tmp_path / "clone")

    assert files_under(tmp_path / "clone") == {"a.py": "one\n"}


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.com/r.git",
        "https://token@example.com/r.git",
        "ssh://user@example.com/r.git",
        "ssh://git:@example.com/r.git",
        "ssh://git:secret@example.com/r.git",
        "ssh://GIT@example.com/r.git",
        "ssh://git@token@example.com/r.git",
        "https://a@token@example.com/r.git",
        "token@example.com:o/r",
        "git:secret@example.com:o/r",
        "user@example.com:o/r",
        "https:u:secret@example.com/r",
        "https:/u:secret@example.com/r",
        "https://example.com/r.git?access_token=token",
        "ssh://git@example.com/r.git?access_token=token",
        "git@example.com:o/r?access_token=token",
        "https://example.com?access_token=token",
        "/srv/repos/r?x.git",
        "relative/r.git?",
        "file:///srv/repos/r.git?x=1",
        "git@example.com:o/r.git?x",
        "TOK@example.com:o/x://y",
        "https://git@example.com/r.git",
        "http://git@example.com/r.git",
        "file://git@example.com/r.git",
        "git://git@example.com/r.git",
        "https://example.com/r.git#token",
        "ssh://git@example.com/r.git#token",
        "git@example.com:o/r#token",
        "relative/r.git#token",
        "https://example.com/r.git?#token",
        "HTTPS://git@example.com/r.git",
        "File://git@example.com/r.git",
    ],
)
def test_clone_refuses_a_url_with_credentials_or_a_query_before_running_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    error = raised(lambda: git.clone(url, tmp_path / "clone"), ValueError)

    assert calls == []
    assert "secret" not in str(error)
    assert "token" not in str(error)
    assert "example.com" not in str(error)
    assert not (tmp_path / "clone").exists()


@pytest.mark.parametrize("url", ["https:///repo.git", "http:///repo.git"])
def test_clone_refuses_an_http_url_with_an_empty_host_before_running_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    # An http(s) URL whose host is empty is refused in the URL check itself — with or
    # without a credential helper — and git never runs; the error quotes nothing from
    # the URL. `file:///x` stays allowed (it clones in the tests above).
    calls: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    error = raised(lambda: git.clone(url, tmp_path / "clone"), ValueError)

    assert calls == []
    assert url not in str(error)
    assert not (tmp_path / "clone").exists()


@pytest.fixture
def fake_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """Put a ``git`` first on PATH that runs the given shell body. It appends its arguments
    to the returned log file, one line per call."""

    def install(body: str = "") -> Path:
        bin_dir = tmp_path / "fakebin"
        bin_dir.mkdir(exist_ok=True)
        log = tmp_path / "fake-git.log"
        script = bin_dir / "git"
        script.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n{body}\n')
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        return log

    return install


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git@example.com/o/r.git",
        "ssh://git@example.com:2222/o/r.git",
        "SSH://git@example.com/o/r.git",
        "git@example.com:o/r.git",
        "https://example.com/o/r.git",
        "file:///srv/repos/r.git",
        "/srv/repos/r.git",
        "relative/r.git",
        "o/r@v2/x.git",
    ],
)
def test_clone_lets_the_bare_git_user_and_credential_free_urls_through(
    tmp_path: Path, fake_git: Callable[..., Path], url: str
) -> None:
    log = fake_git()

    git.clone(url, tmp_path / "clone")

    assert log.read_text().splitlines() == [f"clone --quiet -- {url} {tmp_path / 'clone'}"]


# what is passed to git


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, Any]]]:
    """Every process started from here on, as (argv, keyword arguments); the ``timeout`` of
    its ``communicate`` call is recorded among the keyword arguments."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    real = subprocess.Popen

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, argv: list[str], *args: Any, **kwargs: Any) -> None:
            self.recorded: dict[str, Any] = dict(kwargs)
            calls.append((list(argv), self.recorded))
            super().__init__(argv, *args, **kwargs)

        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            self.recorded["timeout"] = timeout
            return super().communicate(input, timeout)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    return calls


def test_no_git_argv_carries_a_url_with_userinfo_and_each_call_is_isolated_and_quiet(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
) -> None:
    base, _ = base_and_later(git_repo)
    mark = len(git_calls)
    clone_dir = tmp_path / "clone"

    git.clone(f"file://{git_repo.path}", clone_dir)
    git.checkout(clone_dir, base)
    git.apply_check(clone_dir, GOOD_PATCH)
    git.apply_check(clone_dir, STALE_PATCH)
    git.apply(clone_dir, GOOD_PATCH)
    git.export_tree(clone_dir, tmp_path / "snapshot")
    for url in ("https://user:secret@example.com/r.git", "token@example.com:o/r"):
        with pytest.raises(ValueError):
            git.clone(url, tmp_path / "never")
    # The only URLs with an `@` that may reach git; a fake git stands in for the network.
    allowed = ["ssh://git@example.com/o/r.git", "git@example.com:o/r.git"]
    fake_git()
    for url in allowed:
        git.clone(url, tmp_path / "remote-clone")

    ours = git_calls[mark:]
    assert [word for argv, _ in ours for word in argv if "@" in word] == allowed
    words = {word for argv, _ in ours for word in argv}
    assert {"clone", "checkout", "apply"} <= words
    for argv, kwargs in ours:
        assert argv[0] == "git"
        assert all(isinstance(word, str) for word in argv)
        assert all(
            "@" not in word or re.fullmatch(r"(ssh://)?git@[^@\s]+", word) for word in argv
        ), argv
        assert "secret" not in " ".join(argv)
        env = kwargs["env"]
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert kwargs.get("shell", False) is False


# tree_mismatch


def applied_repo(git_repo: GitRepo) -> tuple[str, str]:
    """A repository whose work tree has GOOD_PATCH applied, and the SHAs of the commit it
    started from and of a commit that holds the same result."""
    start = git_repo.commit({"a.py": "one\n", "keep.txt": "same\n"}, "start")
    result = git_repo.commit({"a.py": "two\n"}, "result")
    git_repo.git("checkout", "-q", "--detach", start)
    git.apply(git_repo.path, GOOD_PATCH)
    return start, result


def test_tree_mismatch_is_empty_when_the_work_tree_is_the_commits_tree(
    git_repo: GitRepo,
) -> None:
    _, result = applied_repo(git_repo)

    assert git.tree_mismatch(git_repo.path, result) == ""


def test_tree_mismatch_names_a_path_whose_content_differs(git_repo: GitRepo) -> None:
    start, result = applied_repo(git_repo)
    (git_repo.path / "a.py").write_text("three\n")

    message = git.tree_mismatch(git_repo.path, result)

    assert "a.py" in message
    assert "keep.txt" not in message
    assert start != result


def test_tree_mismatch_names_an_untracked_file_the_commit_lacks(git_repo: GitRepo) -> None:
    _, result = applied_repo(git_repo)
    (git_repo.path / "extra.txt").write_text("stray\n")

    assert "extra.txt" in git.tree_mismatch(git_repo.path, result)


def test_tree_mismatch_names_a_file_the_commit_has_and_the_work_tree_lacks(
    git_repo: GitRepo,
) -> None:
    _, result = applied_repo(git_repo)
    (git_repo.path / "keep.txt").unlink()

    assert "keep.txt" in git.tree_mismatch(git_repo.path, result)


def test_tree_mismatch_names_a_file_whose_only_difference_is_its_mode(
    git_repo: GitRepo,
) -> None:
    _, result = applied_repo(git_repo)
    (git_repo.path / "keep.txt").chmod(0o755)

    assert "keep.txt" in git.tree_mismatch(git_repo.path, result)


def test_tree_mismatch_counts_a_file_that_gitignore_would_hide(git_repo: GitRepo) -> None:
    _, result = applied_repo(git_repo)
    (git_repo.path / ".gitignore").write_text("hidden.txt\n")
    (git_repo.path / "hidden.txt").write_text("sneaky\n")

    message = git.tree_mismatch(git_repo.path, result)

    assert "hidden.txt" in message


def test_tree_mismatch_leaves_the_index_and_work_tree_as_they_were(git_repo: GitRepo) -> None:
    _, result = applied_repo(git_repo)
    (git_repo.path / "extra.txt").write_text("stray\n")
    before = git_repo.git("status", "--porcelain=v1")
    assert before == " M a.py\n?? extra.txt\n"
    index = (git_repo.path / ".git" / "index").read_bytes()

    git.tree_mismatch(git_repo.path, result)

    assert git_repo.git("status", "--porcelain=v1") == before
    assert (git_repo.path / ".git" / "index").read_bytes() == index
    assert git_repo.git("diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("sha", ["", "abc", "main", "HEAD", "--stat", "zzzz1234", *SHORT_OR_ODD])
def test_tree_mismatch_refuses_a_commit_that_is_not_a_sha(git_repo: GitRepo, sha: str) -> None:
    git_repo.commit({"a.py": "one\n"})

    error = raised(lambda: git.tree_mismatch(git_repo.path, sha), ValueError)

    assert repr(sha) in str(error)


def test_tree_mismatch_of_a_commit_the_repository_lacks_is_a_git_error(
    git_repo: GitRepo,
) -> None:
    git_repo.commit({"a.py": "one\n"})

    error = raised(lambda: git.tree_mismatch(git_repo.path, FULL_40), GitError)

    assert isinstance(error, GitError)
    assert error.stderr


# submodules


def repo_with_submodule(git_repo: GitRepo, tmp_path: Path) -> str:
    """Commit a repository that holds a real submodule at ``vendor/sub``; return the SHA."""
    sub = tmp_path / "sub"
    sub.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(sub)], check=True)
    GitRepo(sub).commit({"lib.py": "x\n"}, "sub")
    git_repo.git(
        "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub"
    )
    return git_repo.commit({"a.py": "one\n"}, "with submodule")


def test_tree_mismatch_is_empty_for_a_clean_clone_of_a_repository_with_a_submodule(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    sha = repo_with_submodule(git_repo, tmp_path)
    clone = tmp_path / "clone"
    git.clone(str(git_repo.path), clone)
    git.checkout(clone, sha)

    assert git.tree_mismatch(clone, sha) == ""


def test_tree_mismatch_is_empty_where_the_submodule_is_checked_out(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    sha = repo_with_submodule(git_repo, tmp_path)

    assert git.tree_mismatch(git_repo.path, sha) == ""


def test_tree_mismatch_still_names_a_file_changed_beside_a_submodule(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    sha = repo_with_submodule(git_repo, tmp_path)
    (git_repo.path / "a.py").write_text("changed\n")

    message = git.tree_mismatch(git_repo.path, sha)

    assert "a.py" in message
    assert "vendor/sub" not in message


# timeouts and output encoding


def test_a_git_command_that_runs_too_long_is_a_git_error_and_is_cut_off(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_git("exec sleep 5")
    monkeypatch.setattr(git, "_TIMEOUT_SECONDS", 0.3)
    started = time.monotonic()

    error = raised(lambda: git.clone(str(git_repo.path), tmp_path / "clone"), GitError)

    assert time.monotonic() - started < 3
    assert isinstance(error, GitError)
    assert "timed out" in str(error)
    assert "clone" in str(error)
    assert error.returncode == 124


def test_a_git_command_that_timed_out_brings_back_no_stderr(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_git("exec sleep 5")
    monkeypatch.setattr(git, "_TIMEOUT_SECONDS", 0.3)

    error = raised(lambda: git.clone(str(git_repo.path), tmp_path / "clone"), GitError)

    assert isinstance(error, GitError)
    assert (error.returncode, error.stderr) == (124, "")


def test_apply_check_that_runs_too_long_is_a_git_error_not_a_false(
    git_repo: GitRepo, fake_git: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_git("exec sleep 5")
    monkeypatch.setattr(git, "_TIMEOUT_SECONDS", 0.3)

    error = raised(lambda: git.apply_check(git_repo.path, GOOD_PATCH), GitError)

    assert "timed out" in str(error)
    assert isinstance(error, GitError)
    assert error.returncode == 124


def process_is_gone(pid: int, wait: float = 3.0) -> bool:
    """True once ``pid`` no longer runs (a zombie waiting to be reaped is not running)."""
    deadline = time.monotonic() + wait
    while True:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            # Reading /proc/<pid> of a process that exits mid-read raises ESRCH, not ENOENT.
            return True
        if state == "Z":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def write_pid(pid_file: Path, expression: str) -> str:
    """Shell lines that publish ``expression`` in ``pid_file`` whole, by rename."""
    return f'echo {expression} > "{pid_file}.tmp"\nmv "{pid_file}.tmp" "{pid_file}"'


def read_pid(pid_file: Path, wait: float = 10.0) -> int:
    """The pid in ``pid_file``, once the fake git has finished writing it (it renames it in)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            text = pid_file.read_text().strip()
        except FileNotFoundError:
            text = ""
        if text.isdigit():
            return int(text)
        time.sleep(0.01)
    raise AssertionError(f"the fake git never wrote {pid_file}")


def kill_quietly(pid: int) -> None:
    """SIGKILL ``pid`` unless it is already gone (it may exit between the check and the kill)."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def start_before_the_clock_runs(monkeypatch: pytest.MonkeyPatch, pid_file: Path) -> None:
    """Hold git's timeout clock until the fake git has started its child, however loaded the box."""
    real = subprocess.Popen

    class Patient(real):  # type: ignore[misc, valid-type]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            deadline = time.monotonic() + 10
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            return super().communicate(input, timeout)

    monkeypatch.setattr(subprocess, "Popen", Patient)


def test_a_timeout_also_kills_the_children_git_started(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "child.pid"
    # The child ignores SIGTERM, so only a SIGKILL of the whole group stops it, and the
    # call must return long before the child's own 30 seconds are up.
    fake_git(f'trap "" TERM\nsleep 30 &\n{write_pid(pid_file, "$!")}\nwait')
    monkeypatch.setattr(git, "_TIMEOUT_SECONDS", 1.0)
    start_before_the_clock_runs(monkeypatch, pid_file)
    child = 0
    started = time.monotonic()
    try:
        raised(lambda: git.clone(str(git_repo.path), tmp_path / "clone"), GitError)
        elapsed = time.monotonic() - started
        child = read_pid(pid_file)

        assert elapsed < 10, f"the timeout waited {elapsed:.0f}s for git's child"
        assert process_is_gone(child), f"git's child {child} outlived the timeout"
    finally:
        if child and not process_is_gone(child, wait=0):
            kill_quietly(child)


def test_an_interrupt_while_git_runs_kills_git_and_is_not_swallowed(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "git.pid"
    fake_git(f"{write_pid(pid_file, '$$')}\nexec sleep 30")
    real = subprocess.Popen

    class Interrupted(real):  # type: ignore[misc, valid-type]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", Interrupted)
    pid = 0
    try:
        with pytest.raises(KeyboardInterrupt):
            git.clone(str(git_repo.path), tmp_path / "clone")
        pid = read_pid(pid_file)

        assert process_is_gone(pid, wait=2.0), f"git {pid} outlived the interrupt"
    finally:
        if pid and not process_is_gone(pid, wait=0):
            kill_quietly(pid)


def test_an_interrupt_while_git_runs_also_kills_the_children_git_started(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "child.pid"
    fake_git(f"sleep 30 &\n{write_pid(pid_file, '$!')}\nwait")
    real = subprocess.Popen

    class Interrupted(real):  # type: ignore[misc, valid-type]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", Interrupted)
    child = 0
    try:
        with pytest.raises(KeyboardInterrupt):
            git.clone(str(git_repo.path), tmp_path / "clone")
        child = read_pid(pid_file)

        assert process_is_gone(child, wait=2.0), f"git's child {child} outlived the interrupt"
    finally:
        if child and not process_is_gone(child, wait=0):
            kill_quietly(child)


def test_the_wait_after_an_interrupt_is_bounded_when_a_process_escaped_the_group(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "escaped.pid"
    fake_git(f"setsid sleep 10 &\n{write_pid(pid_file, '$!')}\nwait")
    monkeypatch.setattr(git, "_KILL_WAIT_SECONDS", 0.5)
    real = subprocess.Popen

    class Interrupted(real):  # type: ignore[misc, valid-type]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", Interrupted)
    escaped = 0
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            git.clone(str(git_repo.path), tmp_path / "clone")
        elapsed = time.monotonic() - started
        escaped = read_pid(pid_file)

        assert elapsed < 4, f"the interrupt waited {elapsed:.0f}s for an escaped process"
    finally:
        if escaped:
            kill_quietly(escaped)


def test_when_the_group_kill_misses_the_interrupt_still_kills_git_itself(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "git.pid"
    fake_git(f"{write_pid(pid_file, '$$')}\nsleep 30")
    monkeypatch.setattr(git, "_KILL_WAIT_SECONDS", 0.5)
    monkeypatch.setattr(os, "killpg", lambda *args: None)  # the group kill misses
    real = subprocess.Popen
    git_pids: list[int] = []

    class Interrupted(real):  # type: ignore[misc, valid-type]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            git_pids.append(self.pid)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", Interrupted)
    started = time.monotonic()
    git_pid = 0
    try:
        with pytest.raises(KeyboardInterrupt):
            git.clone(str(git_repo.path), tmp_path / "clone")
        elapsed = time.monotonic() - started
        git_pid = git_pids[-1]

        assert process_is_gone(git_pid, wait=2.0), f"git ({git_pid}) outlived the interrupt"
        assert elapsed < 4, f"the interrupt took {elapsed:.0f}s to give up on git"
    finally:
        if git_pid and not process_is_gone(git_pid, wait=0):
            kill_quietly(git_pid)


def test_the_wait_after_a_timeout_kill_is_bounded_when_a_process_escaped_the_group(
    git_repo: GitRepo,
    tmp_path: Path,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid_file = tmp_path / "escaped.pid"
    # A process in its own session survives the group kill and keeps git's output pipe open.
    fake_git(f"setsid sleep 10 &\n{write_pid(pid_file, '$!')}\nwait")
    monkeypatch.setattr(git, "_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(git, "_KILL_WAIT_SECONDS", 0.5, raising=False)
    start_before_the_clock_runs(monkeypatch, pid_file)
    escaped = 0
    started = time.monotonic()
    try:
        error = raised(lambda: git.clone(str(git_repo.path), tmp_path / "clone"), GitError)
        elapsed = time.monotonic() - started
        escaped = read_pid(pid_file)

        assert elapsed < 4, f"the call waited {elapsed:.0f}s for an escaped process"
        assert cast("GitError", error).returncode == 124
    finally:
        if escaped and not process_is_gone(escaped, wait=0):
            kill_quietly(escaped)


@pytest.mark.parametrize(
    "url", ["git+ssh://git@example.com/o/r.git", "git+ssh://git@example.com:2222/o/r.git"]
)
def test_clone_lets_the_bare_git_user_through_over_git_plus_ssh(
    tmp_path: Path, fake_git: Callable[..., Path], url: str
) -> None:
    log = fake_git()
    refused = None

    try:
        git.clone(url, tmp_path / "clone")
    except ValueError as error:
        refused = str(error)

    assert refused is None, refused
    assert log.read_text().splitlines() == [f"clone --quiet -- {url} {tmp_path / 'clone'}"]


def test_every_git_call_carries_a_positive_timeout(
    git_repo: GitRepo, tmp_path: Path, git_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    base, _ = base_and_later(git_repo)
    mark = len(git_calls)

    git.clone(str(git_repo.path), tmp_path / "clone")
    git.checkout(tmp_path / "clone", base)
    git.apply_check(tmp_path / "clone", GOOD_PATCH)
    git.export_tree(tmp_path / "clone", tmp_path / "snapshot")
    git.tree_mismatch(tmp_path / "clone", base)

    ours = git_calls[mark:]
    assert len(ours) >= 6
    for _, kwargs in ours:
        timeout = kwargs.get("timeout")
        assert timeout is not None
        assert 0 < timeout <= 3600


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_git_output_that_is_not_utf8_is_a_git_error(
    git_repo: GitRepo, fake_git: Callable[..., Path], stream: str, exit_code: int
) -> None:
    redirect = ">&2" if stream == "stderr" else ""
    fake_git(f"printf '\\377\\376' {redirect}\nexit {exit_code}")

    error = raised(lambda: git.tree_mismatch(git_repo.path, "a" * 40), GitError)

    assert "UTF-8" in str(error)
    assert isinstance(error, GitError)
    assert error.returncode == exit_code


def test_apply_check_whose_message_is_not_utf8_is_a_git_error(
    git_repo: GitRepo, fake_git: Callable[..., Path]
) -> None:
    fake_git("printf '\\377\\376' >&2\nexit 1")

    error = raised(lambda: git.apply_check(git_repo.path, GOOD_PATCH), GitError)

    assert "UTF-8" in str(error)


# inherited repository-location variables


def succeeds(call: Callable[[], object]) -> None:
    """Run ``call``; a GitError is an assertion failure here, not a crash."""
    try:
        call()
    except GitError as error:
        pytest.fail(f"git failed: {error}")


REPO_VARS = [
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
]


def test_repository_location_variables_in_the_environment_never_reach_git(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_repo.commit({"a.py": "one\n"})
    mark = len(git_calls)
    for name in REPO_VARS:
        monkeypatch.setenv(name, str(tmp_path / "elsewhere"))

    succeeds(lambda: git.apply_check(git_repo.path, GOOD_PATCH))
    succeeds(lambda: git.export_tree(git_repo.path, tmp_path / "snapshot"))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        env = kwargs["env"]
        assert [name for name in REPO_VARS if name != "GIT_INDEX_FILE" and name in env] == []
        # export_tree sets its own throw-away index; the inherited one is never passed on
        assert env.get("GIT_INDEX_FILE") != str(tmp_path / "elsewhere")
    assert any("GIT_INDEX_FILE" in kwargs["env"] for _, kwargs in ours)


TRANSPORT_VARS = ["GIT_SSH_COMMAND", "GIT_SSH", "GIT_PROXY_COMMAND"]


@pytest.mark.parametrize("name", TRANSPORT_VARS)
def test_transport_override_variables_in_the_environment_never_reach_git(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    # These name the command git runs for its ssh transport and the proxy it speaks
    # through: inherited, they run whatever the caller's environment points at.
    git_repo.commit({"a.py": "one\n"})
    mark = len(git_calls)
    monkeypatch.setenv(name, str(tmp_path / "elsewhere"))

    succeeds(lambda: git.apply_check(git_repo.path, GOOD_PATCH))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        assert name not in kwargs["env"]


def test_a_transport_override_passed_in_extra_env_is_the_caller_s_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in TRANSPORT_VARS:
        monkeypatch.setenv(name, str(Path("/inherited")))
    deliberate = {"GIT_SSH_COMMAND": "ssh -i /elsewhere/key"}

    env = git._environment(deliberate)

    assert [name for name in TRANSPORT_VARS if name in env] == ["GIT_SSH_COMMAND"]
    assert env["GIT_SSH_COMMAND"] == "ssh -i /elsewhere/key"


def test_an_inherited_git_dir_does_not_redirect_a_command_to_another_repository(
    git_repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _ = base_and_later(git_repo)
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
    other_head = GitRepo(other).commit({"o.txt": "other\n"}, "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "stray-index"))

    succeeds(lambda: git.checkout(git_repo.path, base))
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    monkeypatch.delenv("GIT_INDEX_FILE")

    assert head(git_repo) == base
    assert GitRepo(other).git("rev-parse", "HEAD").strip() == other_head
    assert not (tmp_path / "stray-index").exists()
    assert files_under(git_repo.path) == {"a.py": "one\n", "pkg/b.py": "bee\n"}


def test_an_inherited_git_index_file_never_replaces_the_one_export_tree_builds(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, _ = base_and_later(git_repo)
    git.checkout(git_repo.path, base)
    index_before = (git_repo.path / ".git" / "index").read_bytes()
    stray = tmp_path / "stray-index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(stray))
    mark = len(git_calls)

    succeeds(lambda: git.export_tree(git_repo.path, tmp_path / "snapshot"))
    succeeds(lambda: git.tree_mismatch(git_repo.path, base))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        assert kwargs["env"].get("GIT_INDEX_FILE") != str(stray)
    # the tree-building calls each carry a throw-away index; the caller's is never passed on
    assert any(kwargs["env"].get("GIT_INDEX_FILE") for _, kwargs in ours)
    assert not stray.exists()

    monkeypatch.delenv("GIT_INDEX_FILE")
    assert files_under(tmp_path / "snapshot") == {"a.py": "one\n", "pkg/b.py": "bee\n"}
    assert git_repo.git("status", "--porcelain=v1") == ""
    assert (git_repo.path / ".git" / "index").read_bytes() == index_before


@pytest.mark.parametrize("sha", [FULL_40, FULL_40.upper(), FULL_64])
def test_a_full_40_or_64_digit_id_is_passed_to_git(git_repo: GitRepo, sha: str) -> None:
    git_repo.commit({"a.py": "one\n"})

    for call in (
        lambda: git.checkout(git_repo.path, sha),
        lambda: git.tree_mismatch(git_repo.path, sha),
    ):
        error = raised(call, GitError)
        assert isinstance(error, GitError)
        assert error.returncode != 0


# the exit code a GitError carries


def test_a_git_error_carries_the_exit_code_of_the_command_that_failed(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    git_repo.commit({"a.py": "one\n"})
    cloned = raised(lambda: git.clone(str(tmp_path / "missing"), tmp_path / "c"), GitError)
    checked = raised(lambda: git.checkout(git_repo.path, FULL_40), GitError)
    applied = raised(lambda: git.apply(git_repo.path, STALE_PATCH), GitError)
    compared = raised(lambda: git.tree_mismatch(git_repo.path, FULL_40), GitError)

    codes = [
        error.returncode
        for error in (cloned, checked, applied, compared)
        if isinstance(error, GitError)
    ]
    assert codes == [128, 128, 1, 128]


# configuration outside the repository must not reach the commands (hooks, fsmonitor)


def hostile_hook(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """A directory holding one executable hook that records that it ran; (directory, marker)."""
    directory = tmp_path / "hostile-hooks"
    directory.mkdir(exist_ok=True)
    marker = tmp_path / f"{name}.ran"
    hook = directory / name
    hook.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 0\n")
    hook.chmod(0o755)
    return directory, marker


def point_global_config_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str) -> None:
    config = tmp_path / "hostile-gitconfig"
    config.write_text(f"[core]\n\t{setting}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))


def point_system_config_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str) -> None:
    config = tmp_path / "hostile-system-gitconfig"
    config.write_text(f"[core]\n\t{setting}\n")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))


def point_environment_config_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str
) -> None:
    key, _, value = setting.partition(" = ")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"core.{key}")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", value)


def point_parameters_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str) -> None:
    key, _, value = setting.partition(" = ")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.{key}={value}'")


@pytest.mark.parametrize(
    "inject",
    [
        point_global_config_at,
        point_system_config_at,
        point_environment_config_at,
        point_parameters_at,
    ],
    ids=["global file", "system file", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"],
)
def test_a_hooks_path_outside_the_repository_never_runs_a_hook(
    git_repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject: Any
) -> None:
    base, _ = base_and_later(git_repo)
    directory, marker = hostile_hook(tmp_path, "post-checkout")
    inject(monkeypatch, tmp_path, f"hooksPath = {directory}")

    git.clone(str(git_repo.path), tmp_path / "clone")
    git.checkout(tmp_path / "clone", base)

    assert not marker.exists(), "a post-checkout hook from outside the repository ran"


@pytest.mark.parametrize(
    "inject",
    [point_global_config_at, point_environment_config_at],
    ids=["global file", "GIT_CONFIG_COUNT"],
)
def test_an_fsmonitor_outside_the_repository_never_runs(
    git_repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject: Any
) -> None:
    base, _ = base_and_later(git_repo)
    directory, marker = hostile_hook(tmp_path, "fsmonitor")
    git.clone(str(git_repo.path), tmp_path / "clone")
    git.checkout(tmp_path / "clone", base)
    inject(monkeypatch, tmp_path, f"fsmonitor = {directory / 'fsmonitor'}")

    git.tree_mismatch(tmp_path / "clone", base)
    git.export_tree(tmp_path / "clone", tmp_path / "snapshot")

    assert not marker.exists(), "an fsmonitor command from outside the repository ran"


def test_every_git_call_gets_its_own_neutral_configuration(
    git_repo: GitRepo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_calls: list[tuple[list[str], dict[str, Any]]],
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "somewhere"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "elsewhere"))
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath=/tmp'")
    base, _ = base_and_later(git_repo)
    mark = len(git_calls)

    git.clone(str(git_repo.path), tmp_path / "clone")
    git.checkout(tmp_path / "clone", base)

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        env = kwargs["env"]
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_CONFIG_SYSTEM"] == "/dev/null"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert not [
            name
            for name in env
            if name.startswith("GIT_CONFIG_")
            and name not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
        ]


# remote helpers and transports (ext::, fd::)


@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c 'touch /tmp/pwned'",
        "ext::git-server %S /srv/r.git",
        "fd::17",
        "fd::17/o/r",
        "EXT::sh -c id",
        "foo::bar",
        "ssh::host",
    ],
)
def test_clone_refuses_a_remote_helper_url_before_running_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    error = raised(lambda: git.clone(url, tmp_path / "clone"), ValueError)

    assert calls == []
    assert "pwned" not in str(error)
    assert "sh -c" not in str(error)
    assert not (tmp_path / "clone").exists()


@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c 'touch /tmp/pwned'?access_token=secret",
        "fd::17#token",
        "foo::bar?secret=x",
    ],
    ids=["helper with query", "helper with fragment", "helper without scheme"],
)
def test_a_helper_url_that_also_carries_credentials_is_refused_for_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    error = raised(lambda: git.clone(url, tmp_path / "clone"), ValueError)

    assert calls == []
    assert "remote helper" in str(error)
    assert "credentials" not in str(error)
    assert "secret" not in str(error)
    assert "token" not in str(error)
    assert "pwned" not in str(error)
    assert not (tmp_path / "clone").exists()


@pytest.mark.parametrize("inherited", [None, "ext", "ext:fd:file", "file:ext"])
def test_every_git_call_allows_only_the_transports_assay_uses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_git: Callable[..., Path],
    git_calls: list[tuple[list[str], dict[str, Any]]],
    inherited: str | None,
) -> None:
    fake_git()
    if inherited is not None:
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", inherited)
    mark = len(git_calls)

    git.clone("https://example.com/o/r.git", tmp_path / "clone")
    git.checkout(tmp_path / "clone", FULL_40)

    ours = git_calls[mark:]
    assert len(ours) == 2
    for _, kwargs in ours:
        assert kwargs["env"].get("GIT_ALLOW_PROTOCOL") == "file:git:http:https:ssh"


def test_the_protocol_allow_list_reaches_real_git(tmp_path: Path) -> None:
    # Pinned, real git refuses the ext transport and the command it names never runs;
    # granting ext through extra_env runs it — the pin, not a git default, refuses it.
    ran = tmp_path / "ran"
    url = f"ext::touch {ran}"

    refused = raised(lambda: git._must(["ls-remote", url]), GitError)
    assert isinstance(refused, GitError)

    assert "not allowed" in refused.stderr
    assert not ran.exists()

    granted = git._run(["ls-remote", url], extra_env={"GIT_ALLOW_PROTOCOL": "ext"})

    assert granted.returncode != 0  # touch speaks no git protocol; the command still ran
    assert ran.exists()


@pytest.mark.parametrize("url", ["https://example.com/o/r.git", "git@example.com:o/r.git", "a:b"])
def test_a_url_with_a_single_colon_is_not_a_remote_helper(
    tmp_path: Path, fake_git: Callable[..., Path], url: str
) -> None:
    log = fake_git()

    git.clone(url, tmp_path / "clone")

    assert log.read_text().splitlines() == [f"clone --quiet -- {url} {tmp_path / 'clone'}"]


# the credential helper for private clones


HELPER_TOKEN = "tok-E3clone7Kq2mZx9"  # made up: no real credential has this shape
HELPER_VAR = "ASSAY_E3_CLONE_TOKEN"


def test_a_clone_with_a_credential_env_configures_the_helper_for_that_call_alone(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, _ = base_and_later(git_repo)
    fake_git()  # after the commits: the fake answers nothing a checkout could read back
    monkeypatch.setenv(HELPER_VAR, HELPER_TOKEN)
    mark = len(git_calls)

    git.clone("https://github.com/acme/repo.git", tmp_path / "clone", credential_env=HELPER_VAR)
    git.checkout(tmp_path / "clone", base)

    ours = git_calls[mark:]
    assert len(ours) == 2
    clone_argv, clone_kwargs = ours[0]
    checkout_env = ours[1][1]["env"]
    assert "clone" in clone_argv
    assert HELPER_TOKEN not in " ".join(clone_argv)  # the token rides the environment, not argv
    assert HELPER_TOKEN not in str(clone_argv)
    clone_env = clone_kwargs["env"]
    assert clone_env.get("GIT_CONFIG_COUNT") == "1"
    assert clone_env.get("GIT_CONFIG_KEY_0") == "credential.helper"
    assert clone_env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host github.com"
    )
    assert clone_env["GIT_TERMINAL_PROMPT"] == "0"
    # the helper is configured for that one call: the next command answers for no host
    assert "GIT_CONFIG_COUNT" not in checkout_env
    assert not [name for name in checkout_env if name.startswith("GIT_CONFIG_KEY_")]


def test_the_credential_variable_reaches_the_clone_call_and_no_later_call(
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The token variable is lent to the one private clone: every git call after it —
    # a checkout, an apply, an export — runs without it, so no command inherits a
    # credential it has no use for.
    fake_git()  # after the commits: the fake answers nothing a checkout could read back
    monkeypatch.setenv(HELPER_VAR, HELPER_TOKEN)
    mark = len(git_calls)

    git.clone("https://github.com/acme/repo.git", tmp_path / "clone", credential_env=HELPER_VAR)
    git.checkout(tmp_path / "clone", FULL_40)
    git.apply(tmp_path / "clone", GOOD_PATCH)

    ours = git_calls[mark:]
    assert len(ours) == 3
    assert ours[0][1]["env"].get(HELPER_VAR) == HELPER_TOKEN  # the clone's helper answers from it
    for argv, kwargs in ours[1:]:
        assert HELPER_VAR not in kwargs["env"]
        assert HELPER_TOKEN not in " ".join(argv)


def test_the_helper_is_given_the_host_the_clone_url_names(
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_git()
    mark = len(git_calls)

    git.clone(
        "https://ghe.example.com:8443/acme/repo.git", tmp_path / "clone", credential_env=HELPER_VAR
    )

    env = git_calls[mark:][0][1]["env"]
    assert env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host ghe.example.com:8443"
    )


def test_the_helper_is_given_the_bare_host_without_the_bare_git_user(
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
) -> None:
    # ssh://git@example.com passes the URL check with its bare user; the helper must be
    # given example.com — the host it could ever answer for — not git@example.com.
    fake_git()
    mark = len(git_calls)

    git.clone("ssh://git@example.com/o/r.git", tmp_path / "clone", credential_env=HELPER_VAR)

    env = git_calls[mark:][0][1]["env"]
    assert env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host example.com"
    )


def test_a_clone_url_without_a_host_refuses_a_credential_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    def no_git(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        raise AssertionError("git ran")

    monkeypatch.setattr(subprocess, "run", no_git)
    monkeypatch.setattr(subprocess, "Popen", no_git)

    for url in ("/srv/repos/r.git", "git@example.com:o/r.git", "file:///srv/repos/r.git"):

        def attempt(url: str = url) -> None:
            git.clone(url, tmp_path / "clone", credential_env=HELPER_VAR)

        error = raised(attempt, ValueError)
        assert calls == []
        assert "host" in str(error)
        assert url not in str(error)
        assert not (tmp_path / "clone").exists()


def test_a_fetch_into_a_kept_clone_is_lent_the_credential_for_that_call_alone(
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A kept clone is brought up to date by a fetch, and a private one needs the credential
    # for it as its clone did: the helper configured for the URL's host, and the token's
    # variable, for that one call and no call after it.
    fake_git()
    monkeypatch.setenv(HELPER_VAR, HELPER_TOKEN)
    mark = len(git_calls)

    git.fetch("https://github.com/acme/repo.git", tmp_path / "clone", credential_env=HELPER_VAR)
    git.checkout(tmp_path / "clone", FULL_40)

    ours = git_calls[mark:]
    assert len(ours) == 2
    fetch_argv, fetch_kwargs = ours[0]
    assert "fetch" in fetch_argv
    assert HELPER_TOKEN not in " ".join(fetch_argv)  # the token rides the environment, not argv
    assert HELPER_TOKEN not in str(fetch_argv)
    fetch_env = fetch_kwargs["env"]
    assert fetch_env.get("GIT_CONFIG_COUNT") == "1"
    assert fetch_env.get("GIT_CONFIG_KEY_0") == "credential.helper"
    assert fetch_env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host github.com"
    )
    assert fetch_env.get(HELPER_VAR) == HELPER_TOKEN  # the fetch's helper answers from it
    assert fetch_env["GIT_TERMINAL_PROMPT"] == "0"
    checkout_env = ours[1][1]["env"]
    assert "GIT_CONFIG_COUNT" not in checkout_env
    assert HELPER_VAR not in checkout_env


def test_a_fetch_url_without_a_host_refuses_a_credential_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    def no_git(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        raise AssertionError("git ran")

    monkeypatch.setattr(subprocess, "run", no_git)
    monkeypatch.setattr(subprocess, "Popen", no_git)

    for url in ("/srv/repos/r.git", "git@example.com:o/r.git", "file:///srv/repos/r.git"):

        def attempt(url: str = url) -> None:
            git.clone_up_to_date(url, tmp_path / "clone", credential_env=HELPER_VAR)

        error = raised(attempt, ValueError)
        assert calls == []
        assert "host" in str(error)
        assert url not in str(error)
        assert not (tmp_path / "clone").exists()


def test_a_clone_made_over_a_kept_clone_is_lent_the_credential_as_any_clone(
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A kept clone that is made over is cloned as its first clone was, and a private one
    # needs the credential for that clone: the helper configured for the URL's host, and the
    # token's variable, for that one call and no call after it. Here the kept clone is one
    # of another repository, as git tells of its origin.
    kept = tmp_path / "clone"
    kept.mkdir()
    fake_git('case "$*" in *"remote get-url"*) echo "https://example.com/o/r.git";; esac')
    monkeypatch.setenv(HELPER_VAR, HELPER_TOKEN)
    mark = len(git_calls)

    git.clone_up_to_date("https://github.com/acme/repo.git", kept, credential_env=HELPER_VAR)
    git.checkout(kept, FULL_40)

    ours = git_calls[mark:]
    assert len(ours) == 3
    assert "remote" in ours[0][0]
    clone_argv, clone_kwargs = ours[1]
    assert "clone" in clone_argv
    assert HELPER_TOKEN not in " ".join(clone_argv)  # the token rides the environment, not argv
    clone_env = clone_kwargs["env"]
    assert clone_env.get("GIT_CONFIG_COUNT") == "1"
    assert clone_env.get("GIT_CONFIG_KEY_0") == "credential.helper"
    assert clone_env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host github.com"
    )
    assert clone_env.get(HELPER_VAR) == HELPER_TOKEN  # the clone's helper answers from it
    checkout_env = ours[2][1]["env"]
    assert "GIT_CONFIG_COUNT" not in checkout_env
    assert HELPER_VAR not in checkout_env


def test_a_clone_whose_origin_git_cannot_read_is_made_over_and_not_fetched_into(
    tmp_path: Path, fake_git: Callable[..., Path]
) -> None:
    # `git remote get-url origin` ends with anything but 0, and what it printed is not taken
    # for the clone's origin, however it spells the URL: the clone is made over.
    url = "https://github.com/acme/repo.git"
    log = fake_git(f'case "$*" in *"remote get-url"*) echo "{url}"; exit 2;; esac')
    kept = tmp_path / "clone"
    kept.mkdir()

    git.clone_up_to_date(url, kept)

    assert log.read_text().splitlines() == [
        f"-C {kept} remote get-url origin",
        f"clone --quiet -- {url} {kept}",
    ]


def fill_with_the_configured_helper(
    host: str, *, set_var: bool = True
) -> subprocess.CompletedProcess[str]:
    """Real ``git credential fill`` against the helper config ``clone`` would hand git,
    with the environment ``git._run`` builds."""
    config = git.credential_config("https://github.com/acme/repo.git", HELPER_VAR)
    env = git._environment(config)
    if set_var:
        env[HELPER_VAR] = HELPER_TOKEN
    return subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol=https\nhost={host}\n\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_the_helper_config_round_trips_through_real_git() -> None:
    done = fill_with_the_configured_helper("github.com")

    assert done.returncode == 0, done.stderr
    assert "username=x-access-token" in done.stdout
    assert f"password={HELPER_TOKEN}" in done.stdout


def test_real_git_asks_another_host_and_is_answered_nothing() -> None:
    done = fill_with_the_configured_helper("gitlab.com")

    assert done.returncode != 0
    assert "password" not in done.stdout
    assert "not the configured https host" in done.stderr
    assert HELPER_TOKEN not in done.stderr


def test_real_git_reports_a_missing_variable_by_name_and_gets_no_password() -> None:
    done = fill_with_the_configured_helper("github.com", set_var=False)

    assert done.returncode != 0
    assert "password" not in done.stdout
    assert HELPER_VAR in done.stderr
    assert HELPER_TOKEN not in done.stderr


# inherited proxy variables


PROXY_VARS = [
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
]


def test_inherited_proxy_variables_never_reach_git(
    git_repo: GitRepo,
    tmp_path: Path,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A proxy hop inherited from the environment would see every credential git sends,
    # the helper's answer included; a proxy is a deliberate choice, never an accident.
    git_repo.commit({"a.py": "one\n"})
    mark = len(git_calls)
    for name in PROXY_VARS:
        monkeypatch.setenv(name, "http://192.0.2.1:3128")

    succeeds(lambda: git.apply_check(git_repo.path, GOOD_PATCH))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        env = kwargs["env"]
        assert [name for name in PROXY_VARS if name in env] == []


def test_a_proxy_passed_in_extra_env_is_the_caller_s_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in PROXY_VARS:
        monkeypatch.setenv(name, "http://192.0.2.1:3128")
    deliberate = {"HTTPS_PROXY": "http://192.0.2.2:3128"}

    env = git._environment(deliberate)

    assert [name for name in PROXY_VARS if name in env] == ["HTTPS_PROXY"]
    assert env["HTTPS_PROXY"] == "http://192.0.2.2:3128"


# inherited verify bypasses, askpass programs and traces


@pytest.mark.parametrize(
    "name",
    [
        "GIT_SSL_NO_VERIFY",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CURL_VERBOSE",
    ],
    ids=["ssl-no-verify", "git-askpass", "ssh-askpass", "curl-verbose"],
)
def test_an_inherited_verify_bypass_askpass_or_curl_log_never_reaches_git(
    git_repo: GitRepo,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    # A verify bypass inherited from the environment hands every credential git sends
    # to a peer git was told not to verify; an inherited askpass answers git's prompts
    # for it, a redirect target included, after the helper refused; curl logging folds
    # the credentials into stderr, which a GitError quotes. Like a proxy, each is a
    # deliberate choice in extra_env, never an accident of the environment.
    git_repo.commit({"a.py": "one\n"})
    mark = len(git_calls)
    monkeypatch.setenv(name, "1")

    succeeds(lambda: git.apply_check(git_repo.path, GOOD_PATCH))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        assert name not in kwargs["env"]


@pytest.mark.parametrize(
    "name",
    ["GIT_TRACE", "GIT_TRACE_CURL", "GIT_TRACE_PACKET", "GIT_TRACE_X"],
    ids=["trace", "trace-curl", "trace-packet", "trace-anything"],
)
def test_an_inherited_git_trace_variable_never_reaches_git(
    git_repo: GitRepo,
    git_calls: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    # Every GIT_TRACE* variable inherited from the environment is dropped, whatever
    # git names next: a trace of the transport can carry the credential into stderr,
    # which a GitError quotes into its message.
    git_repo.commit({"a.py": "one\n"})
    mark = len(git_calls)
    monkeypatch.setenv(name, "1")

    succeeds(lambda: git.apply_check(git_repo.path, GOOD_PATCH))

    ours = git_calls[mark:]
    assert ours
    for _, kwargs in ours:
        assert name not in kwargs["env"]


def test_git_trace_redact_is_forced_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Trace output is only safe to quote into a GitError while redaction is on, so
    # GIT_TRACE_REDACT=1 is forced past both the environment and extra_env; the
    # traces themselves stay the caller's choice.
    monkeypatch.setenv("GIT_TRACE_REDACT", "0")

    env = git._environment({"GIT_TRACE_REDACT": "0", "GIT_CURL_VERBOSE": "1"})

    assert env.get("GIT_TRACE_REDACT") == "1"
    assert env["GIT_CURL_VERBOSE"] == "1"


# inherited private-CA variables


CA_VARS = ["GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE"]


def test_the_inherited_private_ca_variables_reach_git_and_no_verify_is_still_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A private CA is part of the surroundings a self-hosted host needs, not an
    # accident: the CA variables are inherited on purpose (a GitHub Enterprise host
    # behind a corporate CA), so _environment passes each through verbatim — while the
    # inherited verification bypass is still dropped, here as in the parametrized test
    # above, so the pin cannot drift into trusting whatever the environment says.
    for name in CA_VARS:
        monkeypatch.setenv(name, "/etc/pki/assay-ca.pem")
    monkeypatch.setenv("GIT_SSL_NO_VERIFY", "1")

    env = git._environment(None)

    assert [name for name in CA_VARS if env.get(name) != "/etc/pki/assay-ca.pem"] == []
    assert "GIT_SSL_NO_VERIFY" not in env


# --- tree entries and blob bytes at a commit (E5) ------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


def binary_commit(repo: GitRepo) -> tuple[str, str]:
    """A base commit without the binary and a later one that adds it."""
    base = repo.commit({"src/a.py": "one\n"}, "base")
    (repo.path / "assets/logo.png").parent.mkdir(parents=True, exist_ok=True)
    (repo.path / "assets/logo.png").write_bytes(PNG)
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "binary")
    return base, repo.git("rev-parse", "HEAD").strip()


def test_entry_at_reports_a_path_the_commit_does_not_have_as_none(git_repo: GitRepo) -> None:
    base, head_sha = binary_commit(git_repo)

    assert git.entry_at(git_repo.path, head_sha, "assets/gone.png") is None
    assert git.entry_at(git_repo.path, base, "assets/logo.png") is None


def test_entry_at_refuses_a_ref_that_is_not_a_commit_id(git_repo: GitRepo) -> None:
    with pytest.raises(ValueError, match="commit id"):
        git.entry_at(git_repo.path, "main", "src/a.py")


def test_blob_bytes_refuse_a_sha_that_is_not_an_object_id(git_repo: GitRepo) -> None:
    with pytest.raises(ValueError, match="object id"):
        git.blob_bytes(git_repo.path, "not-a-sha")


def test_entry_at_reports_the_mode_kind_and_size_of_a_blob(git_repo: GitRepo) -> None:
    _, head_sha = binary_commit(git_repo)

    entry = git.entry_at(git_repo.path, head_sha, "assets/logo.png")

    assert entry is not None
    assert entry.mode == "100644"
    assert entry.kind == "blob"
    assert entry.size == len(PNG)
    assert re.fullmatch(r"[0-9a-f]{40}", entry.sha)


def test_entry_at_reports_a_symlink_by_its_mode(git_repo: GitRepo) -> None:
    binary_commit(git_repo)
    (git_repo.path / "assets/link.png").symlink_to("logo.png")
    git_repo.git("add", "-A")
    git_repo.git("commit", "-q", "-m", "link")

    entry = git.entry_at(git_repo.path, head(git_repo), "assets/link.png")

    assert entry is not None
    # A symlink is a blob: ls-tree reports its byte size, the link target's length.
    assert (entry.mode, entry.kind, entry.size) == ("120000", "blob", len("logo.png"))


def test_entry_at_reports_a_submodule_as_a_commit_entry(git_repo: GitRepo, tmp_path: Path) -> None:
    binary_commit(git_repo)
    child = tmp_path / "child"
    child.mkdir()
    (child / "c.txt").write_text("c\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(child)], check=True)
    subprocess.run(["git", "-C", str(child), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(child), "commit", "-q", "-m", "c"], check=True)
    subprocess.run(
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
        check=True,
        capture_output=True,
    )
    git_repo.git("commit", "-q", "-m", "submodule")

    entry = git.entry_at(git_repo.path, head(git_repo), "vendor/child")

    assert entry is not None
    assert (entry.mode, entry.kind, entry.size) == ("160000", "commit", None)


def test_blob_bytes_return_the_raw_bytes_of_a_binary_blob(git_repo: GitRepo) -> None:
    _, head_sha = binary_commit(git_repo)
    entry = git.entry_at(git_repo.path, head_sha, "assets/logo.png")
    assert entry is not None

    assert git.blob_bytes(git_repo.path, entry.sha) == PNG
