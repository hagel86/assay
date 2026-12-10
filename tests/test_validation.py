"""A/B/C validation (COLLECTOR 5.5, 5.6): runs, lists, gates and the runner calls made."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from assay.collect.validation import (
    DETAIL_LIMIT,
    Rejected,
    RunnerInstallError,
    RunnerTimeout,
    Trees,
    Validated,
    validate,
)
from assay.testing.fake_testrunner import FakeTestRunner, RunnerCall

DIGEST = "sha256:feedface"
CMD = ("pytest", "-q", "--json-report")
TIMEOUT = timedelta(minutes=7)
TREES = Trees(Path("/trees/a"), Path("/trees/b"), Path("/trees/c"))

ONE = "tests/test_a.py::test_one"
TWO = "tests/test_a.py::test_two"
THREE = "tests/test_a.py::test_three"
FOUR = "tests/test_a.py::test_four"
FIVE = "tests/test_a.py::test_five"

EXIT_125 = "exit code 125: the environment could not be installed or started"
Outcomes = Mapping[str, str]
RunResult = tuple[int, str]


def log(outcomes: Outcomes, noise: str = "") -> str:
    """A pytest-json-report log: ``noise`` text, then the report document."""
    tests = [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in outcomes.items()]
    return noise + json.dumps({"tests": tests, "collectors": []})


def ran(outcomes: Outcomes) -> RunResult:
    exit_code = 0 if all(outcome == "passed" for outcome in outcomes.values()) else 1
    return exit_code, log(outcomes)


def script(a: Outcomes, b: Outcomes, c: Outcomes, runs: int = 3) -> list[RunResult | Exception]:
    """The scripted answers of a whole validation: A once, then B and C ``runs`` times."""
    return [ran(a), *[ran(b)] * runs, *[ran(c)] * runs]


def check(
    results: Sequence[RunResult | Exception], runs: int = 3, **kwargs: object
) -> tuple[Validated | Rejected, FakeTestRunner]:
    runner = FakeTestRunner(results)
    outcome = validate(
        runner,  # type: ignore[arg-type]  # pytest's __test__ attribute, set per instance
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=runs,
        **kwargs,  # type: ignore[arg-type]
    )
    return outcome, runner


def validated(outcome: Validated | Rejected) -> Validated:
    """The result, or an assertion failure naming the rejection."""
    if not isinstance(outcome, Validated):
        pytest.fail(f"expected a validated candidate, got {outcome}")
    return outcome


def raised(call: Callable[[], object], kind: type[Exception]) -> Exception:
    """The exception ``call`` raises, so a missing raise is an assertion failure, not a crash."""
    try:
        call()
    except Exception as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


ALL_PASS = {ONE: "passed", TWO: "passed", THREE: "passed", FOUR: "passed", FIVE: "failed"}
TWO_FAIL = {ONE: "failed", TWO: "failed", THREE: "passed", FOUR: "passed", FIVE: "failed"}


def test_two_failing_before_and_all_passing_after_split_into_the_four_lists() -> None:
    outcome, _ = check(script(ALL_PASS, TWO_FAIL, {**ALL_PASS, FIVE: "failed"}))

    result = validated(outcome)

    assert result.fail_to_pass == (ONE, TWO)
    assert result.pass_to_pass == (FOUR, THREE)
    assert result.fail_to_fail == (FIVE,)
    assert result.pass_to_fail == ()
    assert result.varying == ()


def test_the_lists_are_sorted_by_id_whatever_the_order_in_the_log() -> None:
    before = {FOUR: "passed", TWO: "failed", THREE: "passed", ONE: "failed"}
    after = {TWO: "passed", ONE: "passed", FOUR: "passed", THREE: "passed"}

    result = validated(check(script(after, before, after))[0])

    assert result.fail_to_pass == (ONE, TWO)
    assert result.pass_to_pass == (FOUR, THREE)


def test_ids_match_across_b_and_c_by_folded_key_and_the_lists_hold_the_spelling_of_c() -> None:
    before = {"Tests/Test_A.py::Test_One": "failed", "tests/test_a.py::test_two": "passed"}
    after = {" tests/test_a.py::test_one": "passed", "TESTS/TEST_A.PY::TEST_TWO": "passed"}

    result = validated(check(script(after, before, after))[0])

    assert result.fail_to_pass == (" tests/test_a.py::test_one",)
    assert result.pass_to_pass == ("TESTS/TEST_A.PY::TEST_TWO",)


def test_the_spelling_of_c_wins_even_when_b_has_the_lower_case_one() -> None:
    before = {"a.py::t": "failed", "a.py::u": "passed"}
    after = {"A.PY::T": "passed", "A.py::U": "passed"}

    result = validated(check(script(after, before, after))[0])

    assert (result.fail_to_pass, result.pass_to_pass) == (("A.PY::T",), ("A.py::U",))


@pytest.mark.parametrize("where", ["b", "c"])
def test_two_ids_in_one_run_that_fold_together_reject_as_a_case_collision(where: str) -> None:
    clash = {**TWO_FAIL, "tests/test_a.py::TEST_ONE": "failed"}
    before = [TWO_FAIL] * 3
    after = [ALL_PASS] * 3
    if where == "b":
        before = [TWO_FAIL, clash, TWO_FAIL]
    else:
        after = [ALL_PASS, ALL_PASS, {**ALL_PASS, "tests/test_a.py::TEST_ONE": "passed"}]

    outcome, runner = check(varying_script(ALL_PASS, before, after))

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == (
        "unstable_test_ids",
        "compare",
        "case_collision",
    )
    assert len(runner.calls) == 7


def test_the_result_records_the_repeat_count_and_policy_and_the_three_gates() -> None:
    result = validated(check(script(ALL_PASS, TWO_FAIL, ALL_PASS, 5), runs=5)[0])

    assert result.flake_runs == 5
    assert result.flake_policy == "instance"
    assert (result.g1_oracle, result.g2_pre_fix_failure, result.g3_flakiness) == (True, True, True)


@pytest.mark.parametrize(("runs", "calls"), [(1, 3), (3, 7), (5, 11)])
def test_the_runner_is_called_a_then_b_repeats_then_c_repeats(runs: int, calls: int) -> None:
    outcome, runner = check(script(ALL_PASS, TWO_FAIL, ALL_PASS, runs), runs=runs)

    validated(outcome)
    assert [call.tree for call in runner.calls] == [
        TREES.base,
        *[TREES.with_tests] * runs,
        *[TREES.with_fix] * runs,
    ]
    assert len(runner.calls) == calls


def test_every_call_gets_the_digest_the_command_and_the_time_box() -> None:
    _, runner = check(script(ALL_PASS, TWO_FAIL, ALL_PASS))

    assert {(call.image_digest, call.test_cmd, call.timeout) for call in runner.calls} == {
        (DIGEST, CMD, TIMEOUT)
    }
    assert all(isinstance(call, RunnerCall) for call in runner.calls)


def test_a_is_a_smoke_run_whose_log_is_not_read() -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    results[0] = (1, "Interleaved noise, no report at all")

    result = validated(check(results)[0])

    assert result.fail_to_pass == (ONE, TWO)


def test_a_fail_to_fail_test_that_varies_does_not_reject_and_is_named_apart() -> None:
    before = [{**TWO_FAIL, FIVE: status} for status in ("failed", "skipped", "failed")]
    after = [{**ALL_PASS, FIVE: status} for status in ("failed", "error", "failed")]
    results = [ran(ALL_PASS), *map(ran, before), *map(ran, after)]

    result = validated(check(results)[0])

    assert result.varying == (FIVE,)
    assert FIVE not in {*result.fail_to_fail, *result.fail_to_pass, *result.pass_to_pass}
    assert result.fail_to_pass == (ONE, TWO)


def test_a_test_skipped_or_missing_a_status_in_both_b_and_c_is_in_no_list() -> None:
    before = {**TWO_FAIL, FIVE: "skipped", "tests/test_a.py::test_six": "error"}
    after = {**ALL_PASS, FIVE: "skipped", "tests/test_a.py::test_six": "error"}

    result = validated(check(script(ALL_PASS, before, after))[0])

    assert result.fail_to_pass == (ONE, TWO)
    assert result.pass_to_pass == (FOUR, THREE)
    assert result.fail_to_fail == ()
    assert result.varying == ()


def test_a_flake_policy_other_than_instance_or_test_is_refused_before_any_run() -> None:
    runner = FakeTestRunner([])

    error = raised(
        lambda: validate(
            runner,  # type: ignore[arg-type]  # pytest's __test__ attribute, set per instance
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
            flake_policy="rerun",
        ),
        ValueError,
    )

    assert str(error) == "unsupported flake policy: 'rerun' (only 'instance' or 'test')"
    assert runner.calls == []


@pytest.mark.parametrize("runs", [0, -1])
def test_fewer_than_one_flake_run_is_refused_before_any_run(runs: int) -> None:
    runner = FakeTestRunner([])

    raised(
        lambda: validate(
            runner,  # type: ignore[arg-type]  # pytest's __test__ attribute, set per instance
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=runs,
        ),
        ValueError,
    )

    assert runner.calls == []


# --- rejections ---------------------------------------------------------------------------


def rejected(outcome: Validated | Rejected) -> Rejected:
    """The rejection, or an assertion failure showing the validated result."""
    if not isinstance(outcome, Rejected):
        pytest.fail(f"expected a rejection, got {outcome}")
    return outcome


def with_run(
    results: list[RunResult | Exception], index: int, run: RunResult | Exception
) -> list[RunResult | Exception]:
    """``results`` with the answer at ``index`` replaced."""
    return [*results[:index], run, *results[index + 1 :]]


def varying_script(
    a: Outcomes, b: Sequence[Outcomes], c: Sequence[Outcomes]
) -> list[RunResult | Exception]:
    return [ran(a), *map(ran, b), *map(ran, c)]


def test_no_failed_to_passed_test_rejects_as_no_fail_to_pass_after_every_run() -> None:
    outcome, runner = check(script(ALL_PASS, ALL_PASS, ALL_PASS))

    result = rejected(outcome)

    assert (result.code, result.step) == ("no_fail_to_pass", "compare")
    assert len(runner.calls) == 7


def test_tests_failing_before_and_after_alone_are_not_a_fail_to_pass() -> None:
    failing = {ONE: "failed", TWO: "failed"}

    assert rejected(check(script(failing, failing, failing))[0]).code == "no_fail_to_pass"


def test_a_passed_to_failed_test_rejects_as_regression_naming_it() -> None:
    after = {**ALL_PASS, THREE: "failed"}

    result = rejected(check(script(ALL_PASS, TWO_FAIL, after))[0])

    assert (result.code, result.step) == ("regression", "compare")
    assert result.detail == THREE


@pytest.mark.parametrize(
    ("before", "after", "shown"),
    [
        ("passed", "error", "PASSED->NONE"),
        ("passed", "skipped", "PASSED->SKIPPED"),
        ("skipped", "failed", "SKIPPED->FAILED"),
        ("error", "failed", "NONE->FAILED"),
    ],
)
def test_exactly_four_changes_of_status_reject_as_an_abnormal_transition(
    before: str, after: str, shown: str
) -> None:
    outcome, _ = check(script(ALL_PASS, {**TWO_FAIL, FOUR: before}, {**ALL_PASS, FOUR: after}))

    result = rejected(outcome)

    assert (result.code, result.step, result.detail) == (
        "abnormal_transition",
        "compare",
        f"{FOUR} {shown}",
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [("failed", "error"), ("failed", "skipped"), ("error", "skipped"), ("skipped", "error")],
)
def test_the_other_changes_of_status_are_not_abnormal_and_are_in_no_list(
    before: str, after: str
) -> None:
    result = validated(
        check(script(ALL_PASS, {**TWO_FAIL, FOUR: before}, {**ALL_PASS, FOUR: after}))[0]
    )

    assert result.fail_to_pass == (ONE, TWO)
    assert FOUR not in {*result.pass_to_pass, *result.fail_to_fail, *result.varying}


def test_a_test_that_errored_or_was_skipped_before_and_passes_after_is_fail_to_pass() -> None:
    before = {ONE: "failed", TWO: "error", THREE: "skipped", FOUR: "passed", FIVE: "failed"}

    result = validated(check(script(ALL_PASS, before, ALL_PASS))[0])

    assert result.fail_to_pass == (ONE, THREE, TWO)
    assert result.pass_to_pass == (FOUR,)
    assert result.f2p_from == {ONE: "failed", TWO: "none", THREE: "skipped"}


def test_a_candidate_whose_only_improvement_is_a_setup_error_fixed_is_validated() -> None:
    before = {ONE: "error", TWO: "passed"}
    after = {ONE: "passed", TWO: "passed"}

    result = validated(check(script(after, before, after))[0])

    assert (result.fail_to_pass, result.pass_to_pass) == ((ONE,), (TWO,))
    assert result.f2p_from == {ONE: "none"}


def test_f2p_from_names_only_the_fail_to_pass_tests_with_the_spelling_of_c() -> None:
    before = {"a.py::t": "skipped", "a.py::u": "passed"}
    after = {"A.PY::T": "passed", "A.PY::U": "passed"}

    result = validated(check(script(after, before, after))[0])

    assert dict(result.f2p_from) == {"A.PY::T": "skipped"}


def test_the_abnormal_transition_detail_shows_the_two_statuses() -> None:
    result = rejected(
        check(script(ALL_PASS, {**TWO_FAIL, FOUR: "passed"}, {**ALL_PASS, FOUR: "error"}))[0]
    )

    assert result.detail == f"{FOUR} PASSED->NONE"


def test_ids_that_differ_between_b_and_c_reject_as_unstable_test_ids_naming_them() -> None:
    after = {**ALL_PASS, "tests/test_a.py::test_extra": "passed"}

    result = rejected(check(script(ALL_PASS, TWO_FAIL, after))[0])

    assert (result.code, result.step) == ("unstable_test_ids", "compare")
    assert result.detail == "tests/test_a.py::test_extra"


def test_ids_that_differ_between_repeats_of_one_configuration_reject_as_unstable() -> None:
    short = {key: value for key, value in TWO_FAIL.items() if key != FOUR}
    before = [TWO_FAIL, short, TWO_FAIL]

    result = rejected(check(varying_script(ALL_PASS, before, [ALL_PASS] * 3))[0])

    assert (result.code, result.detail) == ("unstable_test_ids", FOUR)


def test_a_test_that_vanishes_from_c_when_its_module_fails_to_collect_is_unstable() -> None:
    after = {key: value for key, value in ALL_PASS.items() if key != THREE}

    result = rejected(check(script(ALL_PASS, TWO_FAIL, after))[0])

    assert (result.code, result.detail) == ("unstable_test_ids", THREE)


@pytest.mark.parametrize(
    ("statuses", "where"),
    [
        (["failed", "passed", "failed"], "b"),
        (["passed", "failed", "passed"], "b"),
        (["passed", "passed", "failed"], "c"),
        (["failed", "passed", "passed"], "c"),
    ],
)
def test_a_test_that_varies_across_repeats_rejects_as_flaky_naming_it(
    statuses: list[str], where: str
) -> None:
    before = [TWO_FAIL] * 3
    after = [ALL_PASS] * 3
    if where == "b":
        before = [{**TWO_FAIL, THREE: status} for status in statuses]
    else:
        after = [{**ALL_PASS, THREE: status} for status in statuses]

    outcome, runner = check(varying_script(ALL_PASS, before, after))

    result = rejected(outcome)
    assert (result.code, result.step) == ("flaky", "compare")
    assert result.detail == THREE
    assert len(runner.calls) == 7


def test_a_fail_to_pass_test_that_varies_in_b_rejects_as_flaky() -> None:
    before = [{**TWO_FAIL, ONE: status} for status in ("failed", "passed", "failed")]

    result = rejected(check(varying_script(ALL_PASS, before, [ALL_PASS] * 3))[0])

    assert (result.code, result.detail) == ("flaky", ONE)


def test_unstable_ids_outrank_flaky_and_flaky_outranks_regression_and_the_rest() -> None:
    flaky_c = [{**ALL_PASS, THREE: status} for status in ("passed", "failed", "passed")]
    extra_c = [{**ALL_PASS, "tests/test_a.py::test_extra": "passed"}, *flaky_c[1:], flaky_c[2]]
    regress_c = [
        {**ALL_PASS, FOUR: "failed", THREE: status} for status in ("passed", "failed", "passed")
    ]

    assert (
        rejected(check(varying_script(ALL_PASS, [TWO_FAIL] * 3, extra_c))[0]).code
        == "unstable_test_ids"
    )
    assert rejected(check(varying_script(ALL_PASS, [TWO_FAIL] * 3, regress_c))[0]).code == "flaky"


def test_regression_outranks_an_abnormal_transition_and_both_outrank_no_fail_to_pass() -> None:
    both = {**ALL_PASS, THREE: "failed", FOUR: "error"}
    abnormal = {**ALL_PASS, FOUR: "error"}

    assert rejected(check(script(ALL_PASS, TWO_FAIL, both))[0]).code == "regression"
    assert rejected(check(script(ALL_PASS, ALL_PASS, abnormal))[0]).code == "abnormal_transition"


@pytest.mark.parametrize(
    ("index", "step", "calls"), [(0, "A", 1), (1, "B", 2), (3, "B", 4), (4, "C", 5), (6, "C", 7)]
)
def test_a_runner_timeout_rejects_with_its_step_and_no_further_call(
    index: int, step: str, calls: int
) -> None:
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, RunnerTimeout("over"))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("timeout", step, "over")
    assert len(runner.calls) == calls


@pytest.mark.parametrize(
    ("index", "step", "calls"), [(0, "A", 1), (1, "B", 2), (2, "B", 3), (4, "C", 5)]
)
def test_exit_125_rejects_as_env_install_even_when_the_log_is_a_good_report(
    index: int, step: str, calls: int
) -> None:
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, (125, log(ALL_PASS)))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("env_install", step, EXIT_125)
    assert len(runner.calls) == calls


def test_exit_125_with_an_unreadable_log_is_still_env_install() -> None:
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 1, (125, "docker: no such image"))

    result = rejected(check(results)[0])

    assert (result.code, result.detail) == ("env_install", EXIT_125)


@pytest.mark.parametrize(("index", "step", "calls"), [(0, "A", 1), (1, "B", 2), (4, "C", 5)])
def test_a_runner_install_error_rejects_as_env_install_with_no_further_call(
    index: int, step: str, calls: int
) -> None:
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, RunnerInstallError("pip"))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("env_install", step, "pip")
    assert len(runner.calls) == calls


NO_REPORT = "no pytest-json report was found in the log"
EMPTY_REPORT = "the report holds no tests and no collection errors"
# A report that is there and cannot be read: a test entry with no nodeid.
REFUSED_REPORT = "a test entry has no string 'nodeid': {'outcome': 'passed'}"


@pytest.mark.parametrize(
    ("bad", "detail"),
    [
        ("no report here", NO_REPORT),
        ("", NO_REPORT),
        (json.dumps({"tests": []}), EMPTY_REPORT),
        ("{not json", NO_REPORT),
    ],
)
@pytest.mark.parametrize(
    ("index", "step", "calls"), [(1, "B", 4), (3, "B", 4), (4, "C", 7), (6, "C", 7)]
)
def test_a_log_with_no_test_case_rejects_as_build_failure_after_the_state_s_runs(
    bad: str, detail: str, index: int, step: str, calls: int
) -> None:
    # Whatever the exit code: a run that reported no test case built nothing to test. The
    # runs still to come in its state are made first, so that a state whose every run
    # reported nothing is told from one run that did.
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, (1, bad))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("build_failure", step, detail)
    assert len(runner.calls) == calls


@pytest.mark.parametrize("exit_code", [1, 0])
@pytest.mark.parametrize(("index", "step", "calls"), [(1, "B", 2), (3, "B", 4), (4, "C", 5)])
def test_a_report_that_cannot_be_read_rejects_as_unparseable_log_with_no_further_call(
    exit_code: int, index: int, step: str, calls: int
) -> None:
    # A report is there and cannot be read: that is not a build failure, and the run
    # is refused as before, whatever the exit code.
    bad = json.dumps({"tests": [{"outcome": "passed"}]})
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, (exit_code, bad))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("unparseable_log", step, REFUSED_REPORT)
    assert len(runner.calls) == calls


def collection_error_log(nodeid: str) -> str:
    return json.dumps({"tests": [], "collectors": [{"nodeid": nodeid, "outcome": "failed"}]})


@pytest.mark.parametrize(("index", "calls"), [(1, 2), (2, 3), (3, 4)])
def test_a_collection_error_before_the_fix_rejects_at_once_as_tests_referencing_new_symbols(
    index: int, calls: int
) -> None:
    broken = (2, collection_error_log("tests/test_new.py"))
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, broken)

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step) == ("tests_reference_new_symbols", "B")
    assert result.detail == "collection failed for: tests/test_new.py"
    assert len(runner.calls) == calls


# --- a varying test that passed somewhere is never hidden in `varying` --------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (["passed"] * 3, ["failed", "error", "failed"]),
        (["passed", "failed", "passed"], ["failed"] * 3),
        (["passed"] * 3, ["skipped", "failed", "skipped"]),
        (["passed", "failed", "passed"], ["error"] * 3),
    ],
)
def test_a_test_that_passed_before_and_never_passes_after_is_a_regression_however_it_varies(
    before: list[str], after: list[str]
) -> None:
    runs_before = [{**TWO_FAIL, THREE: status} for status in before]
    runs_after = [{**ALL_PASS, THREE: status} for status in after]

    outcome, runner = check(varying_script(ALL_PASS, runs_before, runs_after))

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("regression", "compare", THREE)
    assert len(runner.calls) == 7


def test_a_varying_test_that_never_passes_in_b_or_c_is_still_only_listed_as_varying() -> None:
    runs_before = [{**TWO_FAIL, THREE: status} for status in ("failed", "error", "skipped")]
    runs_after = [{**ALL_PASS, THREE: status} for status in ("failed", "skipped", "error")]

    result = validated(check(varying_script(ALL_PASS, runs_before, runs_after))[0])

    assert result.varying == (THREE,)
    assert result.fail_to_pass == (ONE, TWO)


# --- a collection error in C ---------------------------------------------------------------


def log_with_collection_error(outcomes: Outcomes, *failed: str) -> str:
    tests = [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in outcomes.items()]
    collectors = [{"nodeid": nodeid, "outcome": "failed"} for nodeid in failed]
    return json.dumps({"tests": tests, "collectors": collectors})


@pytest.mark.parametrize(("index", "calls"), [(4, 5), (5, 6), (6, 7)])
def test_a_collection_error_in_c_rejects_as_unstable_test_ids_even_when_the_ids_match(
    index: int, calls: int
) -> None:
    broken = (2, log_with_collection_error(ALL_PASS, "tests/test_other.py", "tests/test_a.py"))
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, broken)

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == (
        "unstable_test_ids",
        "C",
        "collection failed for: tests/test_a.py, tests/test_other.py",
    )
    assert len(runner.calls) == calls


# --- skips and errors caused by imports (R3) -----------------------------------------------

LOGS = Path(__file__).parent / "fixtures" / "logs"
BODY = "tests/test_body.py"
RUNTIME = "tests/test_runtime.py"


@pytest.mark.parametrize(("index", "calls"), [(1, 7), (2, 7), (3, 7)])
def test_a_skip_by_a_failed_import_before_the_fix_rejects_as_tests_referencing_new_symbols(
    index: int, calls: int
) -> None:
    recorded = (0, (LOGS / "pytest_import_skips.log").read_text())
    results = with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), index, recorded)

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == (
        "tests_reference_new_symbols",
        "B",
        f"skipped by a failed import: {BODY}::test_body_importorskip, tests/test_mod_skip.py",
    )
    assert len(runner.calls) == calls


def test_a_collection_error_is_reported_before_an_import_skip_in_the_same_run() -> None:
    both = json.dumps(
        {
            "tests": [
                {
                    "nodeid": "a.py::t",
                    "outcome": "skipped",
                    "call": {"longrepr": "Skipped: could not import 'x': No module named 'x'"},
                }
            ],
            "collectors": [{"nodeid": "b.py", "outcome": "failed"}],
        }
    )

    outcome, _ = check(with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 1, (2, both)))

    assert rejected(outcome).detail == "collection failed for: b.py"


def test_an_ordinary_skip_before_the_fix_is_not_an_import_skip() -> None:
    plain = {"nodeid": f"{BODY}::test_plain_skip", "outcome": "skipped"}
    log_with_plain_skip = json.dumps(
        {"tests": [plain, *[{"nodeid": n, "outcome": o} for n, o in TWO_FAIL.items()]]}
    )
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    for index in (1, 2, 3):
        results = with_run(results, index, (1, log_with_plain_skip))
    results = [
        *results[:4],
        *[(0, log({**ALL_PASS, f"{BODY}::test_plain_skip": "skipped"}))] * 3,
    ]

    outcome, _ = check(results)

    result = validated(outcome)
    assert result.fail_to_pass == (ONE, TWO)


def test_import_errors_in_a_test_body_are_ordinary_failures_and_count_as_fail_to_pass() -> None:
    before = (LOGS / "pytest_runtime_import_error.log").read_text()
    after = {
        f"{RUNTIME}::{name}": "passed"
        for name in ("test_body_import_error", "test_body_attribute_error", "test_fine")
    }
    results: list[RunResult | Exception] = [
        (0, log(after)),
        *[(1, before)] * 3,
        *[(0, log(after))] * 3,
    ]

    result = validated(check(results)[0])

    assert result.fail_to_pass == (
        f"{RUNTIME}::test_body_attribute_error",
        f"{RUNTIME}::test_body_import_error",
    )
    assert result.pass_to_pass == (f"{RUNTIME}::test_fine",)
    assert dict(result.f2p_from) == {name: "failed" for name in result.fail_to_pass}


# --- the length of a rejection detail ------------------------------------------------------


def test_a_detail_up_to_the_limit_is_kept_whole() -> None:
    exact = "d" * DETAIL_LIMIT

    assert Rejected("regression", "compare", exact).detail == exact
    assert Rejected("regression", "compare", "").detail == ""


def test_a_longer_detail_is_cut_to_the_limit_and_ends_with_three_dots() -> None:
    cut = Rejected("regression", "compare", "d" * (DETAIL_LIMIT + 1)).detail

    assert cut == "d" * (DETAIL_LIMIT - 3) + "..."
    assert len(cut) == DETAIL_LIMIT


def test_a_regression_naming_a_hundred_tests_has_a_detail_within_the_limit() -> None:
    names = [f"tests/test_big.py::test_case_number_{n:04d}" for n in range(100)]
    before = {name: "passed" for name in names} | TWO_FAIL
    after = {name: "failed" for name in names} | ALL_PASS

    result = rejected(check(script(ALL_PASS, before, after))[0])

    assert result.code == "regression"
    assert len(result.detail) == DETAIL_LIMIT
    assert result.detail.startswith(", ".join(names[:5]))
    assert result.detail.endswith("...")
    assert DETAIL_LIMIT == 1000


# --- details, ordering and exit codes the runs must not mistake ---------------------------


def test_the_collection_error_detail_lists_the_collectors_in_sorted_order() -> None:
    broken = json.dumps(
        {
            "tests": [],
            "collectors": [
                {"nodeid": "tests/z.py", "outcome": "failed"},
                {"nodeid": "tests/a.py", "outcome": "failed"},
            ],
        }
    )

    result = rejected(check(with_run(script(ALL_PASS, TWO_FAIL, ALL_PASS), 1, (2, broken)))[0])

    assert result.detail == "collection failed for: tests/a.py, tests/z.py"


def test_varying_lists_every_varying_test_sorted_by_id() -> None:
    late, early = "tests/test_a.py::test_z", "tests/test_a.py::test_b"
    runs_before = [
        {**TWO_FAIL, late: status, early: status} for status in ("failed", "error", "failed")
    ]
    runs_after = [
        {**ALL_PASS, late: status, early: status} for status in ("failed", "skipped", "failed")
    ]

    result = validated(check(varying_script(ALL_PASS, runs_before, runs_after))[0])

    assert result.varying == (early, late)


@pytest.mark.parametrize("exit_code", [1, 2, 3, 4, 124, 126, 127, 137, 255])
@pytest.mark.parametrize("index", [0, 1, 3, 4, 6])
def test_an_exit_code_other_than_125_is_not_an_environment_failure(
    index: int, exit_code: int
) -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    log_of_that_run = (
        cast("RunResult", results[index])[1] if isinstance(results[index], tuple) else ""
    )
    results = with_run(results, index, (exit_code, log_of_that_run))

    outcome, runner = check(results)

    assert validated(outcome).fail_to_pass == (ONE, TWO)
    assert len(runner.calls) == 7


def test_when_the_c_runs_spell_an_id_differently_the_first_c_run_wins() -> None:
    before = {"a.py::t": "failed", "a.py::u": "passed"}
    spelled = [
        {"A.PY::T": "passed", "A.PY::U": "passed"},
        {"a.py::t": "passed", "a.py::u": "passed"},
        {"A.py::T": "passed", "A.py::U": "passed"},
    ]

    result = validated(check(varying_script(spelled[0], [before] * 3, spelled))[0])

    assert (result.fail_to_pass, result.pass_to_pass) == (("A.PY::T",), ("A.PY::U",))


# --- a test id reported twice in one run with different outcomes ------------------------------

DISPUTED = "tests/test_dup.py::test_twice"


def entries_log(*pairs: tuple[str, str]) -> str:
    """A report that lists every pair as it is given, so an id may appear twice."""
    tests = [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in pairs]
    return json.dumps({"tests": tests, "collectors": []})


def disputed_script(
    affected: Sequence[int], pair: tuple[str, str], before: str = "failed", after: str = "passed"
) -> list[RunResult | Exception]:
    """A validation whose runs at ``affected`` report DISPUTED twice, with ``pair``."""
    results: list[RunResult | Exception] = []
    for index in range(7):
        if index == 0:
            outcomes: Outcomes = ALL_PASS
        elif index <= 3:
            outcomes = TWO_FAIL
        else:
            outcomes = ALL_PASS
        extra = (
            [(DISPUTED, pair[0]), (DISPUTED, pair[1])]
            if index in affected
            else [(DISPUTED, before if 1 <= index <= 3 else after)]
        )
        results.append((1, entries_log(*outcomes.items(), *extra)))
    return results


@pytest.mark.parametrize("pair", [("failed", "passed"), ("passed", "failed")])
@pytest.mark.parametrize(
    "affected", [(1, 2, 3), (1,), (3,), (4, 5, 6), (4,), (6,), (1, 2, 3, 4, 5, 6)]
)
def test_an_id_with_two_outcomes_in_one_run_rejects_as_flaky_wherever_it_happens(
    affected: tuple[int, ...], pair: tuple[str, str]
) -> None:
    outcome, runner = check(disputed_script(affected, pair))

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("flaky", "compare", DISPUTED)
    assert len(runner.calls) == 7


def test_b_failed_and_passed_for_one_id_with_c_passed_is_not_fail_to_pass() -> None:
    # Probe D1: the id reads NONE in every B run and PASSED in every C run.
    outcome, _ = check(disputed_script((1, 2, 3), ("failed", "passed")))

    assert isinstance(outcome, Rejected)


def test_c_passed_and_failed_for_one_id_is_not_a_clean_validation() -> None:
    # Probe D2: the id reads NONE in every C run, and FAILED to NONE is in no list.
    outcome, _ = check(disputed_script((4, 5, 6), ("passed", "failed")))

    assert isinstance(outcome, Rejected)


def test_a_disputed_id_is_matched_across_runs_by_its_folded_spelling() -> None:
    # B spells the id in capitals and reports it twice in every run; C spells it as usual.
    shouting = DISPUTED.upper()
    disputed_b = entries_log(*TWO_FAIL.items(), (shouting, "failed"), (shouting, "passed"))
    results: list[RunResult | Exception] = [ran(ALL_PASS), *[(1, disputed_b)] * 3]
    results += [(0, entries_log(*ALL_PASS.items(), (DISPUTED, "passed")))] * 3

    outcome, _ = check(results)

    result = rejected(outcome)
    assert (result.code, result.detail) == ("flaky", DISPUTED)


def test_the_same_outcome_twice_is_not_disputed() -> None:
    twice_failed = entries_log(*TWO_FAIL.items(), (DISPUTED, "failed"), (DISPUTED, "failed"))
    twice_passed = entries_log(*ALL_PASS.items(), (DISPUTED, "passed"), (DISPUTED, "passed"))
    results: list[RunResult | Exception] = [ran(ALL_PASS), *[(1, twice_failed)] * 3]
    results += [(0, twice_passed)] * 3

    outcome, _ = check(results)

    assert validated(outcome).fail_to_pass == (ONE, TWO, DISPUTED)


# --- an import skip is judged after C (Code Boss's ruling on R3) ------------------------------

IMPORT_REASON = "('/work/t.py', 3, \"Skipped: could not import 'dep': No module named 'dep'\")"
OPTIONAL = "tests/test_optional.py::test_needs_dep"
OPTIONAL_MODULE = "tests/test_optional_module.py"


def import_skip_log(
    outcomes: Outcomes, skipped: Sequence[str] = (), modules: Sequence[str] = ()
) -> str:
    """A report in which ``skipped`` tests and ``modules`` were skipped by a failed import."""
    tests: list[dict[str, object]] = [
        {"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in outcomes.items()
    ]
    tests += [
        {"nodeid": nodeid, "outcome": "skipped", "call": {"longrepr": IMPORT_REASON}}
        for nodeid in skipped
    ]
    collectors = [
        {"nodeid": nodeid, "outcome": "skipped", "longrepr": IMPORT_REASON} for nodeid in modules
    ]
    return json.dumps({"tests": tests, "collectors": collectors})


def skip_script(
    b: tuple[Outcomes, Sequence[str], Sequence[str]],
    c: tuple[Outcomes, Sequence[str], Sequence[str]],
) -> list[RunResult | Exception]:
    a = (0, log(ALL_PASS))
    return [a, *[(1, import_skip_log(*b))] * 3, *[(0, import_skip_log(*c))] * 3]


def test_a_test_skipped_by_an_import_before_and_after_the_fix_does_not_reject() -> None:
    # Probe I1: an optional dependency missing from the image skips the test in B and in C.
    results = skip_script((TWO_FAIL, [OPTIONAL], []), (ALL_PASS, [OPTIONAL], []))

    outcome, runner = check(results)

    result = validated(outcome)
    assert result.fail_to_pass == (ONE, TWO)
    assert OPTIONAL not in (*result.pass_to_pass, *result.fail_to_fail, *result.varying)
    assert len(runner.calls) == 7


def test_a_module_skipped_by_an_import_before_and_after_the_fix_does_not_reject() -> None:
    # Probe I4: the same at module level; the collector is skipped in B and in C.
    results = skip_script((TWO_FAIL, [], [OPTIONAL_MODULE]), (ALL_PASS, [], [OPTIONAL_MODULE]))

    outcome, _ = check(results)

    assert validated(outcome).fail_to_pass == (ONE, TWO)


def test_a_test_skipped_by_an_import_before_the_fix_and_run_after_it_rejects() -> None:
    results = skip_script((TWO_FAIL, [OPTIONAL], []), ({**ALL_PASS, OPTIONAL: "passed"}, [], []))

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == (
        "tests_reference_new_symbols",
        "B",
        f"skipped by a failed import: {OPTIONAL}",
    )
    assert len(runner.calls) == 7


def test_a_module_skipped_by_an_import_before_the_fix_whose_tests_run_after_it_rejects() -> None:
    # The module's tests exist only in C, which would also read as unstable ids.
    results = skip_script(
        (TWO_FAIL, [], [OPTIONAL_MODULE]),
        ({**ALL_PASS, f"{OPTIONAL_MODULE}::test_x": "passed"}, [], []),
    )

    outcome, runner = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == (
        "tests_reference_new_symbols",
        "B",
        f"skipped by a failed import: {OPTIONAL_MODULE}",
    )
    assert len(runner.calls) == 7


def test_only_the_import_skips_that_c_does_not_repeat_are_named() -> None:
    other = "tests/test_other.py::test_needs_other"
    results = skip_script(
        (TWO_FAIL, [OPTIONAL, other], []), ({**ALL_PASS, other: "passed"}, [OPTIONAL], [])
    )

    outcome, _ = check(results)

    assert rejected(outcome).detail == f"skipped by a failed import: {other}"


def test_a_skip_that_c_repeats_is_matched_by_the_folded_id() -> None:
    results = skip_script((TWO_FAIL, [OPTIONAL], []), (ALL_PASS, [OPTIONAL.upper()], []))

    outcome, _ = check(results)

    assert validated(outcome).fail_to_pass == (ONE, TWO)


def test_a_plain_skip_that_uses_the_import_wording_rejects_like_an_import_skip() -> None:
    # Probe I2: the report cannot tell the two apart, so the wording decides.
    recorded = (LOGS / "pytest_plain_skip_wording.log").read_text()
    after = {
        "tests/test_wording.py::test_plain_skip_with_import_wording": "passed",
        "tests/test_wording.py::test_fine": "passed",
    }
    results = [(0, log(ALL_PASS)), *[(0, recorded)] * 3, *[ran(after)] * 3]

    outcome, _ = check(results)

    assert rejected(outcome).detail == (
        "skipped by a failed import: tests/test_mod_wording.py, "
        "tests/test_wording.py::test_plain_skip_with_import_wording"
    )


def test_a_skip_spelled_differently_in_b_and_c_is_still_the_same_skip() -> None:
    shouting = OPTIONAL.upper()

    outcome, _ = check(skip_script((TWO_FAIL, [shouting], []), (ALL_PASS, [OPTIONAL], [])))
    assert validated(outcome).fail_to_pass == (ONE, TWO)

    outcome, _ = check(skip_script((TWO_FAIL, [OPTIONAL], []), (ALL_PASS, [shouting], [])))
    assert validated(outcome).fail_to_pass == (ONE, TWO)


def test_a_skip_that_c_repeats_in_only_some_runs_is_flaky_not_a_new_symbol() -> None:
    skipped = import_skip_log(ALL_PASS, [OPTIONAL])
    passed = log({**ALL_PASS, OPTIONAL: "passed"})
    b = [(1, import_skip_log(TWO_FAIL, [OPTIONAL]))] * 3
    results: list[RunResult | Exception] = [
        ran(ALL_PASS),
        *b,
        (0, skipped),
        (0, passed),
        (0, passed),
    ]

    outcome, _ = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("flaky", "compare", OPTIONAL)


def test_a_skip_that_c_repeats_only_after_a_passing_run_is_flaky_not_a_new_symbol() -> None:
    skipped = import_skip_log(ALL_PASS, [OPTIONAL])
    passed = log({**ALL_PASS, OPTIONAL: "passed"})
    b = [(1, import_skip_log(TWO_FAIL, [OPTIONAL]))] * 3
    results: list[RunResult | Exception] = [
        ran(ALL_PASS),
        *b,
        (0, passed),
        (0, skipped),
        (0, passed),
    ]

    outcome, _ = check(results)

    result = rejected(outcome)
    assert (result.code, result.step, result.detail) == ("flaky", "compare", OPTIONAL)


def test_import_skips_named_from_different_b_runs_are_listed_sorted() -> None:
    first, second = "tests/test_z.py::test_z", "tests/test_a.py::test_a"
    skipping = [
        (1, import_skip_log(TWO_FAIL, [first])),
        (1, import_skip_log(TWO_FAIL, [second])),
        (1, import_skip_log(TWO_FAIL, [first])),
    ]
    results: list[RunResult | Exception] = [ran(ALL_PASS), *skipping, *[ran(ALL_PASS)] * 3]

    outcome, _ = check(results)

    assert rejected(outcome).detail == f"skipped by a failed import: {second}, {first}"


# --- flake_policy: test (E7): a varying test is pruned from both lists, not a rejection -----


def varying_f2p(where: str) -> tuple[list[Outcomes], list[Outcomes]]:
    """Three B and three C runs in which TWO varies (and passes somewhere) in B or in C."""
    statuses = ("failed", "passed", "failed")
    before: list[Outcomes] = [TWO_FAIL] * 3
    after: list[Outcomes] = [ALL_PASS] * 3
    if where == "b":
        before = [{**TWO_FAIL, TWO: status} for status in statuses]
    else:
        after = [{**ALL_PASS, TWO: status} for status in statuses]
    return before, after


@pytest.mark.parametrize("where", ["b", "c"])
def test_policy_test_prunes_a_fail_to_pass_test_that_varies_in_b_or_in_c(where: str) -> None:
    before, after = varying_f2p(where)

    outcome, _ = check(varying_script(ALL_PASS, before, after), flake_policy="test")

    assert isinstance(outcome, Validated), outcome
    assert outcome.flake_pruned is True
    assert outcome.flake_pruned_tests == (TWO,)
    assert outcome.fail_to_pass == (ONE,)
    assert outcome.pass_to_pass == (FOUR, THREE)
    assert outcome.flake_policy == "test"
    assert (outcome.g1_oracle, outcome.g2_pre_fix_failure, outcome.g3_flakiness) == (
        True,
        True,
        True,
    )


def test_policy_test_prunes_a_pass_to_pass_test_that_varies_in_c() -> None:
    after = [{**ALL_PASS, FOUR: status} for status in ("passed", "failed", "passed")]

    outcome, _ = check(varying_script(ALL_PASS, [TWO_FAIL] * 3, after), flake_policy="test")

    assert isinstance(outcome, Validated), outcome
    assert outcome.flake_pruned is True
    assert outcome.flake_pruned_tests == (FOUR,)
    assert outcome.fail_to_pass == (ONE, TWO)
    assert outcome.pass_to_pass == (THREE,)


def test_policy_test_prunes_an_id_one_run_reports_twice_with_two_outcomes() -> None:
    outcome, _ = check(disputed_script((1, 2, 3), ("failed", "passed")), flake_policy="test")

    assert isinstance(outcome, Validated), outcome
    assert outcome.flake_pruned is True
    assert outcome.flake_pruned_tests == (DISPUTED,)
    assert outcome.fail_to_pass == (ONE, TWO)


def test_policy_test_lists_the_dropped_tests_sorted() -> None:
    late, early = "tests/test_a.py::test_z", "tests/test_a.py::test_b"
    statuses = ("failed", "passed", "failed")
    runs_before = [{**TWO_FAIL, late: s, early: s} for s in statuses]
    runs_after = [{**ALL_PASS, late: s, early: s} for s in statuses]

    outcome, _ = check(varying_script(ALL_PASS, runs_before, runs_after), flake_policy="test")

    assert isinstance(outcome, Validated), outcome
    assert outcome.flake_pruned_tests == (early, late)
    assert outcome.fail_to_pass == (ONE, TWO)


def test_policy_test_still_rejects_a_regression_beside_a_pruned_test() -> None:
    before = [{**TWO_FAIL, ONE: status} for status in ("failed", "passed", "failed")]
    after = [{**ALL_PASS, FOUR: "failed"}] * 3  # a pass-to-pass test the fix breaks

    outcome, _ = check(varying_script(ALL_PASS, before, after), flake_policy="test")

    result = outcome
    assert isinstance(result, Rejected), result
    assert (result.code, result.step, result.detail) == ("regression", "compare", FOUR)


def test_policy_test_still_rejects_an_abnormal_transition_beside_a_pruned_test() -> None:
    before = [{**TWO_FAIL, ONE: status} for status in ("failed", "passed", "failed")]
    after = [{**ALL_PASS, FOUR: "error"}] * 3  # PASSED->NONE

    outcome, _ = check(varying_script(ALL_PASS, before, after), flake_policy="test")

    result = outcome
    assert isinstance(result, Rejected), result
    assert (result.code, result.step, result.detail) == (
        "abnormal_transition",
        "compare",
        f"{FOUR} PASSED->NONE",
    )


def test_policy_test_without_variance_changes_nothing_and_prunes_nothing() -> None:
    outcome, _ = check(script(ALL_PASS, TWO_FAIL, ALL_PASS), flake_policy="test")

    result = validated(outcome)

    assert result.flake_pruned is False
    assert result.flake_pruned_tests == ()
    assert result.fail_to_pass == (ONE, TWO)
    assert result.pass_to_pass == (FOUR, THREE)


def test_policy_test_leaves_a_never_passing_varying_test_in_varying_and_prunes_nothing() -> None:
    runs_before = [{**TWO_FAIL, THREE: status} for status in ("failed", "error", "skipped")]
    runs_after = [{**ALL_PASS, THREE: status} for status in ("failed", "skipped", "error")]

    outcome, _ = check(varying_script(ALL_PASS, runs_before, runs_after), flake_policy="test")

    result = validated(outcome)

    assert result.varying == (THREE,)
    assert result.flake_pruned is False
    assert result.flake_pruned_tests == ()


# --- flake_policy: test (E7): an empty fail-to-pass list after pruning rejects as flaky -----


def test_policy_test_with_every_fail_to_pass_test_varying_rejects_as_flaky_naming_them() -> None:
    statuses = ("failed", "passed", "failed")
    before = [{**TWO_FAIL, ONE: status, TWO: status} for status in statuses]

    outcome, _ = check(varying_script(ALL_PASS, before, [ALL_PASS] * 3), flake_policy="test")

    result = rejected(outcome)

    assert (result.code, result.step) == ("flaky", "compare")
    assert result.detail == f"{ONE}, {TWO}"


def test_policy_test_an_empty_fail_to_pass_list_after_pruning_rejects_as_flaky() -> None:
    # Nothing failed before the fix, so pruning the one varying pass-to-pass test leaves
    # no fail-to-pass test at all: the same rejection the instance policy would have made.
    after = [{**ALL_PASS, THREE: status} for status in ("passed", "failed", "passed")]

    outcome, _ = check(varying_script(ALL_PASS, [ALL_PASS] * 3, after), flake_policy="test")

    result = rejected(outcome)

    assert (result.code, result.step, result.detail) == ("flaky", "compare", THREE)


def test_policy_test_an_empty_fail_to_pass_list_without_variance_rejects_as_no_fail_to_pass() -> (
    None
):
    outcome, _ = check(script(ALL_PASS, ALL_PASS, ALL_PASS), flake_policy="test")

    result = rejected(outcome)

    assert (result.code, result.step) == ("no_fail_to_pass", "compare")
