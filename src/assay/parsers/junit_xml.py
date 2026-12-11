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
case-folding. The name of the innermost testsuite that has one is kept beside every
case, whatever named its id, and so is which cases had no classname and took their
id's head from a testsuite (``named_by_suite``). ``<failure>`` and ``<error>`` map
to ``FAILED``, ``<skipped>`` to
``SKIPPED``, and a case without any of those to ``PASSED``, with ``FAILED`` beating
``SKIPPED`` beating ``PASSED``. A repeated id anywhere in the log raises
``DuplicateTestIds``; a document type or entity declaration anywhere in the log refuses
the whole log with ``UnparseableLog``. A log with no JUnit document, or a document with
no test case, raises it with ``no_test_cases`` set: the run reported no test at all.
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


@dataclass
class _OpenCase:
    """State of the currently open ``<testcase>`` element."""

    depth: int
    test_id: str
    status: TestStatus = TestStatus.PASSED
    by_suite: bool = False  # the case had no classname: a testsuite's name stands in


@dataclass(frozen=True)
class _Document:
    """One closed XML document in a log: report flag, cases and their testsuites' names,
    blank-name flag, end offset."""

    is_report: bool
    cases: tuple[tuple[str, TestStatus], ...]
    # Beside each case, the name of its innermost testsuite that has one; else empty.
    suites: tuple[str, ...]
    # Beside each case, whether the report gave it no classname.
    by_suite: tuple[bool, ...]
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


def _parse_candidate(view: memoryview, start: int, remaining_budget: int) -> _Document | int:
    """Try to parse one XML document starting at byte offset ``start`` in ``view``.

    Returns the closed ``_Document`` on success, or the number of bytes consumed when
    the candidate fails to close as a valid XML document.
    """
    parser = _new_parser()
    depth = 0
    is_report = False
    suite_stack: list[tuple[int, str]] = []
    properties_depth: int | None = None
    open_case: _OpenCase | None = None
    cases: list[tuple[str, TestStatus]] = []
    suites: list[str] = []
    by_suite: list[bool] = []
    blank_name = False
    closed = False
    total = len(view)
    end_pos = total

    def after_root(_data: str) -> None:
        nonlocal end_pos
        end_pos = start + parser.CurrentByteIndex
        raise _RootClosed

    def start_element(tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth, is_report, properties_depth, open_case, blank_name
        depth += 1
        if depth == 1:
            is_report = tag in _REPORT_ROOTS
        if not is_report or properties_depth is not None:
            return
        if tag == "properties":
            properties_depth = depth
            return
        if open_case is not None:
            if depth == open_case.depth + 1:
                if tag in ("failure", "error"):
                    open_case.status = TestStatus.FAILED
                elif tag == "skipped" and open_case.status is TestStatus.PASSED:
                    open_case.status = TestStatus.SKIPPED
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
            open_case = _OpenCase(depth, built_id, by_suite=not attrs.get("classname", "").strip())

    def end_element(_tag: str) -> None:
        nonlocal depth, properties_depth, open_case, closed
        if properties_depth == depth:
            properties_depth = None
        elif open_case is not None and open_case.depth == depth:
            cases.append((open_case.test_id, open_case.status))
            suites.append(suite_stack[-1][1] if suite_stack else "")
            by_suite.append(open_case.by_suite)
            open_case = None
        elif suite_stack and suite_stack[-1][0] == depth:
            suite_stack.pop()
        depth -= 1
        if depth == 0:
            closed = True
            parser.DefaultHandler = after_root

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element

    fed = 0
    try:
        for offset in range(start, total, _CHUNK_SIZE):
            chunk = view[offset : offset + _CHUNK_SIZE]
            parser.Parse(chunk)
            fed += len(chunk)
            if closed:
                end_pos = start + parser.CurrentByteIndex
                break
            if depth == 0 and fed > remaining_budget:
                return fed
        if not closed:
            parser.Parse(b"", True)
    except _RootClosed:
        pass
    except expat.ExpatError:
        if closed:
            end_pos = start + parser.ErrorByteIndex
    if closed:
        return _Document(
            is_report, tuple(cases), tuple(suites), tuple(by_suite), blank_name, end_pos
        )
    return max(parser.ErrorByteIndex, fed)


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
            result = _parse_candidate(view, start, _SCAN_BUDGET - spent)
        except _ForbiddenXml as error:
            raise UnparseableLog(str(error)) from error
        if isinstance(result, _Document):
            pos = result.end
            at_root_end = True
            if result.is_report:
                yield result
        else:
            spent += result
            if spent > _SCAN_BUDGET:
                raise UnparseableLog("scan budget exceeded while reading failed XML candidates")
            pos = match.end()
            at_root_end = False


def count_reports(log: str) -> int:
    """Return 1 when ``log`` holds at least one JUnit XML report with a test case, else 0."""
    found = 0
    try:
        for document in _scan_documents(log):
            if document.cases:
                found = 1
    except UnparseableLog:
        return 0
    return found


def raw_report(log: str) -> Mapping[str, object] | None:
    """Always ``None``: JUnit XML counts are not checked against the listed cases."""
    return None


def parse(log: str) -> ParsedLog:
    """Parse every JUnit XML document in ``log`` into one ``ParsedLog``.

    All JUnit documents in the log are combined in order. Each test case's id is
    ``classname::name`` when ``classname`` is non-blank, else ``<innermost non-blank
    testsuite name>::name``, else ``name`` alone, kept verbatim. ``<failure>`` and
    ``<error>`` map to ``FAILED``, ``<skipped>`` to ``SKIPPED``, and neither to
    ``PASSED``, with ``FAILED`` beating ``SKIPPED`` beating ``PASSED``. The name of the
    innermost testsuite that has one is kept beside its case in ``suites``, and the ids
    of the cases that had no classname are ``named_by_suite``, sorted and each once. Any repeated id
    raises ``DuplicateTestIds``; a log with no JUnit report or no test cases raises
    ``UnparseableLog`` with ``no_test_cases`` set; a blank test name, a DOCTYPE/entity
    declaration, or an exceeded scan budget raises it without.
    """
    documents = list(_scan_documents(log))
    if not documents:
        raise UnparseableLog("no JUnit XML report was found in the log", no_test_cases=True)
    statuses: dict[str, TestStatus] = {}
    suites: dict[str, str] = {}
    by_suite: list[str] = []
    duplicates: set[str] = set()
    for document in documents:
        if document.blank_name:
            raise UnparseableLog("a test case has a missing or blank 'name'")
        zipped = zip(document.cases, document.suites, document.by_suite, strict=True)
        for (test_id, status), suite, without_classname in zipped:
            if suite:
                suites[test_id] = suite
            if without_classname:
                by_suite.append(test_id)
            if test_id in statuses:
                duplicates.add(test_id)
            else:
                statuses[test_id] = status
    if duplicates:
        raise DuplicateTestIds(duplicates)
    if not statuses:
        raise UnparseableLog("the JUnit XML report holds no test cases", no_test_cases=True)
    return ParsedLog(statuses, (), (), suites=suites, named_by_suite=tuple(sorted(set(by_suite))))
