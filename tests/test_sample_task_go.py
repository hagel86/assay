"""The Go sample task's data, graded without Docker (its Docker run has its own file).

The sample lives in ``tests/sample_tasks/go/``: a small Go module whose ``Median``
returns the upper of the two middle values instead of the mean of the middle pair,
the task's tests, the good and bad arms, and the ``task.json`` that grades a run of
them through the ``junit_xml`` log parser. These tests hold the Dockerfile to the
lint's rules, the stored patches to what the arms really change, the ids to the tests
that exist, a package that fails to build to a ``failed_tests`` grade rather than an
``invalid`` one, and a run that reports no test case at all to ``invalid``.

The three XML logs pinned below are in the shape ``gotestsum`` v1.13.0 writes
(``internal/junitxml/report.go``): a ``<testsuite>`` per package whose cases carry
the package path as ``classname`` and the test name as ``name``, and, when a package
fails to build, one failed case named ``TestMain`` with an empty ``classname``. The
Docker test in ``test_sample_task_go_docker.py`` shows the real toolchain writing
exactly that shape.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from assay._validation import require_task_id
from assay.collect.environment import lint_dockerfile
from assay.eval.grader import Grade, Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.tasks import EvalTask
from assay.parsers.junit_xml import parse
from assay.parsers.pytest_json import TestStatus
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

SAMPLE = Path(__file__).parent / "sample_tasks" / "go"
MODULE = "example.com/assay/gosample"

# A passing run: all seven tests of the task, as gotestsum lists them (the package
# path as classname, the test name as name), under one suite named for the package.
PASS_LOG = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="7" failures="0" errors="0" time="1.2">
\t<testsuite tests="7" failures="0" time="1.2"
\t\t\tname="example.com/assay/gosample" timestamp="2026-12-08T09:00:00Z">
\t\t<properties>
\t\t\t<property name="go.version" value="go1.24.4"></property>
\t\t</properties>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMeanAveragesEveryValue" time="0.000021"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMeanErrorsOnAnEmptySlice" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianAveragesTheMiddlePairOnEvenSizedSlice" time="0.000004"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianErrorsOnAnEmptySlice" time="0.000002"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianKeepsTheMiddlePairWhenItIsEqual" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianOfOddSizedSliceIsTheMiddleValue" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianOfTwoValuesIsTheirMean" time="0.000002"></testcase>
\t</testsuite>
</testsuites>
"""

# The bad arm: it compiles, so both fail-to-pass tests run and fail, and every
# pass-to-pass test passes. gotestsum writes each failure with its output inside.
BAD_ARM_LOG = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="7" failures="2" errors="0" time="1.2">
\t<testsuite tests="7" failures="2" time="1.2"
\t\t\tname="example.com/assay/gosample" timestamp="2026-12-08T09:00:00Z">
\t\t<properties>
\t\t\t<property name="go.version" value="go1.24.4"></property>
\t\t</properties>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMeanAveragesEveryValue" time="0.000021"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMeanErrorsOnAnEmptySlice" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianAveragesTheMiddlePairOnEvenSizedSlice" time="0.000104">
\t\t\t<failure message="Failed" type="">    median_test.go:21: Median of [1 2 3 4]
\t\t\t(-want +got): want 2.5, got 3</failure>
\t\t</testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianErrorsOnAnEmptySlice" time="0.000002"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianKeepsTheMiddlePairWhenItIsEqual" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianOfOddSizedSliceIsTheMiddleValue" time="0.000003"></testcase>
\t\t<testcase classname="example.com/assay/gosample"
\t\t\t\tname="TestMedianOfTwoValuesIsTheirMean" time="0.000092">
\t\t\t<failure message="Failed" type="">    median_test.go:30: Median of [10 20]
\t\t\t(-want +got): want 15, got 20</failure>
\t\t</testcase>
\t</testsuite>
</testsuites>
"""

# A package that fails to build: go test runs no test, so gotestsum writes one
# failed case for the package, named TestMain with an empty classname, carrying
# the compiler's output.
BUILD_FAILURE_LOG = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="1" failures="1" errors="0" time="0.9">
\t<testsuite tests="1" failures="1" time="0.9"
\t\t\tname="example.com/assay/gosample" timestamp="2026-12-08T09:00:00Z">
\t\t<properties>
\t\t\t<property name="go.version" value="go1.24.4"></property>
\t\t</properties>
\t\t<testcase classname="" name="TestMain" time="0.000000">
\t\t\t<failure message="Failed" type=""># example.com/assay/gosample
./median.go:19:25: syntax error: unexpected newline, expecting comma or )</failure>
\t\t</testcase>
\t</testsuite>
</testsuites>
"""

# What a test command may still write for itself when its runner leaves no report at
# all (the sample's own no longer does): one failed case, the same shape gotestsum
# writes for a failed TestMain.
FALLBACK_LOG = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="build" tests="1" failures="1" errors="0">
    <testcase classname="" name="TestMain" time="0.000000">
      <failure message="Failed" type="build">the test build failed; no test report
      was written</failure>
    </testcase>
  </testsuite>
</testsuites>
"""


def _task_json() -> dict[str, Any]:
    path = SAMPLE / "task.json"
    assert path.is_file(), f"the sample task.json is missing at {path}"
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def _dockerfile_text() -> str:
    path = SAMPLE / "Dockerfile"
    assert path.is_file(), f"the sample Dockerfile is missing at {path}"
    return path.read_text(encoding="utf-8")


def _overlay_tree(tmp_path: Path, name: str) -> Path:
    """A copy of the sample project with one arm's (or the tests') overlay in it."""
    project = SAMPLE / "project"
    assert project.is_dir(), f"the sample project is missing at {project}"
    overlay = SAMPLE / name
    assert overlay.is_dir(), f"the sample overlay is missing at {overlay}"
    tree = tmp_path / name.replace("/", "-")
    shutil.copytree(project, tree)
    shutil.copytree(overlay, tree, dirs_exist_ok=True)
    return tree


def _eval_task(doc: dict[str, Any]) -> EvalTask:
    """The task.json as the grader and the eval run see it, image left unpinned."""
    environment = doc["environment"]
    return EvalTask(
        task_id=doc["task_id"],
        content_hash="sha256:" + "0" * 64,
        source_id="sample-go",
        base_commit="0" * 40,
        image="sha256:" + "1" * 64,
        test_cmd=tuple(environment["test_cmd"]),
        log_parser=environment["log_parser"],
        problem_statement=doc["problem_statement"],
        test_patch="",
        fail_to_pass=tuple(doc["fail_to_pass"]),
        pass_to_pass=tuple(doc["pass_to_pass"]),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )


def _grade(tmp_path: Path, exit_code: int, log: str) -> Grade:
    task = _eval_task(_task_json())
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    (base / "go.mod").write_text("module example.com/assay/gosample\n", encoding="utf-8")
    grader = Grader(runner=FakeTestRunner([(exit_code, log)]))
    return grader.grade(task, base, "", workdir=tmp_path / "grade")


def test_the_sample_dockerfile_lints_clean() -> None:
    findings = lint_dockerfile(_dockerfile_text())
    errors = [f for f in findings if f.severity != "warning"]
    assert errors == [], [f"{f.line}: {f.rule}: {f.message}" for f in errors]


def test_the_sample_dockerfile_pins_gotestsum_by_version_and_checksum() -> None:
    text = _dockerfile_text()
    assert "gotestsum_1.13.0_linux_${TARGETARCH}.tar.gz" in text
    assert "11ccddeaf708ef228889f9fe2f68291a75b27013ddfc3b18156e094f5f40e8ee" in text, (
        "the amd64 tarball's sha256 is not pinned in the Dockerfile"
    )
    assert "7644a4c5cd1bb978d56245aeab25a586ac5ac62adebed20a399548867c13499d" in text, (
        "the arm64 tarball's sha256 is not pinned in the Dockerfile"
    )


def test_the_arm_patches_are_exactly_what_the_arms_change(tmp_path: Path) -> None:
    for arm in ("good", "bad"):
        with_arm = _overlay_tree(tmp_path, f"arms/{arm}")
        extracted = extract_patch(SAMPLE / "project", with_arm)
        assert isinstance(extracted, Extracted)
        assert extracted.patch.strip(), f"the {arm} arm changes nothing"
        assert extracted.files, f"the {arm} arm changes no file"
        assert all(
            file.endswith(".go") and not file.endswith("_test.go") for file in extracted.files
        ), f"the {arm} arm touches a test file: {extracted.files}"
        stored = SAMPLE / f"{arm}.patch"
        assert stored.is_file(), f"the {arm} patch is missing at {stored}"
        assert extracted.patch == stored.read_text(encoding="utf-8"), (
            f"{arm}.patch does not match what extract_patch computes for arms/{arm}"
        )


def test_the_tests_overlay_only_adds_the_task_s_test_files(tmp_path: Path) -> None:
    with_tests = _overlay_tree(tmp_path, "tests")
    extracted = extract_patch(SAMPLE / "project", with_tests)
    assert isinstance(extracted, Extracted)
    assert extracted.patch.strip(), "the task's tests add nothing"
    assert extracted.files, "the task's tests add no file"
    assert all(file.endswith("_test.go") for file in extracted.files), extracted.files


def test_the_task_json_grades_through_junit_xml() -> None:
    doc = _task_json()
    environment = doc["environment"]
    # The id the catalog holds the task under: {provider}:{owner}/{repo}:{pull_number}.
    require_task_id(doc["task_id"], "the sample task.json's task_id")
    assert environment["log_parser"] == "junit_xml", environment["log_parser"]
    test_cmd = environment["test_cmd"]
    assert isinstance(test_cmd, list), test_cmd
    assert test_cmd and all(isinstance(part, str) for part in test_cmd), test_cmd
    for key in ("fail_to_pass", "pass_to_pass"):
        ids = doc[key]
        assert ids, f"task.json lists no {key} ids"
        assert all(id.startswith(f"{MODULE}::") for id in ids), ids
    assert doc["arms"] == {"good": "arms/good", "bad": "arms/bad"}, doc["arms"]

    test_file = SAMPLE / "tests" / "median_test.go"
    assert test_file.is_file(), f"the task's test file is missing at {test_file}"
    text = test_file.read_text(encoding="utf-8")
    defined = set(re.findall(r"^func (Test[A-Za-z0-9_]+)\(t \*testing\.T\) \{", text, re.M))
    listed = {id.split("::", 1)[1] for id in (*doc["fail_to_pass"], *doc["pass_to_pass"])}
    assert listed == defined, f"ids name tests that do not exist or miss some: {listed ^ defined}"


def test_a_passing_log_grades_passed_on_the_ids(tmp_path: Path) -> None:
    doc = _task_json()
    grade = _grade(tmp_path, 0, PASS_LOG)
    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.error_code)
    assert grade.error_code is None
    assert grade.f2p_passed == len(doc["fail_to_pass"]), grade.passed_tests
    assert grade.p2p_passed == len(doc["pass_to_pass"]), grade.passed_tests


def test_a_bad_arm_log_grades_failed_tests_with_exactly_the_fail_to_pass_ids(
    tmp_path: Path,
) -> None:
    doc = _task_json()
    grade = _grade(tmp_path, 1, BAD_ARM_LOG)
    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.error_code is None
    assert sorted(grade.failed_tests) == sorted(doc["fail_to_pass"]), grade.failed_tests
    assert sorted(grade.passed_tests) == sorted(doc["pass_to_pass"]), grade.passed_tests


def test_a_build_failure_log_grades_failed_tests_not_invalid(tmp_path: Path) -> None:
    # The empty-classname build-failure case gotestsum writes, and the fallback case
    # a test command may still write for itself when the runner leaves no report at
    # all, both hold one failed case the ids are not in: the grade must be
    # failed_tests, never invalid.
    grade = _grade(tmp_path, 1, BUILD_FAILURE_LOG)
    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.error_code is None
    grade_fallback = _grade(tmp_path, 1, FALLBACK_LOG)
    assert grade_fallback.outcome is Outcome.FAILED_TESTS, (
        grade_fallback.outcome,
        grade_fallback.error_code,
    )
    assert grade_fallback.error_code is None


def test_a_log_with_no_test_case_is_invalid_as_a_build_failure(tmp_path: Path) -> None:
    # gotestsum wrote no report at all, and the test command adds none: nothing was
    # tested. The grade says so, with the reason kept ahead of the runner's output.
    log = "FAIL\texample.com/assay/gosample [build failed]\n"
    grade = _grade(tmp_path, 1, log)
    assert grade.outcome is Outcome.INVALID, (grade.outcome, grade.error_code)
    assert grade.error_code == "build_failure", grade.error_code
    assert grade.log.startswith(
        "assay: build failure (exit code 1): no JUnit XML report was found in the log\n"
    ), grade.log[:300]
    assert grade.log.endswith(log), grade.log


def test_the_test_command_keeps_the_xml_and_the_exit_code_and_writes_no_report() -> None:
    doc = _task_json()
    test_cmd = doc["environment"]["test_cmd"]
    assert test_cmd[:2] == ["/bin/sh", "-c"], test_cmd
    (script,) = test_cmd[2:]
    assert "rm -f /tmp/junit.xml" in script, "stale reports are not cleared first"
    assert "--junitfile /tmp/junit.xml" in script, "gotestsum is not told where to report"
    for setting in (
        "HOME=/tmp",
        "GOPATH=/tmp/gopath",
        "GOCACHE=/tmp/go-build",
        "GOMODCACHE=/opt/gomodcache",
        "GOTOOLCHAIN=local",
        "GOMAXPROCS=2",
    ):
        assert setting in script, f"the test command does not set {setting}"
    assert "-count=1 -p 2 ./..." in script, "the run is not uncached and bounded"
    assert "r=$?" in script, "gotestsum's exit code is not kept"
    assert "cat /tmp/junit.xml" in script, "the report never reaches standard output"
    assert "exit $r" in script, "the exit code is not what the command ends with"
    assert "<testcase" not in script, "the test command writes a report of its own"
    assert "printf" not in script, "the test command writes text of its own"


def test_the_pass_log_junit_ids_are_the_task_s_ids() -> None:
    task = _eval_task(_task_json())
    parsed = parse(PASS_LOG)
    assert set(parsed.statuses) == {*task.fail_to_pass, *task.pass_to_pass}
    assert all(status is TestStatus.PASSED for status in parsed.statuses.values())
