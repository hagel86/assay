"""The .NET sample task graded end to end on a real Docker host.

The module builds the sample's image from its Dockerfile, turns ``project/``
into a one-commit repository, stores the sample as a catalog record (the test
patch from ``tests/`` via ``extract_patch``, the ids and the test command from
``task.json``), and runs ``assay eval run`` twice — once per arm, through the
real CLI entry point, the registry's Docker backend and the real hardened test
runner. The good arm grades ``passed``; the bad arm grades ``failed_tests``
with exactly the fail-to-pass ids failing and every pass-to-pass id passing,
both read back from the JUnit XML the toolchain wrote into its grade log. The
last test grades a tree whose C# does not compile directly through the runner:
no ``<testcase`` comes out and the command writes no case of its own, so the
trial grades as ``invalid`` with ``build_failure`` said.

Deselected unless ``-m integration``; skipped one by one when the docker CLI
cannot reach its daemon (where every test is to run, that skip fails the run,
as the Docker job intends).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import copy_work_tree

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.docker import DockerTestRunner
from assay.eval import run as eval_run
from assay.eval.config import parse_eval_config
from assay.eval.grader import _apply_patch, _evaluate_run
from assay.eval.patch import Extracted, extract_patch
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig
from assay.parsers.junit_xml import parse as parse_junit
from assay.parsers.pytest_json import TestStatus, normalize_test_id
from assay.types import Outcome

pytestmark = pytest.mark.integration

_SAMPLE = Path(__file__).parent / "sample_tasks" / "dotnet"
_IMAGE_TAG = "assay-sample-dotnet:ci"
_TASK_ID = "sample:assay/dotnet-median:1"


def docker_ready() -> bool:
    """Whether the docker CLI can reach its daemon."""
    if shutil.which("docker") is None:
        return False
    done = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def _task() -> dict[str, Any]:
    task: dict[str, Any] = json.loads((_SAMPLE / "task.json").read_text(encoding="utf-8"))
    return task


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@e",
        }
    )
    return env


def _make_repo(tmp_path: Path) -> tuple[Path, str]:
    """The sample's project as a one-commit repository: its path and base commit."""
    repo = tmp_path / "repo"
    shutil.copytree(_SAMPLE / "project", repo)
    for args in (["init", "--quiet"], ["add", "."]):
        subprocess.run(["git", "-C", str(repo), *args], env=_git_env(), check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-m", "base"],
        env=_git_env(),
        capture_output=True,
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=True,
    ).stdout.strip()
    return repo, sha


def _patch_for(repo: Path, overlay: Path, tmp_path: Path, name: str, dest: str = "") -> str:
    """The unified diff from the repository to a copy of it with one overlay applied.

    An arm's overlay is named from the repository's root; the test files are
    named from ``tests/``, the xUnit project the repository already has.
    """
    with_overlay = tmp_path / name
    copy_work_tree(repo, with_overlay)
    shutil.copytree(overlay, with_overlay / dest, dirs_exist_ok=True)
    extracted = extract_patch(repo, with_overlay)
    assert isinstance(extracted, Extracted), extracted
    return extracted.patch


def _seed_catalog(
    cat_dir: Path, task: dict[str, Any], base_sha: str, image_ref: str, test_patch: str
) -> None:
    """The sample as one admitted record, its gold patch being the good arm's fix."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    good_patch = (_SAMPLE / "good.patch").read_text(encoding="utf-8")
    with FileCatalog(cat_dir) as cat:
        statement = cat.put_blob(
            b"Stats.Median returns one middle element of an even-length list. Make it"
            b" return the mean of the two middle values, as its documentation says."
        )
        test_ref = cat.put_blob(test_patch.encode("utf-8"))
        gold_ref = cat.put_blob(good_patch.encode("utf-8"))
        cat.upsert_record(
            TaskRecord(
                task_id=_TASK_ID,
                content_hash="sha256:" + hashlib.sha256(test_patch.encode()).hexdigest(),
                source=SourceInfo(
                    source_id="sample-dotnet",
                    provider="sample",
                    host="localhost",
                    owner="assay",
                    repo="dotnet-sample",
                    pull_id=1,
                    base_commit=base_sha,
                    merge_commit="2" * 40,
                    created_at=now,
                    merged_at=now,
                    first_commit_at=now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef(
                    "e1", image_ref, None, tuple(task["test_cmd"]), task["log_parser"]
                ),
                problem_statement_ref=statement,
                hints_ref=None,
                test_patch_ref=test_ref,
                gold_patch_ref=gold_ref,
                fail_to_pass=tuple(task["fail_to_pass"]),
                pass_to_pass=tuple(task["pass_to_pass"]),
                difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="public",
                source_status="active",
                collector_version="0.1.0",
                config_hash="sha256:" + "8" * 64,
                canary_id=cat.canary_id,
                watermark=Watermark(now, 1),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )


def _eval_config(cat_dir: Path, work: Path, arm: str) -> EvalConfig:
    """One arm of the sample through the built-in cli adapter: its overlay copied in."""
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(work),
            "epochs": 1,
            "budget": {"max_trials": 10, "max_wall_hours": 2},
            "harnesses": {
                "overlay": {
                    "adapter": "cli",
                    "bundle": str(_SAMPLE / "arms"),
                    "command": [
                        "/bin/sh",
                        "-eu",
                        "-c",
                        "cp -rf /opt/harness/{param.arm}/. /work/",
                    ],
                }
            },
            "arms": [
                {
                    "id": arm,
                    "harness": "overlay",
                    "model": "sample-model",
                    "params": {"arm": arm},
                }
            ],
            "sandbox": {"backend": "docker"},
            "grading": {"runs": 1, "timeout": "4m"},
        }
    )


def _local_trees(root: Path, repo: Path) -> Callable[[EvalConfig], TreeCache]:
    """A trees factory that clones the sample's local repository instead of a remote."""

    def _factory(_config: EvalConfig) -> TreeCache:
        return TreeCache(root / "trees", provider_for=lambda _source: SourceTarget(str(repo)))

    return _factory


@dataclass(frozen=True)
class _ArmResult:
    row: EvalTrial
    grade_log: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]


def _run_arm(tmp_path: Path, image_ref: str, arm: str) -> _ArmResult:
    """One arm of the sample, run by ``assay eval run`` against the built image."""
    task = _task()
    repo, base_sha = _make_repo(tmp_path)
    test_patch = _patch_for(repo, _SAMPLE / "tests", tmp_path, "repo-with-tests", dest="tests")
    cat_dir = tmp_path / "cat"
    _seed_catalog(cat_dir, task, base_sha, image_ref, test_patch)
    config = _eval_config(cat_dir, tmp_path / "eval", arm)
    printed = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(eval_run, "_CLI_TREES_FACTORY", _local_trees(tmp_path / "eval", repo))
        exit_code = eval_run.run_cli_eval(
            config, dry_run=False, keep_workdirs=False, as_json=True, stream=printed
        )
    payload = json.loads(printed.getvalue())
    assert exit_code == 0, payload["message"]
    assert payload["status"] == "finished", payload
    run_id = payload["run_id"]
    assert isinstance(run_id, str)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        rows = [r for r in store.trials(run_id) if r.arm_id == arm]
        assert len(rows) == 1, rows
        row = rows[0]
        log_ref = row.grade_log_ref
        assert isinstance(log_ref, str)
        log = cat.get_blob(log_ref).decode("utf-8")
    return _ArmResult(
        row=row,
        grade_log=log,
        fail_to_pass=tuple(task["fail_to_pass"]),
        pass_to_pass=tuple(task["pass_to_pass"]),
    )


def _statuses(log: str) -> dict[str, TestStatus]:
    """The JUnit XML of a grade log, keyed the way the grader compares ids."""
    parsed = parse_junit(log)
    return {normalize_test_id(test_id): status for test_id, status in parsed.statuses.items()}


# What the compile-failure test writes over the library source: text the C#
# compiler refuses, so no test runs and the runner's report holds no testcase.
_BROKEN_STATS = "this is not C# at all\n"


def _eval_task(task: dict[str, Any], base_sha: str, image_ref: str) -> EvalTask:
    """The sample as the grader's compare sees it, for a run graded by hand."""
    return EvalTask(
        task_id=_TASK_ID,
        content_hash="sha256:" + "0" * 64,
        source_id="sample-dotnet",
        base_commit=base_sha,
        image=image_ref,
        test_cmd=tuple(task["test_cmd"]),
        log_parser=task["log_parser"],
        problem_statement="",
        test_patch="",
        fail_to_pass=tuple(task["fail_to_pass"]),
        pass_to_pass=tuple(task["pass_to_pass"]),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )


@pytest.fixture(scope="module")
def image() -> Iterator[str]:
    """The sample's image, built once from its Dockerfile and removed on the way out.

    Everything about the sample's presence is asserted before the first docker
    call, so a run against an absent sample fails on that and builds nothing.
    """
    assert _SAMPLE.is_dir(), f"the .NET sample task is missing {_SAMPLE}"
    contents = sorted(p.name for p in _SAMPLE.iterdir())
    assert (
        "Dockerfile" in contents
        and "NuGet.Config" in contents
        and "task.json" in contents
        and "project" in contents
        and "tests" in contents
        and "arms" in contents
        and "good.patch" in contents
        and "bad.patch" in contents
    ), f"the .NET sample task is incomplete: {_SAMPLE} holds {contents}"
    done = subprocess.run(
        ["docker", "build", "-t", _IMAGE_TAG, str(_SAMPLE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    done = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", _IMAGE_TAG],
        capture_output=True,
        text=True,
        check=True,
    )
    image_ref = done.stdout.strip()
    assert image_ref.startswith("sha256:"), image_ref
    try:
        yield image_ref
    finally:
        subprocess.run(["docker", "rmi", "-f", _IMAGE_TAG], capture_output=True, check=False)


@pytest.mark.timeout(300)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_the_good_arm_grades_passed_with_every_required_test_passing(
    image: str, tmp_path: Path
) -> None:
    result = _run_arm(tmp_path, image, "good")
    row = result.row
    assert row.outcome == Outcome.PASSED, result.grade_log
    assert (row.f2p_passed, row.f2p_total) == (
        len(result.fail_to_pass),
        len(result.fail_to_pass),
    )
    assert (row.p2p_passed, row.p2p_total) == (
        len(result.pass_to_pass),
        len(result.pass_to_pass),
    )
    statuses = _statuses(result.grade_log)
    required = {normalize_test_id(t) for t in result.fail_to_pass + result.pass_to_pass}
    assert set(statuses) == required, sorted(statuses)
    assert all(status is TestStatus.PASSED for status in statuses.values()), statuses


@pytest.mark.timeout(300)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_the_bad_arm_grades_failed_tests_with_exactly_the_fail_to_pass_ids_red(
    image: str, tmp_path: Path
) -> None:
    result = _run_arm(tmp_path, image, "bad")
    row = result.row
    assert row.outcome == Outcome.FAILED_TESTS, result.grade_log
    assert row.f2p_passed == 0, result.grade_log
    assert (row.p2p_passed, row.p2p_total) == (
        len(result.pass_to_pass),
        len(result.pass_to_pass),
    )
    statuses = _statuses(result.grade_log)
    assert set(statuses) == {
        normalize_test_id(t) for t in result.fail_to_pass + result.pass_to_pass
    }, sorted(statuses)
    for test_id in result.fail_to_pass:
        assert statuses[normalize_test_id(test_id)] is TestStatus.FAILED, test_id
    for test_id in result.pass_to_pass:
        assert statuses[normalize_test_id(test_id)] is TestStatus.PASSED, test_id


@pytest.mark.timeout(300)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_compile_failure_grades_invalid_as_a_build_failure(image: str, tmp_path: Path) -> None:
    task = _task()
    repo, base_sha = _make_repo(tmp_path)
    tree = tmp_path / "grade" / "work"
    copy_work_tree(repo, tree)
    (tree / "src" / "Assay.Sample" / "Stats.cs").write_text(_BROKEN_STATS, encoding="utf-8")
    ok, err = _apply_patch(
        tree, _patch_for(repo, _SAMPLE / "tests", tmp_path, "with-tests", dest="tests")
    )
    assert ok, err
    runner = DockerTestRunner(harden=True)
    code, log = runner.run(image, tree, tuple(task["test_cmd"]), timedelta(seconds=240))
    assert code != 0, log[-2000:]
    # The compiler's text is all the run printed: no testcase, and none written by the
    # command. Whatever the exit code, that is a build failure.
    assert "<testcase" not in log, log[-2000:]
    graded = _evaluate_run(_eval_task(task, base_sha, image), code, log)
    assert graded[0] is Outcome.INVALID, graded
    assert graded[1] == "build_failure", graded
    assert graded[2:5] == (0, 0, ()), graded
    assert sorted(graded[5]) == sorted((*task["fail_to_pass"], *task["pass_to_pass"])), graded
