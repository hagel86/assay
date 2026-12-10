"""What a rejection keeps and how it is said: every test run's answer, and a setup failure
named as one.

A rejection was a code and nothing to debug it with, and a repository whose setup was
broken — a cache that could not be read, a tool missing from the image — showed up as
``no_fail_to_pass`` or ``unstable_test_ids``, which reads as "this repository has no good
tasks". A state whose every run reports no test case, or reports nothing but build-failure
markers, now rejects as ``setup_failed`` naming the state; every validation rejection
carries each test run's answer; and one line says a rejection with the state, the run and
the exit code it is about.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import pytest
from test_build_failure_as_fail import (
    ADD,
    AT_BASE,
    AT_BASE_AND_AFTER,
    MARKER,
    NEW,
    OLD,
    PACKAGE,
    RATE,
    WITH_TESTS,
    _marker,
)
from test_build_failure_as_fail import check as check_markers
from test_no_tests_build_failure import NO_PYTEST
from test_validation import (
    ALL_PASS,
    CMD,
    DIGEST,
    TIMEOUT,
    TREES,
    TWO_FAIL,
    check,
    log,
    script,
)

from assay.collect.runlog import SETUP_FAILED, RunLog
from assay.collect.validation import (
    BUILD_FAILURE,
    DETAIL_LIMIT,
    Rejected,
    ReportFileMissing,
    RunnerTimeout,
    Validated,
    describe,
    validate,
)

# What a test command prints when the setup it runs in is broken: no report, at any exit code.
BROKEN = "npm ERR! code ENOENT\nnpm ERR! could not find a passwd entry for the current user\n"
NO_CASE = "every run of the state reported no test case"
ONLY_MARKERS = "every run of the state reported nothing but build-failure markers"
NO_REPORT_FILE = "the test command wrote no report file at /work/report.json"


# --- a setup failure is said to be one -----------------------------------------------------------


@pytest.mark.parametrize(("state", "runs_made"), [("B", 4), ("C", 7)])
def test_a_state_whose_every_run_reports_no_test_case_rejects_as_a_setup_failure(
    state: str, runs_made: int
) -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    first = 1 if state == "B" else 4
    results[first : first + 3] = [(1, BROKEN)] * 3

    outcome, runner = check(results)

    assert outcome == Rejected(SETUP_FAILED, state, NO_CASE), outcome
    assert len(runner.calls) == runs_made, "every run of the state is made before it is judged"


def test_each_run_is_kept_with_its_state_its_number_its_exit_code_and_what_it_printed() -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    results[1:4] = [(1, BROKEN)] * 3

    outcome, _ = check(results)

    assert isinstance(outcome, Rejected), outcome
    assert outcome.runs == (
        RunLog("A", 1, 1, log(ALL_PASS)),
        RunLog("B", 1, 1, BROKEN, problem=NO_PYTEST),
        RunLog("B", 2, 1, BROKEN, problem=NO_PYTEST),
        RunLog("B", 3, 1, BROKEN, problem=NO_PYTEST),
    )


@pytest.mark.parametrize(
    ("index", "step", "at_fault", "runs_made"),
    [(1, "B", 1, 4), (2, "B", 2, 4), (4, "C", 1, 7), (6, "C", 3, 7)],
)
def test_one_run_that_reported_nothing_among_runs_that_did_is_a_build_failure(
    index: int, step: str, at_fault: int, runs_made: int
) -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    results[index] = (1, BROKEN)

    outcome, runner = check(results)

    assert outcome == Rejected(BUILD_FAILURE, step, NO_PYTEST), outcome
    assert len(runner.calls) == runs_made
    assert [(run.state, run.run) for run in outcome.runs if run.problem] == [(step, at_fault)]


def test_a_state_whose_every_run_is_nothing_but_build_markers_is_a_setup_failure() -> None:
    # Off: the marker of a package that did not build is B's whole report.
    outcome, runner = check_markers(AT_BASE, _marker(PACKAGE), AT_BASE_AND_AFTER, on=False)

    assert outcome == Rejected(SETUP_FAILED, "B", ONLY_MARKERS), outcome
    assert len(runner.answers) == 2, "no run of C is made once B failed to build"
    assert [run.problem for run in outcome.runs[1:]] == [
        f"nothing but a build-failure marker: {MARKER}"
    ]


@pytest.mark.parametrize("on", [True, False], ids=["asked", "unasked"])
def test_the_same_of_c_whatever_the_source_asked_of_b(on: bool) -> None:
    outcome, _ = check_markers(AT_BASE, WITH_TESTS, _marker(PACKAGE), on=on)

    assert outcome == Rejected(SETUP_FAILED, "C", ONLY_MARKERS), outcome


def test_asked_to_read_b_s_markers_as_a_build_failure_b_is_left_to_that_rule() -> None:
    # A marker of the package excuses that package's tests; the other package's are still
    # refused, as they were.
    outcome, runner = check_markers(AT_BASE, _marker(PACKAGE), AT_BASE_AND_AFTER)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{ADD}, {RATE}"), outcome
    assert len(runner.answers) == 3
    assert [run.problem for run in outcome.runs] == [None, None, None]


def test_a_marker_beside_tests_of_its_own_is_no_setup_failure() -> None:
    outcome, _ = check_markers(AT_BASE, WITH_TESTS, AT_BASE_AND_AFTER, on=False)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}, {MARKER}"), outcome


# --- a real candidate is still judged as before --------------------------------------------------


def test_a_candidate_with_no_fail_to_pass_test_is_still_rejected_as_no_fail_to_pass() -> None:
    outcome, _ = check(script(ALL_PASS, ALL_PASS, ALL_PASS))

    assert outcome == Rejected(
        "no_fail_to_pass", "compare", "no test failed before the fix and passed after it"
    ), outcome
    assert outcome.runs == (
        RunLog("A", 1, 1, log(ALL_PASS)),
        *[RunLog("B", number, 1, log(ALL_PASS)) for number in (1, 2, 3)],
        *[RunLog("C", number, 1, log(ALL_PASS)) for number in (1, 2, 3)],
    )


def test_a_run_whose_runner_raised_is_kept_with_no_exit_code_what_it_printed_and_why() -> None:
    over = "the test run went over its 0:07:00 time box; container assay-x was killed"
    results: list[tuple[int, str] | Exception] = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    results[5] = RunnerTimeout(over, output="test_one PASSED\ntest_two ")

    outcome, _ = check(results)

    assert outcome == Rejected("timeout", "C", over), outcome
    assert outcome.runs[-1] == RunLog("C", 2, None, "test_one PASSED\ntest_two ", problem=over)
    assert [run.problem for run in outcome.runs[:-1]] == [None] * 5


# --- a run read from a report file keeps what the command printed too ---------------------------


class _FileRunner:
    """A runner asked for a report file. It prints ``printed`` on every run and answers the
    next scripted ``(exit code, report text)``; a text of ``None`` is a file the command
    did not write. Asked for no file, its answer is what it printed."""

    __test__ = False

    def __init__(self, script: Sequence[tuple[int, str | None]], printed: str) -> None:
        self.script = list(script)
        self.printed = printed
        self.answered: list[str | None] = []

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: object = None,
    ) -> tuple[int, str]:
        _ = (image_digest, tree, test_cmd, timeout)
        number = len(self.answered) + 1
        self.answered.append(report_path)
        assert number <= len(self.script), f"the runner was called {number} times"
        exit_code, text = self.script[number - 1]
        if report_path is None:
            return exit_code, self.printed
        assert on_output is not None, "a run read from a file is not asked what the command printed"
        on_output(self.printed)  # type: ignore[operator]
        if text is None:
            raise ReportFileMissing(report_path, exit_code, self.printed)
        return exit_code, text


REPORT_FILE = "/work/report.json"
UNDER = f"--- report file: {REPORT_FILE} ---\n"


def _validated_on(runner: _FileRunner) -> Validated | Rejected:
    return validate(
        runner,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=3,
        report_path=REPORT_FILE,
    )


def test_a_run_read_from_a_report_file_keeps_what_the_command_printed_and_then_the_file() -> None:
    text = log(TWO_FAIL)
    runner = _FileRunner([(0, log(ALL_PASS)), *[(1, text)] * 6], "dots ...\n")

    outcome = _validated_on(runner)

    assert outcome == Rejected(
        "no_fail_to_pass", "compare", "no test failed before the fix and passed after it"
    ), outcome
    assert outcome.runs == (
        RunLog("A", 1, 0, "dots ...\n"),
        *[RunLog("B", number, 1, f"dots ...\n\n{UNDER}{text}") for number in (1, 2, 3)],
        *[RunLog("C", number, 1, f"dots ...\n\n{UNDER}{text}") for number in (1, 2, 3)],
    )


def test_a_run_that_left_no_report_file_keeps_what_the_command_printed() -> None:
    runner = _FileRunner([(0, log(ALL_PASS)), (1, None), (1, None), (1, None)], BROKEN)

    outcome = _validated_on(runner)

    assert outcome == Rejected(SETUP_FAILED, "B", NO_CASE), outcome
    assert outcome.runs[1:] == tuple(
        RunLog("B", number, 1, BROKEN, problem=NO_REPORT_FILE) for number in (1, 2, 3)
    )


# --- one line says it ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rejection", "line"),
    [
        (
            Rejected(
                SETUP_FAILED,
                "C",
                NO_CASE,
                (
                    RunLog("A", 1, 0, ""),
                    RunLog("C", 1, 1, "", problem="no testcases"),
                    RunLog("C", 2, 0, "", problem="no testcases"),
                ),
            ),
            "[setup failed] state C run 1: exit 1, no testcases; run 2: exit 0, no testcases",
        ),
        (
            Rejected("timeout", "C", "over", (RunLog("C", 2, None, "", problem="over"),)),
            "[timeout] state C run 2: over",
        ),
        (
            Rejected("no_fail_to_pass", "compare", "no test failed before"),
            "[no fail to pass] after the runs: no test failed before",
        ),
        (
            Rejected(
                "tests_reference_new_symbols",
                "B",
                "skipped by a failed import: tests/test_a.py::test_one",
                (RunLog("B", 1, 1, ""), RunLog("C", 1, 1, "")),
            ),
            "[tests reference new symbols] state B: skipped by a failed import:"
            " tests/test_a.py::test_one",
        ),
        (
            Rejected("unparseable_log", "A", "the report holds no tests", (RunLog("A", 1, 0, ""),)),
            "[unparseable log] state A: the report holds no tests",
        ),
        (Rejected("env_install", "A", "exit code 125"), "[env install] state A: exit code 125"),
    ],
    ids=["every run", "raised", "compare", "after the runs", "base run", "no runs"],
)
def test_a_rejection_is_said_in_one_line(rejection: Rejected, line: str) -> None:
    assert describe(rejection) == line


def test_a_line_saying_a_rejection_is_no_longer_than_a_detail() -> None:
    rejection = Rejected(
        "unstable_test_ids",
        "compare",
        ", ".join(f"tests/test_mod_{number}.py::test_a" for number in range(80)),
    )

    line = describe(rejection)

    assert len(line) == DETAIL_LIMIT, len(line)
    assert line.endswith("...")
