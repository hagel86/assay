"""The repositories the tests build to take a patch from: committed, and at once copied, and
the copy is what ``extract_patch`` is given beside the repository. What git leaves in a
repository after a commit is not the copy's to take."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import test_cli_eval
import test_eval_docker_egress_docker
import test_eval_run
import test_eval_smoke
import test_eval_trial


class _MaintenanceAtWork:
    """What a commit of git 2.56 leaves behind, the runner's git: its maintenance goes on in the
    background, and its lock stands in the repository for some milliseconds after the commit
    has returned. Here for certain: after each ``git commit`` the lock is made, and it is taken
    away the moment a copy of the repository has listed its ``.git/objects``: listed, and gone
    before it is copied."""

    def __init__(self, where: Path, copy: str) -> None:
        self.listed = where / copy / ".git" / "objects"
        self.locks: list[Path] = []

    def hold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, makedirs = subprocess.run, os.makedirs

        def running(args: Any, *rest: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            finished = run(args, *rest, **kwargs)
            if isinstance(args, list) and "commit" in args and "-C" in args:
                where = Path(str(args[args.index("-C") + 1]))
                lock = where / ".git" / "objects" / "maintenance.lock"
                # Git takes its lock by making the file and leaves one it finds there alone;
                # one of its own still standing is waited for.
                for _ in range(5000):
                    try:
                        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                    except FileExistsError:
                        time.sleep(0.001)
                    else:
                        break
                self.locks.append(lock)
            return finished

        def making(path: Any, *rest: Any, **kwargs: Any) -> Any:
            if self.locks and Path(path) == self.listed:
                self.locks[-1].unlink(missing_ok=True)
            return makedirs(path, *rest, **kwargs)

        monkeypatch.setattr(subprocess, "run", running)
        monkeypatch.setattr(os, "makedirs", making)

    def let_go(self) -> None:
        for lock in self.locks:
            lock.unlink(missing_ok=True)


# Each helper that commits a repository and copies it at once, and the name of the copy.
_HELPERS: dict[str, tuple[Callable[[Path], Any], str]] = {
    "the run": (lambda tmp_path: test_eval_run._seed_env(tmp_path, n_tasks=1), "with_tests"),
    "the command line": (
        lambda tmp_path: test_cli_eval._seed_catalog_and_trees(tmp_path, n_tasks=1),
        "with_tests",
    ),
    "the smoke run": (test_eval_smoke._repo, "with_test"),
    "a trial": (test_eval_trial._make_repo_and_task, "with_tests"),
    "the egress trial": (
        lambda tmp_path: test_eval_docker_egress_docker._tiny_task(tmp_path, "python:3.12-slim"),
        "with_tests",
    ),
}


@pytest.mark.parametrize(("build", "copy"), list(_HELPERS.values()), ids=list(_HELPERS))
def test_a_repository_is_copied_while_git_is_still_at_work_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[Path], Any], copy: str
) -> None:
    work = _MaintenanceAtWork(tmp_path, copy)
    work.hold(monkeypatch)
    try:
        build(tmp_path)
    finally:
        work.let_go()
    assert (tmp_path / copy / "app.py").is_file()
