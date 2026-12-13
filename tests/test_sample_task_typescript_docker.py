"""The TypeScript sample graded end to end on a real Docker host (opt-in).

The image is built once from the sample's own Dockerfile and pinned by digest, a
repository is made from ``project/``, the sample's Jest tests are applied as the
test patch, and ``assay eval run`` grades both arms through ``log_parser:
junit_xml``: the good arm passed, the bad arm failed on exactly the fail-to-pass
ids with every pass-to-pass id passing. A tree that does not compile reports no test
case at all: the last test proves, against the real image, that such a grade is
``invalid`` with ``build_failure`` said and the reason kept ahead of the runner's
output.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from conftest import GIT_ENV, copy_work_tree
from test_sample_task_typescript import BUILD_FAILURE_REASON, SAMPLE, _ids, _task_json

from assay import cli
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
from assay.eval import run as eval_run
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.store import EvalStore
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.types import Outcome

IMAGE_TAG = "assay-sample-typescript"
TASK_ID = "sample:typescript/slugify:1"
STATEMENT = (
    "The docs site builds each page's URL from its title with slugify in src/slug.ts."
    " A title that ends in punctuation leaves a trailing dash in the URL segment:"
    " fix slugify so that no leading or trailing dash is left behind.\n"
)


@pytest.fixture(scope="module")
def image_digest() -> Iterator[str]:
    """The sample image, built once from the sample's Dockerfile and pinned by digest."""
    dockerfile = SAMPLE / "Dockerfile"
    assert dockerfile.is_file(), f"the TypeScript sample has no Dockerfile at {SAMPLE}"
    digest = build_image(dockerfile, SAMPLE, IMAGE_TAG)
    try:
        yield digest
    finally:
        subprocess.run(["docker", "rmi", "-f", IMAGE_TAG], capture_output=True, check=False)


def _test_cmd(task: Mapping[str, object]) -> tuple[str, ...]:
    cmd = task["test_cmd"]
    assert isinstance(cmd, list) and all(isinstance(part, str) for part in cmd), "test_cmd"
    assert cmd[:2] == ["/bin/sh", "-c"], "the sample's test_cmd runs through /bin/sh -c"
    return tuple(cmd)


def _repository(tmp_path: Path) -> tuple[Path, str]:
    """A git repository at the sample's base commit, built from ``project/``."""
    source = SAMPLE / "project"
    assert source.is_dir(), f"the TypeScript sample has no project at {SAMPLE}"
    repo = tmp_path / "repo"
    shutil.copytree(source, repo)
    env = dict(os.environ, **GIT_ENV)
    for argv in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-C", str(repo), *argv], env=env, check=True, capture_output=True)
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo, done.stdout.strip()


def _test_patch(repo: Path, tmp_path: Path) -> str:
    """The sample's ``tests/`` tree as one patch on the base repository."""
    with_tests = tmp_path / "with_tests"
    copy_work_tree(repo, with_tests)
    shutil.copytree(SAMPLE / "tests", with_tests, dirs_exist_ok=True)
    extracted = extract_patch(repo, with_tests)
    assert isinstance(extracted, Extracted), "the sample's test files made no patch"
    return extracted.patch


def _seeded_catalog(
    tmp_path: Path, digest: str, base_commit: str, test_patch: str
) -> tuple[Path, EvalTask]:
    """One admitted task naming the built image, the sample's test command and ids."""
    task = _task_json()
    cat_dir = tmp_path / "cat"
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with FileCatalog(cat_dir) as cat:
        statement = cat.put_blob(STATEMENT.encode("utf-8"))
        test_ref = cat.put_blob(test_patch.encode("utf-8"))
        gold_ref = cat.put_blob(b"the sample carries no gold patch; the arms do\n")
        cat.upsert_record(
            TaskRecord(
                task_id=TASK_ID,
                content_hash="sha256:" + "7" * 64,
                source=SourceInfo(
                    source_id="sample-typescript",
                    provider="github",
                    host="github.com",
                    owner="hagel86",
                    repo="assay",
                    pull_id=1,
                    base_commit=base_commit,
                    merge_commit="2" * 40,
                    created_at=now,
                    merged_at=now,
                    first_commit_at=now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef(
                    environment_id="typescript-sample@base",
                    image_digest=digest,
                    dockerfile_ref=None,
                    test_cmd=_test_cmd(task),
                    log_parser="junit_xml",
                ),
                problem_statement_ref=statement,
                hints_ref=None,
                test_patch_ref=test_ref,
                gold_patch_ref=gold_ref,
                fail_to_pass=_ids(task, "fail_to_pass"),
                pass_to_pass=_ids(task, "pass_to_pass"),
                difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="public",
                source_status="active",
                collector_version="0.1.0",
                config_hash=digest,
                canary_id=cat.canary_id,
                watermark=Watermark(now, 1),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )
    eval_task = EvalTask(
        task_id=TASK_ID,
        content_hash="sha256:" + "7" * 64,
        source_id="sample-typescript",
        base_commit=base_commit,
        image=digest,
        test_cmd=_test_cmd(task),
        log_parser="junit_xml",
        problem_statement=STATEMENT,
        test_patch=test_patch,
        fail_to_pass=_ids(task, "fail_to_pass"),
        pass_to_pass=_ids(task, "pass_to_pass"),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )
    return cat_dir, eval_task


def _eval_config(tmp_path: Path, cat_dir: Path) -> Path:
    """The eval config: one ``cli`` harness carrying the arms as its bundle."""
    document = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(tmp_path / "work"),
        "epochs": 1,
        "max_parallel": 1,
        "budget": {"max_trials": 4, "max_wall_hours": 1},
        "tasks": {"ids": [TASK_ID]},
        "harnesses": {
            "shell": {
                "adapter": "cli",
                "bundle": str(SAMPLE / "arms"),
                "command": ["/bin/sh", "-eu", "-c", "cp -rf /opt/harness/{param.arm}/. /work/"],
            }
        },
        "arms": [
            {"id": "good", "harness": "shell", "model": "unused", "params": {"arm": "good"}},
            {"id": "bad", "harness": "shell", "model": "unused", "params": {"arm": "bad"}},
        ],
        "sandbox": {"backend": "docker"},
        "grading": {"timeout": "10m"},
    }
    path = tmp_path / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_assay_eval_run_grades_the_good_arm_passed_and_the_bad_arm_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    image_digest: str,
) -> None:
    task = _task_json()
    repo, base_commit = _repository(tmp_path)
    test_patch = _test_patch(repo, tmp_path)
    cat_dir, _eval_task = _seeded_catalog(tmp_path, image_digest, base_commit, test_patch)
    config_path = _eval_config(tmp_path, cat_dir)
    monkeypatch.setattr(
        eval_run,
        "_CLI_TREES_FACTORY",
        lambda config: TreeCache(
            tmp_path / "trees", provider_for=lambda source: SourceTarget(str(repo))
        ),
    )

    assert cli.main(["eval", "run", "--config", str(config_path)]) == 0
    said = capsys.readouterr().out
    assert "status: finished" in said and "backend: docker" in said, said
    (run_id,) = re.findall(r"run_id: (\S+)", said)

    assert cli.main(["eval", "status", run_id, "--config", str(config_path)]) == 0
    said = capsys.readouterr().out
    assert "passed: 1" in said, said
    assert "failed_tests: 1" in said, said

    with FileCatalog(cat_dir) as cat:
        rows = EvalStore(cat).trials(run_id)
    by_arm = {row.arm_id: row for row in rows}
    assert set(by_arm) == {"good", "bad"}, sorted(by_arm)
    f2p, p2p = _ids(task, "fail_to_pass"), _ids(task, "pass_to_pass")
    good, bad = by_arm["good"], by_arm["bad"]
    assert Outcome(str(good.outcome)) is Outcome.PASSED, good.error_code
    assert (good.f2p_passed, good.f2p_total) == (len(f2p), len(f2p)), good.f2p_passed
    assert (good.p2p_passed, good.p2p_total) == (len(p2p), len(p2p)), good.p2p_passed
    assert Outcome(str(bad.outcome)) is Outcome.FAILED_TESTS, bad.error_code
    assert (bad.f2p_passed, bad.f2p_total) == (0, len(f2p)), bad.f2p_passed
    assert (bad.p2p_passed, bad.p2p_total) == (len(p2p), len(p2p)), bad.p2p_passed


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_a_compile_failure_grades_invalid_as_a_build_failure(
    tmp_path: Path, image_digest: str
) -> None:
    """A tree that does not compile: Jest's XML holds no testcase and the command writes
    nothing over it, so nothing was tested. The grade says so whatever the exit code."""
    repo, base_commit = _repository(tmp_path)
    test_patch = _test_patch(repo, tmp_path)
    _cat_dir, eval_task = _seeded_catalog(tmp_path, image_digest, base_commit, test_patch)
    broken = tmp_path / "broken"
    shutil.copytree(repo, broken)
    (broken / "src" / "slug.ts").write_text(
        "export function slugify(title: string): string {\n"
        "  return title\n"
        "    .trim()\n"
        "    .toLowerCase()\n"
        '    .replace(/[^a-z0-9]+/g, "-")\n'
        '    .replace(/^-+/, ""; // one paren short: the tree does not compile\n'
        "}\n",
        encoding="utf-8",
    )
    extracted = extract_patch(repo, broken)
    assert isinstance(extracted, Extracted), "the broken tree made no patch"

    grade = Grader(limits=DockerLimits()).grade(
        eval_task, repo, extracted.patch, workdir=tmp_path / "grade"
    )

    assert grade.outcome is Outcome.INVALID, (grade.error_code, grade.log[-2000:])
    assert grade.error_code == "build_failure", grade.error_code
    assert grade.exit_code == 1, grade.exit_code
    assert grade.f2p_total == len(eval_task.fail_to_pass), grade.f2p_total
    assert grade.f2p_passed == 0, grade.f2p_passed
    # The reason leads the kept log, with the exit code; what follows is Jest's own
    # output, whole, and no testcase in it: the command writes no report of its own.
    reason, _, output = grade.log.partition("\n")
    assert reason == f"assay: build failure (exit code {grade.exit_code}): {BUILD_FAILURE_REASON}"
    assert "Test suite failed to run" in output, output[:1500]
    assert "<testcase" not in output, output[-2000:]
