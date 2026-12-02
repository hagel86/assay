"""A/B/C validation (COLLECTOR 5.5, 5.6): runs, lists, gates and the runner calls made."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path

import pytest

from assay.collect.validation import Rejected, Trees, Validated, validate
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
        runner,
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
    assert result.pass_to_pass == (THREE, FOUR)
    assert result.fail_to_fail == (FIVE,)
    assert result.pass_to_fail == ()
    assert result.varying == ()


def test_the_lists_are_sorted_by_id_whatever_the_order_in_the_log() -> None:
    before = {FOUR: "passed", TWO: "failed", THREE: "passed", ONE: "failed"}
    after = {TWO: "passed", ONE: "passed", FOUR: "passed", THREE: "passed"}

    result = validated(check(script(after, before, after))[0])

    assert result.fail_to_pass == (ONE, TWO)
    assert result.pass_to_pass == (THREE, FOUR)


def test_test_ids_are_case_folded_and_trimmed_when_b_and_c_are_compared() -> None:
    before = {"Tests/Test_A.py::Test_One": "failed", "tests/test_a.py::test_two": "passed"}
    after = {" tests/test_a.py::test_one": "passed", "TESTS/TEST_A.PY::TEST_TWO": "passed"}

    result = validated(check(script(after, before, after))[0])

    assert result.fail_to_pass == ("tests/test_a.py::test_one",)
    assert result.pass_to_pass == ("tests/test_a.py::test_two",)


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
    assert result.pass_to_pass == (THREE, FOUR)
    assert result.fail_to_fail == ()
    assert result.varying == ()


def test_a_flake_policy_other_than_instance_is_refused_before_any_run() -> None:
    runner = FakeTestRunner([])

    error = raised(
        lambda: validate(
            runner,
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
            flake_policy="test",
        ),
        ValueError,
    )

    assert "test" in str(error)
    assert runner.calls == []


@pytest.mark.parametrize("runs", [0, -1])
def test_fewer_than_one_flake_run_is_refused_before_any_run(runs: int) -> None:
    runner = FakeTestRunner([])

    raised(
        lambda: validate(
            runner,
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=runs,
        ),
        ValueError,
    )

    assert runner.calls == []
