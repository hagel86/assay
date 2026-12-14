"""The clone a run keeps of a source cloned over a transport: fetched into, made afresh."""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo, clone_cache_root_on_the_machine
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History, good
from test_git import (
    FULL_40,
    HELPER_TOKEN,
    HELPER_VAR,
    raised,
)
from test_git import (
    fake_git as fake_git,
)
from test_git import (
    git_calls as git_calls,
)

import assay.collect.clone_cache as clone_cache
import assay.collect.registry as registry
import assay.collect.run as run
from assay import git
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.git import GitError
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


def kept_clone(tmp_path: Path, source_id: str = "a") -> Path:
    """The directory the run keeps the source's clone in: where the run is asked to keep
    one, it does."""
    where = clone_cache.clone_cache_dir(tmp_path / "catalog", source_id)
    assert where is not None, "no directory of clone caches for this catalog"
    return where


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
    clone_cache.clone_up_to_date(url, kept)
    pack = next((kept / ".git" / "objects" / "pack").glob("*.pack"))
    pack.chmod(0o644)  # git writes a pack read-only
    with pack.open("r+b") as handle:
        handle.seek(1024)
        handle.write(b"\0" * 4096)
    assert not whole(kept), "the clone was not broken"

    clone_cache.clone_up_to_date(url, kept)

    assert whole(kept), "the clone that was broken is kept"
    assert b"\0" * 4096 not in pack.read_bytes(), "the pack that was broken is kept"


def test_a_file_where_a_clone_is_kept_is_made_over(tmp_path: Path, git_repo: GitRepo) -> None:
    git_repo.commit({"a.txt": "one\n"}, "one")
    kept = tmp_path / "kept"
    kept.write_text("not a clone\n", encoding="utf-8")
    url = git_repo.path.as_uri()

    clone_cache.clone_up_to_date(url, kept)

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
    clone_cache.clone_up_to_date(git_repo.path.as_uri(), kept)

    clone_cache.clone_up_to_date(other.path.as_uri(), kept)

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
    clone_cache.clone_up_to_date(url, kept)
    (kept / ".git" / "config").unlink()

    clone_cache.clone_up_to_date(url, kept)

    assert whole(kept)
    made_over = kept.stat().st_ino
    third = git_repo.commit({"b.txt": "two\n"}, "two")
    clone_cache.clone_up_to_date(url, kept)  # fetched into again, as a kept clone is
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
    kept = kept_clone(tmp_path)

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


PIPE_TOKEN_VAR = "ASSAY_E3_RUN_TOKEN"
PIPE_TOKEN = "tok-E3run6Yw3nBv5"  # made up: no real credential has this shape


def test_a_private_source_fetches_into_its_kept_clone_through_the_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The clone a private source keeps is fetched into with the credential its clone was
    # made with: the name of the token's variable is lent to the fetch and to nothing else.
    # The candidate's clone, from the kept clone over a local path, carries none. The
    # token is in no file the run leaves and in nothing it prints.
    history = History(git_repo)
    url = "https://github.com/acme/payments-core.git"
    monkeypatch.setattr(history.source, "clone_url", lambda: url)
    history.land(1)
    kept = kept_clone(tmp_path)
    kept.parent.mkdir(parents=True)
    git_repo.commit({"a.txt": "one\n"}, "one")
    subprocess.run(
        ["git", "clone", "-q", "--no-hardlinks", str(git_repo.path), str(kept)], check=True
    )
    subprocess.run(["git", "-C", str(kept), "remote", "set-url", "origin", url], check=True)
    monkeypatch.setenv(PIPE_TOKEN_VAR, PIPE_TOKEN)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a", "acme/payments-core", auth={"method": "token", "token_env": PIPE_TOKEN_VAR}
            )
        ],
    )
    fake_providers(monkeypatch, {"a": history.source})
    fetches: list[tuple[str, Path, dict[str, Any]]] = []
    clones: list[tuple[str, Path, dict[str, Any]]] = []
    monkeypatch.setattr(
        clone_cache, "fetch", lambda *a, **kw: fetches.append((a[0], a[1], dict(kw)))
    )
    monkeypatch.setattr(git, "clone", lambda *a, **kw: clones.append((a[0], a[1], dict(kw))))
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([]))

    assert main(["collect", "--config", str(config)]) == 0

    # the recorded fetch never runs, so the candidate is rejected at its checkout: it did
    # reach the clone
    assert fetches == [(url, kept, {"credential_env": PIPE_TOKEN_VAR})]
    assert [call[0] for call in clones] == [
        str(kept)
    ]  # the candidate's, and it needs no credential
    assert clones[0][2] == {}
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert PIPE_TOKEN.encode() not in path.read_bytes(), path
    out = capsys.readouterr()
    assert PIPE_TOKEN not in out.out + out.err


def test_a_remote_that_cannot_be_reached_leaves_the_kept_clone_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # A run clones the remote once and keeps the clone. The remote is then gone when the
    # next run comes: the run ends as the source's error, nothing is written for the pull
    # that landed, and the clone it kept is neither replaced nor removed. With the remote
    # back, the run after that fetches into it and records the pull.
    history = served_over_a_transport(git_repo)
    history.land(1)
    remote = history.source._clone_url
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    clones: list[str] = []
    real = git.clone
    real = git.clone

    def counted(url: str, *args: Any, **kwargs: Any) -> None:
        clones.append(url)
        real(url, *args, **kwargs)

    monkeypatch.setattr(git, "clone", counted)
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(1), *good(2)]))
    kept = kept_clone(tmp_path)

    assert main(["collect", "--config", str(config)]) == 0
    made = kept.stat().st_ino
    history.land(2)
    away = git_repo.path.with_name("repo-away")
    git_repo.path.rename(away)
    try:
        code, said = run_quietly(["collect", "--config", str(config)])
    finally:
        away.rename(git_repo.path)
    assert kept.stat().st_ino == made
    assert code == 2 and "git fetch failed" in said, (code, said)
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_record(TASK.format(2)) is None
        assert catalog.get_decision(TASK.format(2)) is None

    assert main(["collect", "--config", str(config)]) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert [catalog.get_record(TASK.format(number)) is not None for number in (1, 2)] == [
            True,
            True,
        ]
    assert clones.count(remote) == 1


def run_quietly(argv: list[str]) -> tuple[int, str]:
    """``assay``'s exit code for ``argv``, with what it printed, kept from pytest's capture."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(argv)
    return code, out.getvalue()


def test_a_fetch_that_fails_is_raised_and_the_clone_stays(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    git_repo.commit({"a.txt": "one\n"}, "one")
    kept = tmp_path / "kept"
    url = git_repo.path.as_uri()
    clone_cache.clone_up_to_date(url, kept)
    away = git_repo.path.with_name("repo-away")
    git_repo.path.rename(away)
    try:
        with pytest.raises(GitError) as raised:
            clone_cache.clone_up_to_date(url, kept)
    finally:
        away.rename(git_repo.path)

    assert str(raised.value).startswith("git fetch failed"), str(raised.value)
    assert whole(kept)


def a_run_over_one_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> tuple[Path, Path]:
    """A config for one source reached over a transport with one pull landed, whose first
    run is over: the config, and the directory the source's clone is kept in."""
    history = served_over_a_transport(git_repo)
    history.land(1)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/payments-core")],
        retention={"clone_cache": "1h"},
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    return config, kept_clone(tmp_path)


def dated(kept: Path, seconds_ago: float) -> None:
    was = time.time() - seconds_ago
    os.utime(kept, (was, was))


@pytest.mark.parametrize(
    ("hours_untouched", "kept_after"),
    [
        (0.5, True),  # reached by a run within the retention: kept
        (2, False),  # no run has reached the source for longer than the retention
    ],
)
def test_a_kept_clone_untouched_for_longer_than_the_retention_is_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    hours_untouched: float,
    kept_after: bool,
) -> None:
    config, kept = a_run_over_one_source(tmp_path, monkeypatch, git_repo)
    dated(kept, hours_untouched * 3600)

    assert main(["collect", "--config", str(config)]) == 0  # nothing new to take

    assert kept.is_dir() == kept_after


def test_a_run_that_reaches_a_source_dates_its_kept_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # The date of a kept clone is when a run last reached its source, whether or not that
    # run had a candidate: a collector that runs hourly keeps the clone of a quiet source.
    config, kept = a_run_over_one_source(tmp_path, monkeypatch, git_repo)
    dated(kept, 30 * 60)
    since = time.time()

    assert main(["collect", "--config", str(config)]) == 0

    assert kept.stat().st_mtime >= since


def test_clone_caches_live_in_one_directory_of_the_catalog_under_the_temporary_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Beside the run's scratch directory, so that a candidate's clone of a cache links its
    # objects; in a directory named for the catalog alone, so that two catalogs (two runs,
    # each alone in its own) keep nothing of each other's.
    real = clone_cache_root_on_the_machine
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "system"))
    (tmp_path / "system").mkdir()  # the system's temporary directory
    one = tmp_path / "catalogs" / "one"
    one.mkdir(parents=True)
    alias = tmp_path / "catalogs" / "alias"
    alias.symlink_to(one, target_is_directory=True)

    root = real(one)

    assert root is not None
    assert root.parent == tmp_path / "system" / f"assay-collect-cache-{os.getuid()}"
    assert real(one) == root and real(alias) == root
    assert real(tmp_path / "catalogs" / "two") != root


def test_a_clone_cache_is_named_for_its_source_and_stays_inside_the_catalog_directory(
    tmp_path: Path,
) -> None:
    under = tmp_path / "clone-caches"
    assert kept_clone(tmp_path, "payments") == under / "payments"
    odd = kept_clone(tmp_path, "../elsewhere")
    assert odd.parent == under and odd.name == hashlib.sha256(b"../elsewhere").hexdigest()
    assert kept_clone(tmp_path, "a/b") != odd


def test_a_kept_clone_is_brought_up_to_date_once_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # A run takes four candidates together off the source's kept clone, which an earlier
    # run made. The first candidate that needs it brings it up to date and the others find
    # it brought: the remote is asked once, whatever the number of candidates.
    history = served_over_a_transport(git_repo)
    for number in range(1, 7):
        history.land(number)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/payments-core")],
        max_pulls_per_run=2,
        concurrency={"candidates_per_source": 4, "containers": 8},
    )
    fake_providers(monkeypatch, {"a": history.source})
    fetches: list[str] = []
    real = clone_cache.fetch

    def counted(url: str, *args: Any, **kwargs: Any) -> None:
        fetches.append(url)
        real(url, *args, **kwargs)

    monkeypatch.setattr(clone_cache, "fetch", counted)
    monkeypatch.setattr(
        registry, "_RUNNER", lambda: FakeTestRunner([*good(1), *good(2), *good(3), *good(4)])
    )

    assert main(["collect", "--config", str(config)]) == 0  # two pulls, and the clone made
    without_limit = write_config(
        tmp_path,
        [source_entry("a", "acme/payments-core")],
        concurrency={"candidates_per_source": 4, "containers": 8},
    )
    assert main(["collect", "--config", str(without_limit)]) == 0  # four, off the kept clone

    assert len(fetches) == 1, fetches
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.known_task_ids("a") == tuple(TASK.format(number) for number in range(1, 7))


def the_real_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Stand the real directory of clone caches back in, under the test's own temporary
    directory in the place of the system's."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "system"))
    monkeypatch.setattr(clone_cache, "clone_cache_root", clone_cache_root_on_the_machine)


def test_a_link_where_a_clone_is_kept_is_not_followed(tmp_path: Path, git_repo: GitRepo) -> None:
    # Where a run keeps its clone of a source stands a link to another clone of the same
    # remote, whole. The run removes the link and makes a clone of its own in its place:
    # the clone the link named is not fetched into.
    git_repo.commit({"a.txt": "one\n"}, "one")
    url = git_repo.path.as_uri()
    elsewhere = tmp_path / "elsewhere"
    clone_cache.clone_up_to_date(url, elsewhere)
    kept = tmp_path / "kept"
    kept.symlink_to(elsewhere, target_is_directory=True)
    newest = git_repo.commit({"b.txt": "two\n"}, "two")

    clone_cache.clone_up_to_date(url, kept)

    assert not kept.is_symlink() and whole(kept)
    assert kept.resolve() != elsewhere.resolve()
    assert remote_branch(elsewhere, "main") != newest, "the clone the link named was fetched"
    assert remote_branch(kept, "main") == newest


def test_the_directory_of_kept_clones_is_for_the_run_s_account_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # A kept clone holds a repository that may be private. The directories it is kept in —
    # this account's under the system's temporary directory, and the catalog's inside it —
    # are made with no access for any other account, as a run's scratch directory is.
    the_real_directory(monkeypatch, tmp_path)
    (tmp_path / "system").mkdir()
    history = served_over_a_transport(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    assert main(["collect", "--config", str(config)]) == 0

    kept = kept_clone(tmp_path)
    assert (kept / ".git").is_dir()
    for made in (kept.parent, kept.parent.parent):  # the catalog's directory, the account's
        mode = stat.S_IMODE(made.stat().st_mode)
        assert mode & 0o077 == 0, oct(mode)


@pytest.mark.parametrize("standing", ["a link", "a file"])
def test_nothing_is_kept_where_something_else_stands_in_the_way_of_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, standing: str
) -> None:
    # The directory of kept clones goes under the system's temporary directory, which other
    # accounts may write in. Where what stands in the place of this account's directory is
    # not a directory of this account's — a link, a file — no clone is kept: each run clones
    # the remote as before, and nothing is written wherever a link points.
    the_real_directory(monkeypatch, tmp_path)
    (tmp_path / "system").mkdir()
    made = clone_cache_root_on_the_machine(tmp_path / "catalog")
    assert made is not None
    in_the_way = made.parent  # this account's directory, made a moment ago
    shutil.rmtree(in_the_way)
    if standing == "a link":
        in_the_way.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    else:
        in_the_way.write_text("not a directory\n", encoding="utf-8")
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

    assert clones.count(remote) == 2  # each run took the whole repository again
    assert not (tmp_path / "elsewhere").exists()
    if standing == "a link":
        assert in_the_way.is_symlink()
    else:
        assert in_the_way.read_text(encoding="utf-8") == "not a directory\n"


def test_nothing_is_kept_in_the_directory_of_another_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The account's directory of clone caches is used only where it is this account's own.
    # One that stands there already and belongs to another account — the system's temporary
    # directory is one any account may write in — is never written in, and no clone is kept.
    # The run's account is the one os.getuid() names: the directory here stands as another
    # account's because its owner is not the one it names from here on.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "system"))
    (tmp_path / "system").mkdir()
    theirs = tmp_path / "system" / f"assay-collect-cache-{os.getuid() + 1}"
    theirs.mkdir()
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)

    root = clone_cache_root_on_the_machine(tmp_path / "catalog")

    assert root is None
    assert list(theirs.iterdir()) == []  # nothing was made in it


def test_a_kept_clone_that_cannot_be_made_over_ends_as_a_clone_that_cannot_be_made(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    # The kept clone is one of another repository, so it is to be removed and the source's
    # cloned afresh in its place — and it cannot be removed. What could not be made over is
    # not fetched into all the same: the clone that cannot be made ends the call, naming
    # itself, as a clone of the remote that cannot be made does.
    if os.geteuid() == 0:
        pytest.skip("root removes anything, whatever the mode bits say")
    git_repo.commit({"old.txt": "the old repository\n"}, "old")
    other = another_repository(tmp_path / "other")
    kept = tmp_path / "kept"
    clone_cache.clone_up_to_date(git_repo.path.as_uri(), kept)
    kept.chmod(0o500)  # nothing directly inside can be removed from now on
    try:
        with pytest.raises(GitError) as raised:
            clone_cache.clone_up_to_date(other.path.as_uri(), kept)
    finally:
        with contextlib.suppress(OSError):
            kept.chmod(0o700)

    assert str(raised.value).startswith("git clone failed"), str(raised.value)
    assert str(kept) in str(raised.value)


def test_a_stale_clone_that_cannot_be_removed_stops_neither_the_run_nor_the_removal_of_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Retention is housekeeping. A kept clone that no run can remove is left where it is, the
    # run goes on, and the stale clones beside it go all the same.
    if os.geteuid() == 0:
        pytest.skip("root removes anything, whatever the mode bits say")
    config, kept = a_run_over_one_source(tmp_path, monkeypatch, git_repo)
    other = kept.with_name("another-source")
    other.mkdir()
    dated(kept, 2 * 3600)
    dated(other, 2 * 3600)
    kept.chmod(0o500)  # nothing directly inside can be removed from now on
    try:
        assert main(["collect", "--config", str(config)]) == 0
    finally:
        with contextlib.suppress(OSError):
            kept.chmod(0o700)

    assert not other.exists(), "the stale clone beside it was kept"
    assert kept.is_dir(), "the clone that cannot be removed is gone"


def test_a_kept_clone_last_reached_exactly_the_retention_ago_has_lived_its_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # A clone is kept for the retention, no longer: one that a run last reached exactly that
    # long ago goes with the older ones. The clock is fixed, so that "exactly" is exact.
    config, kept = a_run_over_one_source(tmp_path, monkeypatch, git_repo)
    noon = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: noon)
    an_hour_ago = int((noon - 3600) * 1_000_000_000)
    os.utime(kept, ns=(an_hour_ago, an_hour_ago))

    clone_cache.forget_stale_clone_caches(tmp_path / "catalog", timedelta(hours=1))

    assert not kept.exists()


def test_a_directory_of_kept_clones_that_cannot_be_looked_into_stops_not_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Retention is housekeeping. Where the directory of the catalog's kept clones cannot be
    # looked into, nothing is removed, and the run goes on: it brings its clone up to date
    # and keeps it, as ever.
    if os.geteuid() == 0:
        pytest.skip("root looks into anything, whatever the mode bits say")
    config, kept = a_run_over_one_source(tmp_path, monkeypatch, git_repo)
    dated(kept, 2 * 3600)
    kept.parent.chmod(0o300)  # walked into and written in from now on, never looked into
    try:
        assert main(["collect", "--config", str(config)]) == 0
    finally:
        with contextlib.suppress(OSError):
            kept.parent.chmod(0o700)

    assert kept.is_dir(), "the clone is gone, from a directory nothing could be seen in"


def test_a_run_that_fails_as_it_forgets_stale_clones_lets_the_catalog_s_lease_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # The run takes the catalog's lease before it forgets the stale clones. Whatever ends the
    # run between that and a source's own release lets the lease go: a failure there is not to
    # hold the catalog until the lease's time is over.
    config, _ = a_run_over_one_source(tmp_path, monkeypatch, git_repo)

    def failing(*_: object) -> None:
        raise OSError("the directory of kept clones cannot be looked into")

    monkeypatch.setattr(run, "forget_stale_clone_caches", failing)
    with pytest.raises(OSError, match="cannot be looked into"):
        main(["collect", "--config", str(config)])

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.lease_holder() is None


@pytest.mark.parametrize(
    ("url", "a_path"),
    [
        ("/srv/repos/r.git", True),
        ("../repos/r.git", True),
        ("https://github.com/o/r.git", False),
        ("ssh://git@example.com/o/r.git", False),
        ("git@example.com:o/r.git", False),  # scp-like: a host before the colon, no scheme
        ("file:///srv/repos/r.git", False),  # a transport, though it names this machine
    ],
)
def test_whether_a_clone_url_names_a_path_on_this_machine(url: str, a_path: bool) -> None:
    # A clone by a path links the remote's objects, and a run keeps no clone of it. Every
    # other name takes them over a transport, an scp-like address included: a colon before
    # the first slash.
    assert clone_cache.is_a_path(url) is a_path


# --- the calls a kept clone makes ---------------------------------------------------------------

A_CALL = list[tuple[list[str], dict[str, Any]]]


def test_a_fetch_into_a_kept_clone_is_lent_the_credential_for_that_call_alone(
    git_calls: A_CALL,
    fake_git: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A kept clone is brought up to date by a fetch, and a private one needs the credential
    # for it as its clone did: the helper configured for the URL's host, and the token's
    # variable, for that one call and no call after it. The test begins with no name
    # remembered, as a run that lent nothing yet: the fetch remembers it itself.
    fake_git()
    monkeypatch.setenv(HELPER_VAR, HELPER_TOKEN)
    monkeypatch.setattr(git, "_CREDENTIAL_ENVS", set())
    mark = len(git_calls)

    clone_cache.fetch(
        "https://github.com/acme/repo.git", tmp_path / "clone", credential_env=HELPER_VAR
    )
    git.checkout(tmp_path / "clone", FULL_40)

    ours = git_calls[mark:]
    assert len(ours) == 2
    fetch_argv, fetch_kwargs = ours[0]
    assert fetch_argv == [
        "git",
        "-C",
        str(tmp_path / "clone"),
        "fetch",
        "--quiet",
        "--prune",
        "origin",
    ]
    fetch_env = fetch_kwargs["env"]
    assert fetch_env.get("GIT_CONFIG_COUNT") == "2"
    assert fetch_env.get("GIT_CONFIG_KEY_0") == "credential.helper"
    assert fetch_env.get("GIT_CONFIG_VALUE_0") == (
        f"!{sys.executable} -m assay.credential_helper {HELPER_VAR} --host github.com"
    )
    assert fetch_env.get(HELPER_VAR) == HELPER_TOKEN  # the fetch's helper answers from it
    assert fetch_env["GIT_TERMINAL_PROMPT"] == "0"
    assert HELPER_TOKEN not in " ".join(fetch_argv)  # the token rides the environment, not argv
    checkout_env = ours[1][1]["env"]
    assert "GIT_CONFIG_COUNT" not in checkout_env
    assert HELPER_VAR not in checkout_env


def test_a_fetch_into_a_kept_clone_keeps_its_maintenance_out_of_the_background(
    git_calls: A_CALL, fake_git: Callable[..., Path], tmp_path: Path
) -> None:
    # Git would leave a fetch's maintenance to run on in the background, while candidates
    # clone from the kept clone. The call turns it off, through git's environment.
    fake_git()
    mark = len(git_calls)

    clone_cache.fetch("https://github.com/acme/repo.git", tmp_path / "clone")

    argv, kwargs = git_calls[mark]
    assert argv == ["git", "-C", str(tmp_path / "clone"), "fetch", "--quiet", "--prune", "origin"]
    assert (kwargs["env"].get("GIT_CONFIG_COUNT")) == "1"
    assert (kwargs["env"].get("GIT_CONFIG_KEY_0")) == "gc.autoDetach"
    assert (kwargs["env"].get("GIT_CONFIG_VALUE_0")) == "false"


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
            clone_cache.clone_up_to_date(url, tmp_path / "clone", credential_env=HELPER_VAR)

        error = raised(attempt, ValueError)
        assert calls == []
        assert "host" in str(error)
        assert url not in str(error)
        assert not (tmp_path / "clone").exists()


def test_a_clone_made_over_a_kept_clone_is_lent_the_credential_as_any_clone(
    tmp_path: Path,
    git_calls: A_CALL,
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

    clone_cache.clone_up_to_date(
        "https://github.com/acme/repo.git", kept, credential_env=HELPER_VAR
    )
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

    clone_cache.clone_up_to_date(url, kept)

    assert log.read_text().splitlines() == [
        f"-C {kept} remote get-url origin",
        f"clone --quiet -- {url} {kept}",
    ]
