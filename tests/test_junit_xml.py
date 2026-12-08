"""The ``junit_xml`` parser: JUnit XML reports inside a run's log to a status per test."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from assay.parsers import junit_xml
from assay.parsers.junit_xml import (
    DuplicateTestIds,
    TestStatus,
    UnparseableLog,
    count_reports,
    parse,
    raw_report,
)

FIXTURES = Path(__file__).parent / "fixtures" / "logs" / "junit"
P, F, S = TestStatus.PASSED, TestStatus.FAILED, TestStatus.SKIPPED


def raised(call: Callable[[], object], kind: type[Exception]) -> Exception:
    """The exception ``call`` raises, so a missing raise is an assertion failure, not a crash."""
    try:
        call()
    except Exception as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


def _suite(*cases: str, name: str = "suite") -> str:
    return f'<testsuite name="{name}">{"".join(cases)}</testsuite>'


# --- measured producers (spec 2.7) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "gotestsum.xml",
            {
                "example.com/shapes/pkga::TestAssertionFails": F,
                "example.com/shapes/pkga::TestParent/sub_case_two": F,
                "example.com/shapes/pkga::TestParent": F,
                "example.com/shapes/pkga::TestErrorsAtRuntime": F,
                "example.com/shapes/pkga::TestSkipped": S,
                "example.com/shapes/pkga::TestPlainPasses": P,
                "example.com/shapes/pkga::TestParent/sub_case_one": P,
                "example.com/shapes/pkgb::TestAlsoSkipped": S,
                "example.com/shapes/pkgb::TestAnotherPlainPass": P,
            },
        ),
        (
            "gotestsum_build_fail.xml",
            {
                "example.com/shapes/broken::TestMain": F,
                "example.com/shapes/pkgb::TestAnotherPlainPass": P,
            },
        ),
        (
            "jest_junit.xml",
            {
                "beta suite beta plain passing test::beta suite beta plain passing test": P,
                " plain passing test:: plain passing test": P,
                " assertion failing test:: assertion failing test": F,
                " skipped test:: skipped test": S,
                " thrown runtime error test:: thrown runtime error test": F,
                "outer describe inner describe nested passing test"
                "::outer describe inner describe nested passing test": P,
                " adds 2 + 3 to equal 6:: adds 2 + 3 to equal 6": F,
            },
        ),
        (
            "vitest.xml",
            {
                "src/alpha.test.js::plain passing test": P,
                "src/alpha.test.js::assertion failing test": F,
                "src/alpha.test.js::skipped test": S,
                "src/alpha.test.js::thrown runtime error test": F,
                "src/alpha.test.js::outer describe > inner describe > nested passing test": P,
                "src/alpha.test.js::adds 1 + 2 to equal 3": P,
                "src/beta.test.js::beta suite > beta plain passing test": P,
            },
        ),
        (
            "vitest_import_fail.xml",
            {
                "src/gamma.test.js::src/gamma.test.js": F,
                "src/ok.test.js::passing sibling test": P,
            },
        ),
        (
            "cargo_nextest.xml",
            {
                "shapes::arithmetic::tests::ignored_test": S,
                "shapes::arithmetic::tests::should_panic_test": P,
                "shapes::arithmetic::tests::assertion_fails": F,
                "shapes::arithmetic::tests::plain_passes": P,
                "shapes::it::integration_plain_passes": P,
                "shapes::it::integration_assertion_fails": F,
            },
        ),
        (
            "maven_surefire.xml",
            {
                "com.example.alpha.AlphaTest::assertionFail": F,
                "com.example.alpha.AlphaTest::errorTest": F,
                "com.example.alpha.AlphaTest::skippedTest": S,
                "com.example.alpha.AlphaTest::parameterizedTest(String)[1]": P,
                "com.example.alpha.AlphaTest::parameterizedTest(String)[2]": P,
                "com.example.alpha.AlphaTest::plainPass": P,
                "com.example.alpha.AlphaTest$InnerSuite::nestedPass": P,
                "com.example.beta.BetaTest::secondSuitePass": P,
            },
        ),
        (
            "gradle.xml",
            {
                "com.example.alpha.AlphaTest::assertionFail()": F,
                "com.example.alpha.AlphaTest::errorTest()": F,
                "com.example.alpha.AlphaTest::skippedTest()": S,
                "com.example.alpha.AlphaTest::[1] alpha": P,
                "com.example.alpha.AlphaTest::[2] beta": P,
                "com.example.alpha.AlphaTest::plainPass()": P,
                "com.example.alpha.AlphaTest$InnerSuite::nestedPass()": P,
                "com.example.beta.BetaTest::secondSuitePass()": P,
            },
        ),
        (
            "dotnet_junit_logger.xml",
            {
                "Example.Alpha.AlphaTests+InnerSuite::NestedPass": P,
                "Example.Beta.BetaTests::SecondSuitePass": P,
                "Example.Alpha.AlphaTests::ErrorTest": F,
                'Example.Alpha.AlphaTests::ParameterizedTest(input: "beta")': P,
                'Example.Alpha.AlphaTests::ParameterizedTest(input: "alpha")': P,
                "Example.Alpha.AlphaTests::AssertionFail": F,
                "Example.Alpha.AlphaTests::SkippedTest": S,
                "Example.Alpha.AlphaTests::PlainPass": P,
            },
        ),
        (
            "dotnet_trx2junit.xml",
            {
                "Example.Alpha.AlphaTests+InnerSuite::NestedPass": P,
                "Example.Beta.BetaTests::SecondSuitePass": P,
                "Example.Alpha.AlphaTests::ErrorTest": F,
                'Example.Alpha.AlphaTests::ParameterizedTest(input: "beta")': P,
                'Example.Alpha.AlphaTests::ParameterizedTest(input: "alpha")': P,
                "Example.Alpha.AlphaTests::AssertionFail": F,
                "Example.Alpha.AlphaTests::SkippedTest": S,
                "Example.Alpha.AlphaTests::PlainPass": P,
            },
        ),
    ],
)
def test_measured_producer_fixtures_give_expected_ids_and_statuses(
    fixture: str, expected: dict[str, TestStatus]
) -> None:
    text = (FIXTURES / fixture).read_text(encoding="utf-8")

    parsed = parse(text)

    assert dict(parsed.statuses) == expected
    assert parsed.collection_errors == ()
    assert parsed.import_skips == ()
    assert parsed.disputed == ()
    assert count_reports(text) == 1
    assert raw_report(text) is None


# --- test ids, nesting, and statuses ----------------------------------------------------------


def test_test_id_prefers_classname_then_innermost_suite_name_then_bare_name() -> None:
    xml = (
        '<testsuites name="root">'
        '<testcase name="bare_root"/>'
        '<testsuite name="outer">'
        '<testcase classname="pkg.Cls" name="explicit"/>'
        '<testcase classname="" name="empty_cls"/>'
        '<testsuite name="inner">'
        '<testcase name="from_inner"/>'
        "</testsuite>"
        '<testsuite><testcase name="unnamed_inner"/></testsuite>'
        '<testcase name="back_to_outer"/>'
        "</testsuite>"
        "</testsuites>"
    )

    assert dict(parse(xml).statuses) == {
        "bare_root": P,
        "pkg.Cls::explicit": P,
        "outer::empty_cls": P,
        "inner::from_inner": P,
        "unnamed_inner": P,
        "outer::back_to_outer": P,
    }


def test_ids_are_kept_as_reported_without_stripping_or_case_folding() -> None:
    xml = _suite(
        '<testcase classname="A" name="t"/>',
        '<testcase classname="a" name="t"><failure/></testcase>',
        '<testcase classname=" a " name=" t "><skipped/></testcase>',
    )

    assert dict(parse(xml).statuses) == {"A::t": P, "a::t": F, " a :: t ": S}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", P),
        ("<failure/>", F),
        ("<error/>", F),
        ("<skipped/>", S),
        ("<failure/><skipped/>", F),
        ("<skipped/><failure/>", F),
        ("<error/><skipped/>", F),
        ("<skipped/><error/>", F),
        ("<failure/><error/>", F),
        ("<system-out>out<failure/></system-out><system-err>err</system-err>", P),
        ("<properties><failure/><testcase name='ghost'/></properties>", P),
    ],
)
def test_status_children_and_precedence(body: str, expected: TestStatus) -> None:
    xml = _suite(f'<testcase classname="c" name="t">{body}</testcase>')

    assert dict(parse(xml).statuses) == {"c::t": expected}


def test_properties_blocks_and_nested_testcases_are_ignored() -> None:
    xml = (
        '<testsuite name="s">'
        '<properties><property name="a" value="b"/><testcase name="ghost"/></properties>'
        '<testcase name="real"><testcase name="nested_ghost"/></testcase>'
        "</testsuite>"
    )

    assert dict(parse(xml).statuses) == {"s::real": P}


# --- document discovery, noise, and encodings -------------------------------------------------


def test_noise_candidate_starts_multiple_documents_and_trailing_junk() -> None:
    log = "\n".join(
        [
            "running tests... <testsuite><testcase name='inline_ghost'/></testsuite>",
            "<testsuite_other><testcase name='prefix_ghost'/></testsuite_other>",
            "<testsuite><testcase name='truncated_ghost'/>",
            '<?xml version="1.0"?><other><testsuite><testcase name="wrapped"/></testsuite></other>',
            '  <?xml version="1.0" encoding="ISO-8859-1"?>',
            '  <testsuite name="s1"><testcase name="café"/></testsuite> trailing junk',
            "<!-- comment before second doc -->",
            '<testsuite name="s2"><testcase name="two"/></testsuite>',
            "<?pi data?><testsuites><testsuite name='s3'>"
            "<testcase name='three'/></testsuite></testsuites>",
            "\ufeff<testsuite name='s4'><testcase name='four'/></testsuite>",
            "done",
        ]
    )

    assert count_reports(log) == 1
    assert dict(parse(log).statuses) == {
        "s1::café": P,
        "s2::two": P,
        "s3::three": P,
        "s4::four": P,
    }


@pytest.mark.parametrize(
    "xml",
    [
        '<?xml version="1.0" encoding="UTF-16"?><testsuite><testcase name="café"/></testsuite>',
        '<?xml version="1.0" encoding="bogus-999"?><testsuite><testcase name="café"/></testsuite>',
        '\ufeff<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite><testcase name="café"/></testsuite>',
        "\ufeff  <testsuite><testcase name='café'/></testsuite>",
    ],
)
def test_declared_encoding_and_leading_bom_are_accepted(xml: str) -> None:
    assert dict(parse(xml).statuses) == {"café": P}


def test_a_lone_surrogate_in_noise_before_a_report_still_parses_the_report() -> None:
    log = 'noise \ud800 line\n<testsuite><testcase name="ok"/></testsuite>\n'

    assert dict(parse(log).statuses) == {"ok": P}


# --- refusals (spec 2.5) ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "log",
    [
        "",
        "   \n",
        "plain runner output\nPASSED a::b\n",
        "<testsuite><testcase name='unclosed'/>",
        "<html><body/></html>",
        '<?xml version="1.0"?><TestRun><Results/></TestRun>',
        '<j:testsuite xmlns:j="urn:x"><j:testcase name="a"/></j:testsuite>',
        "<testsuite/>",
        "<testsuites><testsuite/></testsuites>",
        "<testsuite><testcase/></testsuite>",
        '<testsuite><testcase name=""/></testsuite>',
        '<testsuite><testcase name="  \t "/></testsuite>',
        '<?xml version="1.0"?>\ufeff<testsuite><testcase name="a"/></testsuite>',
        '<!-- c -->\ufeff<testsuite><testcase name="a"/></testsuite>',
        '  \ufeff<testsuite><testcase name="a"/></testsuite>',
        '<testsuite><testcase name="\ud800"/></testsuite>',
    ],
)
def test_unparseable_logs_are_refused(log: str) -> None:
    raised(lambda: parse(log), UnparseableLog)
    assert raw_report(log) is None


@pytest.mark.parametrize(
    "log",
    [
        "",
        "plain output",
        '<?xml version="1.0"?><html></html>',
        '<j:testsuite xmlns:j="urn:x"><j:testcase name="a"/></j:testsuite>',
        "<testsuite><testcase name='unclosed'/>",
    ],
)
def test_count_reports_is_zero_when_no_junit_document_is_present(log: str) -> None:
    assert count_reports(log) == 0


@pytest.mark.parametrize(
    "log",
    [
        '<!DOCTYPE testsuite><testsuite><testcase name="a"/></testsuite>',
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "y">]>'
        '<testsuite><testcase name="&x;"/></testsuite>',
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<testsuite><testcase name="&xxe;"/></testsuite>',
        '<!DOCTYPE foo [<!ENTITY % p SYSTEM "file:///etc/passwd"> %p;]>'
        '<testsuite><testcase name="a"/></testsuite>',
        '<testsuite><testcase name="ok"/></testsuite>\n<!DOCTYPE html><html></html>',
        '<!DOCTYPE html><html></html>\n<testsuite><testcase name="ok"/></testsuite>',
    ],
)
def test_doctype_and_entity_declarations_refuse_the_whole_log(log: str) -> None:
    error = raised(lambda: parse(log), UnparseableLog)
    assert "doctype" in str(error).lower() or "entity" in str(error).lower()
    assert count_reports(log) == 0


def test_doctype_text_inside_cdata_is_not_a_doctype_declaration() -> None:
    xml = (
        '<testsuite name="s"><testcase name="a">'
        "<failure><![CDATA[\n<!DOCTYPE html>\n]]></failure>"
        "</testcase></testsuite>"
    )

    assert dict(parse(xml).statuses) == {"s::a": F}


def test_duplicate_ids_within_suite_across_suites_across_docs_and_by_fallback() -> None:
    same_suite = _suite('<testcase name="a"/>', '<testcase name="a"/>', name="s")
    across_docs = (
        '<testsuite name="s"><testcase name="z"/><testcase name="a"/></testsuite>\n'
        '<testsuite name="s"><testcase classname="s" name="a"/><testcase name="z"/></testsuite>'
    )
    assert count_reports(same_suite) == 1
    assert count_reports(across_docs) == 1

    err1 = raised(lambda: parse(same_suite), DuplicateTestIds)
    assert isinstance(err1, DuplicateTestIds) and isinstance(err1, UnparseableLog)
    assert err1.ids == ("s::a",)
    assert "s::a" in str(err1)

    err2 = raised(lambda: parse(across_docs), DuplicateTestIds)
    assert isinstance(err2, DuplicateTestIds)
    assert err2.ids == ("s::a", "s::z")
    assert str(err2).index("s::a") < str(err2).index("s::z")


def test_many_duplicate_ids_cut_the_message_and_state_the_total() -> None:
    cases = "".join(f'<testcase name="t{i:02d}"/>' * 2 for i in range(12))
    xml = f'<testsuite name="s">{cases}</testsuite>'

    error = raised(lambda: parse(xml), DuplicateTestIds)
    assert isinstance(error, DuplicateTestIds)
    assert len(error.ids) == 12
    assert "12" in str(error)
    assert "s::t00" in str(error)
    assert "s::t11" not in str(error)


def test_scan_budget_bounds_failed_candidates_without_charging_valid_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_comment = "<!-- " + ("x" * 40)
    report = '<testsuite name="s"><testcase name="ok"/></testsuite>'
    log = f"{bad_comment}\n{report}\n"

    # Unclosed comment reads to EOF across multiple chunks; exact budget passes, 1 byte less fails.
    monkeypatch.setattr(junit_xml, "_CHUNK_SIZE", 16)
    exact = len(log.encode("utf-8"))
    monkeypatch.setattr(junit_xml, "_SCAN_BUDGET", exact)
    assert count_reports(log) == 1
    assert dict(parse(log).statuses) == {"s::ok": P}

    monkeypatch.setattr(junit_xml, "_SCAN_BUDGET", exact - 1)
    assert count_reports(log) == 0
    raised(lambda: parse(log), UnparseableLog)

    # A valid report costs nothing against the budget even when larger than the budget.
    monkeypatch.setattr(junit_xml, "_SCAN_BUDGET", 0)
    assert count_reports(report) == 1
    assert dict(parse(report).statuses) == {"s::ok": P}
