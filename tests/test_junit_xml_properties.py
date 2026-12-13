"""What must hold of every JUnit XML log the parser reads, held over Hypothesis draws.

``test_junit_xml.py`` pins the parser on real-tool shapes and boundary examples. Here
Hypothesis draws arbitrary models of documents, nested suites, test cases, status
children, and surrounding noise, serializes them apart from the parser, and checks the
contract laws:

- the parse matches the model: each case's id (non-blank ``classname``, else innermost
  non-blank ``testsuite`` name, else bare ``name``, kept verbatim) and status
  (``FAILED`` beats ``SKIPPED`` beats ``PASSED``), across nested suites, prologs, and
  concatenated documents with or without trailing newlines;
- the order of cases, suites, and documents changes nothing;
- repeated ids raise ``DuplicateTestIds`` naming exactly the repeated ids while
  ``count_reports`` still returns 1;
- non-candidate noise around documents and trailing text after closed roots change
  nothing;
- suites with no test cases anywhere are always unparseable (``count_reports == 0``);
- ids differing only in case or surrounding whitespace stay distinct keys;
- beside the cases, the parse keeps the name of each case's innermost testsuite that has
  one, and the ids of the cases whose classname was blank, which that testsuite named.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from random import Random
from xml.sax.saxutils import quoteattr

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assay.parsers.junit_xml import (
    DuplicateTestIds,
    ParsedLog,
    TestStatus,
    UnparseableLog,
    count_reports,
    parse,
    raw_report,
)

_TOKEN = st.from_regex(r"[A-Za-z0-9_./$-]{1,8}", fullmatch=True)
_RAW_NAME = st.builds(
    lambda pre, tok, post: f"{pre}{tok}{post}",
    st.sampled_from(["", " "]),
    _TOKEN,
    st.sampled_from(["", " "]),
)
_OPT_ATTR = st.one_of(st.none(), st.just(""), st.just("  "), _RAW_NAME)
_CHILD_TAG = st.sampled_from(
    ["failure", "error", "skipped", "system-out", "system-err", "properties"]
)
_PROLOG = st.sampled_from(
    [
        "",
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<?xml version="1.0" encoding="ISO-8859-1"?>',
        '\ufeff<?xml version="1.0" encoding="utf-8"?>',
    ]
)
_NOISE_LINE = st.sampled_from(
    [
        "",
        "running tests...",
        "PASSED pkg::test_a",
        "==== 1 failed, 2 passed ====",
        "inline <testsuite><testcase name='ghost'/></testsuite>",
        "<testsuite_other><testcase name='ghost'/></testsuite_other>",
        "   ",
    ]
)


@dataclass(frozen=True)
class _CaseSpec:
    classname: str | None
    name: str
    children: tuple[str, ...]


@dataclass(frozen=True)
class _SuiteSpec:
    name: str | None
    cases: tuple[_CaseSpec, ...]
    suites: tuple[_SuiteSpec, ...]


@dataclass(frozen=True)
class _DocSpec:
    root: str
    prolog: str
    suites: tuple[_SuiteSpec, ...]
    bare_cases: tuple[_CaseSpec, ...]


_CASE = st.builds(
    _CaseSpec,
    classname=_OPT_ATTR,
    name=_RAW_NAME,
    children=st.lists(_CHILD_TAG, max_size=4).map(tuple),
)


def _suite_strategy(max_depth: int) -> st.SearchStrategy[_SuiteSpec]:
    if max_depth <= 0:
        return st.builds(
            _SuiteSpec,
            name=_OPT_ATTR,
            cases=st.lists(_CASE, max_size=4).map(tuple),
            suites=st.just(()),
        )
    return st.builds(
        _SuiteSpec,
        name=_OPT_ATTR,
        cases=st.lists(_CASE, max_size=3).map(tuple),
        suites=st.lists(_suite_strategy(max_depth - 1), max_size=2).map(tuple),
    )


_EMPTY_SUITE: st.SearchStrategy[_SuiteSpec] = st.recursive(
    st.builds(_SuiteSpec, name=_OPT_ATTR, cases=st.just(()), suites=st.just(())),
    lambda inner: st.builds(
        _SuiteSpec, name=_OPT_ATTR, cases=st.just(()), suites=st.lists(inner, max_size=3).map(tuple)
    ),
    max_leaves=6,
)

_DOC = st.one_of(
    st.builds(
        _DocSpec,
        root=st.just("testsuites"),
        prolog=_PROLOG,
        suites=st.lists(_suite_strategy(2), max_size=3).map(tuple),
        bare_cases=st.lists(_CASE, max_size=2).map(tuple),
    ),
    st.builds(
        _DocSpec,
        root=st.just("testsuite"),
        prolog=_PROLOG,
        suites=st.lists(_suite_strategy(2), min_size=1, max_size=1).map(tuple),
        bare_cases=st.just(()),
    ),
)


def _render_case(case: _CaseSpec, indent: str) -> str:
    attrs = f" name={quoteattr(case.name)}"
    if case.classname is not None:
        attrs = f" classname={quoteattr(case.classname)}{attrs}"
    if not case.children:
        return f"{indent}<testcase{attrs}/>"
    body = "".join(
        f"<{tag}><failure/></{tag}>" if tag in ("system-out", "properties") else f"<{tag}/>"
        for tag in case.children
    )
    return f"{indent}<testcase{attrs}>{body}</testcase>"


def _render_suite(suite: _SuiteSpec, pretty: bool, level: int) -> str:
    indent = "  " * level if pretty else ""
    sep = "\n" if pretty else ""
    attr = f" name={quoteattr(suite.name)}" if suite.name is not None else ""
    parts = [
        *(_render_case(case, "  " * (level + 1) if pretty else "") for case in suite.cases),
        *(_render_suite(child, pretty, level + 1) for child in suite.suites),
    ]
    if not parts:
        return f"{indent}<testsuite{attr}/>"
    return f"{indent}<testsuite{attr}>{sep}{sep.join(parts)}{sep}{indent}</testsuite>"


def _render_doc(doc: _DocSpec, pretty: bool) -> str:
    sep = "\n" if pretty else ""
    if doc.root == "testsuite":
        body = _render_suite(doc.suites[0], pretty, 0)
    else:
        parts = [
            *(_render_case(case, "  " if pretty else "") for case in doc.bare_cases),
            *(_render_suite(suite, pretty, 1) for suite in doc.suites),
        ]
        body = f"<testsuites>{sep}{sep.join(parts)}{sep}</testsuites>"
    return f"{doc.prolog}{sep}{body}" if doc.prolog else body


def _expected_status(children: Sequence[str]) -> TestStatus:
    if "failure" in children or "error" in children:
        return TestStatus.FAILED
    if "skipped" in children:
        return TestStatus.SKIPPED
    return TestStatus.PASSED


@dataclass(frozen=True)
class _Entry:
    """One case as the law reads it: its id and status, the testsuite it sits in that has
    a name, and whether its classname was blank, so that the testsuite named its id."""

    test_id: str
    status: TestStatus
    suite: str
    blank_classname: bool


def _collect_law(
    suites: Sequence[_SuiteSpec],
    bare_cases: Sequence[_CaseSpec],
    ancestor: str | None,
    out: list[_Entry],
) -> None:
    for case in bare_cases:
        blank = case.classname is None or not case.classname.strip()
        prefix = ancestor if blank else case.classname
        test_id = f"{prefix}::{case.name}" if prefix else case.name
        out.append(_Entry(test_id, _expected_status(case.children), ancestor or "", blank))
    for suite in suites:
        next_ancestor = suite.name if (suite.name and suite.name.strip()) else ancestor
        _collect_law(suite.suites, suite.cases, next_ancestor, out)


def _law(
    docs: Sequence[_DocSpec],
) -> tuple[dict[str, TestStatus], tuple[str, ...], dict[str, str], tuple[str, ...]]:
    """The statuses and the duplicate ids; then the testsuite names the log keeps beside
    the cases, by id, and the ids of the cases whose classname was blank."""
    entries: list[_Entry] = []
    for doc in docs:
        _collect_law(doc.suites, doc.bare_cases, None, entries)
    statuses: dict[str, TestStatus] = {}
    suites: dict[str, str] = {}
    by_suite: list[str] = []
    duplicates: set[str] = set()
    for entry in entries:
        if entry.test_id in statuses:
            duplicates.add(entry.test_id)
        else:
            statuses[entry.test_id] = entry.status
        if entry.suite:
            suites[entry.test_id] = entry.suite
        if entry.blank_classname:
            by_suite.append(entry.test_id)
    return statuses, tuple(sorted(duplicates)), suites, tuple(sorted(set(by_suite)))


def _shuffle_suite(suite: _SuiteSpec, rng: Random) -> _SuiteSpec:
    cases = list(suite.cases)
    children = [_shuffle_suite(child, rng) for child in suite.suites]
    rng.shuffle(cases)
    rng.shuffle(children)
    return _SuiteSpec(suite.name, tuple(cases), tuple(children))


@settings(max_examples=120)
@given(
    docs=st.lists(_DOC, min_size=1, max_size=3),
    pretty=st.booleans(),
    concat_no_newline=st.booleans(),
)
def test_parse_matches_generated_model_for_any_nesting_and_concatenation(
    docs: list[_DocSpec], pretty: bool, concat_no_newline: bool
) -> None:
    joiner = "" if concat_no_newline else "\n"
    log = joiner.join(_render_doc(doc, pretty) for doc in docs)
    statuses, duplicates, suites, by_suite = _law(docs)

    assert raw_report(log) is None
    if not statuses:
        assert count_reports(log) == 0
        with pytest.raises(UnparseableLog):
            parse(log)
        return
    assert count_reports(log) == 1
    if duplicates:
        with pytest.raises(DuplicateTestIds) as exc_info:
            parse(log)
        assert exc_info.value.ids == duplicates
        return
    assert parse(log) == ParsedLog(statuses, (), (), (), suites, by_suite)


@settings(max_examples=100)
@given(docs=st.lists(_DOC, min_size=1, max_size=3), seed=st.integers(0, 1000))
def test_reordering_cases_suites_and_documents_changes_nothing(
    docs: list[_DocSpec], seed: int
) -> None:
    rng = Random(seed)
    shuffled_docs = []
    for doc in docs:
        bare = list(doc.bare_cases)
        suites = [_shuffle_suite(suite, rng) for suite in doc.suites]
        rng.shuffle(bare)
        rng.shuffle(suites)
        shuffled_docs.append(_DocSpec(doc.root, doc.prolog, tuple(suites), tuple(bare)))
    rng.shuffle(shuffled_docs)

    original = "\n".join(_render_doc(doc, True) for doc in docs)
    reordered = "\n".join(_render_doc(doc, False) for doc in shuffled_docs)
    assert count_reports(original) == count_reports(reordered)

    try:
        one: object = parse(original)
    except DuplicateTestIds as err:
        one = ("dup", err.ids)
    except UnparseableLog:
        one = ("unparseable",)
    try:
        other: object = parse(reordered)
    except DuplicateTestIds as err:
        other = ("dup", err.ids)
    except UnparseableLog:
        other = ("unparseable",)
    assert one == other


@settings(max_examples=100)
@given(
    unique_names=st.lists(_TOKEN, min_size=2, max_size=8, unique=True),
    dup_count=st.integers(1, 4),
    across_docs=st.booleans(),
)
def test_duplicate_ids_always_raise_naming_exactly_the_repeated_ids(
    unique_names: list[str], dup_count: int, across_docs: bool
) -> None:
    repeated = unique_names[: min(dup_count, len(unique_names))]
    first_cases = tuple(_CaseSpec("pkg", name, ()) for name in unique_names)
    extra_cases = tuple(_CaseSpec("pkg", name, ("failure",)) for name in repeated)
    if across_docs:
        docs = [
            _DocSpec("testsuite", "", (_SuiteSpec("s1", first_cases, ()),), ()),
            _DocSpec("testsuite", "", (_SuiteSpec("s2", extra_cases, ()),), ()),
        ]
    else:
        docs = [_DocSpec("testsuite", "", (_SuiteSpec("s1", first_cases + extra_cases, ()),), ())]
    log = "\n".join(_render_doc(doc, False) for doc in docs)

    assert count_reports(log) == 1
    with pytest.raises(DuplicateTestIds) as exc_info:
        parse(log)
    expected = tuple(sorted(f"pkg::{name}" for name in repeated))
    assert exc_info.value.ids == expected
    for test_id in expected:
        assert test_id in str(exc_info.value)


@settings(max_examples=100)
@given(
    docs=st.lists(_DOC, min_size=1, max_size=2),
    before=st.lists(_NOISE_LINE, max_size=3),
    between=st.lists(_NOISE_LINE, max_size=3),
    after=st.lists(_NOISE_LINE, max_size=3),
    trailing=st.sampled_from(["", " trailing text", "   [ok]"]),
)
def test_noise_around_documents_and_trailing_text_change_nothing(
    docs: list[_DocSpec],
    before: list[str],
    between: list[str],
    after: list[str],
    trailing: str,
) -> None:
    clean = "\n".join(_render_doc(doc, True) for doc in docs)
    rendered = [_render_doc(doc, True) + trailing for doc in docs]
    parts = [*before, rendered[0]]
    for doc_text in rendered[1:]:
        parts.extend([*between, doc_text])
    noisy = "\n".join([*parts, *after])

    assert count_reports(noisy) == count_reports(clean)
    statuses, duplicates, suites, by_suite = _law(docs)
    if not statuses:
        with pytest.raises(UnparseableLog):
            parse(noisy)
    elif duplicates:
        with pytest.raises(DuplicateTestIds) as exc_info:
            parse(noisy)
        assert exc_info.value.ids == duplicates
    else:
        assert parse(noisy) == ParsedLog(statuses, (), (), (), suites, by_suite)


@settings(max_examples=80)
@given(suites=st.lists(_EMPTY_SUITE, min_size=1, max_size=3), wrap=st.booleans())
def test_suites_with_no_cases_anywhere_are_always_unparseable(
    suites: list[_SuiteSpec], wrap: bool
) -> None:
    if wrap:
        log = _render_doc(_DocSpec("testsuites", "", tuple(suites), ()), True)
    else:
        log = "\n".join(
            _render_doc(_DocSpec("testsuite", "", (suite,), ()), True) for suite in suites
        )

    assert count_reports(log) == 0
    with pytest.raises(UnparseableLog):
        parse(log)


@settings(max_examples=80)
@given(
    token=st.from_regex(r"[a-z]{2,8}", fullmatch=True),
    s1=st.sampled_from([(), ("failure",), ("skipped",)]),
    s2=st.sampled_from([(), ("failure",), ("skipped",)]),
    s3=st.sampled_from([(), ("failure",), ("skipped",)]),
)
def test_ids_differing_only_in_case_or_spaces_stay_distinct_keys(
    token: str, s1: tuple[str, ...], s2: tuple[str, ...], s3: tuple[str, ...]
) -> None:
    cases = (
        _CaseSpec("pkg", token, s1),
        _CaseSpec("PKG", token.upper(), s2),
        _CaseSpec(" pkg ", f" {token} ", s3),
    )
    log = _render_doc(_DocSpec("testsuite", "", (_SuiteSpec("s", cases, ()),), ()), False)

    assert dict(parse(log).statuses) == {
        f"pkg::{token}": _expected_status(s1),
        f"PKG::{token.upper()}": _expected_status(s2),
        f" pkg :: {token} ": _expected_status(s3),
    }
