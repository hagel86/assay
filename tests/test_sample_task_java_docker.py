"""Real-Docker proof of the Java sample task: the arms grade end to end through JUnit XML.

The sample image is built from the sample's Dockerfile; the base repository is built
from ``project/`` in a temporary git repository, the task's test files go in as the
test patch, and ``assay``'s eval run grades both arms plus a broken build in real
hardened containers with no network. Skips are failures (``ASSAY_TEST_MUST_RUN``).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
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
from assay.docker import build_image
from assay.eval.config import parse_eval_config
from assay.eval.patch import Extracted, extract_patch
from assay.eval.run import RunOutcome, run_eval
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "sample_tasks" / "java"

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Assay Sample",
    "GIT_AUTHOR_EMAIL": "sample@example.invalid",
    "GIT_COMMITTER_NAME": "Assay Sample",
    "GIT_COMMITTER_EMAIL": "sample@example.invalid",
}

_PROBLEM_STATEMENT = (
    "GreetingService.greet must greet the named person as 'Hello, <name>!', and greet an "
    "empty or blank name as 'Hello, world!'. Today greet always answers 'Hello, world!'. "
    "Fix greet in src/main/java/com/example/greet/GreetingService.java. FarewellService "
    "already behaves as its tests expect."
)


@dataclass(frozen=True)
class SampleEnv:
    """The task in its catalog, with the eval config and the local tree cache."""

    config: EvalConfig
    trees: TreeCache


def _eval_config_doc(cat_dir: Path, workdir: Path, bundle: Path) -> dict[str, Any]:
    """The eval config the sample runs under: one task, one epoch, one arm per patch."""
    return {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(workdir),
        "epochs": 1,
        "max_parallel": 1,
        "stats": {"seed": 17},
        "budget": {"max_trials": 10, "max_wall_hours": 2.0},
        "harnesses": {
            "apply": {
                "adapter": "cli",
                "bundle": str(bundle),
                "command": ["/bin/sh", "-eu", "-c", "cp -rf {bundle_dir}/{param.arm}/. /work/"],
            }
        },
        "arms": [
            {"id": "good", "harness": "apply", "model": "sample", "params": {"arm": "good"}},
            {"id": "bad", "harness": "apply", "model": "sample", "params": {"arm": "bad"}},
            {
                "id": "compile_error",
                "harness": "apply",
                "model": "sample",
                "params": {"arm": "compile_error"},
            },
        ],
    }


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        env={**_GIT_ENV, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        check=True,
        capture_output=True,
    )
    return done.stdout.decode("utf-8", "surrogateescape").strip()


@pytest.fixture(scope="module")
def image_digest() -> Iterator[str]:
    """Build the sample image once for the module and remove it again on the way out."""
    dockerfile = SAMPLE / "Dockerfile"
    assert dockerfile.is_file(), "the Java sample must ship a Dockerfile to build"
    assert (SAMPLE / "task.json").is_file(), "the Java sample must ship task.json"
    tag = "assay-sample-java-it"
    digest = build_image(dockerfile, SAMPLE, tag)
    try:
        yield digest
    finally:
        # Conserve disk: remove what this fixture built, and nothing else.
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, check=False)


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory, image_digest: str) -> SampleEnv:
    """The base repository, the test patch, the catalog record, and the eval config."""
    tmp = tmp_path_factory.mktemp("sample-java")
    repo = tmp / "repo"
    shutil.copytree(SAMPLE / "project", repo)
    _git(repo, "init", "-q", "--initial-branch=main")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "base commit")
    base_commit = _git(repo, "rev-parse", "HEAD")

    with_tests = tmp / "with_tests"
    copy_work_tree(repo, with_tests)
    shutil.copytree(SAMPLE / "tests", with_tests, dirs_exist_ok=True)
    extracted = extract_patch(repo, with_tests)
    assert isinstance(extracted, Extracted), "the task's test files must extract as a patch"
    assert extracted.patch.strip(), "the test patch must add the task's tests"

    task: dict[str, Any] = json.loads((SAMPLE / "task.json").read_text(encoding="utf-8"))
    cat_dir = tmp / "cat"
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with FileCatalog(cat_dir) as cat:
        statement_ref = cat.put_blob(_PROBLEM_STATEMENT.encode("utf-8"))
        test_ref = cat.put_blob(extracted.patch.encode("utf-8"))
        cat.upsert_record(
            TaskRecord(
                task_id="github:hagel86/assay-sample-java:1",
                content_hash="sha256:" + hashlib.sha256(b"assay-sample-java").hexdigest(),
                source=SourceInfo(
                    source_id="assay-sample-java",
                    provider="github",
                    host="github.com",
                    owner="hagel86",
                    repo="assay-sample-java",
                    pull_id=1,
                    base_commit=base_commit,
                    merge_commit="2" * 40,
                    created_at=now,
                    merged_at=now,
                    first_commit_at=now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef(
                    "e1",
                    image_digest,
                    None,
                    tuple(task["test_cmd"]),
                    str(task["log_parser"]),
                ),
                problem_statement_ref=statement_ref,
                hints_ref=None,
                test_patch_ref=test_ref,
                gold_patch_ref=cat.put_blob(b"sample task: no gold patch"),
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
                config_hash="sha256:" + hashlib.sha256(b"assay-sample-java").hexdigest(),
                canary_id=cat.canary_id,
                watermark=Watermark(now, 1),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )

    trees = TreeCache(tmp / "trees", provider_for=lambda _source: SourceTarget(str(repo)))
    config = parse_eval_config(_eval_config_doc(cat_dir, tmp / "work", SAMPLE / "arms"))
    return SampleEnv(config=config, trees=trees)


def _single_trial(sample: SampleEnv, out: RunOutcome) -> EvalTrial:
    assert out.exit_code == 0, out.message
    assert out.run_id is not None
    with FileCatalog(sample.config.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
    assert len(rows) == 1, "one arm, one task, one epoch: exactly one trial"
    row = rows[0]
    assert row.status == "done", f"the trial must end done, error_code={row.error_code}"
    return row


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_the_good_arm_grades_passed_through_junit_xml(sample: SampleEnv) -> None:
    out = run_eval(sample.config, arms=("good",), trees=sample.trees)
    row = _single_trial(sample, out)
    assert row.outcome == "passed"
    assert (row.f2p_passed, row.f2p_total) == (1, 1)
    assert (row.p2p_passed, row.p2p_total) == (2, 2)


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_the_bad_arm_grades_failed_tests_with_only_the_fail_to_pass_red(
    sample: SampleEnv,
) -> None:
    out = run_eval(sample.config, arms=("bad",), trees=sample.trees)
    row = _single_trial(sample, out)
    assert row.outcome == "failed_tests"
    assert (row.f2p_passed, row.f2p_total) == (0, 1)
    assert (row.p2p_passed, row.p2p_total) == (2, 2)


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_a_compile_failure_grades_invalid_as_a_build_failure(sample: SampleEnv) -> None:
    """A patch that does not build reports no test case: the trial ends invalid, with
    ``build_failure`` said, and nothing passed."""
    out = run_eval(sample.config, arms=("compile_error",), trees=sample.trees)
    row = _single_trial(sample, out)
    assert row.outcome == "invalid", (row.outcome, row.error_code)
    assert row.error_code == "build_failure", row.error_code
    # No test ran, and no required id is counted as passed.
    assert (row.f2p_passed, row.f2p_total) == (0, 1)
    assert (row.p2p_passed, row.p2p_total) == (0, 2)
    # The grade log keeps the reason ahead of Maven's own output.
    assert isinstance(row.grade_log_ref, str), row.grade_log_ref
    with FileCatalog(sample.config.catalog_path()) as cat:
        log = cat.get_blob(row.grade_log_ref).decode("utf-8")
    assert log.startswith(
        "assay: build failure (exit code 1): no JUnit XML report was found in the log\n"
    ), log[:600]
    assert "<testcase" not in log, log[-2000:]
