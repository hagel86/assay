"""Workspace layout, patch filtering, tree staging, runner handoff, and cleanup of Grader.grade."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from test_eval_grader import _base_and_task, _InspectingRunner, _report_json

from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.types import GradingSpec
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome


def _ok_log() -> str:
    return _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )


def test_a_missing_nested_workdir_is_created_with_its_parents_and_left_empty(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "missing_a" / "missing_b" / "grade_work"
    runner = FakeTestRunner([(0, _ok_log())])

    grade = Grader(runner).grade(task, base, "", workdir=workdir)

    assert grade.outcome is Outcome.PASSED, grade
    assert workdir.is_dir(), f"expected nested workdir {workdir} to be created"
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_an_existing_workdir_is_accepted_without_error(tmp_path: Path) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "existing_work"
    workdir.mkdir()
    runner = FakeTestRunner([(0, _ok_log())])

    grade = Grader(runner).grade(task, base, "", workdir=workdir)

    assert grade.outcome is Outcome.PASSED, grade
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_the_runner_receives_a_grade_prefixed_work_tree_inside_workdir_and_it_is_removed(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "grade_root"
    existed_during_run: list[bool] = []

    class _CheckingRunner(FakeTestRunner):
        def run(
            self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
        ) -> tuple[int, str]:
            existed_during_run.append(tree.is_dir() and (tree / "app.py").is_file())
            return super().run(image_digest, tree, test_cmd, timeout)

    timeout = timedelta(minutes=7)
    runner = _CheckingRunner([(0, _ok_log())])

    grade = Grader(runner, config=GradingSpec(timeout=timeout)).grade(
        task, base, "", workdir=workdir
    )

    assert grade.outcome is Outcome.PASSED, grade
    assert existed_during_run == [True], "expected staged work tree to exist during run"
    assert len(runner.calls) == 1, runner.calls
    call = runner.calls[0]
    assert call.image_digest == task.image, call
    assert call.test_cmd == task.test_cmd, call
    assert call.timeout == timeout, call
    assert call.tree.name == "work", f"expected 'work' tree leaf, got {call.tree.name!r}"
    assert call.tree.parent.name.startswith("grade-"), (
        f"expected 'grade-' scratch prefix, got {call.tree.parent.name!r}"
    )
    assert call.tree.parent.parent == workdir, (
        f"expected scratch parent {workdir.name!r}, got {call.tree.parent.parent.name!r}"
    )
    assert not call.tree.parent.exists(), f"scratch dir {call.tree.parent.name!r} was not removed"
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_the_default_docker_process_receives_the_staged_work_tree_command_and_timeout(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "docker_work"
    seen: list[tuple[list[str], float, bool]] = []

    def fake_proc(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env
        args = list(argv)
        mount = args[args.index("-v") + 1]
        mounted_tree = Path(mount.removesuffix(":/work"))
        seen.append((args, timeout, mounted_tree.is_dir()))
        return (0, _ok_log(), "")

    grade = Grader(process=fake_proc, config=GradingSpec(timeout=timedelta(minutes=9))).grade(
        task, base, "", workdir=workdir
    )

    assert grade.outcome is Outcome.PASSED, grade
    assert len(seen) == 1, seen
    argv, timeout, tree_existed = seen[0]
    assert timeout == 540.0, timeout
    assert tree_existed is True, "expected mounted grading tree to exist during process call"
    mount = argv[argv.index("-v") + 1]
    assert mount.endswith(":/work"), mount
    mounted_tree = Path(mount.removesuffix(":/work"))
    assert mounted_tree.name == "work", f"expected 'work' tree leaf, got {mounted_tree.name!r}"
    assert mounted_tree.parent.name.startswith("grade-"), (
        f"expected 'grade-' scratch prefix, got {mounted_tree.parent.name!r}"
    )
    assert mounted_tree.parent.parent == workdir, (
        f"expected scratch parent {workdir.name!r}, got {mounted_tree.parent.parent.name!r}"
    )
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none", argv
    assert task.image in argv, argv
    assert argv[-len(task.test_cmd) :] == list(task.test_cmd), argv
    assert not mounted_tree.parent.exists(), (
        f"scratch dir {mounted_tree.parent.name!r} was not removed"
    )
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_configured_test_paths_replace_the_default_test_path_filter(tmp_path: Path) -> None:
    base, task = _base_and_task(tmp_path)
    final = tmp_path / "agent_custom"
    shutil.copytree(base, final)
    (final / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (final / "checks").mkdir()
    (final / "checks" / "verify.py").write_text("assert True\n", encoding="utf-8")
    (final / "tests" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")

    extracted = extract_patch(base, final)
    assert isinstance(extracted, Extracted), extracted

    runner = _InspectingRunner([(0, _ok_log())])
    grade = Grader(runner, config=GradingSpec(test_paths=("checks/**",))).grade(
        task, base, extracted.patch, workdir=tmp_path / "w_custom"
    )

    assert grade.outcome is Outcome.PASSED, grade
    assert grade.flags == ("tests_modified",), grade.flags
    assert grade.dropped_test_paths == ("checks/verify.py",), grade.dropped_test_paths
    snap = runner.snapshots[0]
    assert "checks/verify.py" not in snap, snap
    assert snap["tests/extra.py"] == "VALUE = 1\n", snap
    assert "return a + b" in snap["app.py"], snap


def test_symlinks_in_the_base_tree_stay_symlinks_in_the_grading_tree(tmp_path: Path) -> None:
    base, task = _base_and_task(tmp_path)
    (base / "alias.py").symlink_to("app.py")
    (base / "dangling.py").symlink_to("no_such_target.py")
    observed: list[tuple[bool, str | None, bool, str | None]] = []

    class _SymlinkRunner(FakeTestRunner):
        def run(
            self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
        ) -> tuple[int, str]:
            alias = tree / "alias.py"
            dangling = tree / "dangling.py"
            observed.append(
                (
                    alias.is_symlink(),
                    os.readlink(alias) if alias.is_symlink() else None,
                    dangling.is_symlink(),
                    os.readlink(dangling) if dangling.is_symlink() else None,
                )
            )
            return super().run(image_digest, tree, test_cmd, timeout)

    runner = _SymlinkRunner([(0, _ok_log())])
    grade = Grader(runner).grade(task, base, "", workdir=tmp_path / "w_sym")

    assert grade.outcome is Outcome.PASSED, grade
    assert observed == [(True, "app.py", True, "no_such_target.py")], (
        f"expected base tree symlinks to stay symlinks, got {observed}"
    )


def test_the_git_directory_is_stripped_from_the_grading_tree(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    _, task = _base_and_task(tmp_path)
    git_repo.commit(
        {
            "app.py": "def add(a, b):\n    return a - b\n",
            "tests/test_app.py": "from app import add\ndef test_p2p():\n    assert True\n",
        },
        message="base",
    )
    assert (git_repo.path / ".git").is_dir()
    seen_entries: list[list[str]] = []

    class _GitCheckRunner(FakeTestRunner):
        def run(
            self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
        ) -> tuple[int, str]:
            seen_entries.append(sorted(os.listdir(tree)))
            return super().run(image_digest, tree, test_cmd, timeout)

    runner = _GitCheckRunner([(0, _ok_log())])
    grade = Grader(runner).grade(task, git_repo.path, "", workdir=tmp_path / "w_git")

    assert grade.outcome is Outcome.PASSED, grade
    assert len(seen_entries) == 1, seen_entries
    assert ".git" not in seen_entries[0], f".git leaked into grading tree: {seen_entries[0]}"
    assert (git_repo.path / ".git").is_dir(), "base_tree .git must remain intact"


def test_the_git_directory_is_stripped_by_exact_lowercase_name(
    tmp_path: Path, git_repo: GitRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, task = _base_and_task(tmp_path)
    git_repo.commit(
        {
            "app.py": "def add(a, b):\n    return a - b\n",
            "tests/test_app.py": "from app import add\ndef test_p2p():\n    assert True\n",
        },
        message="base",
    )
    real_rmtree = shutil.rmtree

    def case_sensitive_rmtree(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        ignore = bool(args[0]) if args else bool(kwargs.get("ignore_errors", False))
        if target.parent.is_dir() and target.name not in os.listdir(target.parent):
            if ignore:
                return
            raise FileNotFoundError(target)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", case_sensitive_rmtree)
    seen_entries: list[list[str]] = []

    class _GitCheckRunner(FakeTestRunner):
        def run(
            self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
        ) -> tuple[int, str]:
            seen_entries.append(sorted(os.listdir(tree)))
            return super().run(image_digest, tree, test_cmd, timeout)

    workdir = tmp_path / "w_git_case"
    runner = _GitCheckRunner([(0, _ok_log())])
    grade = Grader(runner).grade(task, git_repo.path, "", workdir=workdir)

    assert grade.outcome is Outcome.PASSED, grade
    assert len(seen_entries) == 1, seen_entries
    assert ".git" not in seen_entries[0], (
        f".git was not removed by exact lowercase name: {seen_entries[0]}"
    )
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_cleanup_succeeds_even_when_the_scratch_directory_is_already_gone(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "w_gone"

    class _RemovingRunner(FakeTestRunner):
        def run(
            self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
        ) -> tuple[int, str]:
            shutil.rmtree(tree.parent)
            return super().run(image_digest, tree, test_cmd, timeout)

    runner = _RemovingRunner([(0, _ok_log())])
    grade = Grader(runner).grade(task, base, "", workdir=workdir)

    assert grade.outcome is Outcome.PASSED, grade
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_cleanup_removes_the_scratch_directory_when_the_runner_raises(tmp_path: Path) -> None:
    base, task = _base_and_task(tmp_path)
    workdir = tmp_path / "w_err"
    runner = FakeTestRunner([RuntimeError("unexpected runner crash")])

    with pytest.raises(RuntimeError, match="unexpected runner crash"):
        Grader(runner).grade(task, base, "", workdir=workdir)

    assert len(runner.calls) == 1, runner.calls
    assert not runner.calls[0].tree.parent.exists(), "scratch dir survived runner exception"
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"
