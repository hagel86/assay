"""The TypeScript sample task's own checks, without Docker (default suite).

The sample lives in ``tests/sample_tasks/typescript/``: a tiny slug helper with one
wrong trim, its Jest tests, a good and a bad arm with the patches they make, and a
Dockerfile that bakes the dependencies. What can be read off the tree is checked
here; the real grading is ``tests/test_sample_task_typescript_docker.py``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path

from assay.collect.environment import lint_dockerfile
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.tasks import EvalTask
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

SAMPLE = Path(__file__).resolve().parent / "sample_tasks" / "typescript"
TASK_JSON = SAMPLE / "task.json"
# What the sample's command answers for a tree that does not compile, measured in the
# sample's image (jest-junit writes its XML with no testcase in it, and Jest then
# prints the suite's failure). Its colour codes are left out here.
JEST_COMPILE_FAILURE_LOG = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="jest tests" tests="0" failures="0" errors="0" time="0.466">
</testsuites>
FAIL src/slug.test.ts
  ● Test suite failed to run

    src/slug.ts:6:23 - error TS1005: ')' expected.

    6     .replace(/^-+/, ""; // one paren short: the tree does not compile
                            ~

Test Suites: 1 failed, 1 total
Tests:       0 total
Snapshots:   0 total
Time:        0.467 s
Ran all test suites.

"""
# What the JUnit parser says of that report, and so the reason the grade keeps.
BUILD_FAILURE_REASON = "the JUnit XML report holds no test cases"


def _task_json() -> dict[str, object]:
    assert TASK_JSON.is_file(), f"the TypeScript sample has no task.json at {TASK_JSON}"
    task: dict[str, object] = json.loads(TASK_JSON.read_text(encoding="utf-8"))
    return task


def _ids(task: Mapping[str, object], key: str) -> tuple[str, ...]:
    ids = task.get(key)
    assert isinstance(ids, list) and ids, f"{key} must be a non-empty list"
    assert all(isinstance(test_id, str) and test_id for test_id in ids), (
        f"{key} must hold non-empty strings"
    )
    return tuple(ids)


def _cmd(task: dict[str, object]) -> tuple[str, ...]:
    cmd = task["test_cmd"]
    assert isinstance(cmd, list), "test_cmd must be a list of strings"
    assert all(isinstance(part, str) for part in cmd), "test_cmd must be a list of strings"
    assert cmd[:2] == ["/bin/sh", "-c"], "test_cmd must run its command through /bin/sh -c"
    return tuple(cmd)


def _test_command(task: dict[str, object]) -> str:
    command: str = _cmd(task)[2]
    return command


def _eval_task(task: dict[str, object]) -> EvalTask:
    """The task.json as the grader sees it: its command, its parser and its ids."""
    return EvalTask(
        task_id=str(task["task_id"]),
        content_hash="sha256:" + "0" * 64,
        source_id="sample-typescript",
        base_commit="0" * 40,
        image="sha256:" + "1" * 64,
        test_cmd=_cmd(task),
        log_parser=str(task["log_parser"]),
        problem_statement="",
        test_patch="",
        fail_to_pass=_ids(task, "fail_to_pass"),
        pass_to_pass=_ids(task, "pass_to_pass"),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )


def test_the_sample_dockerfile_lints_without_an_error_finding() -> None:
    dockerfile = SAMPLE / "Dockerfile"
    assert dockerfile.is_file(), f"the TypeScript sample has no Dockerfile at {SAMPLE}"
    findings = [
        finding
        for finding in lint_dockerfile(dockerfile.read_text(encoding="utf-8"))
        if finding.severity == "error"
    ]
    assert findings == []


def test_the_sample_task_names_the_junit_parser_and_non_empty_test_ids() -> None:
    task = _task_json()
    assert task.get("log_parser") == "junit_xml"
    assert _ids(task, "fail_to_pass")
    assert _ids(task, "pass_to_pass")


def test_every_test_id_names_a_file_the_test_patch_provides() -> None:
    task = _task_json()
    for key in ("fail_to_pass", "pass_to_pass"):
        for test_id in _ids(task, key):
            assert "::" in test_id, test_id
            path_part = test_id.split("::", 1)[0]
            provided = SAMPLE / "tests" / path_part
            assert provided.is_file(), f"{test_id} names no file the test patch provides"


def test_a_jest_report_with_no_test_case_is_a_build_failure_and_the_command_writes_none(
    tmp_path: Path,
) -> None:
    """A compile or import failure makes Jest write an XML with ``tests="0"`` and no
    testcase in it: nothing was tested. The command must not write a case of its own
    over that, and the run is graded invalid as a build failure, whatever the exit code."""
    task = _task_json()
    command = _test_command(task)
    assert "<testcase" not in command, "the test command writes a report of its own"
    assert "printf" not in command, "the test command writes text of its own"
    assert "rm -f /tmp/junit.xml" in command, "a report of an earlier run is not removed first"
    assert "cat /tmp/junit.xml" in command, "Jest's report never reaches standard output"

    base = tmp_path / "base"
    base.mkdir()
    for exit_code in (0, 1):
        grade = Grader(runner=FakeTestRunner([(exit_code, JEST_COMPILE_FAILURE_LOG)])).grade(
            _eval_task(task), base, "", workdir=tmp_path / f"grade-{exit_code}"
        )
        assert grade.outcome is Outcome.INVALID, (exit_code, grade.outcome, grade.error_code)
        assert grade.error_code == "build_failure", (exit_code, grade.error_code)
        # The reason leads the kept log, with the exit code; the runner's output follows.
        assert grade.log.startswith(
            f"assay: build failure (exit code {exit_code}): {BUILD_FAILURE_REASON}\n"
        ), grade.log[:300]
        assert grade.log.partition("\n")[2] == JEST_COMPILE_FAILURE_LOG, grade.log[:300]
        assert grade.passed_tests == (), grade.passed_tests


def test_the_arm_patches_are_the_diffs_the_arm_overlays_make(tmp_path: Path) -> None:
    project = SAMPLE / "project"
    assert project.is_dir(), f"the TypeScript sample has no project at {SAMPLE}"
    for arm, patch_name in (("good", "good.patch"), ("bad", "bad.patch")):
        with_arm = tmp_path / arm
        shutil.copytree(project, with_arm)
        overlay = SAMPLE / "arms" / arm
        assert overlay.is_dir(), f"the TypeScript sample has no {arm} arm overlay"
        shutil.copytree(overlay, with_arm, dirs_exist_ok=True)
        extracted = extract_patch(project, with_arm)
        assert isinstance(extracted, Extracted), f"the {arm} overlay's diff was rejected"
        patch_path = SAMPLE / patch_name
        assert patch_path.is_file(), f"the TypeScript sample has no {patch_name}"
        patch = patch_path.read_text(encoding="utf-8")
        assert patch, f"{patch_name} is empty"
        assert extracted.patch == patch, f"{patch_name} is not the diff the {arm} arm makes"


def test_the_sample_tree_holds_no_dependencies_and_no_reports() -> None:
    assert SAMPLE.is_dir(), f"the TypeScript sample is missing at {SAMPLE}"
    leftovers = ("junit.xml", "package-lock.json.bak")
    found = [
        path.relative_to(SAMPLE).as_posix()
        for path in sorted(SAMPLE.rglob("*"))
        if "node_modules" in path.relative_to(SAMPLE).parts
        or path.name in leftovers
        or path.suffix == ".tsbuildinfo"
    ]
    assert found == []
