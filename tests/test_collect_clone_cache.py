"""The clone a run keeps of a source cloned over a transport: fetched into, made afresh."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History, good

import assay.collect.registry as registry
import assay.collect.run as collect_run
from assay import git
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.testing.fake_testrunner import FakeTestRunner

TASK = "github:acme/payments-core:{}"


def served_over_a_transport(git_repo: GitRepo) -> History:
    """Pulls squash-merged into the repository, which the source names by a ``file://`` URL:
    a clone of it is an object transfer, as of a remote, and not a copy on one disk."""
    return History(git_repo, clone_url=git_repo.path.as_uri())


def test_the_clone_a_run_keeps_is_fetched_into_rather_than_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Two runs over one source. The first makes the clone of the remote; between them a
    # second pull lands; the second run finds the clone and brings it up to date, so the
    # pull that landed since is built from it and validated. The remote is cloned once.
    history = served_over_a_transport(git_repo)
    history.land(1)
    remote = history.source._clone_url
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    clones: list[str] = []
    real = git.clone

    def counted(url: str, *args: Any, **kwargs: Any) -> None:
        clones.append(url)
        real(url, *args, **kwargs)

    monkeypatch.setattr(git, "clone", counted)
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(1), *good(2)]))

    assert main(["collect", "--config", str(config)]) == 0
    history.land(2)
    assert main(["collect", "--config", str(config)]) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert [catalog.get_record(TASK.format(number)) is not None for number in (1, 2)] == [
            True,
            True,
        ]
    assert clones.count(remote) == 1, "the second run cloned the remote again"


def remote_branch(repo: Path, name: str) -> str:
    """The commit the clone at ``repo`` last saw on the remote's branch ``name``."""
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"refs/remotes/origin/{name}"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def whole(repo: Path) -> bool:
    """Whether git finds every object of the clone at ``repo`` there and whole."""
    done = subprocess.run(
        ["git", "-C", str(repo), "fsck", "--no-dangling"], capture_output=True, text=True
    )
    return done.returncode == 0


def test_a_clone_that_is_broken_is_made_afresh(tmp_path: Path, git_repo: GitRepo) -> None:
    # A clone is kept between runs, and may come to harm while no run looks at it: bytes
    # in its pack are lost here. Nothing a fetch does would notice — it reads what is new,
    # not what is kept — and every candidate cloned from it would fail its checkout. The
    # clone is found broken and made afresh, and is whole again.
    git_repo.commit({"a.txt": "one\n"}, "one")
    git_repo.commit({"b.txt": "two\n"}, "two")
    url = git_repo.path.as_uri()
    kept = tmp_path / "kept"
    git.clone_up_to_date(url, kept)
    pack = next((kept / ".git" / "objects" / "pack").glob("*.pack"))
    pack.chmod(0o644)  # git writes a pack read-only
    with pack.open("r+b") as handle:
        handle.seek(1024)
        handle.write(b"\0" * 4096)
    assert not whole(kept), "the clone was not broken"

    git.clone_up_to_date(url, kept)

    assert whole(kept), "the clone that was broken is kept"
    assert b"\0" * 4096 not in pack.read_bytes(), "the pack that was broken is kept"


def test_a_file_where_a_clone_is_kept_is_made_over(tmp_path: Path, git_repo: GitRepo) -> None:
    git_repo.commit({"a.txt": "one\n"}, "one")
    kept = tmp_path / "kept"
    kept.write_text("not a clone\n", encoding="utf-8")
    url = git_repo.path.as_uri()

    git.clone_up_to_date(url, kept)

    assert whole(kept)


def another_repository(where: Path) -> GitRepo:
    """A second repository beside the fixture's, on ``main`` like it."""
    where.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(where)], check=True)
    return GitRepo(where)


def test_a_clone_of_another_repository_is_made_over(tmp_path: Path, git_repo: GitRepo) -> None:
    # The kept clone is looked for by the source's id, and a config may come to name
    # another repository under the same id. What is kept there is of the old one: fetched
    # into, it would never hold the new repository's commits, and every candidate would
    # fail its checkout. It is made over with a clone of the repository now named.
    old_tip = git_repo.commit({"old.txt": "the old repository\n"}, "old")
    other = another_repository(tmp_path / "other")
    new_tip = other.commit({"new.txt": "the new repository\n"}, "new")
    kept = tmp_path / "kept"
    git.clone_up_to_date(git_repo.path.as_uri(), kept)

    git.clone_up_to_date(other.path.as_uri(), kept)

    origin = subprocess.run(
        ["git", "-C", str(kept), "remote", "get-url", "origin"], capture_output=True, text=True
    )
    assert origin.stdout.strip() == other.path.as_uri()
    assert whole(kept)
    held = subprocess.run(
        ["git", "-C", str(kept), "cat-file", "-e", f"{new_tip}^{{commit}}"], capture_output=True
    )
    assert held.returncode == 0, "the clone holds nothing of the repository now named"
    gone = subprocess.run(
        ["git", "-C", str(kept), "cat-file", "-e", f"{old_tip}^{{commit}}"], capture_output=True
    )
    assert gone.returncode != 0, "the clone is still the old repository's"


def test_a_clone_that_names_no_remote_is_made_over(tmp_path: Path, git_repo: GitRepo) -> None:
    # Every object of the clone is whole and its configuration is gone, so that it names
    # no remote to fetch from. It is no clone of the remote any more, and is made over.
    git_repo.commit({"a.txt": "one\n"}, "one")
    kept = tmp_path / "kept"
    url = git_repo.path.as_uri()
    git.clone_up_to_date(url, kept)
    (kept / ".git" / "config").unlink()

    git.clone_up_to_date(url, kept)

    assert whole(kept)
    made_over = kept.stat().st_ino
    third = git_repo.commit({"b.txt": "two\n"}, "two")
    git.clone_up_to_date(url, kept)  # fetched into again, as a kept clone is
    assert kept.stat().st_ino == made_over
    assert remote_branch(kept, "main") == third


def test_a_source_reached_by_a_path_is_cloned_afresh_and_keeps_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # A clone by a path on this machine links the remote's objects instead of taking them,
    # and costs less than the reading of every object that a kept clone is put through
    # before it is trusted. So nothing is kept of it: each run clones afresh.
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    clones: list[str] = []
    real = git.clone

    def counted(url: str, *args: Any, **kwargs: Any) -> None:
        clones.append(url)
        real(url, *args, **kwargs)

    monkeypatch.setattr(git, "clone", counted)
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(1), *good(2)]))
    kept = collect_run.clone_cache_dir(tmp_path / "catalog", "a")

    assert main(["collect", "--config", str(config)]) == 0
    history.land(2)
    assert main(["collect", "--config", str(config)]) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert [catalog.get_record(TASK.format(number)) is not None for number in (1, 2)] == [
            True,
            True,
        ]
    assert clones.count(str(git_repo.path)) == 2  # each run cloned afresh
    assert not kept.exists(), "a clone reached by a path was kept between runs"
