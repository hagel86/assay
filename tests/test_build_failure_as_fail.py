"""A package that failed to build at base: its tests are excused from B and read from A.

Opt-in by a source's ``build_failure_as_fail``. Every report here is of the shape gotestsum
1.13.0 writes, as captured from a run on base + test patch: a package that does not compile
reports one failed case of an empty classname inside a testsuite named for the package, and
the same package after the fix reports its tests under that classname. The validation tests
hand the reports to ``validate`` through the fake runner; one test collects a pull through
the command and reads the record and the review queue.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import GitRepo, make_task_record
from test_catalog_record_rules import exact
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History
from test_validation import CMD, DIGEST, TIMEOUT, TREES, validated

from assay.catalog.records import AdmissionStatus, ExcusedTest
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect import registry
from assay.collect.validation import (
    Rejected,
    ReportFileMissing,
    Trees,
    Validated,
    _build_markers,
    validate,
)
from assay.config import ConfigError, load_config
from assay.parsers.junit_xml import parse
from assay.parsers.pytest_json import TestStatus
from assay.review.queue import item_severity

PACKAGE = "example.com/acme/widget/internal/burst"
NEIGHBOUR = "example.com/acme/widget/internal/rate"
NEW = f"{PACKAGE}::TestBurst"  # the test the test patch adds; it names what the fix defines
OLD = f"{PACKAGE}::TestLimit"  # a test the package has at base
ADD = f"{NEIGHBOUR}::TestAdd"
RATE = f"{NEIGHBOUR}::TestRate"
MARKER = f"{PACKAGE}::TestMain"  # the id the marker takes: its testsuite, then its name
TASK_ID = "github:acme/widget:1"

# The whole-run fallback a test command wrote for itself before a run with no test case was
# a build failure by itself: the Go sample's, and the TypeScript sample's. Neither names a
# package of the report, so neither is a package's marker.
GO_FALLBACK = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites>\n'
    '  <testsuite name="build" tests="1" failures="1" errors="0">\n'
    '    <testcase classname="" name="TestMain" time="0.000000">\n'
    '      <failure message="Failed" type="build">the test build failed\nno test report\n'
    "      was written</failure>\n"
    "    </testcase>\n"
    "  </testsuite>\n"
    "</testsuites>\n"
)
JEST_FALLBACK = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<testsuite name="assay-fallback" tests="1" failures="1" errors="0" skipped="0">'
    '<testcase classname="compile" name="the test command wrote no JUnit report">'
    '<failure message="the test run produced no test cases (compile or import failure)"'
    ' type="NoTestCases">no JUnit XML with a testcase was written</failure>'
    "</testcase></testsuite>"
)


def _suite(package: str, *cases: tuple[str, str]) -> str:
    """One package's tests as gotestsum reports them: each under the package's classname."""
    body = ""
    for name, status in cases:
        failure = (
            f'<failure message="Failed" type="">--- FAIL: {name} (0.00s)</failure>'
            if status == "failed"
            else ""
        )
        body += (
            f'    <testcase classname="{package}" name="{name}" time="0.000000">'
            f"{failure}</testcase>\n"
        )
    failed = sum(status == "failed" for _, status in cases)
    return (
        f'<testsuite tests="{len(cases)}" failures="{failed}" time="0.000000" name="{package}">\n'
        f"{body}</testsuite>\n"
    )


def _marker(package: str) -> str:
    """The case gotestsum writes for a package that failed to build."""
    return (
        f'<testsuite tests="0" failures="0" time="0.000000" name="{package}">\n'
        f'  <testcase classname="" name="TestMain" time="0.000000">\n'
        f'    <failure message="Failed" type="">FAIL\t{package} [build failed]&#xA;</failure>\n'
        f"  </testcase>\n"
        f"</testsuite>\n"
    )


_NEIGHBOUR_PASSING = (("TestAdd", "passed"), ("TestRate", "passed"))
AT_BASE = _suite(PACKAGE, ("TestLimit", "passed")) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)
AT_BASE_AND_AFTER = _suite(PACKAGE, ("TestBurst", "passed"), ("TestLimit", "passed")) + _suite(
    NEIGHBOUR, *_NEIGHBOUR_PASSING
)
WITH_TESTS = _marker(PACKAGE) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)


def check(
    a: str,
    b: str | Sequence[str],
    c: str | Sequence[str],
    *,
    on: bool = True,
) -> tuple[Validated | Rejected, _Scripted]:
    """Validate on the reports: A once, then B and C once per report each is given. B's exit
    code is 1, as ``go test`` leaves it when a package fails to build."""
    befores = [b] if isinstance(b, str) else list(b)
    afters = [c] if isinstance(c, str) else list(c)
    assert len(befores) == len(afters)
    calls = [(0, a), *[(1, report) for report in befores], *[(0, report) for report in afters]]
    runner = _Scripted(calls)
    outcome = validate(
        runner,  # type: ignore[arg-type]  # a stand-in for the runner protocol
        image_digest=DIGEST,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=len(befores),
        log_parser="junit_xml",
        build_failure_as_fail=on,
    )
    return outcome, runner


class _Scripted:
    """A runner answering each call with the next scripted ``(exit_code, log)``."""

    __test__ = False

    def __init__(self, calls: Sequence[tuple[int, str]]) -> None:
        self._calls = list(calls)
        self.answers: list[tuple[int, str]] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        answer = self._calls[len(self.answers)]
        self.answers.append(answer)
        return answer


class _ByTree(_Scripted):
    """A runner answering by the name of the tree it is asked to run."""

    def __init__(self, answers: Mapping[str, tuple[int, str]]) -> None:
        super().__init__([])
        self._by_tree = dict(answers)
        self.trees: list[str] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        self.trees.append(tree.name)
        return self._by_tree[tree.name]


# --- excused, and read from A --------------------------------------------------------------------


def test_a_new_test_of_a_package_that_failed_to_build_at_base_is_fail_to_pass_when_asked() -> None:
    result = validated(check(AT_BASE, WITH_TESTS, AT_BASE_AND_AFTER)[0])

    assert result.fail_to_pass == (NEW,)
    assert result.f2p_from == {NEW: "none"}
    assert result.excused_tests == {NEW: PACKAGE, OLD: PACKAGE}


def test_an_existing_test_of_that_package_passing_at_base_and_after_is_pass_to_pass() -> None:
    result = validated(check(AT_BASE, WITH_TESTS, AT_BASE_AND_AFTER)[0])

    assert result.pass_to_pass == (OLD, ADD, RATE)
    assert OLD not in result.fail_to_pass


def test_an_excused_test_that_failed_at_base_is_fail_to_pass_from_failed() -> None:
    at_base = _suite(PACKAGE, ("TestBurst", "failed"), ("TestLimit", "passed")) + _suite(
        NEIGHBOUR, *_NEIGHBOUR_PASSING
    )

    result = validated(check(at_base, WITH_TESTS, AT_BASE_AND_AFTER)[0])

    assert result.fail_to_pass == (NEW,)
    assert result.f2p_from == {NEW: "failed"}
    assert result.excused_tests == {NEW: PACKAGE, OLD: PACKAGE}


def test_an_excused_test_passing_at_base_and_failing_after_the_fix_is_a_regression() -> None:
    after = _suite(PACKAGE, ("TestBurst", "passed"), ("TestLimit", "failed")) + _suite(
        NEIGHBOUR, *_NEIGHBOUR_PASSING
    )

    outcome, _ = check(AT_BASE, WITH_TESTS, after)

    assert outcome == Rejected("regression", "compare", OLD)


def test_an_excused_test_absent_at_base_and_failing_after_the_fix_is_refused() -> None:
    after = _suite(PACKAGE, ("TestBurst", "failed"), ("TestLimit", "passed")) + _suite(
        NEIGHBOUR, *_NEIGHBOUR_PASSING
    )
    at_base = _suite(PACKAGE, ("TestLimit", "passed")) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)

    outcome, _ = check(at_base, WITH_TESTS, after)

    assert outcome == Rejected("abnormal_transition", "compare", f"{NEW} NONE->FAILED")


def test_the_base_run_s_log_is_read_only_when_an_excuse_is_asked_of_it() -> None:
    nothing = "the base run printed no report at all\n"
    same_before = _suite(NEIGHBOUR, ("TestAdd", "failed"))
    same_after = _suite(NEIGHBOUR, ("TestAdd", "passed"))

    untouched = validated(check(nothing, same_before, same_after)[0])
    outcome, runner = check(nothing, WITH_TESTS, AT_BASE_AND_AFTER)

    assert untouched.fail_to_pass == (ADD,)
    assert outcome == Rejected(
        "unparseable_log", "A", "no JUnit XML report was found in the log"
    ), outcome


# --- a report file: the base run's report is read from the file too -------------------------------

REPORT_FILE = "report.xml"
# What the test command prints while it writes the report to a file: no report of it.
PRINTED = (
    "=== RUN   TestLimit\n"
    "--- PASS: TestLimit (0.00s)\n"
    "ok  \texample.com/acme/widget/internal/rate\t0.010s\n"
)
FILE_TREES = Trees(Path("/trees/base"), Path("/trees/with_tests"), Path("/trees/with_fix"))


class _ReportFiles:
    """A runner by the contract of ``report_path``: asked for the file, it answers with the
    file's text, or raises :class:`ReportFileMissing` for a tree in ``without_a_file``;
    asked for the output alone, it answers with what the command printed. Every call notes
    the path it was asked for, ``None`` included."""

    __test__ = False

    def __init__(self, files: Mapping[str, tuple[int, str]], *, without_a_file: str = "") -> None:
        self._files = dict(files)
        self._without_a_file = without_a_file
        self.asked: dict[str, str | None] = {}

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        _ = (image_digest, test_cmd, timeout)
        self.asked[tree.name] = report_path
        if on_output is not None:
            on_output(PRINTED)
        code, text = self._files[tree.name]
        if report_path is None:
            return code, PRINTED
        if tree.name == self._without_a_file:
            raise ReportFileMissing(report_path, code, PRINTED)
        return code, text


def _files_runner(without_a_file: str = "") -> _ReportFiles:
    """The fixture's three runs, each writing its report to a file and printing none."""
    return _ReportFiles(
        {"base": (0, AT_BASE), "with_tests": (1, WITH_TESTS), "with_fix": (0, AT_BASE_AND_AFTER)},
        without_a_file=without_a_file,
    )


def _from_files(runner: _ReportFiles, *, on: bool = True) -> Validated | Rejected:
    return validate(
        runner,  # type: ignore[arg-type]  # a stand-in for the runner protocol
        image_digest=DIGEST,
        trees=FILE_TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=1,
        log_parser="junit_xml",
        report_path=REPORT_FILE,
        build_failure_as_fail=on,
    )


def test_the_base_run_s_report_is_read_from_the_file_like_the_other_runs() -> None:
    runner = _files_runner()

    result = validated(_from_files(runner))

    assert result.fail_to_pass == (NEW,)
    assert result.excused_tests == {NEW: PACKAGE, OLD: PACKAGE}
    assert runner.asked == {
        "base": REPORT_FILE,
        "with_tests": REPORT_FILE,
        "with_fix": REPORT_FILE,
    }


def test_the_base_run_is_asked_for_no_file_while_nothing_can_be_excused() -> None:
    # Unasked, the base run stays a smoke run: its file is not asked for, and a command
    # that writes none is no refusal.
    runner = _files_runner(without_a_file="base")

    outcome = _from_files(runner, on=False)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}, {MARKER}")
    assert runner.asked == {"base": None, "with_tests": REPORT_FILE, "with_fix": REPORT_FILE}


def test_a_base_run_that_wrote_no_report_file_is_a_build_failure_once_its_report_is_read() -> None:
    runner = _files_runner(without_a_file="base")

    outcome = _from_files(runner)

    assert outcome == Rejected(
        "build_failure", "A", f"the test command wrote no report file at {REPORT_FILE}"
    ), outcome
    assert list(runner.asked) == ["base"]


# --- still rejected ------------------------------------------------------------------------------


def test_with_the_setting_off_the_same_reports_are_rejected_as_unstable_test_ids() -> None:
    outcome, runner = check(AT_BASE, WITH_TESTS, AT_BASE_AND_AFTER, on=False)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}, {MARKER}")
    assert len(runner.answers) == 3


def test_an_id_missing_from_every_b_run_without_a_build_marker_is_still_rejected() -> None:
    outcome, _ = check(AT_BASE, _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING), AT_BASE_AND_AFTER)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}")


def test_a_build_marker_of_another_package_excuses_nothing() -> None:
    before = _marker(NEIGHBOUR)

    outcome, _ = check(AT_BASE, before, AT_BASE_AND_AFTER)

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}")


@pytest.mark.parametrize(
    ("fallback", "left_in_the_comparison"),
    [
        # of an empty classname in a named suite: a marker, of a package no test of C is in
        (GO_FALLBACK, ()),
        # of a classname of its own: a test like any other, which C never reports
        (JEST_FALLBACK, ("compile::the test command wrote no JUnit report",)),
    ],
    ids=["go", "jest"],
)
def test_the_whole_run_fallback_case_excuses_no_id(
    fallback: str, left_in_the_comparison: tuple[str, ...]
) -> None:
    outcome, _ = check(AT_BASE, fallback, AT_BASE_AND_AFTER)

    assert outcome == Rejected(
        "unstable_test_ids",
        "compare",
        ", ".join(sorted([NEW, OLD, ADD, RATE, *left_in_the_comparison])),
    )


def test_two_packages_that_failed_to_build_in_one_run_excuse_their_own_tests() -> None:
    store = "example.com/acme/widget/internal/store"
    put = f"{store}::TestPut"
    at_base = AT_BASE + _suite(store, ("TestOpen", "passed"))
    before = _marker(PACKAGE) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING) + _marker(store)
    after = AT_BASE_AND_AFTER + _suite(store, ("TestPut", "passed"), ("TestOpen", "passed"))

    result = validated(check(at_base, before, after)[0])

    assert result.fail_to_pass == (NEW, put)
    assert result.excused_tests == {
        NEW: PACKAGE,
        OLD: PACKAGE,
        put: store,
        f"{store}::TestOpen": store,
    }


def test_a_marker_in_some_b_runs_only_is_still_rejected() -> None:
    without = _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)

    outcome, _ = check(AT_BASE, [WITH_TESTS, without], [AT_BASE_AND_AFTER, AT_BASE_AND_AFTER])

    assert outcome == Rejected("unstable_test_ids", "compare", f"{NEW}, {OLD}")


def test_ids_that_differ_between_runs_of_one_state_are_still_rejected() -> None:
    thinner = _suite(PACKAGE, ("TestBurst", "passed")) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)

    outcome, _ = check(AT_BASE, [WITH_TESTS, WITH_TESTS], [AT_BASE_AND_AFTER, thinner])

    assert outcome == Rejected("unstable_test_ids", "compare", OLD)


def test_an_id_present_in_b_but_missing_in_c_is_still_rejected() -> None:
    before = _marker(PACKAGE) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)
    after = AT_BASE_AND_AFTER.replace(
        _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING), _suite(NEIGHBOUR, ("TestAdd", "passed"))
    )

    outcome, _ = check(AT_BASE, before, after)

    assert outcome == Rejected("unstable_test_ids", "compare", RATE)


def test_a_flaky_id_across_b_runs_is_still_rejected() -> None:
    flaky = _marker(PACKAGE) + _suite(NEIGHBOUR, ("TestAdd", "failed"), ("TestRate", "passed"))

    outcome, _ = check(AT_BASE, [WITH_TESTS, flaky], [AT_BASE_AND_AFTER, AT_BASE_AND_AFTER])

    assert outcome == Rejected("flaky", "compare", ADD)


# --- the parser keeps each case's testsuite name -------------------------------------------------


def test_the_parser_keeps_the_testsuite_name_of_each_case() -> None:
    parsed = parse(AT_BASE_AND_AFTER + _marker(PACKAGE))

    assert parsed.named_by_suite == (MARKER,)
    assert parsed.suites == {
        NEW: PACKAGE,
        OLD: PACKAGE,
        ADD: NEIGHBOUR,
        RATE: NEIGHBOUR,
        MARKER: PACKAGE,
    }
    assert parsed.statuses == {
        NEW: TestStatus.PASSED,
        OLD: TestStatus.PASSED,
        ADD: TestStatus.PASSED,
        RATE: TestStatus.PASSED,
        MARKER: TestStatus.FAILED,
    }


def test_a_failing_test_that_the_report_gave_a_classname_is_no_marker_and_excuses_nothing() -> None:
    # A package's own failed test carries the package as its classname, and gotestsum names
    # the testsuite by the package too: the two are told apart by the classname alone.
    nothing = "the base run printed no report at all\n"
    before = _suite(PACKAGE, ("TestBurst", "failed"), ("TestLimit", "passed")) + _suite(
        NEIGHBOUR, *_NEIGHBOUR_PASSING
    )

    result = validated(check(nothing, before, AT_BASE_AND_AFTER)[0])

    assert result.fail_to_pass == (NEW,)
    assert result.f2p_from == {NEW: "failed"}
    assert result.excused_tests == {}


def test_a_case_is_kept_under_its_innermost_suite_and_one_in_an_unnamed_suite_by_none() -> None:
    log = (
        '<testsuites name="example.com/acme/widget">\n'
        f"  {_suite(PACKAGE, ('TestBurst', 'passed')).rstrip()}\n"
        "</testsuites>\n"
        '<testsuite tests="1" failures="0" name="">\n'
        '  <testcase classname="example.com/acme/widget/internal/rate" name="TestAdd"/>\n'
        "</testsuite>\n"
    )

    parsed = parse(log)

    assert parsed.suites == {NEW: PACKAGE}
    assert parsed.named_by_suite == ()
    assert parsed.statuses == {NEW: TestStatus.PASSED, ADD: TestStatus.PASSED}


def test_a_failed_case_of_no_classname_in_a_suite_that_has_no_name_is_no_marker() -> None:
    # A marker names the package that failed to build, and a suite with no name names none.
    log = (
        '<testsuite tests="1" failures="1">\n'
        '  <testcase classname="" name="TestMain">\n'
        '    <failure message="Failed" type="">the package could not be built</failure>\n'
        "  </testcase>\n"
        "</testsuite>\n"
    )

    parsed = parse(log)

    assert parsed.named_by_suite == ("TestMain",)
    assert _build_markers(parsed) == {}


def test_the_package_of_an_id_is_what_stands_before_its_last_separator() -> None:
    # A C++ suite is named by its namespace and its class, ``acme::burst``, and a report that
    # names each case by its suite puts the separator between them: such an id holds two.
    package = "acme::burst"
    new = f"{package}::TestBurst"
    old = f"{package}::TestLimit"

    def named(*cases: tuple[str, str]) -> str:
        """The suite's cases, each of no classname and so named by the suite alone."""
        body = ""
        for name, status in cases:
            failure = '<failure message="Failed" type=""/>' if status == "failed" else ""
            body += f'  <testcase classname="" name="{name}">{failure}</testcase>\n'
        failed = sum(status == "failed" for _, status in cases)
        return (
            f'<testsuite name="{package}" tests="{len(cases)}" failures="{failed}">\n'
            f"{body}</testsuite>\n"
        )

    neighbours = _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)
    at_base = named(("TestLimit", "passed")) + neighbours
    with_tests = _marker(package) + neighbours
    after = named(("TestBurst", "passed"), ("TestLimit", "passed")) + neighbours

    result = validated(check(at_base, with_tests, after)[0])

    assert result.fail_to_pass == (new,)
    assert result.excused_tests == {new: package, old: package}


# --- the setting ---------------------------------------------------------------------------------


def test_the_setting_is_off_unless_a_source_turns_it_on(tmp_path: Path) -> None:
    off = write_config(tmp_path, [source_entry("a", "acme/widget")])
    (tmp_path / "on").mkdir()
    on = write_config(
        tmp_path / "on", [source_entry("a", "acme/widget", build_failure_as_fail=True)]
    )
    (tmp_path / "wrong").mkdir()
    wrong = write_config(
        tmp_path / "wrong", [source_entry("a", "acme/widget", build_failure_as_fail="yes")]
    )

    assert load_config(off).sources[0].build_failure_as_fail is False
    assert load_config(on).sources[0].build_failure_as_fail is True
    with pytest.raises(ConfigError) as refused:
        load_config(wrong)
    assert refused.value.problems == ("sources[0].build_failure_as_fail: expected a boolean",)


# --- the record and the review queue -------------------------------------------------------------


def test_the_record_keeps_its_excused_tests_sorted_and_among_its_own_tests() -> None:
    kept = "tests/test_refund.py::test_retry_twice"
    other = "tests/test_refund.py::test_success"
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.excused_tests must be sorted by test id, without repeats, got "
            "(ExcusedTest(test_id='tests/test_refund.py::test_success', package='pkg'), "
            "ExcusedTest(test_id='tests/test_refund.py::test_retry_twice', package='pkg'))"
        ),
    ):
        replace(
            make_task_record(),
            excused_tests=(ExcusedTest(other, "pkg"), ExcusedTest(kept, "pkg")),
        )
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.excused_tests must name a test of the fail-to-pass or pass-to-pass list, "
            "got ExcusedTest(test_id='tests/test_refund.py::test_void', package='pkg')"
        ),
    ):
        replace(
            make_task_record(),
            excused_tests=(ExcusedTest("tests/test_refund.py::test_void", "pkg"),),
        )


def test_an_excused_test_whose_package_is_blank_is_refused_naming_the_field_and_the_value() -> None:
    for blank in ("", " ", "\t\n"):
        with pytest.raises(
            ValueError,
            match=exact(f"ExcusedTest.package must name a package, got {blank!r}"),
        ):
            ExcusedTest(NEW, blank)


def test_an_excused_candidate_waits_for_review_with_its_excused_tests_on_the_record_and_in_show(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/widget",
                build_failure_as_fail=True,
                environment={"test_cmd": ["gotestsum"], "log_parser": "junit_xml"},
            )
        ],
    )
    history = History(git_repo)
    history.land(1)
    fake_providers(monkeypatch, {"a": history.source})
    runner = _ByTree(
        {"base": (0, AT_BASE), "with_tests": (1, WITH_TESTS), "with_fix": (0, AT_BASE_AND_AFTER)}
    )
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0, capsys.readouterr().err
    assert runner.trees == ["base", *["with_tests"] * 3, *["with_fix"] * 3]  # flake_runs: 3
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(TASK_ID)
        assert record is not None
        stored = json.loads(catalog.get_blob(str(record.validation_ref)))
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW
    assert record.excused_tests == (ExcusedTest(NEW, PACKAGE), ExcusedTest(OLD, PACKAGE))
    assert stored["excused_tests"] == {NEW: PACKAGE, OLD: PACKAGE}
    assert item_severity(record) == 1

    shown = main(["review", "show", TASK_ID, "--config", str(config)])
    as_json = main(["review", "show", TASK_ID, "--config", str(config), "--json"])

    out = capsys.readouterr().out.splitlines()
    assert (shown, as_json) == (0, 0)
    assert f"excused at base: {NEW} ({PACKAGE}), {OLD} ({PACKAGE})" in out
    assert json.loads(out[-1])["excused_tests"] == [
        {"test_id": NEW, "package": PACKAGE},
        {"test_id": OLD, "package": PACKAGE},
    ]

    approve = ["review", "approve", TASK_ID, "--config", str(config), "--reviewer", "kim"]

    assert main(approve) == 2
    assert "at severity 1: pick a bucket" in capsys.readouterr().err
    assert main([*approve, "--bucket", "under_15_min"]) == 2
    assert "at severity 1: write a requirements brief" in capsys.readouterr().err


def test_the_journal_counts_an_excused_candidate_among_the_review_and_not_the_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _collected_for_review(tmp_path, monkeypatch, git_repo, capsys)

    assert main(["collect", "status", "--config", str(config), "--json"]) == 0
    captured = capsys.readouterr()

    counts = json.loads(captured.out.splitlines()[-1])["sources"]["a"]
    assert (counts["admitted"], counts["review"]) == (0, 1), (counts, captured.err)


def _collected_for_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    after: str = AT_BASE_AND_AFTER,
) -> Path:
    """Collect the fixture's pull with the setting on, through the command: it waits."""
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/widget",
                build_failure_as_fail=True,
                environment={"test_cmd": ["gotestsum"], "log_parser": "junit_xml"},
            )
        ],
    )
    history = History(git_repo)
    history.land(1)
    fake_providers(monkeypatch, {"a": history.source})
    runner = _ByTree({"base": (0, AT_BASE), "with_tests": (1, WITH_TESTS), "with_fix": (0, after)})
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    assert main(["collect", "--config", str(config)]) == 0, capsys.readouterr().err
    return config


def test_a_reviewer_who_prunes_an_excused_test_leaves_no_excuse_for_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A reviewer who finds that the statement does not name what an excused test uses
    # removes that test with a reason, as any other fail-to-pass test. The test patch
    # adds two tests here, so one is left.
    again = f"{PACKAGE}::TestBurstAgain"
    after = _suite(
        PACKAGE, ("TestBurst", "passed"), ("TestBurstAgain", "passed"), ("TestLimit", "passed")
    ) + _suite(NEIGHBOUR, *_NEIGHBOUR_PASSING)
    config = _collected_for_review(tmp_path, monkeypatch, git_repo, capsys, after)

    approved = main(
        [
            "review",
            "approve",
            TASK_ID,
            "--config",
            str(config),
            "--reviewer",
            "kim",
            "--bucket",
            "under_15_min",
            "--brief",
            "Expected behaviour: a burst is limited to the rate of the package beside it.",
            "--prune-f2p",
            NEW,
            "--reason",
            "the test uses Burst.Limit, which the statement never names",
        ]
    )

    assert approved == 0, capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(TASK_ID)
        assert record is not None
    assert record.admission_status is AdmissionStatus.ADMITTED
    assert record.fail_to_pass == (again,)
    assert record.review_pruned_tests == (NEW,)
    assert record.pass_to_pass == (OLD, ADD, RATE)
    assert record.excused_tests == (ExcusedTest(again, PACKAGE), ExcusedTest(OLD, PACKAGE))


def test_a_candidate_with_nothing_excused_is_admitted_as_before_and_shows_no_excuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/widget",
                build_failure_as_fail=True,
                environment={"test_cmd": ["gotestsum"], "log_parser": "junit_xml"},
            )
        ],
    )
    history = History(git_repo)
    history.land(1)
    fake_providers(monkeypatch, {"a": history.source})
    before = _suite(PACKAGE, ("TestBurst", "failed"), ("TestLimit", "passed")) + _suite(
        NEIGHBOUR, *_NEIGHBOUR_PASSING
    )
    runner = _ByTree(
        {"base": (0, AT_BASE), "with_tests": (1, before), "with_fix": (0, AT_BASE_AND_AFTER)}
    )
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(TASK_ID)
        assert record is not None
    assert record.admission_status is AdmissionStatus.ADMITTED
    assert record.excused_tests == ()
    assert item_severity(record) == 0
    main(["review", "show", TASK_ID, "--config", str(config)])
    assert "excused at base: -" in capsys.readouterr().out
