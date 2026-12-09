"""The TypeScript sample task's own checks, without Docker (default suite).

The sample lives in ``tests/sample_tasks/typescript/``: a tiny slug helper with one
wrong trim, its Jest tests, a good and a bad arm with the patches they make, and a
Dockerfile that bakes the dependencies. What can be read off the tree is checked
here; the real grading is ``tests/test_sample_task_typescript_docker.py``.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping
from pathlib import Path

from assay.collect.environment import lint_dockerfile
from assay.eval.patch import Extracted, extract_patch
from assay.parsers.junit_xml import count_reports, parse
from assay.parsers.pytest_json import TestStatus

SAMPLE = Path(__file__).resolve().parent / "sample_tasks" / "typescript"
TASK_JSON = SAMPLE / "task.json"
FALLBACK_ID = "compile::the test command wrote no JUnit report"
# The same case as the log holds it, before any parser has read it.
FALLBACK_CASE_NAME = 'name="the test command wrote no JUnit report"'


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


def _test_command(task: dict[str, object]) -> str:
    cmd = task["test_cmd"]
    assert isinstance(cmd, list), "test_cmd must be a list of strings"
    assert all(isinstance(part, str) for part in cmd), "test_cmd must be a list of strings"
    assert cmd[:2] == ["/bin/sh", "-c"], "test_cmd must run its command through /bin/sh -c"
    command: str = cmd[2]
    return command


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


def test_the_test_command_writes_a_fallback_case_when_no_testcase_was_written() -> None:
    """A compile or import failure makes Jest write an XML with ``tests="0"``: the command
    must emit its own one-case failed report then, so the trial grades a failure."""
    task = _task_json()
    command = _test_command(task)
    assert "<testcase" in command, "the test command never checks that a testcase was written"
    match = re.search(r"printf '%s\\n' '(.+?)'; r=1", command)
    assert match is not None, "the test command carries no one-case failed fallback report"
    log = f"the runner prints its own text here\n{match.group(1)}\n"
    assert count_reports(log) == 1
    parsed = parse(log)
    assert dict(parsed.statuses) == {FALLBACK_ID: TestStatus.FAILED}
    assert FALLBACK_ID not in _ids(task, "fail_to_pass"), (
        "the fallback's id must not collide with the task's ids"
    )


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
