"""The JUnit XML log reader, fuzzed with malformed, huge, and hostile input.

A task's tests are untrusted, and so is every line they print. What the reader must hold
under arbitrary and adversarial input:

- **any** string is answered: ``count_reports`` returns 0 or 1 and never raises,
  ``raw_report`` returns ``None`` and never raises, and ``parse`` returns a ``ParsedLog``
  or raises ``UnparseableLog`` / ``DuplicateTestIds`` (never ``UnicodeEncodeError``,
  ``LookupError``, ``ValueError`` from expat, or ``RecursionError``);
- any DOCTYPE or entity declaration anywhere in the log refuses the entire log without
  expanding billion-laughs entities or reading external files;
- thousands of late-failing candidates (``<testsuite>``, ``<?pi ``, ``<!-- ``) hit
  ``_SCAN_BUDGET`` rather than hanging quadratically;
- extreme inputs (100,000-deep nesting, lone surrogates, mid-prolog BOM, NUL bytes,
  concatenated Surefire documents with no trailing newline, and non-UTF-8/bogus declared
  encodings) are handled safely;
- prepending blank or comment lines before a valid report leaves its parse unchanged.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from assay.parsers import junit_xml
from assay.parsers.junit_xml import (
    ParsedLog,
    TestStatus,
    UnparseableLog,
    count_reports,
    parse,
    raw_report,
)

_XML_FRAGMENT = st.one_of(
    st.sampled_from(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<?xml version="1.0" encoding="UTF-16"?>',
            '<?xml version="1.0" encoding="ISO-8859-1"?>',
            '<?xml version="1.0" encoding="Shift_JIS"?>',
            '<?xml version="1.0" encoding="NO-SUCH-ENC"?>',
            "<?pi ",
            "<?pi ok?>",
            "<!-- comment -->",
            "<!-- unclosed ",
            "<!DOCTYPE foo>",
            '<!DOCTYPE a [<!ENTITY x "y">]>',
            "<testsuite>",
            '<testsuite name="s">',
            "</testsuite>",
            "<testsuite/>",
            "<testsuites>",
            "</testsuites>",
            '<testcase name="t"/>',
            '<testcase classname="c" name="t">',
            '<testcase name=" ">',
            "</testcase>",
            "<failure/>",
            "<error/>",
            "<skipped/>",
            "<properties><property name='k' value='v'/></properties>",
            "<![CDATA[<!DOCTYPE x>&xxe;]]>",
            "&amp;",
            "&lt;",
            "&xxe;",
            "&#65;",
            "&#x0;",
            "\ufeff",
            "\ud800",
            "\x00",
            "café❯⎯",
            "\n",
            "  ",
        ]
    ),
    st.text(alphabet="<>/?!\"'= \t\r\n&;abc012", max_size=25),
)

_DTD_SNIPPET = st.sampled_from(
    [
        "<!DOCTYPE testsuite>",
        '<!DOCTYPE foo [<!ENTITY x "y">]>',
        '<!DOCTYPE foo SYSTEM "file:///etc/passwd">',
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>',
        '<!DOCTYPE foo [<!ENTITY % p SYSTEM "file:///etc/passwd"> %p;]>',
        '<!DOCTYPE foo [<!NOTATION n SYSTEM "file:///etc/passwd">]>',
    ]
)

_BILLION_LAUGHS = (
    '<?xml version="1.0"?>'
    "<!DOCTYPE lolz ["
    '<!ENTITY lol "lol">'
    '<!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
    '<!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">'
    '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
    '<!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">'
    '<!ENTITY lol5 "&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;">'
    '<!ENTITY lol6 "&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;">'
    '<!ENTITY lol7 "&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;">'
    '<!ENTITY lol8 "&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;">'
    '<!ENTITY lol9 "&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;">'
    "]>"
    '<testsuite><testcase name="&lol9;"/></testsuite>'
)


def _check_contract(log: str) -> None:
    count = count_reports(log)
    assert count in (0, 1), count
    assert raw_report(log) is None
    try:
        parsed = parse(log)
    except UnparseableLog:
        return
    assert isinstance(parsed, ParsedLog)
    assert count == 1
    assert parsed.statuses
    assert parsed.collection_errors == ()
    assert parsed.import_skips == ()
    assert parsed.disputed == ()


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@example(text="")
@example(text="\ud800")
@example(text="\x00<testsuite><testcase name='a'/></testsuite>")
@given(text=st.text(max_size=400))
def test_any_arbitrary_text_is_answered_within_the_contract(text: str) -> None:
    _check_contract(text)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@example(
    pieces=[
        '<?xml version="1.0" encoding="Shift_JIS"?>',
        '<testsuite><testcase name="café"/></testsuite>',
    ],
    joiner="",
)
@example(
    pieces=[
        '<?xml version="1.0" encoding="NO-SUCH-ENC"?>',
        '<testsuite><testcase name="café"/></testsuite>',
    ],
    joiner="\n",
)
@example(pieces=["<testsuite><testcase name='", "\ud800", "'/></testsuite>"], joiner="")
@given(
    pieces=st.lists(_XML_FRAGMENT, min_size=1, max_size=18),
    joiner=st.sampled_from(["", "\n", " "]),
)
def test_xml_grammar_fuzz_never_escapes_the_contract(pieces: list[str], joiner: str) -> None:
    _check_contract(joiner.join(pieces))


@settings(max_examples=80, deadline=None)
@given(
    dtd=_DTD_SNIPPET,
    where=st.sampled_from(["before", "after", "between", "concat"]),
)
def test_doctype_or_entity_declaration_anywhere_refuses_the_log(dtd: str, where: str) -> None:
    doc_a = '<testsuite name="a"><testcase name="one"/></testsuite>'
    doc_b = '<testsuite name="b"><testcase name="two"/></testsuite>'
    if where == "before":
        log = f"{dtd}\n{doc_a}"
    elif where == "after":
        log = f"{doc_a}\n{dtd}"
    elif where == "between":
        log = f"{doc_a}\n{dtd}\n{doc_b}"
    else:
        log = f"{doc_a}{dtd}{doc_b}"

    assert count_reports(log) == 0
    with pytest.raises(UnparseableLog):
        parse(log)


def test_xxe_and_billion_laughs_are_refused_immediately_without_fetching(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")
    xxe_etc = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<testsuite><testcase name="&xxe;"/></testsuite>'
    )
    xxe_local = (
        '<?xml version="1.0"?>'
        f'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "{secret.as_uri()}">]>'
        '<testsuite><testcase name="t"><failure>&xxe;</failure></testcase></testsuite>'
    )

    for hostile in (xxe_etc, xxe_local, _BILLION_LAUGHS):
        started = time.perf_counter()
        assert count_reports(hostile) == 0
        with pytest.raises(UnparseableLog) as exc_info:
            parse(hostile)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.5, elapsed
        assert "TOP_SECRET_VALUE" not in str(exc_info.value)


@pytest.mark.parametrize(
    "hostile",
    [
        "<testsuite>\n" * 10_000,
        "<?pi \n" * 20_000,
        "<!-- " + ("x" * 1_100_000),
    ],
)
def test_thousands_of_unclosed_candidates_are_refused_by_scan_budget(hostile: str) -> None:
    assert count_reports(hostile) == 0
    with pytest.raises(UnparseableLog) as exc_info:
        parse(hostile)
    assert "budget" in str(exc_info.value).lower()


def test_scan_budget_law_on_repeated_unclosed_suites_and_valid_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = '<testsuite name="s"><testcase name="ok"/></testsuite>'
    late = "<testsuite>\n" * 40 + report
    assert count_reports(late) == 1
    assert parse(late).statuses == {"s::ok": TestStatus.PASSED}

    monkeypatch.setattr(junit_xml, "_SCAN_BUDGET", 256)
    assert count_reports(late) == 0
    with pytest.raises(UnparseableLog):
        parse(late)

    monkeypatch.setattr(junit_xml, "_SCAN_BUDGET", 16)
    two = f"{report}\n" + '<testsuite name="s2"><testcase name="ok2"/></testsuite>'
    assert count_reports(two) == 1
    assert parse(two).statuses == {"s::ok": TestStatus.PASSED, "s2::ok2": TestStatus.PASSED}


def test_deep_nesting_odd_encodings_surrogates_bom_nul_and_concat_surefire() -> None:
    # 100,000-deep nesting parses iteratively without RecursionError.
    deep_report = ("<testsuite>" * 100_000) + '<testcase name="deep"/>' + ("</testsuite>" * 100_000)
    assert parse(deep_report).statuses == {"deep": TestStatus.PASSED}
    deep_other = ("<a>" * 100_000) + ("</a>" * 100_000)
    assert count_reports(deep_other) == 0
    with pytest.raises(UnparseableLog):
        parse(deep_other)

    # Non-UTF-8 and unknown declared encodings are ignored because input str is UTF-8 encoded.
    for encoding in ("UTF-16", "ISO-8859-1", "Shift_JIS", "NO-SUCH-ENC"):
        xml = (
            f'<?xml version="1.0" encoding="{encoding}"?>'
            '<testsuite><testcase name="café"/></testsuite>'
        )
        assert parse(xml).statuses == {"café": TestStatus.PASSED}

    # Lone surrogates, mid-prolog BOM, and NUL bytes inside XML are cleanly refused.
    for bad in (
        '<testsuite><testcase name="\ud800"/></testsuite>',
        '<testsuite><testcase name="\udfff"/></testsuite>',
        '<?xml version="1.0"?>\ufeff<testsuite><testcase name="a"/></testsuite>',
        '<testsuite><testcase name="a\x00b"/></testsuite>',
    ):
        assert count_reports(bad) == 0
        with pytest.raises(UnparseableLog):
            parse(bad)

    # Concatenated Surefire reports without trailing newlines (as `cat TEST-*.xml` produces).
    surefire_concat = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="com.ex.A"><testcase classname="com.ex.A" name="t1"/></testsuite>'
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="com.ex.B">'
        '<testcase classname="com.ex.B" name="t2"><error/></testcase>'
        "</testsuite>"
    )
    assert count_reports(surefire_concat) == 1
    assert parse(surefire_concat).statuses == {
        "com.ex.A::t1": TestStatus.PASSED,
        "com.ex.B::t2": TestStatus.FAILED,
    }


@settings(max_examples=80)
@given(
    prolog=st.sampled_from(["", '<?xml version="1.0" encoding="UTF-8"?>\n']),
    prefix_lines=st.lists(
        st.sampled_from(["", "   ", "<!-- extra comment -->", "<!-- a --><!-- b -->"]),
        min_size=1,
        max_size=4,
    ),
    status_tag=st.sampled_from(["", "<failure/>", "<error/>", "<skipped/>"]),
)
def test_prepending_blank_or_comment_lines_preserves_the_parsed_report(
    prolog: str, prefix_lines: list[str], status_tag: str
) -> None:
    doc = f'{prolog}<testsuite name="s"><testcase name="t">{status_tag}</testcase></testsuite>'
    prefixed = "\n".join(prefix_lines) + "\n" + doc

    assert count_reports(prefixed) == count_reports(doc) == 1
    assert parse(prefixed) == parse(doc)
