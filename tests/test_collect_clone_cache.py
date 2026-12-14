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
