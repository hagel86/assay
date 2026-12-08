"""Parser for JUnit XML test reports inside a run's log.

A log is the runner's text output with one or more JUnit XML documents somewhere in it:
a single ``<testsuites>`` document, or one ``<testsuite>`` document per class (as Maven
Surefire and Gradle emit). Every line whose first non-blank characters start an XML
prolog, processing instruction, comment, document type declaration, or
``<testsuite>``/``<testsuites>`` tag is tried as a document start. Once a document's root
element closes, everything inside that span is skipped so inner suites are never read a
second time; trailing text after the root is ignored.

All JUnit documents in a log are read in order as one report. Every test case's id is
``classname::name`` when ``classname`` is non-empty, else ``<innermost testsuite
name>::name``, else ``name`` alone, kept verbatim without stripping or case-folding.
``<failure>`` and ``<error>`` map to ``FAILED``, ``<skipped>`` to ``SKIPPED``, and a case
without any of those to ``PASSED``, with ``FAILED`` beating ``SKIPPED`` beating
``PASSED``. A repeated id anywhere in the log raises ``DuplicateTestIds``; a document
type or entity declaration anywhere in the log refuses the whole log with
``UnparseableLog``.
"""

from __future__ import annotations

import re
import xml.parsers.expat as expat
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import NoReturn

from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog

__all__ = [
    "DuplicateTestIds",
    "ParsedLog",
    "TestStatus",
    "UnparseableLog",
    "count_reports",
    "parse",
    "raw_report",
]

# How many bytes of a log may be read, in all, by candidate starts that fail to parse as
# XML documents before the log is refused. Valid documents cost nothing against this
# budget; failed starts (such as thousands of unclosed ``<testsuite>`` or ``<!--`` lines)
# are bounded so scanning cannot grow quadratically in the length of the log.
_SCAN_BUDGET = 1024 * 1024
_CHUNK_SIZE = 65_536
_DUPLICATE_MESSAGE_LIMIT = 10
_REPORT_ROOTS = frozenset({"testsuite", "testsuites"})

# Line-starting candidates in UTF-8 bytes: optional leading BOM (only at column 0) and/or
# horizontal blanks, followed by an XML declaration / PI, comment, DOCTYPE, or
# ``<testsuite`` / ``<testsuites`` with a tag-name boundary.
_CANDIDATE = re.compile(
    rb"^(?:\xef\xbb\xbf[ \t]*|[ \t]*)(<\?|<!--|<!DOCTYPE|<testsuites?(?=[ \t\r\n/>]))",
    re.MULTILINE,
)


class DuplicateTestIds(UnparseableLog):
    """The log lists one or more test ids more than once."""

    def __init__(self, ids: Iterable[str]) -> None:
        self.ids: tuple[str, ...] = tuple(sorted(set(ids)))
        shown = ", ".join(self.ids[:_DUPLICATE_MESSAGE_LIMIT])
        if len(self.ids) > _DUPLICATE_MESSAGE_LIMIT:
            message = f"duplicate test ids ({len(self.ids)} total): {shown}, ..."
        else:
            message = f"duplicate test ids: {shown}"
        super().__init__(message)


class _RootClosed(Exception):
    """Raised from ``EndElementHandler`` when a document's root element closes."""


class _ForbiddenXml(Exception):
    """Raised from expat's DTD/entity handlers to refuse the whole log."""


@dataclass(frozen=True)
class _Document:
    """One closed XML document in a log: report flag, cases, blank-name flag, end offset."""

    is_report: bool
    cases: tuple[tuple[str, TestStatus], ...]
    blank_name: bool
    end: int


def _refuse_dtd(*_args: object) -> NoReturn:
    raise _ForbiddenXml("XML document type and entity declarations are not allowed")


def _new_parser() -> expat.XMLParserType:
    """Create an expat parser locked to UTF-8 with DTD and entity declarations refused."""
    parser = expat.ParserCreate("UTF-8")
    parser.StartDoctypeDeclHandler = _refuse_dtd
    parser.EntityDeclHandler = _refuse_dtd
    parser.ExternalEntityRefHandler = _refuse_dtd
    return parser


def _test_id(attrs: Mapping[str, str], suite_stack: list[tuple[int, str]]) -> str | None:
    """Build a test case's raw id, or ``None`` when ``name`` is missing or blank."""
    name = attrs.get("name", "")
    if not name.strip():
        return None
    prefix = attrs.get("classname") or (suite_stack[-1][1] if suite_stack else "")
    return f"{prefix}::{name}" if prefix else name


def _feed_candidate(parser: expat.XMLParserType, view: memoryview, start: int) -> tuple[bool, int]:
    """Feed ``view[start:]`` to ``parser`` in chunks; return ``(closed, consumed_bytes)``."""
    closed = False
    fed = 0
    total = len(view)
    try:
        for offset in range(start, total, _CHUNK_SIZE):
            chunk = view[offset : offset + _CHUNK_SIZE]
            parser.Parse(chunk, False)
            fed += len(chunk)
        parser.Parse(b"", True)
    except _RootClosed:
        closed = True
    except expat.ExpatError:
        pass
    if closed:
        return True, 0
    return False, max(parser.ErrorByteIndex, fed)


def _parse_candidate(view: memoryview, start: int) -> tuple[_Document | None, int]:
    """Try to parse one XML document starting at byte offset ``start`` in ``view``."""
    parser = _new_parser()
    depth = 0
    is_report = False
    suite_stack: list[tuple[int, str]] = []
    properties_depth: int | None = None
    case_depth: int | None = None
    case_id = ""
    case_status = TestStatus.PASSED
    cases: list[tuple[str, TestStatus]] = []
    blank_name = False
    root_end = 0

    def start_element(tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth, is_report, properties_depth, case_depth, case_id, case_status, blank_name
        depth += 1
        if depth == 1:
            is_report = tag in _REPORT_ROOTS
        if not is_report or properties_depth is not None:
            return
        if tag == "properties":
            properties_depth = depth
            return
        if case_depth is not None:
            if depth == case_depth + 1:
                if tag in ("failure", "error"):
                    case_status = TestStatus.FAILED
                elif tag == "skipped" and case_status is TestStatus.PASSED:
                    case_status = TestStatus.SKIPPED
            return
        if tag == "testsuite":
            suite_stack.append((depth, attrs.get("name", "")))
        elif tag == "testcase":
            built_id = _test_id(attrs, suite_stack)
            if built_id is None:
                blank_name = True
                return
            case_id = built_id
            case_depth = depth
            case_status = TestStatus.PASSED

    def end_element(_tag: str) -> None:
        nonlocal depth, properties_depth, case_depth, root_end
        if properties_depth == depth:
            properties_depth = None
        elif case_depth == depth:
            cases.append((case_id, case_status))
            case_depth = None
        elif suite_stack and suite_stack[-1][0] == depth:
            suite_stack.pop()
        depth -= 1
        if depth == 0:
            root_end = parser.CurrentByteIndex
            raise _RootClosed

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element

    closed, consumed = _feed_candidate(parser, view, start)
    if closed:
        return _Document(is_report, tuple(cases), blank_name, start + root_end), 0
    return None, consumed


def _scan_documents(log: str) -> Iterator[_Document]:
    """Yield every closed JUnit XML report document in ``log`` in order."""
    raw = log.encode("utf-8", "surrogatepass")
    view = memoryview(raw)
    last_end = 0
    spent = 0
    for match in _CANDIDATE.finditer(raw):
        start = match.start(1)
        if start < last_end:
            continue
        try:
            document, consumed = _parse_candidate(view, start)
        except _ForbiddenXml as error:
            raise UnparseableLog(str(error)) from error
        if document is not None:
            last_end = document.end
            if document.is_report:
                yield document
        else:
            spent += consumed
            if spent > _SCAN_BUDGET:
                raise UnparseableLog("scan budget exceeded while reading failed XML candidates")


def count_reports(log: str) -> int:
    """Return 1 when ``log`` holds at least one JUnit XML report document, else 0."""
    found = False
    try:
        for _ in _scan_documents(log):
            found = True
    except UnparseableLog:
        return 0
    return 1 if found else 0


def raw_report(log: str) -> Mapping[str, object] | None:
    """Always ``None``: JUnit XML counts are not checked against the listed cases."""
    return None


def parse(log: str) -> ParsedLog:
    """Parse every JUnit XML document in ``log`` into one ``ParsedLog``.

    All JUnit documents in the log are combined in order. Each test case's id is
    ``classname::name`` when ``classname`` is non-empty, else ``<innermost testsuite
    name>::name``, else ``name`` alone, kept verbatim. ``<failure>`` and ``<error>``
    map to ``FAILED``, ``<skipped>`` to ``SKIPPED``, and neither to ``PASSED``, with
    ``FAILED`` beating ``SKIPPED`` beating ``PASSED``. Any repeated id raises
    ``DuplicateTestIds``; a log with no JUnit report, no test cases, a blank test name,
    a DOCTYPE/entity declaration, or an exceeded scan budget raises ``UnparseableLog``.
    """
    has_report = False
    has_blank_name = False
    statuses: dict[str, TestStatus] = {}
    duplicates: set[str] = set()
    for document in _scan_documents(log):
        has_report = True
        if document.blank_name:
            has_blank_name = True
        for test_id, status in document.cases:
            if test_id in statuses:
                duplicates.add(test_id)
            else:
                statuses[test_id] = status
    if not has_report:
        raise UnparseableLog("no JUnit XML report was found in the log")
    if has_blank_name:
        raise UnparseableLog("a test case has a missing or blank 'name'")
    if duplicates:
        raise DuplicateTestIds(duplicates)
    if not statuses:
        raise UnparseableLog("the JUnit XML report holds no test cases")
    return ParsedLog(statuses, (), (), ())
