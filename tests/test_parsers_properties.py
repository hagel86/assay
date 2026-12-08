"""What must hold of every log the parser reads, held over what Hypothesis draws.

Item 5 of the testing-methods brief. ``test_parsers.py`` pins the parser on reports recorded
from pytest. Here the report is whatever Hypothesis draws (ids that repeat, outcomes pytest
does not have, skips, failed collectors), set in a log among whatever else Hypothesis puts
there, and written on one line or over many:

- the parse is what the report says: each id's status as reported, an id listed twice with
  one status keeping it and with two losing it (``disputed``), the failed collectors in
  their order, the import skips sorted;
- nothing else in the log is ever read as a result: progress, summary lines, a brace that
  does not start a line, an object with no list of tests;
- of two reports, the last is the one read;
- the order of the tests changes nothing;
- ids are kept exactly as reported, two that differ only in case or in a space being two;
- a log with no report, or a report with nothing in it, is unparseable.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from random import Random
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog, parse

_ID = st.from_regex(r"tests/test_[a-z]{1,3}\.py::test_[a-z]{1,2}", fullmatch=True)
_OUTCOME = st.sampled_from(["passed", "failed", "skipped", "error", "xfail", "xpass", "weird"])
_STATUS = {
    "passed": TestStatus.PASSED,
    "failed": TestStatus.FAILED,
    "skipped": TestStatus.SKIPPED,
}
_WHY = st.sampled_from(
    [
        "Skipped: could not import module 'app'",
        "Skipped: could not import tests.test_x: boom",
        "Skipped: unavailable on this platform",
        None,
    ]
)
_PHASE = st.dictionaries(
    st.sampled_from(["setup", "call"]), st.fixed_dictionaries({"longrepr": _WHY}), max_size=2
)
# A test entry, a collector: the id as reported, the outcome, and what else it says.
_ENTRY = st.tuples(_ID, _OUTCOME, _PHASE)
_COLLECTOR = st.tuples(_ID, st.sampled_from(["passed", "failed", "skipped"]), _WHY)
_REPORT = st.tuples(st.lists(_ENTRY, max_size=10), st.lists(_COLLECTOR, max_size=4))
# What else a log has in it. None starts a line with an object holding a list of tests.
_NOISE = st.sampled_from(
    [
        "",
        "....",
        "F...",
        "PASSED tests/test_a.py::test_b",
        "FAILED tests/test_a.py::test_c - AssertionError",
        "===== 1 failed, 3 passed in 0.01s ====.",
        "collecting ... 4 items",
        '{"created": 1.75, "duration": 0.2}',
        '{"tests": "not a list"}',
        "x = {'tests': []}",
        '  {"tests": []}',
        '{"tests": [1, 2',
        "{\n",
        "==== ERRORS ====",
    ]
)
_Entry = tuple[str, str, dict[str, dict[str, str | None]]]
_Collector = tuple[str, str, str | None]


def _test(entry: _Entry) -> dict[str, Any]:
    nodeid, outcome, phases = entry
    return {"nodeid": nodeid, "outcome": outcome, "lineno": 3, **phases}


def _collector(one: _Collector) -> dict[str, Any]:
    nodeid, outcome, why = one
    return {"nodeid": nodeid, "outcome": outcome, "result": "x", "longrepr": why}


def _document(tests: Sequence[_Entry], collectors: Sequence[_Collector], indent: int | None) -> str:
    report = {
        "created": 1.75,
        "duration": 0.2,
        "exitcode": 1,
        "root": "/work",
        "tests": [_test(entry) for entry in tests],
        "collectors": [_collector(one) for one in collectors],
        "summary": {"passed": 1},
    }
    return json.dumps(report, indent=indent)


def _an_import_skip(text: str | None) -> bool:
    return text is not None and "Skipped: could not import" in text


def _said(tests: Sequence[_Entry], collectors: Sequence[_Collector]) -> ParsedLog | None:
    """What the parse is to be, from the report alone, as the parser's contract says it."""
    listed: dict[str, set[TestStatus]] = {}
    skips: list[str] = []
    for nodeid, outcome, phases in tests:
        listed.setdefault(nodeid, set()).add(_STATUS.get(outcome, TestStatus.NONE))
        if outcome == "skipped" and any(_an_import_skip(p["longrepr"]) for p in phases.values()):
            skips.append(nodeid)
    statuses = {
        nodeid: next(iter(ones)) if len(ones) == 1 else TestStatus.NONE
        for nodeid, ones in listed.items()
    }
    disputed = {nodeid for nodeid, ones in listed.items() if len(ones) > 1}
    errors = [nodeid for nodeid, outcome, _ in collectors if outcome == "failed"]
    skips.extend(
        nodeid
        for nodeid, outcome, why in collectors
        if outcome == "skipped" and _an_import_skip(why)
    )
    if not statuses and not errors and not skips:
        return None
    return ParsedLog(statuses, tuple(errors), tuple(sorted(skips)), tuple(sorted(disputed)))


def _log(before: Sequence[str], document: str, after: Sequence[str]) -> str:
    lines = [*before, document, *after]
    return "\n".join(lines) + "\n"


@settings(max_examples=150)
@given(
    report=_REPORT,
    before=st.lists(_NOISE, max_size=4),
    after=st.lists(_NOISE, max_size=4),
    indent=st.none() | st.integers(0, 4),
)
def test_the_parse_is_what_the_report_says_and_nothing_else_in_the_log(
    report: tuple[list[_Entry], list[_Collector]],
    before: list[str],
    after: list[str],
    indent: int | None,
) -> None:
    tests, collectors = report
    log = _log(before, _document(tests, collectors, indent), after)
    expected = _said(tests, collectors)
    if expected is None:
        with pytest.raises(UnparseableLog):
            parse(log)
        return
    got = parse(log)
    assert dict(got.statuses) == dict(expected.statuses)
    assert (got.collection_errors, got.import_skips, got.disputed) == (
        expected.collection_errors,
        expected.import_skips,
        expected.disputed,
    )


@settings(max_examples=150)
@given(
    first=_REPORT,
    last=_REPORT,
    between=st.lists(_NOISE, max_size=3),
    indent=st.none() | st.integers(0, 4),
)
def test_of_two_reports_in_a_log_the_last_is_the_one_read(
    first: tuple[list[_Entry], list[_Collector]],
    last: tuple[list[_Entry], list[_Collector]],
    between: list[str],
    indent: int | None,
) -> None:
    log = _log([_document(*first, indent)], _document(*last, None), between)
    expected = _said(*last)
    if expected is None:
        with pytest.raises(UnparseableLog):
            parse(log)
        return
    got = parse(log)
    assert dict(got.statuses) == dict(expected.statuses)
    assert (got.collection_errors, got.import_skips, got.disputed) == (
        expected.collection_errors,
        expected.import_skips,
        expected.disputed,
    )


@given(report=_REPORT)
def test_the_order_of_the_tests_changes_nothing(
    report: tuple[list[_Entry], list[_Collector]],
) -> None:
    tests, collectors = report
    shuffled = list(tests)
    Random(5).shuffle(shuffled)
    try:
        one = parse(_log([], _document(tests, collectors, None), []))
    except UnparseableLog:
        one = None
    try:
        other = parse(_log([], _document(shuffled, collectors, None), []))
    except UnparseableLog:
        other = None
    assert one == other


@given(report=_REPORT, extra=_ENTRY)
def test_one_more_test_adds_its_own_line_and_changes_no_other(
    report: tuple[list[_Entry], list[_Collector]], extra: _Entry
) -> None:
    tests, collectors = report
    nodeid, outcome, _ = extra
    if any(nodeid == one[0] for one in tests):
        return
    try:
        before = parse(_log([], _document(tests, collectors, None), []))
    except UnparseableLog:
        before = ParsedLog({}, (), (), ())
    after = parse(_log([], _document([*tests, extra], collectors, None), []))
    status = _STATUS.get(outcome, TestStatus.NONE)
    assert dict(after.statuses) == {**before.statuses, nodeid: status}
    assert after.collection_errors == before.collection_errors
    assert set(after.import_skips) >= set(before.import_skips)
    assert after.disputed == before.disputed


@given(outcome=_OUTCOME, folded=_OUTCOME)
def test_two_ids_that_fold_together_are_two_ids_with_a_status_each(
    outcome: str, folded: str
) -> None:
    # Case and a space at either end are what a comparison folds away. The parse does not.
    tests: list[_Entry] = [
        ("tests/test_a.py::test_b", outcome, {}),
        ("TESTS/Test_A.py::Test_B", folded, {}),
        (" tests/test_a.py::test_b ", folded, {}),
    ]
    got = parse(_log([], _document(tests, [], None), []))
    assert dict(got.statuses) == {
        nodeid: _STATUS.get(one, TestStatus.NONE) for nodeid, one, _ in tests
    }
    assert got.disputed == ()


@given(log=st.lists(_NOISE, max_size=8))
def test_a_log_with_no_report_in_it_is_unparseable(log: list[str]) -> None:
    with pytest.raises(UnparseableLog):
        parse("\n".join(log) + "\n")


@given(collectors=st.lists(_COLLECTOR, max_size=4))
def test_a_report_of_which_nothing_is_a_test_a_failed_collector_or_an_import_skip_is_unparseable(
    collectors: list[_Collector],
) -> None:
    quiet = [one for one in collectors if one[1] != "failed" and not _an_import_skip(one[2])]
    with pytest.raises(UnparseableLog):
        parse(_log([], _document([], quiet, None), []))


@given(blank=st.text(alphabet=" \t", min_size=0, max_size=3), outcome=_OUTCOME)
def test_a_test_entry_with_an_id_that_is_blank_makes_the_log_unparseable(
    blank: str, outcome: str
) -> None:
    with pytest.raises(UnparseableLog):
        parse(_log([], _document([(blank, outcome, {})], [], None), []))
