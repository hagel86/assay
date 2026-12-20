"""The Rust sample task, graded end to end in real Docker (B4).

The image is built from the sample's own Dockerfile (Rust 1.86, cargo-nextest 0.9.152
prebuilt and sha256-verified per TARGETARCH), a task is seeded into a catalog from the
sample's ``project/``, ``tests/`` and ``task.json``, and the engine the ``assay eval
run`` command drives (``run_cli_eval``) runs one trial per arm, with the trees factory
pointed at the local repository the sample's project makes. Everything else is the real
path: the cli harness's copy of the arm's overlay, the patch that is extracted from what
it wrote, and the grader's hardened container running the sample's own command with no
network as the host user. The good arm must come out ``passed``; the bad arm
``failed_tests``, with exactly the sample's fail_to_pass ids failing and every
pass_to_pass id passing, both read back from the JUnit XML the real toolchain wrote.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import copy_work_tree
from test_sample_task_rust import (
    SAMPLE_DIR,
    _task,
    _task_arms,
    _task_fail_to_pass,
    _task_pass_to_pass,
    _task_test_cmd,
)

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
from assay.eval.config import parse_eval_config
from assay.eval.patch import Extracted, extract_patch
from assay.eval.run import run_cli_eval
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig
from assay.parsers import parser_for
from assay.parsers.junit_xml import TestStatus
from assay.types import Outcome

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def sample_image() -> Iterator[str]:
    """The image built from the sample's Dockerfile, named by its own sha256, and
    removed again on teardown."""
    assert SAMPLE_DIR.is_dir(), f"the Rust sample task is missing: {SAMPLE_DIR}"
    assert (SAMPLE_DIR / "Dockerfile").is_file(), "the sample's Dockerfile is missing"
    if shutil.which("docker") is None:
        pytest.fail("the docker CLI is not installed, and the sample test must not skip")
    tag = f"assay-sample-rust:{uuid.uuid4().hex[:12]}"
    done = subprocess.run(
        ["docker", "build", "-q", "-t", tag, str(SAMPLE_DIR)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if done.returncode != 0:
        pytest.fail(f"docker build of the sample failed ({done.returncode}): {done.stderr[-800:]}")
    image = done.stdout.strip()
    assert image.startswith("sha256:"), f"docker build did not pin an image digest: {image!r}"
    try:
        yield image
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, text=True, timeout=120)


def _git_env() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@e",
    }


def _repository(tmp_path: Path) -> tuple[Path, str]:
    """The sample's project as a repository, and its base commit."""
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_DIR / "project", repo)
    env = _git_env()
    for argv in (["init", "--quiet"], ["add", "."], ["commit", "-q", "-m", "base"]):
        subprocess.run(
            ["git", "-C", str(repo), *argv], env=env, check=True, capture_output=True, text=True
        )
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo, done.stdout.strip()


def _test_patch(repo: Path) -> str:
    """The sample's ``tests/`` tree as the grader receives it: one extract_patch."""
    with_tests = repo.parent / "with_tests"
    copy_work_tree(repo, with_tests)
    shutil.copytree(SAMPLE_DIR / "tests", with_tests / "tests")
    extracted = extract_patch(repo, with_tests)
    assert isinstance(extracted, Extracted), extracted
    assert extracted.patch.strip(), "the sample's test patch is empty"
    return extracted.patch


def _seed_catalog(
    cat_dir: Path, base_commit: str, test_patch: str, image: str, task: dict[str, object]
) -> FileCatalog:
    """One admitted public task on the sample's repository, in a catalog of its own."""
    arms = _task_arms(task)
    cat = FileCatalog(cat_dir)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    statement = cat.put_blob(str(task["problem_statement"]).encode("utf-8"))
    test_ref = cat.put_blob(test_patch.encode("utf-8"))
    good_ref = cat.put_blob((SAMPLE_DIR / arms["good"]["patch"]).read_bytes())
    cat.upsert_record(
        TaskRecord(
            task_id=str(task["task_id"]),
            content_hash="sha256:" + "1" * 64,
            source=SourceInfo(
                source_id="sample-rust",
                provider="github",
                host="github.com",
                owner="sample",
                repo="caldate",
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
                image,
                None,
                _task_test_cmd(task),
                str(task["log_parser"]),
            ),
            problem_statement_ref=statement,
            hints_ref=None,
            test_patch_ref=test_ref,
            gold_patch_ref=good_ref,
            fail_to_pass=_task_fail_to_pass(task),
            pass_to_pass=_task_pass_to_pass(task),
            difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
            gates=GateResults(True, True, 3, "not_run", (), 0),
            admission_status=AdmissionStatus.ADMITTED,
            rejection_code=None,
            tenant="default",
            visibility="public",
            source_status="active",
            collector_version="0.1.0",
            config_hash=image,
            canary_id=cat.canary_id,
            watermark=Watermark(now, 1),
            flake_runs=3,
            collected_at=now,
            updated_at=now,
        )
    )
    return cat


def _config(cat_dir: Path, tmp_path: Path) -> EvalConfig:
    """One run's config: the two arms, each a cli harness whose bundle is the sample's
    ``arms/`` tree mounted at ``/opt/harness`` and whose command copies its overlay into
    ``/work``, exactly as the sample's task.json describes them."""
    bundle = str(SAMPLE_DIR / "arms")
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(tmp_path / "work"),
            "epochs": 1,
            "max_parallel": 1,
            "budget": {"max_trials": 1, "max_wall_hours": 1},
            "harnesses": {
                "copy-good": {
                    "adapter": "cli",
                    "bundle": bundle,
                    "command": ["/bin/sh", "-eu", "-c", "cp -rf {bundle_dir}/good/. {workdir}/"],
                },
                "copy-bad": {
                    "adapter": "cli",
                    "bundle": bundle,
                    "command": ["/bin/sh", "-eu", "-c", "cp -rf {bundle_dir}/bad/. {workdir}/"],
                },
            },
            "arms": [
                {"id": "good", "harness": "copy-good", "model": "scripted-copy"},
                {"id": "bad", "harness": "copy-bad", "model": "scripted-copy"},
            ],
            "sandbox": {"backend": "docker"},
        }
    )


def _run_arm(
    tmp_path: Path, image: str, arm: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[FileCatalog, EvalTrial]:
    """One ``assay eval run`` trial for ``arm``, end to end, and what it left."""
    task: dict[str, object] = json.loads((SAMPLE_DIR / "task.json").read_text(encoding="utf-8"))
    repo, base_commit = _repository(tmp_path / "source")
    test_patch = _test_patch(repo)
    cat = _seed_catalog(tmp_path / "cat", base_commit, test_patch, image, task)
    config = _config(tmp_path / "cat", tmp_path)
    trees = TreeCache(
        tmp_path / "trees",
        provider_for=lambda _source_id: SourceTarget(clone_url=str(repo)),
        history="none",
    )
    monkeypatch.setattr("assay.eval.run._CLI_TREES_FACTORY", lambda _config: trees, raising=True)
    out = io.StringIO()
    exit_code = run_cli_eval(
        config, arms=(arm,), dry_run=False, keep_workdirs=False, as_json=True, stream=out
    )
    assert exit_code == 0, out.getvalue()
    summary = json.loads(out.getvalue())
    run_id = summary["run_id"]
    assert run_id, out.getvalue()
    trials = [trial for trial in EvalStore(cat).trials(run_id) if trial.arm_id == arm]
    assert len(trials) == 1, f"one trial was planned for the {arm} arm, got {len(trials)}"
    return cat, trials[0]


def _graded_ids(cat: FileCatalog, trial: EvalTrial) -> tuple[set[str], set[str]]:
    """The ids the trial's grade log reports, apart: the failed ones and the passed
    ones, parsed from the JUnit XML the real toolchain wrote."""
    assert trial.grade_log_ref is not None, "the trial kept no grade log"
    grade_log = cat.get_blob(trial.grade_log_ref).decode("utf-8")
    parser = parser_for("junit_xml")
    assert parser is not None, "junit_xml is a registered parser"
    parsed = parser.parse(grade_log)
    failed = {tid for tid, status in parsed.statuses.items() if status is TestStatus.FAILED}
    passed = {tid for tid, status in parsed.statuses.items() if status is TestStatus.PASSED}
    return failed, passed


def test_the_good_arm_grades_passed(
    tmp_path: Path, sample_image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat, trial = _run_arm(tmp_path, sample_image, "good", monkeypatch)
    assert trial.status == "done"
    assert trial.outcome == Outcome.PASSED.value, f"{trial.outcome}: {trial.error_code}"
    assert trial.error_code is None
    assert (trial.f2p_passed, trial.f2p_total) == (3, 3)
    assert (trial.p2p_passed, trial.p2p_total) == (6, 6)
    failed, passed = _graded_ids(cat, trial)
    assert failed == set(), f"the good arm failed: {sorted(failed)}"
    assert passed == set(_task_fail_to_pass(_task())) | set(_task_pass_to_pass(_task()))


def test_the_bad_arm_fails_exactly_the_fail_to_pass_ids(
    tmp_path: Path, sample_image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat, trial = _run_arm(tmp_path, sample_image, "bad", monkeypatch)
    assert trial.status == "done"
    assert trial.outcome == Outcome.FAILED_TESTS.value, f"{trial.outcome}: {trial.error_code}"
    assert trial.error_code is None
    assert (trial.f2p_passed, trial.f2p_total) == (0, 3)
    assert (trial.p2p_passed, trial.p2p_total) == (6, 6)
    failed, passed = _graded_ids(cat, trial)
    assert failed == set(_task_fail_to_pass(_task())), (
        f"the bad arm failed {sorted(failed)}, not exactly the fail_to_pass ids"
    )
    assert passed == set(_task_pass_to_pass(_task()))
