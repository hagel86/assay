"""Parser for a pytest ``--json-report`` document inside a run's log (COLLECTOR 5.5).

A log is the runner's text output with the JSON report somewhere in it: the whole
log, a trailing one-liner, or an indented document after the failure summary. Every
line-starting ``{`` is tried as a document start, and the last one that decodes to
an object with a list ``tests`` is the report. Nothing else in the log (progress
dots, ``PASSED x::y`` summary lines, noise) is ever read as a test result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class TestStatus(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    NONE = "NONE"


class UnparseableLog(ValueError):
    """The log holds no readable report."""


@dataclass(frozen=True)
class ParsedLog:
    statuses: Mapping[str, TestStatus]
    collection_errors: tuple[str, ...]
    import_skips: tuple[str, ...] = ()


_LINE_START_BRACE = re.compile(r"^\{", re.MULTILINE)
_OUTCOME_STATUSES: Mapping[str, TestStatus] = {
    "passed": TestStatus.PASSED,
    "failed": TestStatus.FAILED,
    "skipped": TestStatus.SKIPPED,
    "error": TestStatus.NONE,
}


def normalize_test_id(nodeid: str) -> str:
    """The comparison form of a test id: whitespace-trimmed and case-folded."""
    return nodeid.strip().casefold()


def _last_report(log: str) -> object:
    """The last line-starting ``{`` that decodes to an object with a list ``tests``."""
    decoder = json.JSONDecoder()
    report: object = None
    for match in _LINE_START_BRACE.finditer(log):
        try:
            candidate, _ = decoder.raw_decode(log, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("tests"), list):
            report = candidate
    return report


def _entry_status(entry: object) -> tuple[str, TestStatus]:
    """The folded id and mapped status of one ``tests`` entry; anything odd raises."""
    if not isinstance(entry, dict):
        raise UnparseableLog(f"a test entry is not an object: {entry!r}")
    nodeid = entry.get("nodeid")
    if not isinstance(nodeid, str):
        raise UnparseableLog(f"a test entry has no string 'nodeid': {entry!r}")
    outcome = entry.get("outcome")
    if not isinstance(outcome, str):
        raise UnparseableLog(f"a test entry has no string 'outcome': {entry!r}")
    return normalize_test_id(nodeid), _OUTCOME_STATUSES.get(outcome, TestStatus.NONE)


def _collection_errors(report: Mapping[str, object]) -> tuple[str, ...]:
    """The raw nodeids of the failed ``collectors``, in order (missing means none)."""
    collectors = report.get("collectors")
    if not isinstance(collectors, list):
        return ()
    errors: list[str] = []
    for collector in collectors:
        if isinstance(collector, dict) and collector.get("outcome") == "failed":
            nodeid = collector.get("nodeid")
            if isinstance(nodeid, str):
                errors.append(nodeid)
    return tuple(errors)


def parse(log: str) -> ParsedLog:
    """The per-test statuses and collection errors of the last report in ``log``.

    Known outcomes map to their status; ``error`` and every unknown outcome (xfail,
    xpass, ...) map to ``NONE``. Ids that fold together share one key: agreeing
    statuses keep that status, disputed ones fall to ``NONE``.
    """
    document = _last_report(log)
    if not isinstance(document, dict):
        raise UnparseableLog("no pytest-json report was found in the log")

    tests = document.get("tests")
    if not isinstance(tests, list):  # _last_report already required this; narrows types
        raise UnparseableLog("the report's 'tests' is not a list")

    statuses: dict[str, TestStatus] = {}
    for entry in tests:
        key, status = _entry_status(entry)
        seen = statuses.get(key)
        if seen is not None and seen is not status:
            statuses[key] = TestStatus.NONE
        else:
            statuses[key] = status

    errors = _collection_errors(document)
    if not statuses and not errors:
        raise UnparseableLog("the report holds no tests and no collection errors")
    return ParsedLog(statuses, errors)
