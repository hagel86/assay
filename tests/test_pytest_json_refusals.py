"""The pytest-log parser's refusals: every ``UnparseableLog`` says exactly what it refused.

``tests/test_parsers.py`` holds the parser's main body and checks that a bad log raises
``UnparseableLog``. This file pins what each refusal says — an entry that is not an object
or has no string id, a blank id, no string outcome, a log with no report, a report with
nothing in it — and what ``raw_report`` hands back: the last report of the log, and none
when there is no report.
"""

from __future__ import annotations

import json

import pytest

from assay.parsers.pytest_json import TestStatus, UnparseableLog, count_reports, parse, raw_report

P, F = TestStatus.PASSED, TestStatus.FAILED


def report(*tests: tuple[str, str]) -> str:
    """A minimal report document: the fields the parser reads."""
    return json.dumps(
        {"tests": [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in tests]}
    )


def refused(log: str) -> str:
    """The message of the ``UnparseableLog`` ``parse`` raises for ``log``; a missing
    raise is an assertion failure, not a crash."""

    with pytest.raises(UnparseableLog) as exc:
        parse(log)
    return str(exc.value)


# --- a tests entry the report cannot be read from --------------------------------


def test_an_entry_that_is_not_an_object_is_named_as_such() -> None:
    log = json.dumps({"tests": ["tests/test_a.py::t"]})

    assert refused(log) == "a test entry is not an object: 'tests/test_a.py::t'"


def test_an_entry_without_a_string_id_is_named_as_such() -> None:
    log = json.dumps({"tests": [{"outcome": "passed"}]})

    assert refused(log) == "a test entry has no string 'nodeid': {'outcome': 'passed'}"


def test_an_entry_with_a_blank_id_is_named_as_such() -> None:
    log = json.dumps({"tests": [{"nodeid": "", "outcome": "passed"}]})

    assert refused(log) == (
        "a test entry has a blank 'nodeid': {'nodeid': '', 'outcome': 'passed'}"
    )


def test_an_entry_without_a_string_outcome_is_named_as_such() -> None:
    log = json.dumps({"tests": [{"nodeid": "tests/test_a.py::t"}]})

    assert refused(log) == (
        "a test entry has no string 'outcome': {'nodeid': 'tests/test_a.py::t'}"
    )


# --- a log with no report, and a report with nothing in it ------------------------


def test_a_log_without_a_report_says_so() -> None:
    log = "PASSED tests/test_a.py::t\n==== 1 passed in 0.01s ====\n"

    assert refused(log) == "no pytest-json report was found in the log"


def test_a_report_with_no_tests_and_no_collection_errors_says_so() -> None:
    assert refused(json.dumps({"tests": [], "collectors": []})) == (
        "the report holds no tests and no collection errors"
    )


# --- what raw_report hands back ---------------------------------------------------


def test_raw_report_is_the_last_report_of_the_log_and_none_without_one() -> None:
    first = json.dumps({"tests": [{"nodeid": "a.py::old", "outcome": "passed"}]})
    last = json.dumps({"tests": [{"nodeid": "a.py::new", "outcome": "failed"}]})

    got = raw_report(f"noise\n{first}\nmid\n{last}\ntrailer\n")

    assert got is not None
    assert got["tests"] == [{"nodeid": "a.py::new", "outcome": "failed"}]
    assert raw_report("PASSED tests/test_a.py::t, and no braces anywhere") is None


def test_an_object_without_a_list_of_tests_is_never_a_report() -> None:
    noise = json.dumps({"created": 1.75, "duration": 0.2})

    assert raw_report(f"{noise}\n") is None
    assert refused(f"{noise}\n") == "no pytest-json report was found in the log"

    log = f"{noise}\n{report(('tests/test_a.py::t', 'passed'))}\n"
    got = raw_report(log)
    assert got is not None
    assert got["tests"] == [{"nodeid": "tests/test_a.py::t", "outcome": "passed"}]
    assert dict(parse(log).statuses) == {"tests/test_a.py::t": P}


def test_a_report_is_read_whole_even_when_a_later_line_starts_inside_it() -> None:
    first = '{"tests": [\n{"nodeid": "a.py::one", "outcome": "passed"}\n]}'
    log = f"{first}\n{report(('a.py::two', 'failed'))}\n"

    assert count_reports(log) == 2
    got = raw_report(log)
    assert got is not None
    assert got["tests"] == [{"nodeid": "a.py::two", "outcome": "failed"}]
    assert dict(parse(log).statuses) == {"a.py::two": F}
