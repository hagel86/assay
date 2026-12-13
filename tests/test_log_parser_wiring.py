"""Log parser registry and wiring across task selection, grading, validation, and collect."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from conftest import GitRepo
from test_collect_pipeline import (
    IMAGE,
    Clock,
    History,
    good,
    make_effective,
    record_of,
)
from test_eval_tasks import _add_record, _cfg
from test_eval_verdict import _base_tree, _report, _task
from test_validation import ALL_PASS, CMD, DIGEST, TIMEOUT, TREES, TWO_FAIL, script

from assay.catalog.store import FileCatalog
from assay.collect.pipeline import collect_source
from assay.collect.validation import Rejected, Validated, validate
from assay.config.schema import EnvironmentConfig
from assay.eval.grader import Grader
from assay.eval.tasks import EvalTask, select_tasks
from assay.parsers import PARSERS, junit_xml, known_parsers, parser_for, pytest_json
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_GO_F2P = "example.com/calc::TestAdd/negative"
_GO_P2P = "example.com/calc::TestSub"

_MVN_F2P_ERR = "com.example.alpha.AlphaTest::errorTest"
_MVN_F2P_PARAM = "com.example.alpha.AlphaTest::parameterizedTest(String)[1]"
_MVN_P2P = "com.example.beta.BetaTest::secondSuitePass"


def _gotestsum_log(
    *,
    fix_passes: bool,
    p2p_passes: bool = True,
    extra_failure: bool = False,
    duplicate: bool = False,
) -> str:
    """Go gotestsum JUnit XML report with sub-test and optional failure/duplicate cases."""
    f2p_body = "" if fix_passes else '<failure message="Failed" type="">got -1, want 1</failure>'
    p2p_body = "" if p2p_passes else '<failure message="Failed" type="">sub regression</failure>'
    extra = (
        '<testcase classname="example.com/calc" name="TestUnrelated">'
        '<failure message="Failed" type="">unrelated failure</failure></testcase>'
        if extra_failure
        else ""
    )
    dup = (
        f'<testcase classname="example.com/calc" name="TestAdd/negative">{f2p_body}</testcase>'
        if duplicate
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testsuites tests="2" failures="0" errors="0" time="0.01">\n'
        '  <testsuite tests="2" failures="0" time="0.01" name="example.com/calc">\n'
        "    <properties>"
        '<property name="go.version" value="go1.27.4 linux/arm64"/>'
        "</properties>\n"
        '    <testcase classname="example.com/calc" name="TestAdd/negative">'
        f"{f2p_body}</testcase>\n"
        f'    <testcase classname="example.com/calc" name="TestSub">{p2p_body}</testcase>\n'
        f"    {extra}{dup}\n"
        "  </testsuite>\n"
        "</testsuites>\n"
    )


def _maven_surefire_log(
    *,
    fix_passes: bool,
    error_on_fix: bool = False,
    p2p_passes: bool = True,
) -> str:
    """Two concatenated Maven Surefire XML class reports (no trailing newline between them)."""
    if fix_passes:
        err_body = ""
    elif error_on_fix:
        err_body = (
            '<error message="boom" type="java.lang.IllegalStateException">'
            "<![CDATA[java.lang.IllegalStateException: boom]]></error>"
        )
    else:
        err_body = '<failure message="expected 42" type="org.opentest4j.AssertionFailedError"/>'
    p2p_body = (
        ""
        if p2p_passes
        else '<failure message="beta failed" type="org.opentest4j.AssertionFailedError"/>'
    )
    alpha = "com.example.alpha.AlphaTest"
    beta = "com.example.beta.BetaTest"
    doc_a = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite version="3.0.2" name="{alpha}" tests="2">\n'
        f'  <testcase name="errorTest" classname="{alpha}">{err_body}</testcase>\n'
        f'  <testcase name="parameterizedTest(String)[1]" classname="{alpha}"/>\n'
        "</testsuite>"
    )
    doc_b = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite version="3.0.2" name="{beta}" tests="1">\n'
        f'  <testcase name="secondSuitePass" classname="{beta}">{p2p_body}</testcase>\n'
        "</testsuite>\n"
    )
    return doc_a + doc_b


def _junit_task(
    f2p: tuple[str, ...] = (_GO_F2P,),
    p2p: tuple[str, ...] = (_GO_P2P,),
    *,
    log_parser: str = "junit_xml",
) -> EvalTask:
    return replace(
        _task(f2p=f2p, p2p=p2p),
        test_cmd=("gotestsum", "--junitfile", "-"),
        log_parser=log_parser,
    )


# --- parser registry -------------------------------------------------------------------------


def test_the_parser_registry_resolves_known_parsers_and_refuses_unknown_names() -> None:
    assert known_parsers() == ("pytest_json", "junit_xml"), known_parsers()
    assert PARSERS == {"pytest_json": pytest_json, "junit_xml": junit_xml}, PARSERS
    assert parser_for("pytest_json") is pytest_json
    assert parser_for("junit_xml") is junit_xml
    assert parser_for("mocha_json") is None
    assert parser_for("") is None


# --- eval task selection ---------------------------------------------------------------------


def test_task_selection_admits_junit_xml_and_excludes_empty_and_unknown_parsers(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path / "cat") as cat:
        _add_record(cat, 1, log_parser="pytest_json")
        _add_record(cat, 2, log_parser="junit_xml")
        _add_record(cat, 3, log_parser="")
        _add_record(cat, 4, log_parser="mocha_json")

        sel = select_tasks(cat, _cfg())

    excluded = dict(sel.excluded)
    assert excluded == {
        "github:org/repo:3": "unsupported_log_parser",
        "github:org/repo:4": "unsupported_log_parser",
    }, excluded
    assert [t.task_id for t in sel.tasks] == ["github:org/repo:1", "github:org/repo:2"], sel.tasks
    assert sel.tasks[1].log_parser == "junit_xml", sel.tasks[1]


# --- eval grader -----------------------------------------------------------------------------


def test_grader_passes_a_go_gotestsum_junit_xml_task(tmp_path: Path) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task()
    runner = FakeTestRunner([(0, _gotestsum_log(fix_passes=True))])

    grade = Grader(runner).grade(task, base, "", workdir=tmp_path / "work")

    assert grade.outcome is Outcome.PASSED, grade
    assert grade.error_code is None, grade
    assert (grade.f2p_passed, grade.f2p_total) == (1, 1), grade
    assert (grade.p2p_passed, grade.p2p_total) == (1, 1), grade
    assert grade.passed_tests == (_GO_F2P, _GO_P2P), grade
    assert grade.failed_tests == (), grade
    assert grade.exit_code == 0, grade


def test_grader_fails_and_detects_regression_on_maven_surefire_junit_xml_tasks(
    tmp_path: Path,
) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task(f2p=(_MVN_F2P_ERR, _MVN_F2P_PARAM), p2p=(_MVN_P2P,))

    failed = Grader(
        FakeTestRunner([(1, _maven_surefire_log(fix_passes=False, error_on_fix=True))])
    ).grade(task, base, "", workdir=tmp_path / "work-fail")
    assert failed.outcome is Outcome.FAILED_TESTS, failed
    assert failed.error_code is None, failed
    assert (failed.f2p_passed, failed.f2p_total) == (1, 2), failed
    assert (failed.p2p_passed, failed.p2p_total) == (1, 1), failed
    assert failed.passed_tests == (_MVN_F2P_PARAM, _MVN_P2P), failed
    assert failed.failed_tests == (_MVN_F2P_ERR,), failed

    regressed = Grader(
        FakeTestRunner([(1, _maven_surefire_log(fix_passes=True, p2p_passes=False))])
    ).grade(task, base, "", workdir=tmp_path / "work-reg")
    assert regressed.outcome is Outcome.REGRESSION, regressed
    assert (regressed.f2p_passed, regressed.p2p_passed) == (2, 0), regressed
    assert regressed.failed_tests == (_MVN_P2P,), regressed


def test_grader_invalidates_junit_logs_it_cannot_test_even_with_pytest_json_noise(
    tmp_path: Path,
) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task()
    pytest_noise = _report([(_GO_F2P, "passed"), (_GO_P2P, "passed")], exitcode=0)
    blank_case_xml = (
        '<testsuite name="example.com/calc">'
        '<testcase classname="example.com/calc" name="TestSub"/>'
        '<testcase classname="example.com/calc" name="   "/>'
        "</testsuite>\n"
    )
    doctype_xml = (
        '<!DOCTYPE testsuite SYSTEM "file:///etc/passwd">\n'
        '<testsuite name="example.com/calc">'
        '<testcase classname="example.com/calc" name="TestSub"/>'
        "</testsuite>\n"
    )
    # A log with no report at all is a build failure; one whose report is there and
    # cannot be read is an unparseable report. Each is invalid, and nothing passed.
    for idx, (log_text, error_code) in enumerate(
        (
            (pytest_noise, "build_failure"),
            (f"{pytest_noise}\n{blank_case_xml}", "unparseable_report"),
            (f"{pytest_noise}\n{doctype_xml}", "unparseable_report"),
        )
    ):
        grade = Grader(FakeTestRunner([(0, log_text)])).grade(
            task, base, "", workdir=tmp_path / f"work-{idx}"
        )
        assert grade.outcome is Outcome.INVALID, (idx, grade)
        assert grade.error_code == error_code, (idx, grade)
        assert (grade.f2p_passed, grade.p2p_passed) == (0, 0), (idx, grade)
        assert grade.passed_tests == (), (idx, grade)
        assert grade.failed_tests == (_GO_F2P, _GO_P2P), (idx, grade)


def test_grader_invalidates_duplicate_junit_test_ids_as_duplicate_tests(tmp_path: Path) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task()
    runner = FakeTestRunner([(0, _gotestsum_log(fix_passes=True, duplicate=True))])

    grade = Grader(runner).grade(task, base, "", workdir=tmp_path / "work")

    assert grade.outcome is Outcome.INVALID, grade
    assert grade.error_code == "duplicate_tests", grade
    assert (grade.f2p_passed, grade.f2p_total) == (0, 1), grade
    assert (grade.p2p_passed, grade.p2p_total) == (0, 1), grade
    assert grade.passed_tests == (), grade
    assert grade.failed_tests == (_GO_F2P, _GO_P2P), grade


@pytest.mark.parametrize("bad_parser", ["mocha_json", ""])
def test_grader_invalidates_unknown_and_empty_log_parser_names(
    tmp_path: Path, bad_parser: str
) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task(log_parser=bad_parser)
    pytest_log = _report([(_GO_F2P, "passed"), (_GO_P2P, "passed")], exitcode=0)

    grade = Grader(FakeTestRunner([(0, pytest_log)])).grade(
        task, base, "", workdir=tmp_path / "work"
    )

    assert grade.outcome is Outcome.INVALID, grade
    assert grade.error_code == "unsupported_log_parser", grade
    assert (grade.f2p_passed, grade.f2p_total) == (0, 1), grade
    assert (grade.p2p_passed, grade.p2p_total) == (0, 1), grade
    assert grade.passed_tests == (), grade
    assert grade.failed_tests == (_GO_F2P, _GO_P2P), grade


def test_grader_checks_exit_status_disagreement_for_junit_xml_without_raw_report(
    tmp_path: Path,
) -> None:
    base = _base_tree(tmp_path)
    task = _junit_task()

    disagreed = Grader(FakeTestRunner([(1, _gotestsum_log(fix_passes=True))])).grade(
        task, base, "", workdir=tmp_path / "work-disagree"
    )
    assert disagreed.outcome is Outcome.INVALID, disagreed
    assert disagreed.error_code == "exit_status_disagrees", disagreed
    assert (disagreed.f2p_passed, disagreed.p2p_passed) == (1, 1), disagreed

    unrelated = Grader(
        FakeTestRunner([(1, _gotestsum_log(fix_passes=True, extra_failure=True))])
    ).grade(task, base, "", workdir=tmp_path / "work-unrelated")
    assert unrelated.outcome is Outcome.PASSED, unrelated
    assert unrelated.error_code is None, unrelated


# --- collect validation ----------------------------------------------------------------------


def test_validate_accepts_go_gotestsum_and_maven_surefire_junit_xml_logs() -> None:
    go_runner = FakeTestRunner(
        [
            (0, "smoke"),
            (1, _gotestsum_log(fix_passes=False)),
            (1, _gotestsum_log(fix_passes=False)),
            (0, _gotestsum_log(fix_passes=True)),
            (0, _gotestsum_log(fix_passes=True)),
        ]
    )
    go_res = validate(
        go_runner,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=("gotestsum", "--junitfile", "-"),
        timeout=TIMEOUT,
        flake_runs=2,
        log_parser="junit_xml",
    )
    assert isinstance(go_res, Validated), go_res
    assert go_res.fail_to_pass == (_GO_F2P,), go_res
    assert go_res.pass_to_pass == (_GO_P2P,), go_res
    assert go_res.f2p_from == {_GO_F2P: "failed"}, go_res
    assert (go_res.g1_oracle, go_res.g2_pre_fix_failure, go_res.g3_flakiness) == (
        True,
        True,
        True,
    ), go_res

    mvn_runner = FakeTestRunner(
        [
            (0, "smoke"),
            (1, _maven_surefire_log(fix_passes=False, error_on_fix=True)),
            (0, _maven_surefire_log(fix_passes=True)),
        ]
    )
    mvn_res = validate(
        mvn_runner,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=("mvn", "test"),
        timeout=TIMEOUT,
        flake_runs=1,
        log_parser="junit_xml",
    )
    assert isinstance(mvn_res, Validated), mvn_res
    assert mvn_res.fail_to_pass == (_MVN_F2P_ERR,), mvn_res
    assert mvn_res.pass_to_pass == (_MVN_F2P_PARAM, _MVN_P2P), mvn_res
    assert mvn_res.f2p_from == {_MVN_F2P_ERR: "failed"}, mvn_res


def test_validate_rejects_duplicate_junit_test_ids_in_step_b_and_step_c() -> None:
    dup_log = _gotestsum_log(fix_passes=True, duplicate=True)
    runner_b = FakeTestRunner([(0, "smoke"), (0, dup_log)])
    res_b = validate(
        runner_b,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=("gotestsum", "--junitfile", "-"),
        timeout=TIMEOUT,
        flake_runs=1,
        log_parser="junit_xml",
    )
    assert res_b == Rejected("duplicate_tests", "B", f"duplicate test ids: {_GO_F2P}"), res_b
    assert len(runner_b.calls) == 2, runner_b.calls

    runner_c = FakeTestRunner([(0, "smoke"), (1, _gotestsum_log(fix_passes=False)), (0, dup_log)])
    res_c = validate(
        runner_c,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=("gotestsum", "--junitfile", "-"),
        timeout=TIMEOUT,
        flake_runs=1,
        log_parser="junit_xml",
    )
    assert res_c == Rejected("duplicate_tests", "C", f"duplicate test ids: {_GO_F2P}"), res_c
    assert len(runner_c.calls) == 3, runner_c.calls


@pytest.mark.parametrize("bad_parser", ["mocha_json", ""])
def test_validate_rejects_unknown_or_empty_log_parser_before_any_runner_call(
    bad_parser: str,
) -> None:
    runner = FakeTestRunner(script(ALL_PASS, TWO_FAIL, ALL_PASS, runs=1))

    res = validate(
        runner,  # type: ignore[arg-type]
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=1,
        log_parser=bad_parser,
    )

    assert res == Rejected(
        "unsupported_log_parser", "A", f"unsupported log parser: {bad_parser!r}"
    ), res
    assert runner.calls == [], f"runner was called for unsupported parser {bad_parser!r}"


# --- collect pipeline ------------------------------------------------------------------------


def test_collect_pipeline_forwards_junit_xml_and_defaults_empty_log_parser_to_pytest_json(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    history = History(git_repo)
    history.land(1)
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        junit_effective = make_effective(
            environment=EnvironmentConfig(
                test_cmd=("gotestsum", "--junitfile", "-"),
                log_parser="junit_xml",
            )
        )
        junit_runner = FakeTestRunner(
            [
                (0, "smoke"),
                *[(1, _gotestsum_log(fix_passes=False))] * 3,
                *[(0, _gotestsum_log(fix_passes=True))] * 3,
            ]
        )
        junit_result = collect_source(
            junit_effective,
            history.source,
            catalog,
            junit_runner,  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=tmp_path / "work-junit",
            holder="run-junit",
        )
        assert junit_result.records == ("github:acme/payments-core:1",), junit_result
        rec1 = record_of(catalog, 1)
        assert rec1.environment.log_parser == "junit_xml", rec1
        assert rec1.fail_to_pass == (_GO_F2P,), rec1
        assert rec1.pass_to_pass == (_GO_P2P,), rec1

        history.land(2)
        empty_effective = make_effective(
            environment=EnvironmentConfig(
                test_cmd=("python", "-m", "pytest", "tests"),
                log_parser="",
            )
        )
        empty_runner = FakeTestRunner(good(1))
        empty_result = collect_source(
            empty_effective,
            history.source,
            catalog,
            empty_runner,  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=tmp_path / "work-empty",
            holder="run-empty",
        )
        assert empty_result.records == ("github:acme/payments-core:2",), empty_result
        rec2 = record_of(catalog, 2)
        assert rec2.environment.log_parser == "", rec2
        assert rec2.fail_to_pass, rec2
