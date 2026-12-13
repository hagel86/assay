"""The reader of a pytest log from a task image, fuzzed (item 7 of the testing-methods brief).

A task's tests are the agent's, and so is every line they print. The grader reads the run's
log for the last line-starting JSON object with a list ``tests``, and what it asks of the
reader here is written apart from its code:

- a report in the log is read as it was written: each test's status under its id as reported,
  a disputed id falling to none, the failed collectors in their order, the skips by a failed
  import, and the last report of the log is the one;
- **any** text is answered, and the only answer that is not a report is ``UnparseableLog``:
  a log nested past what the decoder follows raises nothing;
- a log written to make every line start fail late is not waited out: the reading gives up
  once more than a budget of it has been read in attempts that failed.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from assay.parsers import pytest_json
from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog

_ID = st.from_regex(r"[A-Za-z_][A-Za-z0-9_/]{0,10}(\.py)?(::[A-Za-z_]+)?", fullmatch=True)
_OUTCOME = st.sampled_from(["passed", "failed", "skipped", "error", "xfail", "PASSED"])
_LONGREPR = st.sampled_from(
    ["assert 1 == 2", "Skipped: could not import module", "E   could not import", None, 7]
)
_PHASE: st.SearchStrategy[object] = st.one_of(
    st.none(), st.fixed_dictionaries({"longrepr": _LONGREPR}), st.just({"duration": 0.01})
)
_TEST = st.fixed_dictionaries(
    {"nodeid": _ID, "outcome": _OUTCOME},
    optional={"setup": _PHASE, "call": _PHASE, "teardown": _PHASE},
)
_COLLECTOR = st.fixed_dictionaries(
    {"nodeid": _ID, "outcome": _OUTCOME}, optional={"longrepr": _LONGREPR}
)
_REPORT = st.fixed_dictionaries(
    {"tests": st.lists(_TEST, max_size=4)},
    optional={
        "collectors": st.lists(_COLLECTOR, max_size=3),
        "exitcode": st.integers(0, 5),
        "summary": st.fixed_dictionaries({"total": st.integers(0, 6)}),
    },
)

# Lines a runner prints about a report. None starts a document that could be a report, and
# the two in braces are starts that fail: the worst a log can hold before a report.
_JUNK = st.lists(
    st.one_of(
        st.sampled_from(
            [
                "",
                "PASSED tests/test_a.py::test_one",
                "...",
                "= FAILURES =",
                "[100%]",
                "{'repr': 1}",
                '  {"indented": 1}',
                '{"a": ',
                '{"b": "unterminated',
            ]
        ),
        st.text(alphabet="abc 0123[]().:", max_size=20).map(
            lambda text: text if text[:1] not in "{}]," else "~" + text[1:]
        ),
    ),
    max_size=4,
)

_STATUS = {
    "passed": TestStatus.PASSED,
    "failed": TestStatus.FAILED,
    "skipped": TestStatus.SKIPPED,
    "error": TestStatus.NONE,
}
_IMPORT_SKIP = "Skipped: could not import"


def _says_import_skip(text: object) -> bool:
    return isinstance(text, str) and _IMPORT_SKIP in text


def _test_skipped_for_an_import(entry: dict[str, object]) -> bool:
    if entry["outcome"] != "skipped":
        return False
    for phase in ("setup", "call"):
        detail = entry.get(phase)
        if isinstance(detail, dict) and _says_import_skip(detail.get("longrepr")):
            return True
    return False


def _law(report: dict[str, object]) -> ParsedLog | None:
    """What the reader must make of ``report``, by its own words; None where it must say the
    log is unparseable."""
    statuses: dict[str, TestStatus] = {}
    disputed: set[str] = set()
    skips: list[str] = []
    tests = report["tests"]
    assert isinstance(tests, list)
    for entry in tests:
        assert isinstance(entry, dict)
        nodeid, status = entry["nodeid"], _STATUS.get(entry["outcome"], TestStatus.NONE)
        if nodeid in statuses and statuses[nodeid] is not status:
            disputed.add(nodeid)
            statuses[nodeid] = TestStatus.NONE
        else:
            statuses[nodeid] = status
        if _test_skipped_for_an_import(entry):
            skips.append(nodeid)
    collectors = report.get("collectors", [])
    assert isinstance(collectors, list)
    errors = tuple(
        collector["nodeid"]
        for collector in collectors
        if isinstance(collector, dict) and collector["outcome"] == "failed"
    )
    skips += [
        collector["nodeid"]
        for collector in collectors
        if isinstance(collector, dict)
        and collector["outcome"] == "skipped"
        and _says_import_skip(collector.get("longrepr"))
    ]
    if not statuses and not errors and not skips:
        return None
    return ParsedLog(statuses, errors, tuple(sorted(skips)), tuple(sorted(disputed)))


def _text(report: dict[str, object], pretty: bool) -> str:
    return json.dumps(report, indent=2 if pretty else None)


@settings(max_examples=150, deadline=None)
@example(
    reports=[
        {"tests": [{"nodeid": "tests/test_a.py::t", "outcome": "passed"}]},
        {"tests": [], "collectors": [{"nodeid": "tests/test_b.py", "outcome": "failed"}]},
    ],
    before=['{"a": '],
    between=[],
    after=["PASSED"],
    pretty=False,
)
@given(
    reports=st.lists(_REPORT, min_size=1, max_size=2),
    before=_JUNK,
    between=_JUNK,
    after=_JUNK,
    pretty=st.booleans(),
)
def test_the_last_report_in_a_log_is_read_as_it_was_written(
    reports: list[dict[str, object]],
    before: list[str],
    between: list[str],
    after: list[str],
    pretty: bool,
) -> None:
    parts = [*before, _text(reports[0], pretty)]
    for report in reports[1:]:
        parts += [*between, _text(report, pretty)]
    log = "\n".join([*parts, *after])
    assert pytest_json.count_reports(log) == len(reports), log
    assert pytest_json.raw_report(log) == reports[-1], log
    expected = _law(reports[-1])
    if expected is None:
        with pytest.raises(UnparseableLog):
            pytest_json.parse(log)
    else:
        assert pytest_json.parse(log) == expected, log


# What a test can print to make the reader's work long: starts that nest without end, each
# read from again by the start after it.
_NEST = st.builds(lambda depth: '{"a":\n' * depth, st.integers(1, 40_000))
_ANY = st.lists(
    st.one_of(
        _NEST,
        st.sampled_from(["{", "}", "]", '"', ":", ", ", "1}", '{"tests": ', "tests"]),
        st.text(max_size=200),
    ),
    max_size=12,
)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
# Nested past what the decoder follows: on Python 3.12 from 9,997 objects on.
@example(pieces=['{"a":\n'] * 40_000)
@given(pieces=_ANY)
def test_any_log_is_answered_and_nothing_but_unparseable_is_raised(pieces: list[str]) -> None:
    log = "\n".join(pieces)
    reads: tuple[Callable[[str], object], ...] = (
        pytest_json.count_reports,
        pytest_json.raw_report,
        pytest_json.parse,
    )
    for read in reads:
        try:
            read(log)
        except UnparseableLog:
            pass


# 48 KB of starts that each read on to the end of the log, and so does the start after it.
_LATE = '{"a":\n' * 8_000
# The same, nested past what the decoder follows: every start is read ten thousand lines in.
_DEEP = '{"a":\n' * 40_000


def test_a_log_written_to_make_every_start_fail_late_is_not_waited_out() -> None:
    for log in (_LATE, _DEEP):
        started = time.perf_counter()
        assert pytest_json.count_reports(log) == 0
        # Half a second is generous: on the machine this was written on it is a few thousandths.
        assert time.perf_counter() - started < 0.5, len(log)


def test_the_reading_gives_up_once_more_than_its_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late = '{"a":\n' * 100 + "1}" * 100
    report = json.dumps({"tests": [{"nodeid": "tests/test_a.py::t", "outcome": "passed"}]})
    log = f"{late}\n{report}\n"
    assert pytest_json.count_reports(log) == 1
    assert pytest_json.parse(log).statuses == {"tests/test_a.py::t": TestStatus.PASSED}
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", 4_096)
    assert pytest_json.count_reports(log) == 0
    with pytest.raises(UnparseableLog):
        pytest_json.parse(log)
    # A report is not a failed attempt, and costs nothing: two are found on a budget of
    # less than either.
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", 16)
    assert pytest_json.count_reports(f"{report}\n{report}\n") == 2


# A start that fails at once: the brace is read, the ``x`` is not a property name.
_Fails = "{x\n"
_ONE_TEST_REPORT = json.dumps({"tests": [{"nodeid": "tests/test_a.py::t", "outcome": "passed"}]})


def test_spending_exactly_the_budget_is_not_more_than_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Kills x__read__mutmut_3 (the spending starts at one, so the second start goes over)
    # and x__read__mutmut_15 (``>=``: the budget itself refuses).
    log = f"{_Fails}{_Fails}{_ONE_TEST_REPORT}\n"
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", 2)
    assert pytest_json.count_reports(log) == 1
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", 1)
    assert pytest_json.count_reports(log) == 0


def test_a_failed_start_is_charged_from_where_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Kills x__read__mutmut_14, which charges the start's offset as well as what was read.
    log = f"{'x' * 40}\n{_Fails}{_ONE_TEST_REPORT}\n"
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", 2)
    assert pytest_json.count_reports(log) == 1


def test_a_start_nested_past_the_decoder_is_charged_the_rest_of_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Kills x__read__mutmut_11, which charges the start's offset as well as the rest.
    start = len("noise\n")
    log = "noise\n" + '{"a":' + "[" * 100_000 + f"\n{_ONE_TEST_REPORT}\n"
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", len(log) - start)
    assert pytest_json.count_reports(log) == 1
    monkeypatch.setattr(pytest_json, "_SCAN_BUDGET", len(log) - start - 1)
    assert pytest_json.count_reports(log) == 0
