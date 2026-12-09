"""The Rust sample task's data and command, checked without Docker (B4).

The sample under ``tests/sample_tasks/rust/`` is graded like every task: the arm's
overlay is copied into the work tree, the patch is extracted from it, and the grade is
run in a fresh container whose log the ``junit_xml`` parser reads. Docker is not needed
for the checks here: the sample's own ``test_cmd`` runs on the host under a fake
``cargo`` that answers as cargo-nextest 0.9.152 answered in the task image — the same
report path under the workspace's ``target/``, the same ids, the same exit codes — so
the Grader, the parser and the command's own XML handling are exercised end to end
without a container. What the real toolchain itself answers is the Docker test's to
prove (``tests/test_sample_task_rust_docker.py``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from assay.collect.environment import lint_dockerfile
from assay.eval.grader import Grade, Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.tasks import EvalTask

SAMPLE_DIR = Path(__file__).parent / "sample_tasks" / "rust"

# What cargo-nextest 0.9.152 wrote for this sample in the task image (measured in the
# container, 2026-12-08): a case's id is ``classname::name``, where the classname is the
# test binary's ``package::target`` (``caldate::it_leap_years``) and the name is the test
# function's path in it. The ids in ``task.json`` are these, and nothing else.
MEASURED_FAIL_TO_PASS: tuple[str, ...] = (
    "caldate::it_leap_years::a_year_divisible_by_400_is_a_leap_year",
    "caldate::it_leap_years::every_fourth_century_is_a_leap_year",
    "caldate::it_leap_years::february_of_a_400th_year_has_29_days",
)
MEASURED_PASS_TO_PASS: tuple[str, ...] = (
    "caldate::it_leap_years::an_ordinary_leap_year_is_divisible_by_four",
    "caldate::it_leap_years::a_common_year_is_not_a_leap_year",
    "caldate::it_leap_years::a_century_year_not_divisible_by_400_is_common",
    "caldate::it_leap_years::february_of_an_ordinary_leap_year_has_29_days",
    "caldate::it_leap_years::february_of_a_century_common_year_has_28_days",
    "caldate::it_leap_years::the_other_months_keep_their_lengths",
)

# The exit codes the toolchain answered with in the image: 0 when every test passed,
# nextest's own 100 when a test failed, cargo's 101 when the build failed.
_SCENARIO_EXIT = {"good": 0, "bad": 100, "build_failure": 101}


def _require_sample() -> None:
    assert SAMPLE_DIR.is_dir(), f"the Rust sample task is missing: {SAMPLE_DIR}"


def _task() -> dict[str, object]:
    _require_sample()
    loaded: dict[str, object] = json.loads((SAMPLE_DIR / "task.json").read_text(encoding="utf-8"))
    return loaded


def _string_list(value: object, what: str) -> tuple[str, ...]:
    assert isinstance(value, list) and value, f"{what} is a non-empty list"
    assert all(isinstance(word, str) for word in value), f"{what} is a list of strings"
    return tuple(value)


def _task_test_cmd(task: dict[str, object]) -> tuple[str, ...]:
    return _string_list(task["test_cmd"], "test_cmd")


def _task_fail_to_pass(task: dict[str, object]) -> tuple[str, ...]:
    return _string_list(task["fail_to_pass"], "fail_to_pass")


def _task_pass_to_pass(task: dict[str, object]) -> tuple[str, ...]:
    return _string_list(task["pass_to_pass"], "pass_to_pass")


def _task_arms(task: dict[str, object]) -> dict[str, dict[str, str]]:
    """The arms as task.json gives them: ``good`` and ``bad``, each naming its overlay
    tree and the patch that matches it, relative to the sample's directory."""
    arms = task["arms"]
    assert isinstance(arms, dict), "arms is an object"
    assert set(arms) == {"good", "bad"}, (
        f"the sample has a good and a bad arm, has: {sorted(str(key) for key in arms)}"
    )
    shaped: dict[str, dict[str, str]] = {}
    for arm in ("good", "bad"):
        entry = arms[arm]
        assert isinstance(entry, dict), f"arms.{arm} is an object"
        assert set(entry) == {"overlay", "patch"}, f"arms.{arm} names overlay and patch"
        shaped[arm] = {str(key): str(value) for key, value in entry.items()}
    return shaped


def _tree_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix)) / "tree"


def _overlay_tree(dest: Path, arm: str | None) -> Path:
    """The sample's project at ``dest``, with the arm's overlay copied over it as the
    harness copies it into a trial's work tree, or without one for the base."""
    shutil.copytree(SAMPLE_DIR / "project", dest)
    if arm is not None:
        shutil.copytree(SAMPLE_DIR / "arms" / arm, dest, dirs_exist_ok=True)
    return dest


@contextmanager
def _sample_tree(arm: str | None = None, *, task_tests: bool = False) -> Iterator[Path]:
    """A throwaway tree of the sample's project, with the arm's overlay or the task's
    tests copied over it, gone again when the block ends."""
    tree = _overlay_tree(_tree_dir("caldate-sample-"), arm)
    if task_tests:
        shutil.copytree(SAMPLE_DIR / "tests", tree / "tests")
    try:
        yield tree
    finally:
        shutil.rmtree(tree.parent, ignore_errors=True)


def _extracted_arm(arm: str) -> Extracted:
    """What ``extract_patch`` computes for one arm's overlay: the patch a trial keeps."""
    with _sample_tree(arm) as with_arm:
        extracted = extract_patch(SAMPLE_DIR / "project", with_arm)
        assert isinstance(extracted, Extracted), extracted
        return extracted


def _extracted_arm_patch(arm: str) -> str:
    return _extracted_arm(arm).patch


def _extracted_test_patch() -> str:
    """What the sample's ``tests/`` tree is applied as: the grader's test patch."""
    with _sample_tree(task_tests=True) as with_tests:
        extracted = extract_patch(SAMPLE_DIR / "project", with_tests)
        assert isinstance(extracted, Extracted), extracted
        assert extracted.patch.strip(), "the sample's test patch is empty"
        return extracted.patch


def _junit_case(test_id: str, failed: bool) -> str:
    """One ``<testcase>`` of the measured report: the id split back into the classname
    and the name nextest wrote, failing when the run failed it."""
    classname, _sep, name = test_id.rpartition("::")
    if failed:
        return (
            f'        <testcase name="{name}" classname="{classname}">'
            '<failure message="assertion failed" type="test failure with exit code 100"/>'
            "</testcase>\n"
        )
    return f'        <testcase name="{name}" classname="{classname}" time="0.001"/>\n'


def _junit_document(failed_ids: Iterable[str]) -> str:
    """The report cargo-nextest 0.9.152 wrote for a run of the sample's tests: one
    document, one suite named ``caldate::it_leap_years``, the measured ids, only the
    given ones failing."""
    failed = set(failed_ids)
    ids = sorted((*MEASURED_FAIL_TO_PASS, *MEASURED_PASS_TO_PASS))
    cases = "".join(_junit_case(test_id, test_id in failed) for test_id in ids)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuites name="nextest-run" tests="{len(ids)}" skipped="0"'
        f' failures="{len(failed)}" errors="0">\n'
        f'    <testsuite name="caldate::it_leap_years" tests="{len(ids)}" skipped="0"'
        f' failures="{len(failed)}" errors="0">\n' + cases + "    </testsuite>\n"
        "</testsuites>\n"
    )


def _stale_marker_case() -> str:
    """One extra passing case, with an id nothing but a stale report writes."""
    return (
        '        <testcase name="stale_report_left_in_the_tree"'
        ' classname="caldate::it_leap_years" time="0.001"/>\n'
    )


def _fake_cargo_script() -> str:
    """A ``cargo`` that answers as the real toolchain did: ``cargo nextest`` writes its
    JUnit report under the workspace's ``target/nextest/ci/`` (where nextest 0.9.152
    wrote it in the image, whatever CARGO_TARGET_DIR holds) and exits with what the run
    earned. A build failure writes no report, as a crate that fails to compile does
    not."""
    scenarios = {
        "good": (_junit_document(()), _SCENARIO_EXIT["good"]),
        "bad": (_junit_document(MEASURED_FAIL_TO_PASS), _SCENARIO_EXIT["bad"]),
        "build_failure": (None, _SCENARIO_EXIT["build_failure"]),
    }
    cases = "".join(
        (
            f"{scenario})\n"
            f"    cat > \"$dir/junit.xml\" <<'XML'\n{report}XML\n"
            f"    exit {exit_code} ;;\n"
        )
        if report is not None
        else f"{scenario})\n    exit {exit_code} ;;\n"
        for scenario, (report, exit_code) in scenarios.items()
    )
    return (
        "#!/bin/sh\n"
        "# A stand-in for cargo + cargo-nextest, scripted by the test that runs it.\n"
        'if [ "$1" != "nextest" ]; then\n'
        "    echo \"fake cargo: only 'nextest' is scripted, got: $*\" >&2\n"
        "    exit 2\n"
        "fi\n"
        'dir="target/nextest/ci"\n'
        'mkdir -p "$dir"\n'
        'case "$FAKE_CARGO_SCENARIO" in\n' + cases + "*)\n"
        '    echo "fake cargo: unknown scenario: $FAKE_CARGO_SCENARIO" >&2\n'
        "    exit 2 ;;\n"
        "esac\n"
    )


class _ScriptedToolchain:
    """The grader's runner, on the host: the sample's own ``test_cmd`` runs in the tree
    with the fake ``cargo`` first on PATH, under the scenario the test chose. The tree is
    left as the command left it, so a test may plant a stale report in it first."""

    def __init__(self, scenario: str) -> None:
        self._scenario = scenario
        self.tree: Path | None = None

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        _ = image_digest
        self.tree = tree
        bin_dir = Path(tempfile.mkdtemp(prefix="caldate-fake-cargo-"))
        try:
            fake = bin_dir / "cargo"
            fake.write_text(_fake_cargo_script(), encoding="utf-8")
            fake.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "FAKE_CARGO_SCENARIO": self._scenario,
            }
            done = subprocess.run(
                list(test_cmd),
                cwd=tree,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout.total_seconds(),
                check=False,
            )
            return done.returncode, done.stdout + "\n" + done.stderr
        finally:
            shutil.rmtree(bin_dir, ignore_errors=True)


def _eval_task(base: Path) -> EvalTask:
    """The sample as an :class:`EvalTask`, with the base tree the project makes at
    ``base``: a trial's work tree before anything runs in it."""
    _require_sample()
    shutil.copytree(SAMPLE_DIR / "project", base)
    task = _task()
    return EvalTask(
        task_id=str(task["task_id"]),
        content_hash="sha256:" + "0" * 64,
        source_id="sample-rust",
        base_commit="0" * 40,
        image="sha256:" + "0" * 64,
        test_cmd=_task_test_cmd(task),
        log_parser=str(task["log_parser"]),
        problem_statement=str(task["problem_statement"]),
        test_patch=_extracted_test_patch(),
        fail_to_pass=_task_fail_to_pass(task),
        pass_to_pass=_task_pass_to_pass(task),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )


def _grade(scenario: str, arm: str, workdir: Path) -> Grade:
    """What the grader answers for one arm's patch with the toolchain scripted to
    ``scenario``: the real Grader, the real parser, the sample's own command."""
    base = _tree_dir("caldate-base-")
    task = _eval_task(base)
    grader = Grader(runner=_ScriptedToolchain(scenario))
    try:
        return grader.grade(task, base, _extracted_arm_patch(arm), workdir=workdir)
    finally:
        shutil.rmtree(base.parent, ignore_errors=True)


def test_the_dockerfile_lints_clean() -> None:
    """The sample's Dockerfile earns no refusal from the lint, only advisories."""
    _require_sample()
    text = (SAMPLE_DIR / "Dockerfile").read_text(encoding="utf-8")
    errors = [f for f in lint_dockerfile(text) if f.severity == "error"]
    assert errors == [], (
        "the sample's Dockerfile has error findings the build refuses: "
        + ", ".join(f"{f.rule} at line {f.line}" for f in errors)
    )


def test_task_json_specifies_the_junit_xml_grading() -> None:
    """The task grades through junit_xml, ids as measured, arms with overlay and patch."""
    _require_sample()
    task = _task()
    assert _task_test_cmd(task), "test_cmd is a non-empty list"
    assert task["log_parser"] == "junit_xml", task["log_parser"]
    assert _task_fail_to_pass(task) == MEASURED_FAIL_TO_PASS, (
        "fail_to_pass must be the ids the real toolchain wrote"
    )
    assert _task_pass_to_pass(task) == MEASURED_PASS_TO_PASS, (
        "pass_to_pass must be the ids the real toolchain wrote"
    )
    assert set(MEASURED_FAIL_TO_PASS).isdisjoint(MEASURED_PASS_TO_PASS)
    arms = _task_arms(task)
    for arm, entry in arms.items():
        assert (SAMPLE_DIR / entry["overlay"]).is_dir(), entry["overlay"]
        assert (SAMPLE_DIR / entry["patch"]).is_file(), entry["patch"]
        assert arm in ("good", "bad")


def test_the_arm_patches_match_the_overlay_trees() -> None:
    """good.patch and bad.patch are what extract_patch computes from the overlays."""
    _require_sample()
    for arm in ("good", "bad"):
        extracted = _extracted_arm(arm)
        assert extracted.patch.strip(), f"the {arm} arm changes nothing"
        assert extracted.files == ("src/lib.rs",), extracted.files
        assert extracted.patch == (SAMPLE_DIR / f"{arm}.patch").read_text(encoding="utf-8"), (
            f"{arm}.patch is not what extract_patch computes from arms/{arm}"
        )


def test_the_good_arm_grades_passed_and_the_bad_arm_fails_its_fail_to_pass(
    tmp_path: Path,
) -> None:
    """Through the real Grader and the sample's own command: the good arm passes all the
    fail_to_pass ids and every pass_to_pass id; the bad arm fails exactly the
    fail_to_pass ids and none of the pass_to_pass ids."""
    _require_sample()
    good = _grade("good", "good", tmp_path / "good")
    bad = _grade("bad", "bad", tmp_path / "bad")
    f2p, p2p = MEASURED_FAIL_TO_PASS, MEASURED_PASS_TO_PASS

    assert good.outcome.value == "passed", good.error_code
    assert good.f2p_passed == len(f2p) and good.p2p_passed == len(p2p)
    assert good.failed_tests == ()

    assert bad.outcome.value == "failed_tests", bad.error_code
    assert bad.f2p_passed == 0 and bad.p2p_passed == len(p2p)
    assert sorted(bad.failed_tests) == sorted(f2p), "the bad arm fails exactly the f2p ids"
    assert sorted(bad.passed_tests) == sorted(p2p)


def test_a_build_failure_grades_invalid_as_a_build_failure(tmp_path: Path) -> None:
    """A run whose build fails reports no test case, and the command adds none: the
    trial ends invalid with ``build_failure`` said, and the reason leads the kept log."""
    _require_sample()
    grade = _grade("build_failure", "good", tmp_path / "grade")
    assert grade.outcome.value == "invalid", f"{grade.outcome.value}: {grade.error_code}"
    assert grade.error_code == "build_failure", grade.error_code
    assert grade.exit_code == 101, grade.exit_code
    assert grade.f2p_passed == 0 and grade.p2p_passed == 0
    assert sorted(grade.failed_tests) == sorted((*MEASURED_FAIL_TO_PASS, *MEASURED_PASS_TO_PASS))
    assert grade.log.startswith(
        "assay: build failure (exit code 101): no JUnit XML report was found in the log\n"
    ), grade.log[:400]


def test_a_stale_report_left_in_the_tree_is_not_read(tmp_path: Path) -> None:
    """A report an earlier run left under the tree's target/ — all nine ids passing,
    with a case id nothing else writes — is removed by the command before it runs, so
    a run whose build fails is graded on nothing, not on the old one."""
    _require_sample()
    base = tmp_path / "base"
    task = _eval_task(base)
    stale = base / "target" / "nextest" / "ci"
    stale.mkdir(parents=True)
    (stale / "junit.xml").write_text(_junit_document(()) + _stale_marker_case(), encoding="utf-8")
    runner = _ScriptedToolchain("build_failure")
    grade = Grader(runner=runner).grade(
        task, base, _extracted_arm_patch("good"), workdir=tmp_path / "grade"
    )
    assert "stale_report_left_in_the_tree" not in grade.log, (
        "the grader saw the stale report left in the tree"
    )
    assert runner.tree is not None, "the command never ran"
    assert not (runner.tree / "target" / "nextest" / "ci" / "junit.xml").exists(), (
        "the stale report is still in the tree the command ran in"
    )
    assert grade.outcome.value == "invalid", (
        f"the grader graded on the stale report: {grade.outcome.value}: {grade.error_code}"
    )
    assert grade.error_code == "build_failure", grade.error_code
