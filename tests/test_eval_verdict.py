"""The verdict one test run earns: how the grader reads a run's exit code and log.

``_evaluate_run`` reads one run the runner made — its exit code and its log, which must
hold exactly one pytest JSON report — and answers the outcome, the error code when the
run is not a valid one, and the f2p/p2p counts with the test lists that back them, said
by the task's own spelling of every id. ``Grader._run_once`` drives the runner once and
answers what that attempt made of it: an exit code and log, a time box reached, an
install failure, a docker exit, or, with no attempt budget left at all, the runner's own
error. And the grader's constructor takes the runner's docker shape: the user the
container runs as and its resource limits, handed to the hardened default runner.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from assay.collect.validation import RunnerInstallError, RunnerTimeout
from assay.docker import DockerLimits
from assay.eval.grader import Grader, _evaluate_run
from assay.eval.tasks import EvalTask
from assay.eval.types import GradingSpec
from assay.testing.fake_testrunner import FakeTestRunner, RunnerCall
from assay.types import Outcome

_IMAGE = "sha256:" + "9" * 64


def _task(f2p: tuple[str, ...] = (), p2p: tuple[str, ...] = ()) -> EvalTask:
    return EvalTask(
        task_id="github:org/repo:7",
        content_hash="sha256:" + "7" * 64,
        source_id="src7",
        base_commit="7" * 40,
        image=_IMAGE,
        test_cmd=("pytest", "--json-report"),
        log_parser="pytest_json",
        problem_statement="Fix the subtraction",
        test_patch="",
        fail_to_pass=f2p,
        pass_to_pass=p2p,
        human_minutes=10.0,
        human_bucket="under_15_min",
        hints=None,
        visibility="public",
    )


def _report(
    tests: list[tuple[str, str]],
    *,
    exitcode: int | None = 0,
    summary_total: int | None = None,
    collectors: list[dict[str, str]] | None = None,
) -> str:
    doc: dict[str, Any] = {
        "tests": [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in tests],
        "summary": {"total": len(tests) if summary_total is None else summary_total},
    }
    if exitcode is not None:
        doc["exitcode"] = exitcode
    if collectors is not None:
        doc["collectors"] = collectors
    return json.dumps(doc)


_PASSING_LOG = _report([("tests/test_mod.py::test_a", "passed")], exitcode=0)


def _base_tree(tmp_path: Path) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    (base / "README.md").write_text("readme\n", encoding="utf-8")
    return base


def _argv_value(argv: Sequence[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class _RecordingProcess:
    """A ``ProcessRunner`` that keeps every docker argv it is handed and answers one log."""

    def __init__(self, log: str) -> None:
        self.log = log
        self.argvs: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = (env, timeout)
        self.argvs.append(list(argv))
        return (0, self.log, "")


def test_a_log_without_a_readable_report_is_unparseable() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",), p2p=("tests/test_mod.py::test_b",))
    no_report = "stderr noise\ntraceback (most recent call last)\nValueError: no report here\n"
    report_without_tests = _report([], exitcode=0)
    for log in (no_report, report_without_tests):
        answer = _evaluate_run(task, 0, log)
        assert answer == (
            Outcome.INVALID,
            "unparseable_report",
            0,
            0,
            (),
            ("tests/test_mod.py::test_a", "tests/test_mod.py::test_b"),
        ), (log, answer)


def test_two_reports_in_one_log_are_invalid_with_the_required_tests_said_failed() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",), p2p=("tests/test_mod.py::test_b",))
    one = _report([("tests/test_mod.py::test_a", "passed")], exitcode=0)
    log = one + "\n" + one
    answer = _evaluate_run(task, 0, log)
    assert answer == (
        Outcome.INVALID,
        "multiple_reports",
        0,
        0,
        (),
        ("tests/test_mod.py::test_a", "tests/test_mod.py::test_b"),
    ), (log, answer)


def test_a_report_exit_code_that_disagrees_with_the_container_is_inconsistent() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",), p2p=("tests/test_mod.py::test_b",))
    log = _report(
        [
            ("tests/test_mod.py::test_a", "passed"),
            ("tests/test_mod.py::test_b", "passed"),
        ],
        exitcode=0,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (
        Outcome.INVALID,
        "report_inconsistent",
        0,
        0,
        (),
        ("tests/test_mod.py::test_a", "tests/test_mod.py::test_b"),
    ), (log, answer)


def test_a_report_summary_total_that_disagrees_with_its_tests_is_inconsistent() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",), p2p=("tests/test_mod.py::test_b",))
    log = _report(
        [
            ("tests/test_mod.py::test_a", "passed"),
            ("tests/test_mod.py::test_b", "passed"),
        ],
        exitcode=0,
        summary_total=99,
    )
    answer = _evaluate_run(task, 0, log)
    assert answer == (
        Outcome.INVALID,
        "report_inconsistent",
        0,
        0,
        (),
        ("tests/test_mod.py::test_a", "tests/test_mod.py::test_b"),
    ), (log, answer)


def test_a_summary_that_is_not_a_dict_is_not_read_as_a_lie() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    doc: dict[str, Any] = {
        "tests": [{"nodeid": "tests/test_mod.py::test_a", "outcome": "passed"}],
        "summary": "1 passed",
        "exitcode": 0,
    }
    log = json.dumps(doc)
    answer = _evaluate_run(task, 0, log)
    assert answer == (Outcome.PASSED, None, 1, 0, ("tests/test_mod.py::test_a",), ()), (log, answer)


def test_a_required_test_the_report_lists_twice_with_two_statuses_is_disputed() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    log = _report(
        [
            ("tests/test_mod.py::test_a", "passed"),
            ("tests/test_mod.py::test_a", "failed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (Outcome.INVALID, "disputed_test", 0, 0, (), ("tests/test_mod.py::test_a",)), (
        log,
        answer,
    )


def test_two_reported_ids_that_fold_to_one_with_different_statuses_dispute_the_test() -> None:
    task = _task(f2p=("tests/test_mod.py::TestA::TEST_X",))
    log = _report(
        [
            ("tests/test_mod.py::TestA::test_x", "passed"),
            ("tests/test_mod.py::testa::TEST_X", "failed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (
        Outcome.INVALID,
        "disputed_test",
        0,
        0,
        (),
        ("tests/test_mod.py::TestA::TEST_X",),
    ), (log, answer)


def test_two_reported_ids_that_fold_to_one_and_agree_pass_by_the_task_s_spelling() -> None:
    task = _task(f2p=("tests/test_mod.py::TestA::TEST_X",))
    log = _report(
        [
            (" tests/test_mod.py::TestA::test_x ", "passed"),
            ("tests/test_mod.py::testa::TEST_X", "passed"),
        ],
        exitcode=0,
    )
    answer = _evaluate_run(task, 0, log)
    assert answer == (Outcome.PASSED, None, 1, 0, ("tests/test_mod.py::TestA::TEST_X",), ()), (
        log,
        answer,
    )


def test_the_f2p_and_p2p_counts_and_lists_when_every_required_test_passes() -> None:
    f2p = ("tests/test_mod.py::TestOne::test_a", "tests/test_mod.py::TestOne::test_b")
    p2p = ("tests/test_mod.py::test_p1", "tests/test_mod.py::test_p2")
    task = _task(f2p=f2p, p2p=p2p)
    log = _report(
        [
            (" TESTS/TEST_MOD.PY::TESTONE::TEST_A ", "passed"),
            ("tests/test_mod.py::testone::Test_B", "passed"),
            ("tests/test_mod.py::TEST_P1", "passed"),
            ("tests/test_mod.py::test_p2 ", "passed"),
        ],
        exitcode=0,
    )
    answer = _evaluate_run(task, 0, log)
    assert answer == (Outcome.PASSED, None, 2, 2, f2p + p2p, ()), (log, answer)


def test_a_failing_required_test_is_said_failed_by_its_task_spelling() -> None:
    task = _task(f2p=("tests/test_mod.py::TestOne::test_a",), p2p=("tests/test_mod.py::test_p1",))
    log = _report(
        [
            ("tests/test_mod.py::testone::TEST_A", "failed"),
            ("tests/test_mod.py::TEST_P1", "passed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (
        Outcome.FAILED_TESTS,
        None,
        0,
        1,
        ("tests/test_mod.py::test_p1",),
        ("tests/test_mod.py::TestOne::test_a",),
    ), (log, answer)


def test_losing_a_pass_to_pass_test_after_the_f2p_ones_pass_is_a_regression() -> None:
    task = _task(f2p=("tests/test_mod.py::TestOne::test_a",), p2p=("tests/test_mod.py::test_p1",))
    log = _report(
        [
            ("tests/test_mod.py::TestOne::test_a", "passed"),
            ("tests/test_mod.py::test_p1", "failed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (
        Outcome.REGRESSION,
        None,
        1,
        0,
        ("tests/test_mod.py::TestOne::test_a",),
        ("tests/test_mod.py::test_p1",),
    ), (log, answer)


def test_a_nonzero_exit_for_a_run_with_no_failure_anywhere_is_invalid() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    log = _report([("tests/test_mod.py::test_a", "passed")], exitcode=None)
    answer = _evaluate_run(task, 1, log)
    assert answer == (
        Outcome.INVALID,
        "exit_status_disagrees",
        1,
        0,
        ("tests/test_mod.py::test_a",),
        (),
    ), (log, answer)


def test_a_collection_error_is_a_failure_even_when_every_required_test_passed() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    log = _report(
        [("tests/test_mod.py::test_a", "passed")],
        exitcode=None,
        collectors=[{"outcome": "failed", "nodeid": "tests/test_mod.py"}],
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (Outcome.PASSED, None, 1, 0, ("tests/test_mod.py::test_a",), ()), (log, answer)


def test_a_failing_test_the_task_does_not_require_explains_a_nonzero_exit() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    log = _report(
        [
            ("tests/test_mod.py::test_a", "passed"),
            ("tests/test_other.py::test_extra", "failed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (Outcome.PASSED, None, 1, 0, ("tests/test_mod.py::test_a",), ()), (log, answer)


def test_a_dispute_about_a_test_the_task_does_not_require_leaves_the_run_valid() -> None:
    task = _task(f2p=("tests/test_mod.py::test_a",))
    log = _report(
        [
            ("tests/test_other.py::test_x", "passed"),
            ("tests/test_other.py::test_x", "failed"),
            ("tests/test_mod.py::test_a", "passed"),
        ],
        exitcode=1,
    )
    answer = _evaluate_run(task, 1, log)
    assert answer == (Outcome.PASSED, None, 1, 0, ("tests/test_mod.py::test_a",), ()), (log, answer)


def test_a_time_box_reached_is_retried_and_answered_with_the_last_timeout_said(
    tmp_path: Path,
) -> None:
    runner = FakeTestRunner([RunnerTimeout("t1"), RunnerTimeout("t2"), RunnerTimeout("t3")])
    tree = tmp_path / "tree"
    answer = Grader(runner)._run_once(_task(), tree, ())
    assert len(runner.calls) == 3, runner.calls
    assert answer == (None, "grade_timeout: t3", "grade_infra"), answer
    assert runner.calls[0] == RunnerCall(
        image_digest=_IMAGE,
        tree=tree,
        test_cmd=("pytest", "--json-report"),
        timeout=timedelta(minutes=15),
    ), runner.calls[0]


def test_an_install_failure_is_retried_and_answered_with_the_last_one_said(tmp_path: Path) -> None:
    runner = FakeTestRunner(
        [RunnerInstallError("i1"), RunnerInstallError("i2"), RunnerInstallError("i3")]
    )
    answer = Grader(runner)._run_once(_task(), tmp_path / "tree", ())
    assert len(runner.calls) == 3, runner.calls
    assert answer == (None, "grade_install: i3", "grade_infra"), answer


def test_a_docker_exit_125_is_retried_and_answered_as_docker_exit(tmp_path: Path) -> None:
    runner = FakeTestRunner([(125, "the log\n")] * 3)
    answer = Grader(runner)._run_once(_task(), tmp_path / "tree", ())
    assert len(runner.calls) == 3, runner.calls
    assert answer == (None, "docker_exit_125", "grade_infra"), answer


def test_a_finished_attempt_answers_the_exit_code_and_the_scrubbed_log(tmp_path: Path) -> None:
    runner = FakeTestRunner([(1, "before s3cret after\n")])
    answer = Grader(runner)._run_once(_task(), tmp_path / "tree", ("s3cret",))
    assert answer == (1, "before *** after\n", None), answer


def test_with_no_attempt_budget_the_runner_error_stands_and_nothing_runs(tmp_path: Path) -> None:
    runner = FakeTestRunner([])
    grader = Grader(runner, config=GradingSpec(infra_retries=-1))
    answer = grader._run_once(_task(), tmp_path / "tree", ())
    assert runner.calls == [], runner.calls
    assert answer == (None, "runner_error", "grade_infra"), answer


def test_the_default_runner_runs_the_container_as_the_host_user(tmp_path: Path) -> None:
    process = _RecordingProcess(_PASSING_LOG)
    grade = Grader(process=process).grade(
        _task(f2p=("tests/test_mod.py::test_a",)), _base_tree(tmp_path), "", workdir=tmp_path / "w"
    )
    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.log)
    argv = process.argvs[0]
    assert _argv_value(argv, "--user") == f"{os.getuid()}:{os.getgid()}", argv


def test_the_user_the_grader_is_built_with_is_the_user_the_container_runs_as(
    tmp_path: Path,
) -> None:
    process = _RecordingProcess(_PASSING_LOG)
    Grader(process=process, user="0:0").grade(
        _task(f2p=("tests/test_mod.py::test_a",)), _base_tree(tmp_path), "", workdir=tmp_path / "w"
    )
    argv = process.argvs[0]
    assert _argv_value(argv, "--user") == "0:0", argv


def test_the_limits_the_grader_is_built_with_reach_the_container(tmp_path: Path) -> None:
    process = _RecordingProcess(_PASSING_LOG)
    grade = Grader(process=process, limits=DockerLimits(cpus=1.5, memory_mb=256, pids=7)).grade(
        _task(f2p=("tests/test_mod.py::test_a",)), _base_tree(tmp_path), "", workdir=tmp_path / "w"
    )
    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.log)
    argv = process.argvs[0]
    assert _argv_value(argv, "--cpus") == "1.5", argv
    assert _argv_value(argv, "--memory") == "256m", argv
    assert _argv_value(argv, "--memory-swap") == "256m", argv
    assert _argv_value(argv, "--pids-limit") == "7", argv
