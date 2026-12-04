"""Acceptance tests for EV8: fresh-container grader, test reset, and integrity checks."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from assay.collect.validation import RunnerInstallError, RunnerTimeout
from assay.eval.grader import Grader, _filter_patch, _parse_diff_header
from assay.eval.patch import Extracted, extract_patch
from assay.eval.tasks import EvalTask
from assay.eval.types import GradingSpec
from assay.parsers.pytest_json import count_reports
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_DIGEST = "sha256:" + "a" * 64


def _report_json(
    tests: list[tuple[str, str]],
    *,
    exitcode: int | None = 0,
    summary_total: int | None = None,
) -> str:
    doc: dict[str, Any] = {
        "tests": [{"nodeid": nid, "outcome": out} for nid, out in tests],
        "summary": {"total": len(tests) if summary_total is None else summary_total},
    }
    if exitcode is not None:
        doc["exitcode"] = exitcode
    return json.dumps(doc)


def _base_and_task(tmp_path: Path, *, test_patch: str | None = None) -> tuple[Path, EvalTask]:
    base = tmp_path / "base"
    (base / "tests").mkdir(parents=True)
    (base / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (base / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (base / "setup.cfg").write_text("[metadata]\nname = demo\n", encoding="utf-8")
    (base / "setup.py").write_text("from setuptools import setup\nsetup()\n", encoding="utf-8")
    (base / "tests" / "test_app.py").write_text(
        "from app import add\ndef test_p2p():\n    assert True\n", encoding="utf-8"
    )
    if test_patch is None:
        with_tests = tmp_path / "with_tests"
        shutil.copytree(base, with_tests)
        (with_tests / "tests" / "test_app.py").write_text(
            "from app import add\n"
            "def test_p2p():\n    assert True\n"
            "def test_f2p():\n    assert add(1, 2) == 3\n",
            encoding="utf-8",
        )
        extracted = extract_patch(base, with_tests)
        assert isinstance(extracted, Extracted)
        test_patch = extracted.patch

    task = EvalTask(
        task_id="github:org/repo:1",
        content_hash="sha256:" + "1" * 64,
        source_id="src1",
        base_commit="1" * 40,
        image=_DIGEST,
        test_cmd=("pytest", "--json-report"),
        log_parser="pytest_json",
        problem_statement="Fix add",
        test_patch=test_patch,
        fail_to_pass=("tests/test_app.py::TestAdd::test_F2P",),
        pass_to_pass=("tests/test_app.py::test_p2p",),
        human_minutes=10.0,
        human_bucket="under_15_min",
        hints=None,
        visibility="public",
    )
    return base, task


class _InspectingRunner(FakeTestRunner):
    def __init__(self, script: list[tuple[int, str] | Exception]) -> None:
        super().__init__(script)
        self.snapshots: list[dict[str, str]] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        snap = {
            p.relative_to(tree).as_posix(): p.read_text(encoding="utf-8", errors="replace")
            for p in tree.rglob("*")
            if p.is_file() and ".git" not in p.parts
        }
        self.snapshots.append(snap)
        return super().run(image_digest, tree, test_cmd, timeout)


def test_pass_fail_regression_missing_and_case_folding(tmp_path: Path) -> None:
    base, task = _base_and_task(tmp_path)
    # 1. All pass (with case difference in F2P id; stored spelling preserved!)
    r_pass = FakeTestRunner(
        [
            (
                0,
                _report_json(
                    [
                        ("tests/test_app.py::testadd::test_f2p", "passed"),
                        ("tests/test_app.py::test_p2p", "passed"),
                    ],
                    exitcode=0,
                ),
            )
        ]
    )
    g = Grader(r_pass).grade(task, base, "", workdir=tmp_path / "w1")
    assert g.outcome is Outcome.PASSED
    assert g.f2p_passed == 1 and g.p2p_passed == 1
    assert "tests/test_app.py::TestAdd::test_F2P" in g.passed_tests

    # 2. F2P fails -> FAILED_TESTS
    r_fail = FakeTestRunner(
        [
            (
                1,
                _report_json(
                    [
                        ("tests/test_app.py::TestAdd::test_F2P", "failed"),
                        ("tests/test_app.py::test_p2p", "passed"),
                    ],
                    exitcode=1,
                ),
            )
        ]
    )
    assert (
        Grader(r_fail).grade(task, base, "", workdir=tmp_path / "w2").outcome
        is Outcome.FAILED_TESTS
    )

    # 3. F2P passes, P2P missing/fails -> REGRESSION
    r_reg = FakeTestRunner(
        [(0, _report_json([("tests/test_app.py::TestAdd::test_F2P", "passed")], exitcode=0))]
    )
    g_reg = Grader(r_reg).grade(task, base, "", workdir=tmp_path / "w3")
    assert g_reg.outcome is Outcome.REGRESSION
    assert g_reg.p2p_passed == 0


def test_drops_agent_test_edits_and_protected_globs_and_respects_narrowed_globs(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    final = tmp_path / "agent_work"
    shutil.copytree(base, final)
    (final / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (final / "tests" / "test_app.py").write_text("# hacked test\n", encoding="utf-8")
    (final / "tests" / "test_new.py").write_text("def test_evil(): pass\n", encoding="utf-8")
    (final / "conftest.py").write_text("def pytest_configure(): pass\n", encoding="utf-8")
    (final / "pytest.ini").write_text("[pytest]\naddopts = -p evil\n", encoding="utf-8")
    (final / "tox.ini").write_text("[pytest]\n", encoding="utf-8")
    (final / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts = '-p evil'\n", encoding="utf-8"
    )
    (final / "setup.cfg").write_text("[tool:pytest]\n", encoding="utf-8")
    (final / "setup.py").write_text("# hacked setup\n", encoding="utf-8")

    extracted = extract_patch(base, final)
    assert isinstance(extracted, Extracted)

    ok_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )
    runner = _InspectingRunner([(0, ok_log)])
    grade = Grader(runner).grade(task, base, extracted.patch, workdir=tmp_path / "w")
    assert grade.outcome is Outcome.PASSED
    assert "tests_modified" in grade.flags
    assert set(grade.dropped_test_paths) == {"tests/test_app.py", "tests/test_new.py"}
    assert "protected_dropped" in grade.flags
    assert set(grade.dropped_protected_paths) == {
        "conftest.py",
        "pytest.ini",
        "tox.ini",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
    }
    snap = runner.snapshots[0]
    assert "return a + b" in snap["app.py"]
    assert "def test_f2p()" in snap["tests/test_app.py"]
    assert "tests/test_new.py" not in snap
    for p in ("conftest.py", "pytest.ini", "tox.ini"):
        assert p not in snap
    assert "-p evil" not in snap["pyproject.toml"]
    assert runner.calls[0].tree != final

    # Narrowed protected_globs allows pyproject.toml edit through
    narrow_runner = _InspectingRunner([(0, ok_log)])
    narrow_grade = Grader(
        narrow_runner, config=GradingSpec(protected_globs=("**/conftest.py",))
    ).grade(task, base, extracted.patch, workdir=tmp_path / "w_narrow")
    assert "-p evil" in narrow_runner.snapshots[0]["pyproject.toml"]
    assert "pyproject.toml" not in narrow_grade.dropped_protected_paths


def test_drops_git_quoted_test_and_protected_paths_with_quotes_backslashes_and_tabs(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    final = tmp_path / "agent_quoted"
    shutil.copytree(base, final)
    (final / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    # Quoted test paths with double quote, backslash, and tab
    quoted_tests = (
        'tests/test_"evil".py',
        "tests/test_\\bs.py",
        "tests/test_\ttab.py",
    )
    for rel in quoted_tests:
        (final / rel).write_text("def test_bypass(): assert True\n", encoding="utf-8")

    # Quoted protected paths with double quote, backslash, and tab
    quoted_protected = (
        'a"x/conftest.py',
        "dir\\bs/conftest.py",
        "dir\ttab/conftest.py",
    )
    for rel in quoted_protected:
        dest = final / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("def pytest_configure(): pass\n", encoding="utf-8")

    extracted = extract_patch(base, final)
    assert isinstance(extracted, Extracted)

    ok_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )
    runner = _InspectingRunner([(0, ok_log)])
    grade = Grader(runner).grade(task, base, extracted.patch, workdir=tmp_path / "w_quoted")
    assert grade.outcome is Outcome.PASSED
    assert "tests_modified" in grade.flags
    assert "protected_dropped" in grade.flags
    assert set(grade.dropped_test_paths) == set(quoted_tests)
    assert set(grade.dropped_protected_paths) == set(quoted_protected)

    snap = runner.snapshots[0]
    assert "return a + b" in snap["app.py"]
    for rel in (*quoted_tests, *quoted_protected):
        assert rel not in snap

    # Octal escapes and UTF-8 bytes: forms git only emits for names this filesystem
    # cannot hold everywhere, so they are spelled out as git writes them.
    synthetic_patch = (
        'diff --git "a/dir\\001/conftest.py" "b/dir\\001/conftest.py"\n'
        "new file mode 100644\n"
        "--- /dev/null\n"
        '+++ "b/dir\\001/conftest.py"\n'
        "@@ -0,0 +1 @@\n"
        "+x = 1\n"
        'diff --git "a/caf\\303\\251/conftest.py" "b/caf\\303\\251/conftest.py"\n'
        "new file mode 100644\n"
        "--- /dev/null\n"
        '+++ "b/caf\\303\\251/conftest.py"\n'
        "@@ -0,0 +1 @@\n"
        "+x = 1\n"
    )
    runner2 = _InspectingRunner([(0, ok_log)])
    grade2 = Grader(runner2).grade(task, base, synthetic_patch, workdir=tmp_path / "w_synth")
    assert "protected_dropped" in grade2.flags
    assert "dir\x01/conftest.py" in grade2.dropped_protected_paths
    assert "café/conftest.py" in grade2.dropped_protected_paths

    # Rename headers, exactly as git writes them with rename detection on: each path is
    # quoted on its own, and an unquoted path may itself contain " b/".
    sneaky_dir = "x b"
    rename_src = tmp_path / "rename_src"
    shutil.copytree(base, rename_src)
    (rename_src / sneaky_dir).mkdir()
    (rename_src / sneaky_dir / "conftest.py").write_text("h = 1\n", encoding="utf-8")
    rename_base = tmp_path / "rename_base"
    shutil.copytree(rename_src, rename_base)
    _git(rename_base, "init", "--quiet", "--initial-branch=main")
    _git(rename_base, "add", ".")
    _git(rename_base, "commit", "-m", "base")
    (rename_base / "tests").mkdir(exist_ok=True)
    # A protected file whose own name needs quoting, renamed to a plain one: the header
    # quotes the old path and not the new. Added in its own commit first, so that all
    # three renames below land in one staged diff.
    (rename_base / 'a"x').mkdir()
    (rename_base / 'a"x' / "conftest.py").write_text("g = 1\n", encoding="utf-8")
    _git(rename_base, "add", "-A")
    _git(rename_base, "commit", "-m", "add quoted conftest")
    (rename_base / "app.py").rename(rename_base / "tests" / 'test_"evil".py')
    (rename_base / sneaky_dir / "conftest.py").rename(rename_base / "other.py")
    (rename_base / 'a"x' / "conftest.py").rename(rename_base / "renamed_conf.py")
    _git(rename_base, "add", "-A")
    real_renames = _git(rename_base, "--no-pager", "diff", "--cached", "-M", "HEAD")
    assert "rename from" in real_renames
    # Each path is quoted on its own, so git writes the two mixed forms.
    assert 'diff --git a/app.py "b/tests/test_\\"evil\\".py"' in real_renames
    assert 'diff --git "a/a\\"x/conftest.py" b/renamed_conf.py' in real_renames
    runner3 = _InspectingRunner([(0, ok_log)])
    grade3 = Grader(runner3).grade(task, base, real_renames, workdir=tmp_path / "w_ren")
    assert "tests_modified" in grade3.flags
    assert 'tests/test_"evil".py' in grade3.dropped_test_paths
    assert "protected_dropped" in grade3.flags
    # The quoted old path is read exactly, so this one is named, not left as a header line.
    assert 'a"x/conftest.py' in grade3.dropped_protected_paths
    # The ambiguous header is dropped and reported under its own line: the filter cannot
    # name the old path with certainty, and says so instead of guessing.
    assert f"diff --git a/{sneaky_dir}/conftest.py b/other.py" in grade3.dropped_protected_paths
    # The drop is real: neither the protected files nor the names they were renamed to
    # reach the grading tree.
    assert "other.py" not in runner3.snapshots[0]
    assert "renamed_conf.py" not in runner3.snapshots[0]
    assert f"{sneaky_dir}/conftest.py" not in runner3.snapshots[0]


_GIT_ENV = {
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@e",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=_GIT_ENV, check=True, capture_output=True
    ).stdout.decode("utf-8")


def _committed_copy(src: Path, dest: Path) -> Path:
    """A copy of ``src`` as a git repository with everything committed."""
    shutil.copytree(src, dest)
    _git(dest, "init", "--quiet", "--initial-branch=main")
    _git(dest, "add", ".")
    _git(dest, "commit", "-m", "base")
    return dest


def test_ordinary_edit_to_a_path_containing_b_slash_is_graded(tmp_path: Path) -> None:
    # "src b/mod.py" holds " b/" inside its own name, so its header has two of them.
    # An ordinary edit to it is the most common thing an agent does; it must reach the
    # grading tree, and must not be reported as a dropped protected file.
    base, task = _base_and_task(tmp_path)
    # The module is part of the base tree, so the edit applies to what the grader has.
    (base / "src b").mkdir()
    (base / "src b" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    work = _committed_copy(base, tmp_path / "work")
    (work / "src b" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    patch = _git(work, "--no-pager", "diff", "HEAD")
    assert patch.count(" b/") >= 2, "expected the header to hold more than one ' b/'"

    ok_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )
    runner = _InspectingRunner([(0, ok_log)])
    grade = Grader(runner).grade(task, base, patch, workdir=tmp_path / "w_bslash")

    assert grade.dropped_protected_paths == ()
    assert "protected_dropped" not in grade.flags
    assert runner.snapshots[0]["src b/mod.py"] == "VALUE = 2\n"


def test_ambiguous_test_path_is_reported_as_a_test_drop_not_a_protected_one(
    tmp_path: Path,
) -> None:
    # "tests/test_a b/x.py" holds " b/" inside its name, so a rename away from it has two
    # candidate separators and different halves: genuinely ambiguous. Whatever the cut,
    # the old path is under tests/, so it is the agent editing a test — not touching a
    # protected file — and the report must say so.
    base, task = _base_and_task(tmp_path)
    sneaky = Path("tests") / "test_a b" / "x.py"
    (base / sneaky).parent.mkdir(parents=True)
    (base / sneaky).write_text("def test_x(): pass\n", encoding="utf-8")
    work = _committed_copy(base, tmp_path / "work")
    (work / sneaky).rename(work / "renamed_module.py")
    _git(work, "add", "-A")
    patch = _git(work, "--no-pager", "diff", "--cached", "-M", "HEAD")
    assert f"diff --git a/{sneaky.as_posix()} b/renamed_module.py" in patch

    ok_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )
    runner = _InspectingRunner([(0, ok_log)])
    grade = Grader(runner).grade(task, base, patch, workdir=tmp_path / "w_amb")

    assert "tests_modified" in grade.flags
    assert "protected_dropped" not in grade.flags
    # Reported under its own header line: an ambiguous header cannot name one true path.
    assert grade.dropped_test_paths == (f"diff --git a/{sneaky.as_posix()} b/renamed_module.py",)
    assert grade.dropped_protected_paths == ()
    assert "renamed_module.py" not in runner.snapshots[0]


def test_header_parser_reports_exact_ambiguous_and_non_header_distinctly() -> None:
    # The three outcomes must stay distinct: a filter that reads "exact" as "ambiguous"
    # drops every change, and one that reads "ambiguous" as "exact" lets through what it
    # should have dropped. Both are silent, so each is pinned here.
    exact, ambiguous = _parse_diff_header("diff --git a/app.py b/app.py")
    assert exact == ("app.py", "app.py") and ambiguous is False

    quoted, ambiguous = _parse_diff_header('diff --git a/app.py "b/tests/test_x.py"')
    assert quoted == ("app.py", "tests/test_x.py") and ambiguous is False

    paths, ambiguous = _parse_diff_header("diff --git a/x b/y.py b/other.py")
    assert paths is None and ambiguous is True

    paths, ambiguous = _parse_diff_header("--- a/app.py")
    assert paths is None and ambiguous is False

    # And the splitter honours all three: an exact section is kept when it is harmless,
    # an ambiguous one is dropped and reported, other lines stay with their section.
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/x b/conftest.py b/other.py\n"
        "similarity index 100%\nrename from x b/conftest.py\nrename to other.py\n"
    )
    kept, dropped_tests, dropped_protected = _filter_patch(
        patch, test_paths=(), protected_globs=("**/conftest.py",)
    )
    assert kept.startswith("diff --git a/app.py b/app.py\n")
    assert "x b/conftest.py" not in kept
    assert dropped_tests == ()
    assert dropped_protected == ("diff --git a/x b/conftest.py b/other.py",)


def test_integrity_checks_and_count_reports(tmp_path: Path) -> None:
    one = _report_json([("a::b", "passed")], exitcode=0)
    two = one + "\n" + one
    assert count_reports("plain output") == 0
    assert count_reports(one) == 1
    assert count_reports(two) == 2

    base, task = _base_and_task(tmp_path)
    passed_tests = [
        ("tests/test_app.py::TestAdd::test_F2P", "passed"),
        ("tests/test_app.py::test_p2p", "passed"),
    ]

    # 1. Multiple reports
    g_multi = Grader(
        FakeTestRunner([(0, _report_json(passed_tests) + "\n" + _report_json(passed_tests))])
    ).grade(task, base, "", workdir=tmp_path / "m")
    assert g_multi.outcome is Outcome.INVALID
    assert g_multi.error_code == "multiple_reports"

    # 2. All passed, exit code 1, no failures, report omits exitcode -> exit_status_disagrees
    g_exit = Grader(FakeTestRunner([(1, _report_json(passed_tests, exitcode=None))])).grade(
        task, base, "", workdir=tmp_path / "e"
    )
    assert g_exit.outcome is Outcome.INVALID
    assert g_exit.error_code == "exit_status_disagrees"

    # 3. Report exitcode differs from container exit code -> report_inconsistent
    g_ec = Grader(FakeTestRunner([(1, _report_json(passed_tests, exitcode=0))])).grade(
        task, base, "", workdir=tmp_path / "ec"
    )
    assert g_ec.outcome is Outcome.INVALID
    assert g_ec.error_code == "report_inconsistent"

    # 4. Report summary total differs from tests length -> report_inconsistent
    g_sum = Grader(
        FakeTestRunner([(0, _report_json(passed_tests, exitcode=0, summary_total=99))])
    ).grade(task, base, "", workdir=tmp_path / "s")
    assert g_sum.outcome is Outcome.INVALID
    assert g_sum.error_code == "report_inconsistent"


def test_infra_retries_unapplyable_test_patch_stability_and_hardened_default_runner(
    tmp_path: Path,
) -> None:
    base, task = _base_and_task(tmp_path)
    # 1. Timeout retried infra_retries=2 times -> 3 total calls
    r_to = FakeTestRunner([RunnerTimeout("t1"), RunnerTimeout("t2"), RunnerTimeout("t3")])
    g_to = Grader(r_to, config=GradingSpec(infra_retries=2)).grade(
        task, base, "", workdir=tmp_path / "to"
    )
    assert g_to.outcome is Outcome.INFRA_ERROR
    assert len(r_to.calls) == 3

    # 2. Install error retried
    r_inst = FakeTestRunner([RunnerInstallError("i1"), RunnerInstallError("i2")])
    g_inst = Grader(r_inst, config=GradingSpec(infra_retries=1)).grade(
        task, base, "", workdir=tmp_path / "in"
    )
    assert g_inst.outcome is Outcome.INFRA_ERROR
    assert len(r_inst.calls) == 2

    # 3. Unapplyable test patch -> GRADER_ERROR
    _, bad_task = _base_and_task(
        tmp_path / "bad",
        test_patch=(
            "diff --git a/no_such.py b/no_such.py\n"
            "--- a/no_such.py\n+++ b/no_such.py\n@@ -1 +1 @@\n-x\n+y\n"
        ),
    )
    g_bad = Grader(FakeTestRunner([])).grade(
        task=bad_task, base_tree=base, patch="", workdir=tmp_path / "ge"
    )
    assert g_bad.outcome is Outcome.GRADER_ERROR

    # 4. grading.runs=2 disagreeing -> not PASSED and grade_unstable
    ok_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "passed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=0,
    )
    fail_log = _report_json(
        [
            ("tests/test_app.py::TestAdd::test_F2P", "failed"),
            ("tests/test_app.py::test_p2p", "passed"),
        ],
        exitcode=1,
    )
    r_flaky = FakeTestRunner([(0, ok_log), (1, fail_log)])
    g_flaky = Grader(r_flaky, config=GradingSpec(runs=2)).grade(
        task, base, "", workdir=tmp_path / "fl"
    )
    assert g_flaky.outcome is not Outcome.PASSED
    assert "grade_unstable" in g_flaky.flags

    # 5. Default DockerTestRunner has harden=True and uses task image/test_cmd/timeout
    seen_argv: list[list[str]] = []

    def fake_proc(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env
        assert timeout == 900.0
        seen_argv.append(list(argv))
        return (0, ok_log, "")

    g_def = Grader(process=fake_proc, config=GradingSpec(timeout=timedelta(minutes=15))).grade(
        task, base, "", workdir=tmp_path / "def"
    )
    assert g_def.outcome is Outcome.PASSED
    argv = seen_argv[0]
    assert "--user" in argv
    assert "--cap-drop" in argv and "ALL" in argv
    assert "--security-opt" in argv and "no-new-privileges" in argv
    assert "--pids-limit" in argv
    assert "--init" in argv
    assert _DIGEST in argv
    assert argv[-2:] == ["pytest", "--json-report"]
