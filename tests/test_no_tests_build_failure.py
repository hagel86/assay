"""A run that reports no test case at all is a build failure, whatever its exit code.

A test command whose tree does not build prints its compile errors and no report, or a
report with no test case, and may still exit 0: a runner that swallows the build failure,
or a command whose last word was ``cat`` of a file nothing wrote. Assay does not read
that as a test result. A trial is ``INVALID`` with the code ``build_failure`` and the
reason at the head of the log it keeps; a candidate with one run that reported nothing
among runs that reported is rejected as ``build_failure`` at that step, once the runs
still to come in it are made. A report that holds
test cases is never "no tests", whatever else it holds — a package's build-failure case
beside them included — and a test command that writes its own one-case fallback report
grades exactly as it did.
"""

from __future__ import annotations

import json
import re
import types
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from hypothesis import given, settings
from hypothesis import strategies as st
from test_cli_eval import _seed_catalog_and_trees, _write_eval_yaml
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History
from test_eval_verdict import _IMAGE, _base_tree, _task
from test_validation import ALL_PASS, TWO_FAIL, check, script

import assay.cli as cli
import assay.collect.registry as registry
import assay.parsers as parsers
from assay.catalog.store import FileCatalog
from assay.collect.validation import Rejected, Trees, validate
from assay.eval import run as eval_run
from assay.eval.adapters.base import AgentReport, Invocation
from assay.eval.grader import Grade, Grader, _evaluate_run
from assay.eval.sandbox.base import ExecResult
from assay.eval.store import EvalStore
from assay.eval.tasks import EvalTask
from assay.parsers import junit_xml, pytest_json
from assay.parsers.pytest_json import ParsedLog, TestStatus, UnparseableLog
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

BUILD_FAILURE = "build_failure"
# What each parser says of a log that reports no test case.
NO_JUNIT = "no JUnit XML report was found in the log"
NO_JUNIT_CASE = "the JUnit XML report holds no test cases"
NO_PYTEST = "no pytest-json report was found in the log"
NO_PYTEST_CASE = "the report holds no tests and no collection errors"

BURST = "example.com/acme/widget/internal/burst"
RATE = "example.com/acme/widget/internal/rate"
BURST_TEST = f"{BURST}::TestBurst"
RATE_TEST = f"{RATE}::TestAllow"
REQUIRED = (BURST_TEST, RATE_TEST)
# gotestsum 1.13.0's own report for a package of base + test patch that does not compile:
# one failed case with an empty classname, under the package's testsuite.
GO_BUILD_FAILED = f"""\
<testsuite tests="0" failures="0" time="0.000000" name="{BURST}">
  <testcase classname="" name="TestMain" time="0.000000">
    <failure message="Failed" type="">FAIL\t{BURST} [build failed]&#xA;</failure>
  </testcase>
</testsuite>
"""
RATE_PASSING = f"""\
<testsuite tests="1" failures="0" time="0.010000" name="{RATE}">
  <testcase classname="{RATE}" name="TestAllow" time="0.001000"></testcase>
</testsuite>
"""
RATE_FAILING = f"""\
<testsuite tests="1" failures="1" time="0.010000" name="{RATE}">
  <testcase classname="{RATE}" name="TestAllow" time="0.001000">
    <failure message="Failed" type="">got 3, want 4</failure>
  </testcase>
</testsuite>
"""
# What a test command writes itself when its runner wrote no report at all.
OWN_FALLBACK = """\
<testsuite name="assay-fallback" tests="1" failures="1" errors="0" skipped="0">
  <testcase classname="compile" name="the test command wrote no JUnit report">
    <failure message="the test run produced no test cases" type="NoTestCases">no report</failure>
  </testcase>
</testsuite>
"""
# jest-junit 16.0.0's document when nothing could be imported: a report with no case.
JEST_NOTHING_RUN = '<testsuite name="jest" tests="0" failures="0" errors="0"></testsuite>\n'
COMPILE_ERRORS = (
    "internal/burst/rate.go:12:3: undefined: Limiter\nmake: *** [Makefile:9: test] Error 1\n"
)
DOCTYPE_WITH_A_CASE = f"""\
<!DOCTYPE testsuite SYSTEM "file:///etc/passwd">
<testsuite name="{RATE}"><testcase classname="{RATE}" name="TestAllow"/></testsuite>
"""
PYTEST_TEST = "tests/test_mod.py::test_a"


def _junit_task() -> EvalTask:
    return replace(
        _task(f2p=(BURST_TEST,), p2p=(RATE_TEST,)),
        test_cmd=("/bin/sh", "-c", "go test ./..."),
        log_parser="junit_xml",
    )


def _graded(tmp_path: Path, log: str, exit_code: int, *, junit: bool = True) -> Grade:
    """One graded run of an empty patch whose test command printed ``log`` and exited with
    ``exit_code``, on a JUnit task (or a pytest one)."""
    task = _junit_task() if junit else _task(f2p=(PYTEST_TEST,))
    base = _base_tree(tmp_path)
    grader = Grader(FakeTestRunner([(exit_code, log)]))
    return grader.grade(task, base, "", workdir=tmp_path / "grade")


def _reason(exit_code: int, words: str) -> str:
    return f"assay: build failure (exit code {exit_code}): {words}"


# --- a graded trial ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("junit", "exit_code", "output", "words"),
    [
        (True, 0, "", NO_JUNIT),
        (True, 0, COMPILE_ERRORS, NO_JUNIT),
        (True, 0, JEST_NOTHING_RUN, NO_JUNIT_CASE),
        (True, 1, COMPILE_ERRORS, NO_JUNIT),
        (True, 137, "", NO_JUNIT),
        (False, 0, "", NO_PYTEST),
        (False, 0, "Traceback (most recent call last)\nValueError: no report here\n", NO_PYTEST),
        (False, 0, json.dumps({"tests": [], "collectors": []}), NO_PYTEST_CASE),
        (False, 1, "", NO_PYTEST),
    ],
)
def test_a_run_that_reports_no_test_case_is_a_build_failure_whatever_its_exit_code(
    tmp_path: Path, junit: bool, exit_code: int, output: str, words: str
) -> None:
    grade = _graded(tmp_path, output, exit_code, junit=junit)
    required = REQUIRED if junit else (PYTEST_TEST,)

    assert grade.outcome is Outcome.INVALID, (grade.outcome, grade.error_code)
    assert grade.error_code == BUILD_FAILURE, grade.error_code
    assert grade.exit_code == exit_code, grade.exit_code
    assert (grade.f2p_passed, grade.p2p_passed) == (0, 0), grade
    assert grade.failed_tests == required, grade.failed_tests
    # The reason is the first line of the log the trial keeps; what the command printed
    # follows it, the compile errors included.
    assert grade.log == f"{_reason(exit_code, words)}\n{output}", grade.log


def test_a_non_zero_exit_with_a_valid_report_grades_as_it_did(tmp_path: Path) -> None:
    # gotestsum exits 1 when a test fails; the report is read from its cases.
    grade = _graded(tmp_path, GO_BUILD_FAILED + RATE_FAILING, 1)

    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.error_code is None, grade.error_code
    assert grade.exit_code == 1
    assert sorted(grade.failed_tests) == sorted(REQUIRED), grade.failed_tests
    assert grade.log == GO_BUILD_FAILED + RATE_FAILING, "a graded run's log is not touched"


def test_a_passing_report_at_exit_1_with_no_failure_is_the_disagreement_it_was(
    tmp_path: Path,
) -> None:
    both_passing = RATE_PASSING + RATE_PASSING.replace(RATE, BURST).replace(
        "TestAllow", "TestBurst"
    )
    grade = _graded(tmp_path, both_passing, 1)

    assert grade.outcome is Outcome.INVALID, grade.outcome
    assert grade.error_code == "exit_status_disagrees", grade.error_code
    assert grade.log == both_passing


def test_a_test_command_that_writes_its_own_fallback_case_grades_as_it_did(
    tmp_path: Path,
) -> None:
    grade = _graded(tmp_path, OWN_FALLBACK, 1)

    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.error_code is None, grade.error_code
    assert grade.f2p_passed == 0 and grade.p2p_passed == 0
    assert sorted(grade.failed_tests) == sorted(REQUIRED), grade.failed_tests
    assert grade.log == OWN_FALLBACK, "a report with a case is not a build failure"


def test_a_report_with_some_test_cases_is_never_no_tests_though_a_package_did_not_build(
    tmp_path: Path,
) -> None:
    # The burst package did not compile: its test is missing from the report, which still
    # holds the build-failure case and the rate package's test. That is a graded run.
    grade = _graded(tmp_path, GO_BUILD_FAILED + RATE_PASSING, 1)

    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.error_code is None, grade.error_code
    assert grade.passed_tests == (RATE_TEST,), grade.passed_tests
    assert grade.failed_tests == (BURST_TEST,), grade.failed_tests
    assert grade.log == GO_BUILD_FAILED + RATE_PASSING


def test_a_report_with_a_case_that_is_refused_is_still_an_unparseable_report(
    tmp_path: Path,
) -> None:
    # A document type declaration is refused with the whole log; the log has its case, so
    # it is not a build failure.
    grade = _graded(tmp_path, DOCTYPE_WITH_A_CASE, 1)

    assert grade.outcome is Outcome.INVALID, grade.outcome
    assert grade.error_code == "unparseable_report", grade.error_code
    assert grade.log == DOCTYPE_WITH_A_CASE


# A parser that reads a report where it counts none: neither built-in parser does (each
# refuses such a log), so one is registered here to reach the rule that still applies.
_EMPTY_REPORT = types.SimpleNamespace(
    count_reports=lambda log: 0,
    parse=lambda log: ParsedLog({}, (), ()),
    raw_report=lambda log: None,
)


def test_a_parser_that_reads_a_report_holding_no_case_is_answered_a_build_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(parsers.PARSERS, "empty_report", _EMPTY_REPORT)
    task = replace(_junit_task(), log_parser="empty_report")

    assert _evaluate_run(task, 0, "anything") == (
        Outcome.INVALID,
        BUILD_FAILURE,
        0,
        0,
        (),
        (BURST_TEST, RATE_TEST),
    )
    grade = Grader(FakeTestRunner([(0, "anything")])).grade(
        task, _base_tree(tmp_path), "", workdir=tmp_path / "grade"
    )
    assert grade.log == (
        "assay: build failure (exit code 0): the report holds no test case\nanything"
    ), grade.log


# --- a candidate -------------------------------------------------------------------------------

TREES = Trees(Path("/trees/a"), Path("/trees/b"), Path("/trees/c"))
CMD = ("pytest", "-q", "--json-report")


@pytest.mark.parametrize(
    ("index", "step", "calls"), [(1, "B", 4), (3, "B", 4), (4, "C", 7), (6, "C", 7)]
)
@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ((0, ""), NO_PYTEST),
        ((0, COMPILE_ERRORS), NO_PYTEST),
        ((0, json.dumps({"tests": []})), NO_PYTEST_CASE),
        ((1, ""), NO_PYTEST),
    ],
)
def test_a_validation_run_that_reports_no_test_case_rejects_as_a_build_failure(
    index: int, step: str, calls: int, answer: tuple[int, str], words: str
) -> None:
    results = script(ALL_PASS, TWO_FAIL, ALL_PASS)
    results[index] = answer

    outcome, runner = check(results)

    assert isinstance(outcome, Rejected), f"expected a rejection, got {outcome!r}"
    assert (outcome.code, outcome.step, outcome.detail) == (BUILD_FAILURE, step, words), outcome
    assert len(runner.calls) == calls, "the runs still to come in the state are made first"


@pytest.mark.parametrize(
    ("step", "calls", "before", "after"),
    [
        ("B", 4, [], [(1, RATE_PASSING)] * 2),
        ("C", 7, [(1, RATE_PASSING)] * 3, [(1, RATE_PASSING)] * 2),
    ],
)
@pytest.mark.parametrize(
    ("answer", "words"), [((0, ""), NO_JUNIT), ((0, JEST_NOTHING_RUN), NO_JUNIT_CASE)]
)
def test_the_same_of_a_junit_log(
    step: str,
    calls: int,
    before: list[tuple[int, str]],
    after: list[tuple[int, str]],
    answer: tuple[int, str],
    words: str,
) -> None:
    runner = FakeTestRunner([(0, ""), *before, answer, *after])

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=timedelta(minutes=7),
        flake_runs=3,
        log_parser="junit_xml",
    )

    assert isinstance(outcome, Rejected), outcome
    assert (outcome.code, outcome.step, outcome.detail) == (BUILD_FAILURE, step, words), outcome
    assert len(runner.calls) == calls


def test_a_validation_run_with_cases_is_compared_and_never_called_a_build_failure() -> None:
    # With JUnit XML, a B run holding gotestsum's build-failure case and the rate package's
    # failing test is a report: it is compared with C as it was, and the rate package's test
    # is the one fail-to-pass test.
    results = [
        (0, ""),
        *[(1, GO_BUILD_FAILED + RATE_FAILING)] * 3,
        *[(1, GO_BUILD_FAILED + RATE_PASSING)] * 3,
    ]
    runner = FakeTestRunner(results)

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=("go", "test", "./..."),
        timeout=timedelta(minutes=7),
        flake_runs=3,
        log_parser="junit_xml",
    )

    assert not isinstance(outcome, Rejected), outcome
    assert outcome.fail_to_pass == (RATE_TEST,), outcome
    assert len(runner.calls) == 7


def test_a_validation_run_whose_report_is_refused_is_still_an_unparseable_log() -> None:
    refused = DOCTYPE_WITH_A_CASE + RATE_PASSING
    runner = FakeTestRunner([(0, ""), *[(1, refused)] * 3, *[(0, RATE_PASSING)] * 3])

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=timedelta(minutes=7),
        flake_runs=3,
        log_parser="junit_xml",
    )

    assert isinstance(outcome, Rejected), outcome
    assert (outcome.code, outcome.step) == ("unparseable_log", "B"), outcome
    assert len(runner.calls) == 2


def test_the_whole_collect_through_the_cli_records_a_setup_failure_for_the_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Every pre-fix run (base + test patch) exits 0 and prints nothing: the pull is
    # rejected at the validate stage as a setup failure of state B and no task record
    # is written.
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([(0, "")] * 4))

    assert cli.main(["collect", "--config", str(config)]) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        decision = catalog.get_decision("github:acme/widget:1")
        assert decision is not None, "the pull left no decision"
        assert (decision.outcome, decision.code, decision.stage) == (
            "rejected",
            "setup_failed",
            "validate",
        ), decision
        assert catalog.get_record("github:acme/widget:1") is None


def test_the_whole_eval_run_through_the_cli_keeps_the_build_failure_on_the_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, trees = _seed_catalog_and_trees(tmp_path, n_tasks=1)
    config = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")

    class _SilentAdapter(FakeAdapter):
        def invocation(self, ctx: Any) -> Invocation:
            return Invocation(argv=("/bin/agent",), env={}, stdin=None, files={})

        def report(self, ctx: Any, result: Any) -> AgentReport:
            return AgentReport(usage=None, events=(), crashed=False)

    monkeypatch.setattr(
        eval_run,
        "_CLI_SANDBOX_FACTORY",
        lambda c: FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
    )
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", lambda c: trees)
    monkeypatch.setattr(
        eval_run,
        "_CLI_GRADER_FACTORY",
        lambda c: Grader(FakeTestRunner([(0, COMPILE_ERRORS)])),
    )
    monkeypatch.setattr(eval_run, "_CLI_ADAPTER_FACTORY", lambda spec: _SilentAdapter(spec))

    assert cli.main(["eval", "run", "--config", str(config)]) == 0
    printed = capsys.readouterr().out
    run_id = re.search(r"run_id: (\S+)", printed)
    assert run_id is not None, printed

    with FileCatalog(cat_dir) as catalog:
        (trial,) = EvalStore(catalog).trials(run_id.group(1))
        assert (trial.outcome, trial.error_code) == ("invalid", BUILD_FAILURE), (
            trial.outcome,
            trial.error_code,
        )
        assert trial.grade_log_ref is not None, "the trial keeps no grade log"
        kept = catalog.get_blob(trial.grade_log_ref).decode("utf-8")
    assert kept == f"{_reason(0, NO_PYTEST)}\n{COMPILE_ERRORS}", kept


# --- the parsers: what is no tests, and what is not ---------------------------------------------


Parse = Callable[[str], ParsedLog]


def _no_test_cases(parse: Parse, log: str) -> UnparseableLog:
    """What ``parse`` says of ``log``, which reports no test case: its refusal, with the
    flag that says so; a refusal for another reason, or a report read, fails the test."""
    try:
        parse(log)
    except UnparseableLog as error:
        assert error.no_test_cases is True, f"{parse} refused {log!r} for another reason: {error}"
        return error
    pytest.fail(f"{parse} read {log!r} as a report")


def test_the_parsers_refuse_a_log_that_reports_no_test_case_saying_so() -> None:
    for parse, log, words in (
        (junit_xml.parse, "", NO_JUNIT),
        (junit_xml.parse, COMPILE_ERRORS, NO_JUNIT),
        (junit_xml.parse, JEST_NOTHING_RUN, NO_JUNIT_CASE),
        (pytest_json.parse, "", NO_PYTEST),
        (pytest_json.parse, json.dumps({"tests": []}), NO_PYTEST_CASE),
    ):
        assert str(_no_test_cases(parse, log)) == words, parse


def test_a_log_with_no_test_case_is_refused_by_the_class_every_caller_catches() -> None:
    # The parsers' own tests hold the class of every refusal; it does not change.
    with pytest.raises(UnparseableLog) as refused:
        junit_xml.parse("")
    assert type(refused.value) is UnparseableLog, type(refused.value)


@pytest.mark.parametrize(
    ("parse", "refused_log"),
    [
        (junit_xml.parse, DOCTYPE_WITH_A_CASE),
        (pytest_json.parse, json.dumps({"tests": [{"outcome": "passed"}]})),
    ],
)
def test_a_refused_report_that_holds_its_case_is_not_read_as_no_tests(
    parse: Parse, refused_log: str
) -> None:
    with pytest.raises(UnparseableLog) as refused:
        parse(refused_log)

    assert refused.value.no_test_cases is False, refused.value


_JUNIT_REPORT = RATE_PASSING
_PYTEST_REPORT = json.dumps({"tests": [{"nodeid": PYTEST_TEST, "outcome": "passed"}]})


@settings(deadline=None, max_examples=200)
@given(before=st.text(max_size=300), after=st.text(max_size=300))
def test_whatever_surrounds_a_junit_report_with_a_test_case_it_is_never_no_tests(
    before: str, after: str
) -> None:
    """Fuzz: any text before and after a report that holds a test case. The report is read
    from its cases, or the log is refused for a reason of its own (a document type
    declaration in the text, a repeated id); it is never read as a log with no test case.

    Kills, in ``parsers/junit_xml.py``, each by a failing assertion: ``x_parse__mutmut_4``
    (the emptiness of the documents flipped) and ``x_parse__mutmut_22`` (the emptiness of
    the statuses flipped); either would refuse a report that holds a test case.
    """
    try:
        parsed = junit_xml.parse(f"{before}\n{_JUNIT_REPORT}\n{after}")
    except UnparseableLog as error:
        assert error.no_test_cases is False, f"a report with a test case: {error}"
        return

    assert parsed.statuses[RATE_TEST] is TestStatus.PASSED, parsed.statuses


@settings(deadline=None, max_examples=200)
@given(before=st.text(max_size=300), after=st.text(max_size=300))
def test_whatever_surrounds_a_pytest_report_with_a_test_it_is_never_no_tests(
    before: str, after: str
) -> None:
    """Fuzz: any text before and after a pytest-json report that holds a test. The report
    is read, or the log is refused for a reason of its own; it is never read as no tests.

    Kills, in ``parsers/pytest_json.py``, each by a failing assertion: ``x_parse__mutmut_3``
    (the test of there being a report flipped) and ``x_parse__mutmut_38``, ``_39`` and
    ``_40`` (the test of the report holding nothing flipped).
    """
    try:
        parsed = pytest_json.parse(f"{before}\n{_PYTEST_REPORT}\n{after}")
    except UnparseableLog as error:
        assert error.no_test_cases is False, f"a report with a test: {error}"
        return

    assert parsed.statuses[PYTEST_TEST] is TestStatus.PASSED, parsed.statuses


def _no_declaration(text: str) -> bool:
    """A log with no document type or entity declaration: one that holds such a
    declaration is refused as unreadable whatever else it holds, which the parser's own
    tests pin."""
    return "<!DOCTYPE" not in text and "<!ENTITY" not in text


@settings(deadline=None, max_examples=200)
@given(
    text=st.text(max_size=300).filter(lambda text: "<testcase" not in text).filter(_no_declaration)
)
def test_text_with_no_test_case_element_is_never_a_junit_report(text: str) -> None:
    """Fuzz: a log with no ``<testcase`` in it is never a report. It is refused as a log
    that reports no test case, and the refusal says so.

    Kills, in ``parsers/junit_xml.py``, each by a failing assertion: ``x_parse__mutmut_6``
    and ``x_parse__mutmut_12``, the flag of the no-report refusal made None or False.
    """
    with pytest.raises(UnparseableLog) as refused:
        junit_xml.parse(text)
    assert refused.value.no_test_cases is True, refused.value
    assert junit_xml.count_reports(text) == 0


@settings(deadline=None, max_examples=200)
@given(
    text=st.text(max_size=300).filter(lambda text: '"tests"' not in text and "'tests'" not in text)
)
def test_text_with_no_report_is_never_a_pytest_report(text: str) -> None:
    """Fuzz: a log holding no ``tests`` key is never a report. It is refused as a log that
    reports no test case, and the refusal says so.

    Kills, in ``parsers/pytest_json.py``, each by a failing assertion: ``x_parse__mutmut_5``
    and ``x_parse__mutmut_10``, the flag of the no-report refusal made None or False.
    """
    with pytest.raises(UnparseableLog) as refused:
        pytest_json.parse(text)
    assert refused.value.no_test_cases is True, refused.value
    assert pytest_json.count_reports(text) == 0


# --- huge logs: a report buried in a runner's output is read; noise is not a report ----


@pytest.mark.parametrize("noise", ["x" * 1_100_000, "warning: attempt 7 of 9\n" * 50_000])
@pytest.mark.parametrize(
    ("parse", "report", "test_id"),
    [(junit_xml.parse, _JUNIT_REPORT, RATE_TEST), (pytest_json.parse, _PYTEST_REPORT, PYTEST_TEST)],
)
def test_a_report_with_its_test_after_a_megabyte_of_noise_is_read(
    noise: str, parse: Parse, report: str, test_id: str
) -> None:
    assert len(noise) > 1_000_000
    parsed = parse(f"{noise}\n{report}\n{noise}")
    assert parsed.statuses == {test_id: TestStatus.PASSED}, parsed.statuses


def test_noise_that_exhausts_the_scan_budget_is_unreadable_not_no_tests() -> None:
    # A million bytes of documents that never close: the parser stops reading and refuses
    # the log as one it cannot read, which is not a run that reported no test case.
    log = "<testsuite name='x'>\n" * 60_000 + _JUNIT_REPORT
    with pytest.raises(UnparseableLog) as refused:
        junit_xml.parse(log)
    assert refused.value.no_test_cases is False, refused.value
    assert "scan budget" in str(refused.value), refused.value
