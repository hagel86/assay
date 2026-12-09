"""The .NET sample task's data contract, checked without Docker.

The sample under ``tests/sample_tasks/dotnet`` is what ``assay eval`` grades: a
C# project with one wrong function, the xUnit tests that show it, two arm
overlays and the patches that come from them, a digest-pinned Dockerfile, and a
``task.json`` naming the JUnit log parser and the test lists the grader holds a
run to. These checks read that data alone: the Dockerfile lints with zero
errors, each patch is exactly the one ``extract_patch`` computes when its arm's
overlay is applied, and the task names its parser, its test lists, and a test
command that builds offline and reports what the runner wrote, nothing of its own.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from assay.collect.environment import DockerfileFinding, lint_dockerfile
from assay.eval.patch import Extracted, extract_patch

SAMPLE = Path(__file__).parent / "sample_tasks" / "dotnet"


def _sample_file(*parts: str) -> Path:
    """One file of the sample, refused by an assertion when it does not exist."""
    path = SAMPLE.joinpath(*parts)
    assert path.is_file(), f"the .NET sample task is missing {path}"
    return path


def _project_with_arm(arm: str, tmp_path: Path) -> Path:
    """A copy of the sample's project with one arm's overlay copied over it, the way
    the harness does it in the container: ``cp -rf /opt/harness/<arm>/. /work/``."""
    tree = tmp_path / f"project-with-{arm}"
    shutil.copytree(SAMPLE / "project", tree)
    shutil.copytree(SAMPLE / "arms" / arm, tree, dirs_exist_ok=True)
    return tree


def _task() -> dict[str, Any]:
    task: dict[str, Any] = json.loads(_sample_file("task.json").read_text(encoding="utf-8"))
    return task


def test_the_dockerfile_lints_with_zero_error_findings() -> None:
    findings = lint_dockerfile(_sample_file("Dockerfile").read_text(encoding="utf-8"))
    errors: list[DockerfileFinding] = [f for f in findings if f.severity == "error"]
    assert errors == [], [f"line {f.line} {f.rule}: {f.message}" for f in errors]


def test_the_good_patch_is_what_the_project_becomes_with_the_good_arm(
    tmp_path: Path,
) -> None:
    extracted = extract_patch(SAMPLE / "project", _project_with_arm("good", tmp_path))
    assert isinstance(extracted, Extracted), extracted
    assert extracted.patch.strip() != "", "the good patch is empty"
    assert extracted.patch == _sample_file("good.patch").read_text(encoding="utf-8")


def test_the_bad_patch_is_what_the_project_becomes_with_the_bad_arm(
    tmp_path: Path,
) -> None:
    extracted = extract_patch(SAMPLE / "project", _project_with_arm("bad", tmp_path))
    assert isinstance(extracted, Extracted), extracted
    assert extracted.patch.strip() != "", "the bad patch is empty"
    assert extracted.patch == _sample_file("bad.patch").read_text(encoding="utf-8")


def test_the_task_names_the_junit_parser_and_two_disjoint_test_lists() -> None:
    task = _task()
    assert task["log_parser"] == "junit_xml"
    fail_to_pass: list[str] = task["fail_to_pass"]
    pass_to_pass: list[str] = task["pass_to_pass"]
    assert len(fail_to_pass) > 0, "fail_to_pass is empty"
    assert len(pass_to_pass) > 0, "pass_to_pass is empty"
    overlap = sorted(set(fail_to_pass) & set(pass_to_pass))
    assert overlap == [], f"a test cannot grade both ways: {overlap}"


def test_the_test_command_builds_offline_and_writes_no_report_of_its_own() -> None:
    test_cmd: list[str] = _task()["test_cmd"]
    assert test_cmd[:2] == ["/bin/sh", "-c"], test_cmd
    script = test_cmd[2]
    # The graded container has no network and the tree of the previous run behind it:
    # restore is baked into the image, the build goes to a fresh copy in /tmp, and the
    # report is the runner's own. A run that writes no <testcase (a compile failure)
    # is a build failure by assay's own rule; the command adds no case of its own.
    for needle in (
        "rm -rf /tmp/build",
        "cp -R /opt/build /tmp/build",
        "--no-restore",
        "-m:1",
        "cat /tmp/TestResults/results.xml",
        "exit $r",
    ):
        assert needle in script, f"the test command says nothing about {needle!r}"
    assert "<testcase" not in script, "the test command writes a report of its own"
    assert "<testsuite" not in script, "the test command writes a report of its own"
