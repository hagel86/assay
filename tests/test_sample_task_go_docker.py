"""The Go sample task against a real daemon: build the image, run the eval, grade it.

The image is built from the sample's Dockerfile (the Go toolchain pinned by digest,
gotestsum pinned by version and checksum, the module cache baked outside ``/root``
and ``/work``), a temp git repo is made from the project, the task's tests become
the test patch, and ``run_eval`` — the core ``assay eval run`` calls — judges two
arms in real hardened containers, with no network and the tree mounted at ``/work``,
through the ``junit_xml`` log parser: the good arm fixes the bug and grades
``passed``; the bad arm compiles and leaves exactly the fail-to-pass tests red,
every pass-to-pass test green. One grade more feeds the grader a patch that breaks
the build, to show the real toolchain's build failure grading ``failed_tests``, not
``invalid``: gotestsum writes the package's failure as one case named ``TestMain``
with an empty classname, exactly as ``test_sample_task_go.py`` pins it.

Deselected unless ``-m integration``; skipped, saying why, when the docker CLI
cannot reach its daemon. With ``ASSAY_TEST_MUST_RUN=1`` (CI's Docker job) a skip
fails the run, and the daemon is there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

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
from assay.docker import DockerLimits, build_image
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.run import RunOutcome, run_eval
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import GradingSpec
from assay.parsers.junit_xml import parse
from assay.parsers.pytest_json import TestStatus
from assay.types import Outcome

pytestmark = [pytest.mark.integration]

SAMPLE = Path(__file__).parent / "sample_tasks" / "go"
MODULE = "example.com/assay/gosample"
IMAGE_TAG = "assay-sample-go:ci"

GIT_ENV = {
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Assay Test",
    "GIT_AUTHOR_EMAIL": "assay@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_NAME": "Assay Test",
    "GIT_COMMITTER_EMAIL": "assay@example.invalid",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}

# The image this module's tests built, if one has been built yet: one build for the
# whole module, removed when its tests are done.
_BUILT: dict[str, str] = {}


def _docker_ready() -> bool:
    """Whether the docker CLI can reach its daemon."""
    if shutil.which("docker") is None:
        return False
    done = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def _require_docker() -> None:
    """Skip, saying why, unless the docker CLI can reach its daemon.

    Checked inside the tests, after the sample's files are asserted, so that a run
    whose sample is missing fails on that assertion before any docker call.
    """
    if not _docker_ready():
        pytest.skip("the docker CLI cannot reach its daemon from here")


@pytest.fixture(scope="module")
def image_teardown() -> Iterator[None]:
    yield
    tag = _BUILT.get("tag")
    if tag is not None:
        subprocess.run(["docker", "rmi", "-f", tag], check=False, capture_output=True)


def _built_image() -> str:
    digest = _BUILT.get("digest")
    if digest is None:
        dockerfile = SAMPLE / "Dockerfile"
        assert dockerfile.is_file(), f"the sample Dockerfile is missing at {dockerfile}"
        digest = build_image(dockerfile, SAMPLE, IMAGE_TAG)
        _BUILT["digest"] = digest
        _BUILT["tag"] = IMAGE_TAG
    return digest


def _task_json() -> dict[str, Any]:
    path = SAMPLE / "task.json"
    assert path.is_file(), f"the sample task.json is missing at {path}"
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def _repo_from_project(tmp_path: Path) -> tuple[Path, str]:
    """The sample project as a git repository on one commit; its path and HEAD."""
    source = SAMPLE / "project"
    assert source.is_dir(), f"the sample project is missing at {source}"
    repo = tmp_path / "repo"
    shutil.copytree(source, repo)
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], env=GIT_ENV, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=GIT_ENV, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-m", "base"],
        env=GIT_ENV,
        check=True,
        capture_output=True,
    )
    return repo, _repo_head(repo)


def _repo_head(repo: Path) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _test_patch(tmp_path: Path, repo: Path) -> str:
    """The diff the task's tests add to the project."""
    with_tests = tmp_path / "with-tests"
    shutil.copytree(repo, with_tests)
    shutil.copytree(SAMPLE / "tests", with_tests, dirs_exist_ok=True)
    extracted = extract_patch(repo, with_tests)
    assert isinstance(extracted, Extracted)
    assert extracted.patch.strip(), "the task's tests add nothing"
    return extracted.patch


def _eval_task(doc: dict[str, Any], image_digest: str) -> EvalTask:
    """The task.json as the grader sees it, with the image the run built."""
    environment = doc["environment"]
    return EvalTask(
        task_id=doc["task_id"],
        content_hash="sha256:" + "2" * 64,
        source_id="sample-go",
        base_commit="0" * 40,
        image=image_digest,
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


def _catalog(
    tmp_path: Path, base_commit: str, image_digest: str, test_patch: str
) -> tuple[Path, tuple[str, ...], tuple[str, ...]]:
    """A catalog of one admitted task: the sample's record, with its blobs in it."""
    doc = _task_json()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        statement = cat.put_blob(doc["problem_statement"].encode("utf-8"))
        patch_ref = cat.put_blob(test_patch.encode("utf-8"))
        cat.upsert_record(
            TaskRecord(
                task_id=doc["task_id"],
                content_hash="sha256:" + "2" * 64,
                source=SourceInfo(
                    source_id="sample-go",
                    provider="github",
                    host="github.com",
                    owner="assay",
                    repo="gosample",
                    pull_id=1,
                    base_commit=base_commit,
                    merge_commit="3" * 40,
                    created_at=now,
                    merged_at=now,
                    first_commit_at=now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef(
                    "sample-go-env",
                    image_digest,
                    None,
                    tuple(doc["environment"]["test_cmd"]),
                    doc["environment"]["log_parser"],
                ),
                problem_statement_ref=statement,
                hints_ref=None,
                test_patch_ref=patch_ref,
                gold_patch_ref=cat.put_blob(b"gold patch, never graded in this run"),
                fail_to_pass=tuple(doc["fail_to_pass"]),
                pass_to_pass=tuple(doc["pass_to_pass"]),
                difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="public",
                source_status="active",
                collector_version="0.1.0",
                config_hash="sha256:" + "4" * 64,
                canary_id=cat.canary_id,
                watermark=Watermark(now, 1),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )
    return cat_dir, tuple(doc["fail_to_pass"]), tuple(doc["pass_to_pass"])


def _eval_config(tmp_path: Path, cat_dir: Path) -> Any:
    """The eval run's config: one cli harness whose trial copies its arm's overlay."""
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(tmp_path / "work"),
            "epochs": 1,
            "max_parallel": 1,
            "budget": {"max_trials": 2, "max_wall_hours": 1.0},
            "harnesses": {
                "sample": {
                    "adapter": "cli",
                    "bundle": str(SAMPLE / "arms"),
                    "command": [
                        "/bin/sh",
                        "-eu",
                        "-c",
                        "cp -rf {param.arm_dir}/. /work/",
                    ],
                }
            },
            "arms": [
                {
                    "id": "good",
                    "harness": "sample",
                    "model": "sample-good",
                    "params": {"arm_dir": "/opt/harness/good"},
                },
                {
                    "id": "bad",
                    "harness": "sample",
                    "model": "sample-bad",
                    "params": {"arm_dir": "/opt/harness/bad"},
                },
            ],
        }
    )


def _run_both_arms(tmp_path: Path) -> tuple[RunOutcome, Path]:
    repo, base_commit = _repo_from_project(tmp_path)
    image_digest = _built_image()
    test_patch = _test_patch(tmp_path, repo)
    cat_dir, _f2p, _p2p = _catalog(tmp_path, base_commit, image_digest, test_patch)
    cfg = _eval_config(tmp_path, cat_dir)
    trees = TreeCache(tmp_path / "trees", provider_for=lambda _source: SourceTarget(str(repo)))
    return run_eval(cfg, trees=trees), cat_dir


def _trials(outcome: RunOutcome, cat_dir: Path) -> dict[str, tuple[EvalTrial, str | None]]:
    assert outcome.exit_code == 0, (outcome.exit_code, outcome.status, outcome.message)
    assert outcome.run_id is not None
    with FileCatalog(cat_dir) as cat:
        trials = EvalStore(cat).trials(outcome.run_id)
        logs = {
            trial.arm_id: cat.get_blob(trial.grade_log_ref).decode("utf-8")
            for trial in trials
            if trial.grade_log_ref is not None
        }
    assert len(trials) == 2, [(t.arm_id, t.status) for t in trials]
    return {trial.arm_id: (trial, logs.get(trial.arm_id)) for trial in trials}


@pytest.mark.timeout(300)
def test_the_good_arm_fixes_the_bug_and_the_bad_arm_leaves_it_red(
    tmp_path: Path, image_teardown: None
) -> None:
    _task_json()
    _require_docker()
    outcome, cat_dir = _run_both_arms(tmp_path)
    rows = _trials(outcome, cat_dir)
    doc = _task_json()
    f2p, p2p = tuple(doc["fail_to_pass"]), tuple(doc["pass_to_pass"])

    good, good_log = rows["good"]
    assert good.outcome == Outcome.PASSED.value, (good.outcome, good.error_code)
    assert good.error_code is None
    assert good.f2p_passed == len(f2p), (good.f2p_passed, good.f2p_total)
    assert good.p2p_passed == len(p2p), (good.p2p_passed, good.p2p_total)

    bad, bad_log = rows["bad"]
    assert bad.outcome == Outcome.FAILED_TESTS.value, (bad.outcome, bad.error_code)
    assert bad.error_code is None
    assert bad.f2p_passed == 0, (bad.f2p_passed, bad.f2p_total)
    assert bad.p2p_passed == len(p2p), (bad.p2p_passed, bad.p2p_total)

    # The ids both arms are judged by are the ids the real toolchain wrote, in the
    # log the grade kept: gotestsum's package-path classname and test name.
    assert good_log is not None and bad_log is not None
    good_parsed = parse(good_log)
    assert set(good_parsed.statuses) == {*f2p, *p2p}, sorted(good_parsed.statuses)
    assert all(status is TestStatus.PASSED for status in good_parsed.statuses.values())
    bad_parsed = parse(bad_log)
    assert set(bad_parsed.statuses) == {*f2p, *p2p}, sorted(bad_parsed.statuses)
    assert all(
        bad_parsed.statuses[id] is (TestStatus.FAILED if id in f2p else TestStatus.PASSED)
        for id in (*f2p, *p2p)
    )


@pytest.mark.timeout(300)
def test_a_build_failure_grades_failed_tests_not_invalid(
    tmp_path: Path, image_teardown: None
) -> None:
    doc = _task_json()
    assert (SAMPLE / "Dockerfile").is_file(), "the sample Dockerfile is missing"
    assert (SAMPLE / "project" / "median.go").is_file(), "the sample project is missing"
    _require_docker()
    f2p, p2p = tuple(doc["fail_to_pass"]), tuple(doc["pass_to_pass"])
    image_digest = _built_image()

    base = tmp_path / "base"
    shutil.copytree(SAMPLE / "project", base)
    broken = tmp_path / "broken"
    shutil.copytree(SAMPLE / "project", broken)
    text = (broken / "median.go").read_text(encoding="utf-8")
    (broken / "median.go").write_text(
        text.replace("sort.Float64s(sorted)", "sort.Float64s(sorted"), encoding="utf-8"
    )
    extracted = extract_patch(base, broken)
    assert isinstance(extracted, Extracted)

    grade = Grader(
        config=GradingSpec(),
        limits=DockerLimits(cpus=2.0, memory_mb=4096, pids=512),
    ).grade(_eval_task(doc, image_digest), base, extracted.patch, workdir=tmp_path / "grade")
    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code, grade.log)
    assert grade.error_code is None, (grade.error_code, grade.log)
    assert grade.exit_code == 1, (grade.exit_code, grade.log)
    # gotestsum wrote the package's failure as one case, named TestMain, with an
    # empty classname — the shape the unit tests pin, and no id of the task's.
    assert '<testcase classname="" name="TestMain"' in grade.log, grade.log[-2000:]
    parsed = parse(grade.log)
    assert set(parsed.statuses) == {f"{MODULE}::TestMain"}, sorted(parsed.statuses)
    assert parsed.statuses[f"{MODULE}::TestMain"] is TestStatus.FAILED
    assert sorted(grade.failed_tests) == sorted((*f2p, *p2p)), grade.failed_tests
    assert grade.passed_tests == (), grade.passed_tests
