"""Parser for a pytest ``--json-report`` document inside a run's log (COLLECTOR 5.5).

A log is the runner's text output with the JSON report somewhere in it: the whole
log, a trailing one-liner, or an indented document after the failure summary. Every
line-starting ``{`` is tried as a document start, and the last one that decodes to
an object with a list ``tests`` is the report. Nothing else in the log (progress
dots, ``PASSED x::y`` summary lines, noise) is ever read as a test result.

From the report, ``parse`` reads each test's status under its id exactly as
reported, the failed collectors, the collectors and tests skipped because an
import failed, and the ids one report lists more than once with different
statuses (``disputed``). A log with no report, or a report with no test and no
failed collector, raises :class:`UnparseableLog` with ``no_test_cases`` set.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum


class TestStatus(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    NONE = "NONE"


class UnparseableLog(ValueError):
    """The log holds no readable report.

    ``no_test_cases`` is set when the run reported no test case at all — no report, or
    a report that holds none: a tree that did not compile, a toolchain that never ran.
    The class stays one for every caller that catches it; a caller that tells a build
    failure from a report it cannot read reads the flag.
    """

    def __init__(self, message: str, *, no_test_cases: bool = False) -> None:
        super().__init__(message)
        self.no_test_cases = no_test_cases


@dataclass(frozen=True)
class ParsedLog:
    statuses: Mapping[str, TestStatus]
    collection_errors: tuple[str, ...]
    import_skips: tuple[str, ...]
    disputed: tuple[str, ...] = ()
    # The name of the testsuite each test was reported in, by test id, where the report
    # names one: a JUnit XML report does, a pytest JSON report has no such thing.
    suites: Mapping[str, str] = field(default_factory=dict)
    # The ids of the cases the report gave no classname, so that a testsuite's name
    # stands in for it: where such a report's build-failure markers are found.
    named_by_suite: tuple[str, ...] = ()


_LINE_START_BRACE = re.compile(r"^\{", re.MULTILINE)
# How much of a log may be read, in all, by line starts that failed to be documents, before
# the rest of its line starts are not tried. A test can print a line starting with a brace
# that opens more than it closes, and the next such line is read from again by the one after
# it: the reading of such a log grows with the square of its length. A log written so is
# answered as unreadable, not waited out. A report costs nothing: it is read whole.
_SCAN_BUDGET = 1024 * 1024
_IMPORT_SKIP_TEXT = "Skipped: could not import"
_OUTCOME_STATUSES: Mapping[str, TestStatus] = {
    "passed": TestStatus.PASSED,
    "failed": TestStatus.FAILED,
    "skipped": TestStatus.SKIPPED,
    "error": TestStatus.NONE,
}


def normalize_test_id(nodeid: str) -> str:
    """The comparison form of a test id: whitespace-trimmed and case-folded.

    Not applied by the parser, which keeps ids as reported; callers comparing
    ids across reports fold them with this first.
    """
    return nodeid.strip().casefold()


def _read(log: str) -> Iterator[tuple[int, object, int]]:
    """Each line-starting ``{`` of ``log``, read as a JSON document where it can be: where it
    starts, what was read, and where it ended. A start that cannot be read yields nothing,
    and what its attempt read is charged against ``_SCAN_BUDGET``; once more than that is
    spent, no later start is tried."""
    decoder = json.JSONDecoder()
    spent = 0
    for match in _LINE_START_BRACE.finditer(log):
        try:
            yield match.start(), *decoder.raw_decode(log, match.start())
        except RecursionError:
            # Nested past what the decoder follows. What it read is not known: the rest is charged.
            spent += len(log) - match.start()
        except json.JSONDecodeError as error:
            spent += error.pos - match.start()
        if spent > _SCAN_BUDGET:
            return


def _all_reports(log: str) -> list[dict[str, object]]:
    """All top-level line-starting JSON objects with a list ``tests`` in ``log``."""
    reports: list[dict[str, object]] = []
    last_end = 0
    for start, candidate, end in _read(log):
        if start < last_end:
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("tests"), list):
            reports.append(candidate)
            last_end = end
    return reports


def count_reports(log: str) -> int:
    """Count line-starting JSON objects with a list ``tests`` in ``log`` (EV8)."""
    return len(_all_reports(log))


def raw_report(log: str) -> dict[str, object] | None:
    """Return the last line-starting report dict, or None if none exists (EV8)."""
    reports = _all_reports(log)
    return reports[-1] if reports else None


def _last_report(log: str) -> object:
    """The last line-starting ``{`` that decodes to an object with a list ``tests``."""
    report: object = None
    for _, candidate, _ in _read(log):
        if isinstance(candidate, dict) and isinstance(candidate.get("tests"), list):
            report = candidate
    return report


def _entry_status(entry: object) -> tuple[str, TestStatus]:
    """The id as reported and the mapped status of one ``tests`` entry; odd ones raise."""
    if not isinstance(entry, dict):
        raise UnparseableLog(f"a test entry is not an object: {entry!r}")
    nodeid = entry.get("nodeid")
    if not isinstance(nodeid, str):
        raise UnparseableLog(f"a test entry has no string 'nodeid': {entry!r}")
    if nodeid.strip() == "":
        raise UnparseableLog(f"a test entry has a blank 'nodeid': {entry!r}")
    outcome = entry.get("outcome")
    if not isinstance(outcome, str):
        raise UnparseableLog(f"a test entry has no string 'outcome': {entry!r}")
    return nodeid, _OUTCOME_STATUSES.get(outcome, TestStatus.NONE)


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


def _is_import_skip(text: object) -> bool:
    """Whether a ``longrepr`` text says the entry was skipped by a failed import."""
    return isinstance(text, str) and _IMPORT_SKIP_TEXT in text


def _entry_import_skip(entry: object) -> bool:
    """Whether a ``tests`` entry skipped in its ``setup`` or ``call`` missed an import."""
    if not isinstance(entry, dict) or entry.get("outcome") != "skipped":
        return False
    for phase in ("setup", "call"):
        detail = entry.get(phase)
        if isinstance(detail, dict) and _is_import_skip(detail.get("longrepr")):
            return True
    return False


def _collector_import_skips(report: Mapping[str, object]) -> list[str]:
    """The raw nodeids of ``collectors`` skipped because an import failed."""
    collectors = report.get("collectors")
    if not isinstance(collectors, list):
        return []
    return [
        collector["nodeid"]
        for collector in collectors
        if isinstance(collector, dict)
        and collector.get("outcome") == "skipped"
        and isinstance(collector.get("nodeid"), str)
        and _is_import_skip(collector.get("longrepr"))
    ]


def parse(log: str) -> ParsedLog:
    """The per-test statuses, collection errors, import skips, and disputed ids.

    Known outcomes map to their status; ``error`` and every unknown outcome (xfail,
    xpass, ...) map to ``NONE``. Each id is keyed exactly as the report gives it:
    the same id twice keeps an agreed status and falls to ``NONE`` when disputed,
    while ids that only fold together stay separate keys. ``disputed`` holds the
    raw ids the report lists more than once with different mapped statuses, each
    once, sorted. ``import_skips`` is the sorted raw ids of the collectors and
    tests whose skip reason was a failed import; ``collection_errors`` the raw ids
    of the failed collectors, in order.
    """
    document = _last_report(log)
    if not isinstance(document, dict):
        raise UnparseableLog("no pytest-json report was found in the log", no_test_cases=True)

    tests = document.get("tests")
    if not isinstance(tests, list):  # _last_report already required this; narrows types
        raise UnparseableLog("the report's 'tests' is not a list")

    statuses: dict[str, TestStatus] = {}
    disputed: set[str] = set()
    skips: list[str] = []
    for entry in tests:
        nodeid, status = _entry_status(entry)
        seen = statuses.get(nodeid)
        if seen is not None and seen is not status:
            disputed.add(nodeid)
            statuses[nodeid] = TestStatus.NONE
        else:
            statuses[nodeid] = status
        if _entry_import_skip(entry):
            skips.append(nodeid)

    errors = _collection_errors(document)
    skips.extend(_collector_import_skips(document))
    if not statuses and not errors and not skips:
        raise UnparseableLog(
            "the report holds no tests and no collection errors", no_test_cases=True
        )
    return ParsedLog(statuses, errors, tuple(sorted(skips)), tuple(sorted(disputed)))
