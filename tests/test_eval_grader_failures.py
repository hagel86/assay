"""Failure outcomes of Grader.grade: patch_apply_failed, test_patch_conflict, and grade_infra."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from test_eval_grader import _base_and_task, _report_json

from assay.collect.validation import RunnerTimeout
from assay.eval.grader import Grader
from assay.eval.tasks import EvalTask
from assay.eval.types import GradingSpec
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_F2P = (
    "tests/test_app.py::TestAdd::test_f2p_a",
    "tests/test_app.py::TestAdd::test_f2p_b",
)
_P2P = (
    "tests/test_app.py::test_p2p_a",
    "tests/test_app.py::test_p2p_b",
    "tests/test_app.py::test_p2p_c",
)

_DROPPED_SECTIONS = (
    "diff --git a/tests/test_hack.py b/tests/test_hack.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/tests/test_hack.py\n"
    "@@ -0,0 +1 @@\n"
    "+def test_hack(): assert True\n"
    "diff --git a/conftest.py b/conftest.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/conftest.py\n"
    "@@ -0,0 +1 @@\n"
    "+def pytest_configure(): pass\n"
)


def _task_with_counts(tmp_path: Path, *, test_patch: str | None = None) -> tuple[Path, EvalTask]:
    base, task = _base_and_task(tmp_path, test_patch=test_patch)
    return base, replace(task, fail_to_pass=_F2P, pass_to_pass=_P2P)


def _all_pass_log() -> str:
    return _report_json([(tid, "passed") for tid in (*_F2P, *_P2P)], exitcode=0)


def test_an_unapplyable_agent_patch_returns_invalid_with_counts_flags_and_scrubbed_log(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    secret = "canary-secret-agent-patch"
    bad_file = f"missing_{secret}.py"
    patch = (
        _DROPPED_SECTIONS
        + f"diff --git a/{bad_file} b/{bad_file}\n"
        + f"--- a/{bad_file}\n"
        + f"+++ b/{bad_file}\n"
        + "@@ -1 +1 @@\n"
        + "-old\n"
        + "+new\n"
    )
    workdir = tmp_path / "w_agent_fail"
    runner = FakeTestRunner([])

    grade = Grader(runner).grade(task, base, patch, workdir=workdir, secrets=(secret,))

    assert grade.outcome is Outcome.INVALID, grade
    assert grade.error_code == "patch_apply_failed", grade
    assert grade.f2p_passed == 0, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 0, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code is None, grade
    assert isinstance(grade.log, str) and grade.log, grade
    assert secret not in grade.log, f"secret leaked into patch_apply_failed log: {grade.log!r}"
    assert "missing_***.py" in grade.log, f"expected scrubbed filename in log, got {grade.log!r}"
    assert grade.flags == ("tests_modified", "protected_dropped"), grade.flags
    assert grade.dropped_test_paths == ("tests/test_hack.py",), grade.dropped_test_paths
    assert grade.dropped_protected_paths == ("conftest.py",), grade.dropped_protected_paths
    assert grade.passed_tests == (), grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests
    assert runner.calls == [], f"runner was called after patch apply failure: {runner.calls}"
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_a_conflicting_test_patch_returns_grader_error_with_counts_flags_and_scrubbed_log(
    tmp_path: Path,
) -> None:
    secret = "canary-secret-test-patch"
    bad_file = f"missing_{secret}.py"
    bad_test_patch = (
        f"diff --git a/{bad_file} b/{bad_file}\n"
        f"--- a/{bad_file}\n"
        f"+++ b/{bad_file}\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    base, task = _task_with_counts(tmp_path, test_patch=bad_test_patch)
    agent_patch = (
        _DROPPED_SECTIONS
        + "diff --git a/app.py b/app.py\n"
        + "--- a/app.py\n"
        + "+++ b/app.py\n"
        + "@@ -1,2 +1,2 @@\n"
        + " def add(a, b):\n"
        + "-    return a - b\n"
        + "+    return a + b\n"
    )
    workdir = tmp_path / "w_test_conflict"
    runner = FakeTestRunner([])

    grade = Grader(runner).grade(task, base, agent_patch, workdir=workdir, secrets=(secret,))

    assert grade.outcome is Outcome.GRADER_ERROR, grade
    assert grade.error_code == "test_patch_conflict", grade
    assert grade.f2p_passed == 0, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 0, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code is None, grade
    assert isinstance(grade.log, str) and grade.log, grade
    assert secret not in grade.log, f"secret leaked into test_patch_conflict log: {grade.log!r}"
    assert "missing_***.py" in grade.log, f"expected scrubbed filename in log, got {grade.log!r}"
    assert grade.flags == ("tests_modified", "protected_dropped"), grade.flags
    assert grade.dropped_test_paths == ("tests/test_hack.py",), grade.dropped_test_paths
    assert grade.dropped_protected_paths == ("conftest.py",), grade.dropped_protected_paths
    assert grade.passed_tests == (), grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests
    assert runner.calls == [], f"runner was called after test patch conflict: {runner.calls}"
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_an_exhausted_runner_returns_infra_error_with_counts_flags_and_scrubbed_log(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    secret = "canary-secret-infra-timeout"
    workdir = tmp_path / "w_infra"
    runner = FakeTestRunner([RunnerTimeout(f"timed out holding {secret}")])

    grade = Grader(runner, config=GradingSpec(infra_retries=0)).grade(
        task, base, _DROPPED_SECTIONS, workdir=workdir, secrets=(secret,)
    )

    assert grade.outcome is Outcome.INFRA_ERROR, grade
    assert grade.error_code == "grade_infra", grade
    assert grade.f2p_passed == 0, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 0, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code is None, grade
    assert grade.log == "grade_timeout: timed out holding ***", grade.log
    assert secret not in grade.log, f"secret leaked into infra log: {grade.log!r}"
    assert grade.flags == ("tests_modified", "protected_dropped"), grade.flags
    assert grade.dropped_test_paths == ("tests/test_hack.py",), grade.dropped_test_paths
    assert grade.dropped_protected_paths == ("conftest.py",), grade.dropped_protected_paths
    assert grade.passed_tests == (), grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_an_infra_error_on_an_earlier_run_still_executes_the_remaining_runs(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    workdir = tmp_path / "w_infra_continue"
    runner = FakeTestRunner([RunnerTimeout("first run timed out"), (0, _all_pass_log())])

    grade = Grader(runner, config=GradingSpec(runs=2, infra_retries=0)).grade(
        task, base, "", workdir=workdir
    )

    assert len(runner.calls) == 2, (
        f"expected both configured runs to execute after an infra error, got {len(runner.calls)}"
    )
    assert grade.outcome is Outcome.INFRA_ERROR, grade
    assert grade.error_code == "grade_infra", grade
    assert grade.f2p_passed == 0, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 0, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code is None, grade
    assert grade.log == "grade_timeout: first run timed out", grade.log
    assert grade.flags == ("grade_unstable",), grade.flags
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"
