"""Parser for JUnit XML test reports inside a run's log.

A log is the runner's text output with one or more JUnit XML documents somewhere in it:
a single ``<testsuites>`` document, or one ``<testsuite>`` document per class (as Maven
Surefire and Gradle emit, including concatenated files with no trailing newline). Every
line whose first non-blank characters start an XML prolog, processing instruction,
comment, document type declaration, or ``<testsuite>``/``<testsuites>`` tag — as well as
any such candidate immediately following a closed root element — is tried as a document
start. Once a document's root element closes, everything inside that span is skipped so
inner suites are never read a second time; trailing text after the root is ignored.

All JUnit documents in a log are read in order as one report. Every test case's id is
``classname::name`` when ``classname`` is non-blank, else ``<innermost non-blank
testsuite name>::name``, else ``name`` alone, kept verbatim without stripping or
case-folding. ``<failure>`` and ``<error>`` map to ``FAILED``, ``<skipped>`` to
``SKIPPED``, and a case without any of those to ``PASSED``, with ``FAILED`` beating
``SKIPPED`` beating ``PASSED``. A repeated id anywhere in the log raises
``DuplicateTestIds``; a document type or entity declaration anywhere in the log refuses
the whole log with ``UnparseableLog``.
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
# budget; failed starts (such as thousands of unclosed ``<testsuite>``, ``<!--``, or
# ``<?pi`` lines) are bounded so scanning cannot grow quadratically in the length of the
# log.
_SCAN_BUDGET = 1024 * 1024
_CHUNK_SIZE = 65_536
_DUPLICATE_MESSAGE_LIMIT = 10
_REPORT_ROOTS = frozenset({"testsuite", "testsuites"})

# Candidate prefixes in UTF-8 bytes: optional BOM (at column 0 / post-root) and/or
# horizontal blanks (never ``\s*``, which backtracks across blank lines), followed by an
# XML declaration / PI, comment, DOCTYPE, or ``<testsuite``/``<testsuites`` with a tag
# boundary.
_CANDIDATE_PREFIX = (
    rb"(?:\xef\xbb\xbf[ \t]*|[ \t]*)(<\?|<!--|<!DOCTYPE|<testsuites?(?=[ \t\r\n/>]))"
)
_LINE_CANDIDATE = re.compile(rb"^" + _CANDIDATE_PREFIX, re.MULTILINE)
_CONT_CANDIDATE = re.compile(_CANDIDATE_PREFIX)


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
    """Raised from the post-root handler once a document's root element has closed."""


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
    """Create an expat parser locked to UTF-8 with all DTD and entity handlers refusing."""
    parser = expat.ParserCreate("UTF-8")
    parser.StartDoctypeDeclHandler = _refuse_dtd
    parser.EntityDeclHandler = _refuse_dtd
    parser.UnparsedEntityDeclHandler = _refuse_dtd
    parser.NotationDeclHandler = _refuse_dtd
    parser.ExternalEntityRefHandler = _refuse_dtd
    return parser


def _test_id(attrs: Mapping[str, str], suite_stack: list[tuple[int, str]]) -> str | None:
    """Build a test case's raw id, or ``None`` when ``name`` is missing or blank."""
    name = attrs.get("name", "")
    if not name.strip():
        return None
    classname = attrs.get("classname", "")
    prefix = classname if classname.strip() else (suite_stack[-1][1] if suite_stack else "")
    return f"{prefix}::{name}" if prefix else name


def _parse_candidate(
    view: memoryview, start: int, remaining_budget: int
) -> tuple[_Document | None, int]:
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
    closed = False
    after_end = 0

    def after_root(_data: str) -> None:
        nonlocal after_end
        after_end = parser.CurrentByteIndex
        raise _RootClosed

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
            suite_name = attrs.get("name", "")
            if suite_name.strip():
                suite_stack.append((depth, suite_name))
        elif tag == "testcase":
            built_id = _test_id(attrs, suite_stack)
            if built_id is None:
                blank_name = True
                return
            case_id = built_id
            case_depth = depth
            case_status = TestStatus.PASSED

    def end_element(_tag: str) -> None:
        nonlocal depth, properties_depth, case_depth, closed
        if properties_depth == depth:
            properties_depth = None
        elif case_depth == depth:
            cases.append((case_id, case_status))
            case_depth = None
        elif suite_stack and suite_stack[-1][0] == depth:
            suite_stack.pop()
        depth -= 1
        if depth == 0:
            closed = True
            parser.DefaultHandler = after_root

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element

    fed = 0
    total = len(view)
    try:
        for offset in range(start, total, _CHUNK_SIZE):
            chunk = view[offset : offset + _CHUNK_SIZE]
            parser.Parse(chunk, False)
            fed += len(chunk)
            if closed:
                after_end = parser.CurrentByteIndex
                break
            if depth == 0 and fed > remaining_budget:
                return None, fed
        if not closed:
            parser.Parse(b"", True)
            if closed:
                after_end = total - start
    except _RootClosed:
        pass
    except expat.ExpatError:
        if closed:
            after_end = parser.ErrorByteIndex
    if closed:
        return _Document(is_report, tuple(cases), blank_name, start + after_end), 0
    return None, max(parser.ErrorByteIndex, fed)


def _scan_documents(log: str) -> Iterator[_Document]:
    """Yield every closed JUnit XML report document in ``log`` in order."""
    raw = log.encode("utf-8", "surrogatepass")
    view = memoryview(raw)
    pos = 0
    at_root_end = False
    spent = 0
    while True:
        match = _CONT_CANDIDATE.match(raw, pos) if at_root_end else None
        if match is None:
            match = _LINE_CANDIDATE.search(raw, pos)
        if match is None:
            return
        start = match.start(1)
        try:
            document, consumed = _parse_candidate(view, start, _SCAN_BUDGET - spent)
        except _ForbiddenXml as error:
            raise UnparseableLog(str(error)) from error
        if document is not None:
            pos = document.end
            at_root_end = True
            if document.is_report:
                yield document
        else:
            spent += consumed
            if spent > _SCAN_BUDGET:
                raise UnparseableLog("scan budget exceeded while reading failed XML candidates")
            pos = match.end()
            at_root_end = False


def count_reports(log: str) -> int:
    """Return 1 when ``log`` holds at least one JUnit XML report with a test case, else 0."""
    found = False
    try:
        for document in _scan_documents(log):
            if document.cases:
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
    ``classname::name`` when ``classname`` is non-blank, else ``<innermost non-blank
    testsuite name>::name``, else ``name`` alone, kept verbatim. ``<failure>`` and
    ``<error>`` map to ``FAILED``, ``<skipped>`` to ``SKIPPED``, and neither to
    ``PASSED``, with ``FAILED`` beating ``SKIPPED`` beating ``PASSED``. Any repeated id
    raises ``DuplicateTestIds``; a log with no JUnit report, no test cases, a blank test
    name, a DOCTYPE/entity declaration, or an exceeded scan budget raises
    ``UnparseableLog``.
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
