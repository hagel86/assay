"""A directory an agent, a command or a run before left closed to its owner: an attempt's
directories are opened again wherever one is taken away or copied over — where the trial's
work tree is made, where the tree is taken back from a sandbox, where a tree is landed, and
at the end of the trial, so the trial's directory is really gone and its next run finds
nothing. A trial without a setup command and one with it are treated alike, and what cannot
be opened — a directory of another user's — is left as it is. Nothing here spends a token,
starts a container or uses the network."""

from __future__ import annotations

import io
import os
import stat
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_eval_setup_trial import _agent, _ran, _trial
from test_eval_trial import _config, _make_repo_and_task, _pass_log, _setup_trial, _step_ok

from assay.catalog.store import FileCatalog
from assay.eval import setup
from assay.eval.grader import Grader
from assay.eval.sandbox.base import ExecResult, SandboxError
from assay.eval.sandbox.openshell_backend import OpenShellBackend
from assay.eval.trees import open_again
from assay.eval.trial import TrialError, execute_trial
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome


def _reopen(place: Path) -> None:
    """Every directory under ``place`` opened again, so that a trial's failure leaves nothing
    behind the temp root cannot take away."""
    if not place.exists():
        return
    os.chmod(place, 0o700)
    for root, dirs, _files in os.walk(place):
        for name in dirs:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass


def _closed(place: Path) -> None:
    """``place`` made, given a file, and closed to its owner."""
    place.mkdir(parents=True)
    (place / "made.txt").write_text("made\n", encoding="utf-8")
    os.chmod(place, 0o000)


def _grader() -> Grader:
    return Grader(FakeTestRunner([(0, _pass_log())]))


@contextmanager
def _plain(tmp_path: Path) -> Iterator[tuple[Any, Any, Any, Path, Any]]:
    """A trial of the first arm over the task, with no setup command: its trees, its task,
    its config, the work directory of its trials and the trial's row."""
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)
    with FileCatalog(tmp_path / "cat") as cat:
        _store, trial = _setup_trial(cat)
        yield trees, task, cfg, Path(cfg.workdir), trial


def _ends_as_it_ends(
    tmp_path: Path,
    trees: Any,
    task: Any,
    cfg: Any,
    work: Path,
    trial: Any,
    sandbox: FakeBackend,
) -> None:
    """The trial run, whatever comes of it: an agent's own closed directory can end the
    trial's reading of its tree, and how the trial answers is not what is held here."""
    try:
        execute_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            sandbox,
            trees,
            _grader(),
            cfg,
            workdir=work,
        )
    except TrialError:
        pass


def test_an_agent_s_closed_directory_leaves_the_trial_s_directory_taken_away(
    tmp_path: Path,
) -> None:
    with _plain(tmp_path) as (trees, task, cfg, work, trial):

        def closes(work_tree: Path) -> None:
            _closed(work_tree / "gen")

        sandbox = FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "done\n", "", False, 0.2), closes)]
        )
        trial_dir = work / "trials" / trial.trial_id
        try:
            _ends_as_it_ends(tmp_path, trees, task, cfg, work, trial, sandbox)
            if trial_dir.exists():
                # The mode is to be what blocked the taking away: where it blocks nothing,
                # the fixture did not take, and the test says so instead of passing.
                left = [
                    Path(root) / name
                    for root, dirs, _files in os.walk(trial_dir)
                    for name in dirs
                    if stat.S_IMODE((Path(root) / name).stat().st_mode) == 0o000
                ]
                assert left, "the fixture did not take: nothing closed was left behind"
                with pytest.raises(PermissionError):
                    os.listdir(left[0])
            assert not trial_dir.exists()
        finally:
            _reopen(work / "trials")


def test_a_work_tree_a_run_before_left_closed_is_copied_over(tmp_path: Path) -> None:
    with _plain(tmp_path) as (trees, task, cfg, work, trial):
        _closed(work / "trials" / trial.trial_id / "attempt-0" / "work" / "gen")
        trial_dir = work / "trials" / trial.trial_id
        try:
            with pytest.raises(PermissionError):
                os.listdir(work / "trials" / trial.trial_id / "attempt-0" / "work" / "gen")

            said = execute_trial(
                trial,
                task,
                cfg.arms[0],
                FakeAdapter(script=[_step_ok()]),
                FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
                trees,
                _grader(),
                cfg,
                workdir=work,
            )

            assert said.outcome is Outcome.PASSED
            assert not trial_dir.exists()
        finally:
            _reopen(work / "trials")


def test_a_tree_a_run_before_left_closed_is_taken_over(tmp_path: Path) -> None:
    with _plain(tmp_path) as (trees, task, cfg, work, trial):
        _closed(work / "trials" / trial.trial_id / "attempt-0" / "out" / "gen")
        trial_dir = work / "trials" / trial.trial_id
        try:
            with pytest.raises(PermissionError):
                os.listdir(work / "trials" / trial.trial_id / "attempt-0" / "out" / "gen")

            said = execute_trial(
                trial,
                task,
                cfg.arms[0],
                FakeAdapter(script=[_step_ok()]),
                FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
                trees,
                _grader(),
                cfg,
                workdir=work,
            )

            assert said.outcome is Outcome.PASSED
            assert not trial_dir.exists()
        finally:
            _reopen(work / "trials")


def test_a_second_trial_of_the_same_attempt_succeeds(tmp_path: Path) -> None:
    with _plain(tmp_path) as (trees, task, cfg, work, trial):

        def closes(work_tree: Path) -> None:
            _closed(work_tree / "gen")

        first = FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "done\n", "", False, 0.2), closes)]
        )
        trial_dir = work / "trials" / trial.trial_id
        try:
            _ends_as_it_ends(tmp_path, trees, task, cfg, work, trial, first)

            said = execute_trial(
                trial,
                task,
                cfg.arms[0],
                FakeAdapter(script=[_step_ok()]),
                FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
                trees,
                _grader(),
                cfg,
                workdir=work,
            )

            assert said.outcome is Outcome.PASSED
            assert not trial_dir.exists()
        finally:
            _reopen(work / "trials")


def test_a_work_tree_left_closed_is_copied_over_with_a_setup_command_as_before(
    tmp_path: Path,
) -> None:
    with _trial(tmp_path) as (trees, task, cfg, store, cat, trial):
        closed = tmp_path / "work" / "trials" / trial.trial_id / "attempt-0" / "work" / "gen"
        _closed(closed)
        try:
            with pytest.raises(PermissionError):
                os.listdir(closed)

            outcome = setup.record_trial(
                store,
                cat,
                setup.execute_trial(
                    trial,
                    task,
                    cfg.arms[0],
                    FakeAdapter(script=[_step_ok()]),
                    FakeSetupBackend(script=[_ran(), _agent()]),
                    trees,
                    _grader(),
                    cfg,
                    workdir=tmp_path / "work",
                ),
            )

            assert outcome.outcome is Outcome.PASSED
        finally:
            _reopen(tmp_path / "work" / "trials")


def test_what_cannot_be_opened_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    (work / "theirs" / "closed").mkdir(parents=True)
    (work / "theirs" / "closed" / "x.txt").write_text("x\n", encoding="utf-8")
    os.chmod(work / "theirs" / "closed", 0o000)
    os.chmod(work, 0o000)
    chmod = os.chmod

    def cannot_set_theirs(path: Any, mode: int, **what: Any) -> None:
        if os.path.basename(path) == "theirs":
            raise PermissionError(13, "Operation not permitted", path)
        chmod(path, mode, **what)

    monkeypatch.setattr(os, "chmod", cannot_set_theirs)
    try:
        with pytest.raises(PermissionError):
            os.listdir(work)
        open_again(work)
    finally:
        monkeypatch.undo()
        # Theirs is left as it is, as the opening left it: only what the trial owns is put
        # back, so that a failure leaves nothing the temp root cannot take away.
        if work.exists():
            os.chmod(work, 0o700)
            for root, dirs, _files in os.walk(work):
                for name in dirs:
                    if name == "theirs":
                        continue
                    try:
                        os.chmod(os.path.join(root, name), 0o700)
                    except OSError:
                        pass

    assert stat.S_IMODE(work.stat().st_mode) == 0o700
    assert stat.S_IMODE((work / "theirs").stat().st_mode) == 0o755
    assert stat.S_IMODE((work / "theirs" / "closed").stat().st_mode) == 0o700


def test_a_staging_whose_directory_a_run_before_left_closed_is_taken_away(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    staging = dest.parent / f".{dest.name}.assay-incoming"
    _closed(staging / "gen")
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w:") as tar:
        said = b"tree\n"
        one = tarfile.TarInfo("README.md")
        one.size = len(said)
        tar.addfile(one, io.BytesIO(said))
    try:
        with pytest.raises(PermissionError):
            os.listdir(staging / "gen")

        OpenShellBackend._land(held.getvalue(), dest)

        assert dest.is_dir()
        assert sorted(one.name for one in dest.iterdir()) == ["README.md"]
        assert not staging.exists()
    finally:
        _reopen(dest.parent)


def test_each_branch_of_a_closed_tree_is_opened_whichever_is_read_first(tmp_path: Path) -> None:
    work = tmp_path / "work"
    _closed(work / "first")
    _closed(work / "second")

    open_again(work)

    assert stat.S_IMODE((work / "first").stat().st_mode) & 0o700 == 0o700
    assert stat.S_IMODE((work / "second").stat().st_mode) & 0o700 == 0o700


def test_a_link_to_a_directory_outside_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("kept\n", encoding="utf-8")
    os.chmod(outside, 0o500)
    work = tmp_path / "work"
    (work / "gen").mkdir(parents=True)
    (work / "gen" / "made.txt").write_text("made\n", encoding="utf-8")
    os.chmod(work / "gen", 0o000)
    (work / "elsewhere").symlink_to(outside, target_is_directory=True)
    try:
        open_again(work)

        assert stat.S_IMODE(work.stat().st_mode) & 0o700 == 0o700
        assert stat.S_IMODE((work / "gen").stat().st_mode) & 0o700 == 0o700
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
        assert [one.name for one in outside.iterdir()] == ["kept.txt"]
    finally:
        os.chmod(work / "gen", 0o700)
        os.chmod(work, 0o700)
        # The outside directory is reopened too, so that a pass leaves nothing the temp
        # root cannot take away.
        os.chmod(outside, 0o700)


def test_the_copy_of_the_base_tree_holds_its_links_as_links(tmp_path: Path) -> None:
    trees, task = _make_repo_and_task(tmp_path)
    (trees.base_tree(task) / "link").symlink_to("app.py")

    dest = tmp_path / "work" / "copy"
    trees.copy_for_trial(task, dest)

    assert (dest / "link").is_symlink()
    assert os.readlink(dest / "link") == "app.py"
    assert (dest / "app.py").is_file()


def test_a_plain_file_handed_over_is_left_alone(tmp_path: Path) -> None:
    file = tmp_path / "plain.txt"
    file.write_text("text\n", encoding="utf-8")
    os.chmod(file, 0o644)

    open_again(file)

    assert stat.S_IMODE(file.stat().st_mode) == 0o644


def test_a_landing_that_cannot_replace_says_where_it_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out"
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w:") as tar:
        said = b"tree\n"
        one = tarfile.TarInfo("README.md")
        one.size = len(said)
        tar.addfile(one, io.BytesIO(said))

    real_replace = Path.replace

    def replace_that_fails(self: Path, target: Any) -> Path:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(Path, "replace", replace_that_fails)
    with pytest.raises(SandboxError) as stuck:
        OpenShellBackend._land(held.getvalue(), dest)

    assert "cannot put the trial's tree where it goes" in str(stuck.value)
    assert real_replace is not None


def test_a_directory_removed_while_queued_is_skipped_and_the_later_one_still_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The walk keeps its queued paths on a stack, so of three branches the LAST is opened
    # first, then the middle, then the first. While the middle is being opened the hook
    # removes the first branch from disk — a queued path that is gone by its turn: the walk
    # must skip it and still open the branch queued after it.
    work = tmp_path / "work"
    for name in ("first", "middle", "late"):
        (work / name / "sub").mkdir(parents=True)
        (work / name / "sub" / "made.txt").write_text("made\n", encoding="utf-8")
    os.chmod(work / "first" / "sub", 0o000)

    real_scandir = os.scandir
    removed: list[Path] = []

    def scandir_and_remove_the_first(path: Any) -> Any:
        if path == work / "middle" and not removed:
            removed.append(path)
            os.chmod(work / "first" / "sub", 0o700)
            (work / "first" / "sub" / "made.txt").unlink()
            (work / "first" / "sub").rmdir()
            (work / "first").rmdir()
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_and_remove_the_first)
    try:
        open_again(work)
    finally:
        monkeypatch.undo()
        for name in ("middle", "late"):
            place = work / name / "sub"
            if place.exists():
                os.chmod(place, 0o700)

    assert stat.S_IMODE((work / "late" / "sub").stat().st_mode) & 0o700 == 0o700
    assert stat.S_IMODE((work / "middle" / "sub").stat().st_mode) & 0o700 == 0o700
    assert not (work / "first").exists()


def test_a_link_handed_as_the_tree_itself_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("kept\n", encoding="utf-8")
    os.chmod(outside, 0o500)
    work_link = tmp_path / "work_link"
    work_link.symlink_to(outside, target_is_directory=True)
    try:
        open_again(work_link)

        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
        assert [one.name for one in outside.iterdir()] == ["kept.txt"]
    finally:
        os.chmod(outside, 0o700)
