"""What a kept run of a validation holds, and the lines built from the runs.

Every test run ``validate`` makes is kept as a :class:`RunLog` — its state, its number
among that state's runs, its exit code, what the command answered, and why when the run
is the rejection's own doing. The tests here pin those records for the base run each
runner trouble stops the validation on: a timeout, an install error, an exit 125, a
report file that was not written; then the log a run without a report file hands its
keeper, a rejection line exactly one detail long, and a state whose every run is nothing
but build-failure markers: both markers named, and only the state's own runs marked.
"""

from __future__ import annotations

from test_build_failure_as_fail import (
    AT_BASE,
    MARKER,
    NEIGHBOUR,
    PACKAGE,
    WITH_TESTS,
    _marker,
)
from test_build_failure_as_fail import (
    check as check_markers,
)
from test_rejection_logs import NO_REPORT_FILE, REPORT_FILE, _FileRunner
from test_validation import (
    ALL_PASS,
    CMD,
    DIGEST,
    EXIT_125,
    TIMEOUT,
    TREES,
    TWO_FAIL,
    check,
    log,
    script,
    with_run,
)

from assay.collect.runlog import SETUP_FAILED, RunLog
from assay.collect.validation import (
    BUILD_FAILURE,
    DETAIL_LIMIT,
    Rejected,
    RunnerInstallError,
    RunnerTimeout,
    describe,
    run_tests,
    validate,
)
from assay.testing.fake_testrunner import FakeTestRunner, RunnerCall

# --- a run the runner raised on is kept with its state, its number and its reason ----------------


def test_a_runner_timeout_that_kept_no_output_is_kept_with_an_empty_output() -> None:
    # A timeout carries what the command printed before the kill; a runner that kept
    # nothing leaves the kept run's output empty, and the reason names the timeout.
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 0, RunnerTimeout("over"))

    outcome, _ = check(results)

    assert isinstance(outcome, Rejected), outcome
    assert outcome == Rejected("timeout", "A", "over"), outcome
    assert outcome.runs == (RunLog("A", 1, None, "", problem="over"),), outcome.runs


def test_an_install_error_run_keeps_its_state_its_number_no_exit_code_and_its_reason() -> None:
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 0, RunnerInstallError("pip is gone"))

    outcome, _ = check(results)

    assert isinstance(outcome, Rejected), outcome
    assert outcome == Rejected("env_install", "A", "pip is gone"), outcome
    assert outcome.runs == (RunLog("A", 1, None, "", problem="pip is gone"),), outcome.runs


def test_an_exit_125_run_keeps_its_state_its_number_the_code_the_log_and_the_reason() -> None:
    # A 125 is refused before its log is read, but the log it answered is kept beside it.
    good = log(ALL_PASS)
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 0, (125, good))

    outcome, _ = check(results)

    assert isinstance(outcome, Rejected), outcome
    assert outcome == Rejected("env_install", "A", EXIT_125), outcome
    assert outcome.runs == (RunLog("A", 1, 125, good, problem=EXIT_125),), outcome.runs


def test_a_base_run_that_wrote_no_report_file_keeps_the_code_the_log_and_the_reason() -> None:
    # Asked to read the base run's report from the file, a run that wrote none is kept with
    # the exit code and log the command answered, and the reason names the missing file.
    runner = _FileRunner([(3, None)], "what the command printed\n")

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=1,
        report_path=REPORT_FILE,
        build_failure_as_fail=True,
    )

    assert isinstance(outcome, Rejected), outcome
    assert outcome == Rejected(BUILD_FAILURE, "A", NO_REPORT_FILE), outcome
    assert outcome.runs == (
        RunLog("A", 1, 3, "what the command printed\n", problem=NO_REPORT_FILE),
    ), outcome.runs


# --- a run without a report file hands the log itself to the keeper ------------------------------


def test_a_run_without_a_report_file_hands_the_log_itself_to_the_keeper() -> None:
    # With no report file named, the log is what the command printed: the keeper is handed
    # that log, and the runner is asked for the run as any plain runner is.
    runner = FakeTestRunner([(3, "the command's whole output\n")])
    kept: list[str] = []

    answer = run_tests(runner, DIGEST, TREES.with_tests, CMD, TIMEOUT, None, kept.append)

    assert answer == (3, "the command's whole output\n"), answer
    assert kept == ["the command's whole output\n"], kept
    assert runner.calls == [RunnerCall(DIGEST, TREES.with_tests, CMD, TIMEOUT)], runner.calls


# --- a rejection line exactly one detail long is kept whole --------------------------------------


def test_a_rejection_line_exactly_as_long_as_the_limit_is_kept_whole() -> None:
    # The line is cut only past the limit: one as long as the limit is not "longer than" it.
    prefix = "[no fail to pass] after the runs: "
    detail = "d" * (DETAIL_LIMIT - len(prefix))
    assert len(prefix) + len(detail) == DETAIL_LIMIT, len(prefix) + len(detail)

    line = describe(Rejected("no_fail_to_pass", "compare", detail))

    assert line == f"[no fail to pass] after the runs: {detail}", (len(line), line[:60])


# --- a state of nothing but build-failure markers names them, and marks its own runs -------------


ONLY_MARKERS = "every run of the state reported nothing but build-failure markers"
TWO_MARKERS = _marker(PACKAGE) + _marker(NEIGHBOUR)
NEIGHBOUR_MARKER = f"{NEIGHBOUR}::TestMain"
BOTH_MARKED = f"nothing but a build-failure marker: {MARKER}, {NEIGHBOUR_MARKER}"


def test_a_state_of_two_build_markers_names_both_in_its_own_runs_problem() -> None:
    # Two packages failed to build in C: the state's own run is marked with both markers,
    # sorted and joined the way a reader reads a list, and no other run is marked.
    outcome, runner = check_markers(AT_BASE, WITH_TESTS, TWO_MARKERS, on=False)

    assert isinstance(outcome, Rejected), outcome
    assert outcome == Rejected(SETUP_FAILED, "C", ONLY_MARKERS), outcome
    assert len(runner.answers) == 3, "the C run is the last one made"
    assert outcome.runs == (
        RunLog("A", 1, 0, AT_BASE),
        RunLog("B", 1, 1, WITH_TESTS),
        RunLog("C", 1, 0, TWO_MARKERS, problem=BOTH_MARKED),
    ), outcome.runs
