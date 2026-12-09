"""Fields carried by Grade on passing, failing, repeated, and secret-bearing runs."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from test_eval_grader import _base_and_task, _report_json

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


def _task_with_counts(tmp_path: Path) -> tuple[Path, EvalTask]:
    base, task = _base_and_task(tmp_path)
    return base, replace(task, fail_to_pass=_F2P, pass_to_pass=_P2P)


def _pass_log(*, prefix: str = "") -> str:
    return prefix + _report_json([(tid, "passed") for tid in (*_F2P, *_P2P)], exitcode=0)


def _fail_log() -> str:
    return _report_json(
        [
            (_F2P[0], "passed"),
            (_F2P[1], "failed"),
            (_P2P[0], "passed"),
            (_P2P[1], "passed"),
            (_P2P[2], "failed"),
        ],
        exitcode=1,
    )


def test_a_passing_grade_carries_counts_exit_code_scrubbed_log_and_no_unstable_flag(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    secret = "canary-secret-pass-log"
    raw_log = _pass_log(prefix=f"debug token={secret}\n")
    expected_log = raw_log.replace(secret, "***")
    workdir = tmp_path / "w_pass"
    runner = FakeTestRunner([(0, raw_log)])

    grade = Grader(runner).grade(task, base, "", workdir=workdir, secrets=(secret,))

    assert grade.outcome is Outcome.PASSED, grade
    assert grade.error_code is None, grade
    assert grade.f2p_passed == 2, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 3, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code == 0, grade
    assert grade.log == expected_log, grade.log
    assert secret not in grade.log, f"secret leaked into passing log: {grade.log!r}"
    assert grade.flags == (), grade.flags
    assert grade.dropped_test_paths == (), grade.dropped_test_paths
    assert grade.dropped_protected_paths == (), grade.dropped_protected_paths
    assert grade.passed_tests == (*_F2P, *_P2P), grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_a_failing_grade_carries_partial_counts_nonzero_exit_code_and_failed_tests(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    fail_log = _fail_log()
    workdir = tmp_path / "w_fail"
    runner = FakeTestRunner([(1, fail_log)])

    grade = Grader(runner).grade(task, base, "", workdir=workdir)

    assert grade.outcome is Outcome.FAILED_TESTS, grade
    assert grade.error_code is None, grade
    assert grade.f2p_passed == 1, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 2, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code == 1, grade
    assert grade.log == fail_log, grade.log
    assert grade.flags == (), grade.flags
    assert grade.dropped_test_paths == (), grade.dropped_test_paths
    assert grade.dropped_protected_paths == (), grade.dropped_protected_paths
    assert grade.passed_tests == (_F2P[0], _P2P[0], _P2P[1]), grade.passed_tests
    assert grade.failed_tests == (_F2P[1], _P2P[2]), grade.failed_tests
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"


def test_consistent_repeated_runs_keep_the_first_run_without_the_unstable_flag(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    first_log = _pass_log(prefix="run-1\n")
    second_log = _pass_log(prefix="run-2\n")
    workdir = tmp_path / "w_repeat_pass"
    runner = FakeTestRunner([(0, first_log), (0, second_log)])

    grade = Grader(runner, config=GradingSpec(runs=2)).grade(task, base, "", workdir=workdir)

    assert len(runner.calls) == 2, runner.calls
    assert grade.outcome is Outcome.PASSED, grade
    assert grade.error_code is None, grade
    assert grade.f2p_passed == 2, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 3, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code == 0, grade
    assert grade.log == first_log, grade.log
    assert grade.flags == (), grade.flags
    assert grade.passed_tests == (*_F2P, *_P2P), grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests


def test_disagreeing_repeated_runs_report_the_non_passing_run_and_all_flags(
    tmp_path: Path,
) -> None:
    base, task = _task_with_counts(tmp_path)
    pass_log = _pass_log(prefix="run-1\n")
    fail_log = _fail_log()
    workdir = tmp_path / "w_repeat_flaky"
    runner = FakeTestRunner([(0, pass_log), (1, fail_log)])

    grade = Grader(runner, config=GradingSpec(runs=2)).grade(
        task, base, _DROPPED_SECTIONS, workdir=workdir
    )

    assert len(runner.calls) == 2, runner.calls
    assert grade.outcome is Outcome.FAILED_TESTS, grade
    assert grade.error_code is None, grade
    assert grade.f2p_passed == 1, grade
    assert grade.f2p_total == 2, grade
    assert grade.p2p_passed == 2, grade
    assert grade.p2p_total == 3, grade
    assert grade.exit_code == 1, grade
    assert grade.log == fail_log, grade.log
    assert grade.flags == ("tests_modified", "protected_dropped", "grade_unstable"), grade.flags
    assert grade.dropped_test_paths == ("tests/test_hack.py",), grade.dropped_test_paths
    assert grade.dropped_protected_paths == ("conftest.py",), grade.dropped_protected_paths
    assert grade.passed_tests == (_F2P[0], _P2P[0], _P2P[1]), grade.passed_tests
    assert grade.failed_tests == (_F2P[1], _P2P[2]), grade.failed_tests
    assert list(workdir.iterdir()) == [], f"leftover files in workdir: {list(workdir.iterdir())}"
