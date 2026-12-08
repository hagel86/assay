"""Rejection-detail and comparison-loop tests for :func:`assay.collect.validation.validate`."""

from __future__ import annotations

import pytest
from test_validation import (
    ALL_PASS,
    CMD,
    DIGEST,
    FIVE,
    FOUR,
    ONE,
    THREE,
    TIMEOUT,
    TREES,
    TWO,
    TWO_FAIL,
    RunResult,
    check,
    entries_log,
    raised,
    ran,
    rejected,
    script,
    validated,
    varying_script,
)

from assay.collect.validation import Rejected, validate
from assay.testing.fake_testrunner import FakeTestRunner


@pytest.mark.parametrize("runs", [0, -1])
def test_fewer_than_one_flake_run_names_the_invalid_count_in_its_error(runs: int) -> None:
    runner = FakeTestRunner([])

    error = raised(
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

    assert str(error) == f"flake_runs must be at least 1, got {runs}", str(error)
    assert runner.calls == [], runner.calls


def test_multiple_unstable_test_ids_are_comma_separated_in_sorted_order() -> None:
    extra_z = "tests/test_a.py::test_extra_z"
    extra_a = "tests/test_a.py::test_extra_a"
    after = {**ALL_PASS, extra_z: "passed", extra_a: "passed"}

    result = rejected(check(script(ALL_PASS, TWO_FAIL, after))[0])

    assert result == Rejected("unstable_test_ids", "compare", f"{extra_a}, {extra_z}"), result


def test_a_disputed_id_does_not_stop_the_comparison_of_later_tests() -> None:
    early_disputed = "tests/test_a.py::test_0_disputed"
    disputed_b = entries_log(
        *TWO_FAIL.items(), (early_disputed, "failed"), (early_disputed, "passed")
    )
    clean_c = entries_log(*ALL_PASS.items(), (early_disputed, "passed"))
    results: list[RunResult | Exception] = [
        ran(ALL_PASS),
        *[(1, disputed_b)] * 3,
        *[(0, clean_c)] * 3,
    ]

    outcome, _ = check(results, flake_policy="test")
    result = validated(outcome)

    assert result.flake_pruned is True, result
    assert result.flake_pruned_tests == (early_disputed,), result
    assert result.fail_to_pass == (ONE, TWO), result
    assert result.pass_to_pass == (FOUR, THREE), result
    assert result.fail_to_fail == (FIVE,), result


def test_multiple_flaky_tests_under_instance_policy_are_comma_separated_in_sorted_order() -> None:
    after = [{**ALL_PASS, THREE: status, FOUR: status} for status in ("passed", "failed", "passed")]

    result = rejected(check(varying_script(ALL_PASS, [TWO_FAIL] * 3, after))[0])

    assert result == Rejected("flaky", "compare", f"{FOUR}, {THREE}"), result


def test_multiple_abnormal_transitions_are_comma_separated_in_sorted_order() -> None:
    after = {**ALL_PASS, THREE: "skipped", FOUR: "error"}

    result = rejected(check(script(ALL_PASS, TWO_FAIL, after))[0])

    assert result == Rejected(
        "abnormal_transition",
        "compare",
        f"{FOUR} PASSED->NONE, {THREE} PASSED->SKIPPED",
    ), result


def test_no_fail_to_pass_reports_its_exact_explanation() -> None:
    result = rejected(check(script(ALL_PASS, ALL_PASS, ALL_PASS))[0])

    assert result == Rejected(
        "no_fail_to_pass",
        "compare",
        "no test failed before the fix and passed after it",
    ), result
