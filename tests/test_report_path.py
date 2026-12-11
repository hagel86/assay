"""A test report read from a file in the container, not from the command's output.

``environment.report_path`` names a file inside the container. When it is set, the log a
run is graded from is that file's text, read back after ``test_cmd`` exits: what the
command printed is not parsed, so a runner's console output cannot corrupt the report.
A command that wrote no file, or one with no test case in it, reported no test case. When
it is unset nothing changes: the log is the command's output, as before.

What the Docker CLI is asked to do is pinned here behind a scripted process runner; the
same calls against a real daemon are ``tests/test_docker_report_file_integration.py``.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import GitRepo
from hypothesis import given, settings
from hypothesis import strategies as st
from test_cli_eval import _seed_catalog_and_trees, _write_eval_yaml
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History
from test_docker import IMAGE as RUN_IMAGE
from test_docker import TREE, FakeProcess, raised
from test_eval_verdict import _IMAGE, _task

import assay.cli as cli
import assay.collect.registry as registry
from assay.catalog.store import FileCatalog
from assay.collect.validation import (
    Rejected,
    ReportFileMissing,
    RunnerInstallError,
    RunnerTimeout,
    Trees,
    Validated,
    run_tests,
    validate,
)
from assay.config import ConfigError
from assay.config.loader import load_config
from assay.docker import DockerTestRunner
from assay.eval import run as eval_run
from assay.eval.adapters.base import AgentReport, Invocation
from assay.eval.grader import BUILD_FAILURE, Grade, Grader
from assay.eval.sandbox.base import ExecResult
from assay.eval.store import EvalStore
from assay.eval.tasks import EvalTask, load_task
from assay.eval.types import GradingSpec
from assay.serde import from_json_dict, to_json_dict
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

BURST = "example.com/acme/burst"
RATE = "example.com/acme/rate"
BURST_TEST = f"{BURST}::TestLimit"
RATE_TEST = f"{RATE}::TestAdd"
REPORT_PATH = "/tmp/junit.xml"


def _junit(*cases: tuple[str, str]) -> str:
    """A JUnit document: one suite per case, the case passing or failing as given."""
    suites = []
    for test_id, status in cases:
        classname, _, name = test_id.partition("::")
        child = '<failure message="assert" type="">no</failure>' if status == "failed" else ""
        suites.append(
            f'<testsuite name="{classname}" tests="1" failures="{int(status == "failed")}">'
            f'<testcase classname="{classname}" name="{name}">{child}</testcase></testsuite>'
        )
    return "\n".join(suites) + "\n"


def _pytest(*cases: tuple[str, str]) -> str:
    return json.dumps({"tests": [{"nodeid": i, "outcome": s} for i, s in cases]})


PASSING = _junit((BURST_TEST, "passed"), (RATE_TEST, "passed"))
F2P_FAILING = _junit((BURST_TEST, "failed"), (RATE_TEST, "passed"))
# What the runner prints: its own output holds a report too, one that says both tests
# failed. Read instead of the file, it would grade the trial failed_tests.
NOISY_OUTPUT = (
    "compiling 47 packages...\n"
    + _junit((BURST_TEST, "failed"), (RATE_TEST, "failed"))
    + "\nfinished in 3.2s\n"
)
TIMEOUT = timedelta(minutes=7)
CMD = ("/bin/sh", "-c", "make test")


class _FileRunner:
    """A ``TestRunner`` whose command writes its report to a file and prints noise.

    Each call takes the next scripted ``(exit_code, file_text)``; a ``None`` text is a
    command that wrote no file. Asked for the file, the runner answers with its text, or
    raises :class:`ReportFileMissing`; asked for the output alone, it answers with the
    noise. Every call records the path it was asked for, ``None`` included.
    """

    __test__ = False

    def __init__(
        self, script: Sequence[tuple[int, str | None]], *, output: str = NOISY_OUTPUT
    ) -> None:
        self.script = list(script)
        self.output = output
        self.paths: list[str | None] = []

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        _ = (image_digest, tree, test_cmd, timeout)
        number = len(self.paths) + 1
        self.paths.append(report_path)
        assert number <= len(self.script), f"the runner was called {number} times"
        exit_code, text = self.script[number - 1]
        if report_path is None:
            return exit_code, self.output
        if on_output is not None:
            on_output(self.output)
        if text is None:
            raise ReportFileMissing(report_path, exit_code, self.output)
        return exit_code, text


def _task_with(report_path: str | None, parser: str = "junit_xml") -> EvalTask:
    return replace(
        _task(f2p=(BURST_TEST,), p2p=(RATE_TEST,)),
        test_cmd=CMD,
        log_parser=parser,
        report_path=report_path,
    )


def _graded(runner: _FileRunner, task: EvalTask, tmp_path: Path) -> Grade:
    """One graded run of an empty patch on a bare base tree."""
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    (base / "README.md").write_text("readme\n", encoding="utf-8")
    return Grader(runner=runner).grade(task, base, "", workdir=tmp_path / "g")


# --- the config -----------------------------------------------------------------------------


def _problems(tmp_path: Path, value: object) -> tuple[str, ...] | None:
    """The loader's refusals of a config whose one source sets ``report_path`` to
    ``value``; ``None`` when it loads."""
    path = tmp_path / f"collector-{abs(hash(repr(value)))}.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "collector_version": "0.1.0",
                "catalog": f"file://{tmp_path / 'catalog'}",
                "sources": [source_entry("a", "acme/widget", environment={"report_path": value})],
            }
        ),
        encoding="utf-8",
    )
    try:
        load_config(path)
    except ConfigError as error:
        return error.problems
    return None


def _loaded(tmp_path: Path, value: object) -> Any:
    """The source's environment with ``report_path`` set to ``value``; a refusal fails."""
    problems = _problems(tmp_path, value)
    assert problems is None, f"report_path {value!r} was refused: {problems}"
    return load_config(tmp_path / f"collector-{abs(hash(repr(value)))}.yaml").sources[0].environment


def _refusal(tmp_path: Path, value: object) -> tuple[str, ...] | None:
    """The refusals of ``value`` as ``report_path``; ``None`` when it was accepted."""
    return _problems(tmp_path, value)


MESSAGE = (
    "sources[0].environment.report_path: expected an absolute path in the container, "
    "outside /work, with no '..' and no control character"
)


def test_a_source_may_name_the_file_its_test_command_writes_its_report_to(tmp_path: Path) -> None:
    assert _loaded(tmp_path, REPORT_PATH).report_path == REPORT_PATH


def test_a_source_that_names_no_file_has_none(tmp_path: Path) -> None:
    assert _loaded(tmp_path, None).report_path is None


# The ids are spelled out, though the values could stand for themselves: three of them hold a
# control character, and a node id holding one cannot be selected by name in a process that
# collected the suite before, as a mutation worker does. The three are a NUL, a newline and
# a delete, in that order.
@pytest.mark.parametrize(
    "value",
    [
        "junit.xml",
        "tmp/junit.xml",
        "",
        "/work/junit.xml",
        "/work/target/surefire-reports/junit.xml",
        "/work",
        "/work/",
        "//work/junit.xml",
        "/tmp/../work/junit.xml",
        "/reports/../junit.xml",
        "/tmp/\x00junit.xml",
        "/tmp/ju\nnit.xml",
        "/tmp/ju\x7fnit.xml",
    ],
    ids=[
        "bare",
        "relative",
        "empty",
        "in-the-tree",
        "in-a-directory-of-the-tree",
        "the-tree",
        "the-tree-with-a-slash",
        "doubled-slash",
        "climbing-into-the-tree",
        "climbing-out-of-the-tree",
        "with-a-nul",
        "with-a-newline",
        "with-a-delete",
    ],
)
def test_a_report_path_that_is_no_file_outside_the_tree_is_refused_with_one_line(
    tmp_path: Path, value: object
) -> None:
    assert _refusal(tmp_path, value) == (MESSAGE,), value


@pytest.mark.parametrize(
    "path",
    [
        "/tmp/junit.xml",
        "/reports/junit.xml",
        "/work-reports/junit.xml",
        "/WORK/junit.xml",
        "/tmp/./junit.xml",
        "/tmp/reports//junit.xml",
        "/tmp/-junit.xml",
        "/tmp/ju nit.xml",
        "/opt/assay/report éü.xml",
    ],
)
def test_each_way_of_naming_a_file_outside_the_tree_is_taken_as_written(
    tmp_path: Path, path: str
) -> None:
    assert _loaded(tmp_path, path).report_path == path, path


@pytest.mark.parametrize("value", [12, ["/tmp/junit.xml"], {"path": "/tmp/junit.xml"}, True])
def test_a_report_path_that_is_not_a_string_is_refused_as_such(
    tmp_path: Path, value: object
) -> None:
    assert _refusal(tmp_path, value) == (
        "sources[0].environment.report_path: expected a string",
    ), value


def _names_a_file_outside_the_tree(text: str) -> bool:
    """The law, apart from the code: absolute, printable, no climb, and its first
    directory is not the tree the runner mounts."""
    parts = [part for part in text.split("/") if part]
    printable = all(ord(char) >= 32 and char != "\x7f" for char in text)
    return text.startswith("/") and printable and ".." not in parts and parts[:1] != ["work"]


# A report path built as one is written: pieces joined by slashes, behind no slash, one or
# two, with the tree's own directory, a climb, an empty piece and control characters among
# the pieces, so that both sides of the law are generated and not only the refusals.
_PIECES = st.one_of(
    st.sampled_from(
        [
            "work",
            "WORK",
            "..",
            ".",
            "tmp",
            "reports",
            "junit.xml",
            "-x",
            "a b",
            "ju\x7fit",
            "\x00",
            "\n",
        ]
    ),
    st.text(alphabet=st.characters(codec="utf-8"), max_size=6),
)
_PATHS = st.builds(
    lambda lead, parts: lead + "/".join(parts),
    st.sampled_from(["", "/", "//"]),
    st.lists(_PIECES, min_size=1, max_size=5),
)


@settings(deadline=None, max_examples=300)
@given(text=_PATHS)
def test_whatever_is_written_as_report_path_it_loads_by_the_rule_and_never_otherwise(
    text: str,
) -> None:
    """Fuzz: any path-like text as ``report_path``. It loads with exactly that path when
    it names a file outside the mounted tree by the law above, and is refused with the
    one line otherwise; no text is changed on the way and none crashes the loader.

    Kills, in ``config/schema.py``, every one of the 22 mutants of
    ``_names_a_file_outside_the_tree``, each by a failing assertion: a test dropped or
    flipped (absolute, control character, ``..``, the first directory being ``work``), a
    boundary moved, or a literal altered.
    """
    tmp_path = Path(tempfile.mkdtemp(prefix="report-path-"))
    try:
        if _names_a_file_outside_the_tree(text):
            assert _loaded(tmp_path, text).report_path == text, repr(text)
        else:
            assert _refusal(tmp_path, text) == (MESSAGE,), repr(text)
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_a_very_long_report_path_is_taken_as_written(tmp_path: Path) -> None:
    path = "/tmp/" + "a" * 100_000 + ".xml"
    assert _loaded(tmp_path, path).report_path == path


# --- the record and the task ----------------------------------------------------------------


def test_the_whole_collect_through_the_cli_grades_from_the_file_and_keeps_the_path_on_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    history = History(git_repo)
    history.land(1)
    test = "tests/test_n1.py::test_it"
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/widget", environment={"report_path": REPORT_PATH})],
    )
    fake_providers(monkeypatch, {"a": history.source})
    runner = _FileRunner(
        [(0, ""), *[(1, _pytest((test, "failed")))] * 3, *[(0, _pytest((test, "passed")))] * 3]
    )
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    assert cli.main(["collect", "--config", str(config)]) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/widget:1")
        assert record is not None, "the pull left no record"
        assert record.environment.report_path == REPORT_PATH, record.environment
        assert load_task(catalog, record).report_path == REPORT_PATH
    # The smoke run asks for no file; every pre-fix and post-fix run asks for the one named.
    assert runner.paths == [None, *[REPORT_PATH] * 6], runner.paths


def test_a_record_written_before_a_report_path_existed_loads_with_none(tmp_path: Path) -> None:
    cat_dir, _trees = _seed_catalog_and_trees(tmp_path, n_tasks=1)
    with FileCatalog(cat_dir) as catalog:
        record = catalog.get_record("github:org/repo:1")
        assert record is not None
    stored = to_json_dict(record)
    assert stored["environment"].pop("report_path") is None

    loaded = from_json_dict(type(record), stored)

    assert loaded.environment.report_path is None
    assert load_task(FileCatalog(cat_dir), loaded).report_path is None


# --- a graded trial -------------------------------------------------------------------------


def test_the_report_is_read_from_the_file_and_the_output_is_not_parsed(tmp_path: Path) -> None:
    runner = _FileRunner([(0, PASSING)])
    grade = _graded(runner, _task_with(REPORT_PATH), tmp_path)

    assert runner.paths == [REPORT_PATH]
    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.error_code)
    assert sorted(grade.passed_tests) == [BURST_TEST, RATE_TEST], grade.passed_tests
    assert grade.failed_tests == (), grade.failed_tests
    assert grade.log == PASSING, grade.log


@pytest.mark.parametrize(
    ("parser", "file_text"),
    [
        ("junit_xml", PASSING),
        ("pytest_json", _pytest((BURST_TEST, "passed"), (RATE_TEST, "passed"))),
    ],
)
def test_the_file_is_read_with_the_parsers_the_environment_names(
    tmp_path: Path, parser: str, file_text: str
) -> None:
    grade = _graded(_FileRunner([(0, file_text)]), _task_with(REPORT_PATH, parser), tmp_path)

    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.error_code)
    assert sorted(grade.passed_tests) == [BURST_TEST, RATE_TEST], grade.passed_tests


@pytest.mark.parametrize("exit_code", [0, 1, 137])
def test_a_command_that_wrote_no_report_file_is_invalid_with_the_path_in_the_reason(
    tmp_path: Path, exit_code: int
) -> None:
    grade = _graded(_FileRunner([(exit_code, None)]), _task_with(REPORT_PATH), tmp_path)

    assert grade.outcome is Outcome.INVALID, (grade.outcome, grade.error_code)
    assert grade.error_code == BUILD_FAILURE, grade.error_code
    assert grade.exit_code == exit_code, grade.exit_code
    # The reason names the path and leads the log; what the command printed follows.
    assert grade.log == (
        f"assay: build failure (exit code {exit_code}): "
        f"the test command wrote no report file at {REPORT_PATH}\n{NOISY_OUTPUT}"
    ), grade.log


def test_a_grade_for_a_missing_report_file_carries_the_task_s_counts_and_no_tests(
    tmp_path: Path,
) -> None:
    task = _task_with(REPORT_PATH)
    grade = _graded(_FileRunner([(1, None)]), task, tmp_path)

    assert (grade.f2p_passed, grade.f2p_total) == (0, len(task.fail_to_pass)), grade
    assert (grade.p2p_passed, grade.p2p_total) == (0, len(task.pass_to_pass)), grade
    assert (grade.passed_tests, grade.failed_tests) == ((), ()), grade


def test_a_missing_report_file_in_one_run_leaves_the_runs_after_it_made(tmp_path: Path) -> None:
    # A run that wrote no report is graded invalid and is not retried. The next run of the
    # patch is made all the same, and its verdict stands beside that one.
    runner = _FileRunner([(1, None), (0, PASSING)])
    base = tmp_path / "base"
    base.mkdir()
    (base / "README.md").write_text("readme\n", encoding="utf-8")

    grade = Grader(runner, config=GradingSpec(runs=2, infra_retries=0)).grade(
        _task_with(REPORT_PATH), base, "", workdir=tmp_path / "g"
    )

    assert runner.paths == [REPORT_PATH, REPORT_PATH], runner.paths
    assert grade.outcome is Outcome.INVALID, (grade.outcome, grade.error_code)
    assert grade.flags == ("grade_unstable",), grade.flags


@pytest.mark.parametrize("empty", ["", "  \n"])
def test_an_empty_report_file_is_invalid_as_a_run_that_reported_no_test_case(
    tmp_path: Path, empty: str
) -> None:
    grade = _graded(_FileRunner([(0, empty)]), _task_with(REPORT_PATH), tmp_path)

    assert grade.outcome is Outcome.INVALID, (grade.outcome, grade.error_code)
    assert grade.error_code == BUILD_FAILURE, grade.error_code
    assert grade.log == (
        f"assay: build failure (exit code 0): no JUnit XML report was found in the log\n{empty}"
    ), grade.log


def test_a_report_file_that_holds_no_test_case_is_invalid_too(tmp_path: Path) -> None:
    grade = _graded(
        _FileRunner([(0, '<testsuites name="jest tests" tests="0"/>\n')]),
        _task_with(REPORT_PATH),
        tmp_path,
    )

    assert (grade.outcome, grade.error_code) == (Outcome.INVALID, BUILD_FAILURE)
    assert grade.log.startswith(
        "assay: build failure (exit code 0): the JUnit XML report holds no test cases\n"
    ), grade.log


def test_a_report_file_whose_report_is_refused_is_an_unparseable_report(tmp_path: Path) -> None:
    refused = '<!DOCTYPE testsuite SYSTEM "file:///etc/passwd">\n' + PASSING
    grade = _graded(_FileRunner([(1, refused)]), _task_with(REPORT_PATH), tmp_path)

    assert grade.outcome is Outcome.INVALID, grade.outcome
    assert grade.error_code == "unparseable_report", grade.error_code
    assert grade.log == refused, grade.log


@pytest.mark.parametrize(
    ("exit_code", "file_text", "outcome", "error_code"),
    [
        (0, F2P_FAILING, Outcome.FAILED_TESTS, None),
        (3, PASSING, Outcome.INVALID, "exit_status_disagrees"),
    ],
)
def test_the_exit_code_plays_the_same_part_in_the_verdict_of_a_report_read_from_a_file(
    tmp_path: Path, exit_code: int, file_text: str, outcome: Outcome, error_code: str | None
) -> None:
    grade = _graded(_FileRunner([(exit_code, file_text)]), _task_with(REPORT_PATH), tmp_path)

    assert (grade.outcome, grade.error_code) == (outcome, error_code), (
        grade.outcome,
        grade.error_code,
    )


def test_without_a_report_path_the_output_is_parsed_as_before(tmp_path: Path) -> None:
    runner = _FileRunner([(0, None)], output=PASSING)
    grade = _graded(runner, _task_with(None), tmp_path)
    assert runner.paths == [None]
    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.error_code)
    assert grade.log == PASSING, grade.log

    # And the output's own word still decides the grade.
    runner = _FileRunner([(0, None)], output=F2P_FAILING)
    grade = _graded(runner, _task_with(None), tmp_path)
    assert grade.outcome is Outcome.FAILED_TESTS, (grade.outcome, grade.error_code)
    assert grade.failed_tests == (BURST_TEST,), grade.failed_tests


def test_a_run_that_reports_no_test_case_on_stdout_is_still_a_build_failure(tmp_path: Path) -> None:
    runner = _FileRunner([(0, None)], output="")
    grade = _graded(runner, _task_with(None), tmp_path)

    assert (grade.outcome, grade.error_code) == (Outcome.INVALID, BUILD_FAILURE)


def test_the_whole_eval_run_through_the_cli_grades_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, trees = _seed_catalog_and_trees(tmp_path, n_tasks=1)
    f2p, p2p = "tests/test_app.py::test_f2p", "tests/test_app.py::test_p2p"
    with FileCatalog(cat_dir) as catalog:
        record = catalog.get_record("github:org/repo:1")
        assert record is not None
        catalog.upsert_record(
            replace(
                record,
                environment=replace(record.environment, report_path=REPORT_PATH),
            )
        )
    config = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")
    file_report = _pytest((f2p, "passed"), (p2p, "passed"))

    class _SilentAdapter(FakeAdapter):
        def invocation(self, ctx: Any) -> Invocation:
            return Invocation(argv=("/bin/agent",), env={}, stdin=None, files={})

        def report(self, ctx: Any, result: Any) -> AgentReport:
            return AgentReport(usage=None, events=(), crashed=False)

    runner = _FileRunner([(0, file_report)], output=_pytest((f2p, "failed"), (p2p, "failed")))
    monkeypatch.setattr(
        eval_run,
        "_CLI_SANDBOX_FACTORY",
        lambda c: FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
    )
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", lambda c: trees)
    monkeypatch.setattr(eval_run, "_CLI_GRADER_FACTORY", lambda c: Grader(runner=runner))
    monkeypatch.setattr(eval_run, "_CLI_ADAPTER_FACTORY", lambda spec: _SilentAdapter(spec))

    assert cli.main(["eval", "run", "--config", str(config)]) == 0
    printed = capsys.readouterr().out
    run_id = re.search(r"run_id: (\S+)", printed)
    assert run_id is not None, printed

    with FileCatalog(cat_dir) as catalog:
        (trial,) = EvalStore(catalog).trials(run_id.group(1))
        assert (trial.outcome, trial.error_code) == ("passed", None), (
            trial.outcome,
            trial.error_code,
        )
    assert runner.paths == [REPORT_PATH], runner.paths


# --- a candidate ----------------------------------------------------------------------------


TREES = Trees(Path("/trees/a"), Path("/trees/b"), Path("/trees/c"))


def test_a_validation_reads_its_pre_fix_and_post_fix_runs_from_the_file() -> None:
    runner = _FileRunner([(0, ""), *[(1, F2P_FAILING)] * 3, *[(0, PASSING)] * 3])

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=3,
        log_parser="junit_xml",
        report_path=REPORT_PATH,
    )

    assert isinstance(outcome, Validated), outcome
    assert outcome.fail_to_pass == (BURST_TEST,), outcome.fail_to_pass
    assert outcome.pass_to_pass == (RATE_TEST,), outcome.pass_to_pass
    assert runner.paths == [None, *[REPORT_PATH] * 6], runner.paths


@pytest.mark.parametrize(
    ("script", "step", "calls"),
    [
        ([(0, ""), (0, None), *[(1, F2P_FAILING)] * 2], "B", 4),
        ([(0, ""), *[(1, F2P_FAILING)] * 3, (0, None), *[(0, PASSING)] * 2], "C", 7),
    ],
)
def test_a_validation_run_whose_command_wrote_no_report_file_rejects_as_a_build_failure_naming_it(
    script: list[tuple[int, str | None]], step: str, calls: int
) -> None:
    runner = _FileRunner(script)

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=3,
        log_parser="junit_xml",
        report_path=REPORT_PATH,
    )

    assert isinstance(outcome, Rejected), outcome
    assert (outcome.code, outcome.step, outcome.detail) == (
        BUILD_FAILURE,
        step,
        f"the test command wrote no report file at {REPORT_PATH}",
    ), outcome
    assert len(runner.paths) == calls, "the runs still to come in the state are made first"


def test_a_validation_run_whose_report_file_is_empty_rejects_as_a_run_that_reported_no_case() -> (
    None
):
    runner = _FileRunner([(0, ""), (0, ""), *[(1, F2P_FAILING)] * 2])

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=3,
        log_parser="junit_xml",
        report_path=REPORT_PATH,
    )

    assert isinstance(outcome, Rejected), outcome
    assert (outcome.code, outcome.step, outcome.detail) == (
        BUILD_FAILURE,
        "B",
        "no JUnit XML report was found in the log",
    ), outcome


def test_without_a_report_path_a_validation_reads_the_output_as_before() -> None:
    test = "tests/test_n1.py::test_it"
    runner = FakeTestRunner(
        [(0, ""), *[(1, _pytest((test, "failed")))] * 3, *[(0, _pytest((test, "passed")))] * 3]
    )

    outcome = validate(
        runner,  # type: ignore[arg-type]
        image_digest=_IMAGE,
        trees=TREES,
        test_cmd=CMD,
        timeout=TIMEOUT,
        flake_runs=3,
        log_parser="pytest_json",
    )

    assert isinstance(outcome, Validated), outcome
    assert len(runner.calls) == 7


class _Seen:
    """A runner that notes every argument of a call and answers nothing of note."""

    __test__ = False

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        self.calls.append((image_digest, tree, test_cmd, timeout, report_path, on_output))
        return (0, "")


def test_a_runner_asked_for_a_report_file_is_given_the_run_as_any_other_run() -> None:
    seen = _Seen()

    assert run_tests(seen, RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT, REPORT_PATH) == (0, "")
    assert run_tests(seen, RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT) == (0, "")

    # A runner asked for a report file is handed `on_output` beside the path, as a run
    # without one hands the log to it: the log-keeping's contract with every runner.
    assert seen.calls == [
        (RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT, REPORT_PATH, None),
        (RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT, None, None),
    ], seen.calls


def test_a_runner_asked_for_a_report_file_is_handed_the_keeper_of_the_printed_log() -> None:
    seen = _Seen()
    kept: list[str] = []

    run = run_tests(
        seen, RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT, REPORT_PATH, on_output=kept.append
    )

    assert run == (0, "")
    assert seen.calls == [(RUN_IMAGE, TREES.with_tests, CMD, TIMEOUT, REPORT_PATH, kept.append)]


# --- the Docker runner's calls --------------------------------------------------------------


def _docker_cp_stream(name: str, text: str) -> str:
    """What ``docker cp <container>:<path> -`` prints for a file holding ``text``: the
    tar archive of that one file (measured against a real daemon)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(name)
        info.size = len(text.encode("utf-8"))
        info.mtime = 0
        archive.addfile(info, io.BytesIO(text.encode("utf-8")))
    return buffer.getvalue().decode("utf-8")


def _name_of(run_argv: tuple[str, ...]) -> str:
    return run_argv[run_argv.index("--name") + 1]


def test_with_a_report_path_the_container_is_kept_until_its_file_is_copied_out() -> None:
    process = FakeProcess(
        [
            (3, "noise", "warnings"),
            (0, _docker_cp_stream("junit.xml", PASSING), ""),
            (0, "", ""),
        ]
    )

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
    )

    assert len(process.calls) == 3, f"expected the run, the copy and the remove: {process.calls}"
    run, copy, remove = process.calls
    assert run.argv[:2] == ("docker", "run") and "--rm" not in run.argv, run.argv
    name = _name_of(run.argv)
    assert copy.argv == ("docker", "cp", f"{name}:{REPORT_PATH}", "-"), copy.argv
    assert copy.timeout == 60.0, copy.timeout
    assert remove.argv == ("docker", "rm", "-f", name), remove.argv
    assert (code, log) == (3, PASSING)


def test_an_empty_report_file_is_read_as_an_empty_log() -> None:
    process = FakeProcess([(0, "", ""), (0, _docker_cp_stream("junit.xml", ""), ""), (0, "", "")])

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
    )

    assert (code, log) == (0, "")


def test_the_runner_hands_back_what_the_command_printed_beside_the_file() -> None:
    # What the command printed is not the log, which is the file's text; a rejection keeps
    # both, so the runner tells what it printed to whoever asks.
    process = FakeProcess(
        [
            (0, "compiling...\n", "npm ERR! could not find a passwd entry\n"),
            (0, _docker_cp_stream("junit.xml", PASSING), ""),
            (0, "", ""),
        ]
    )
    seen: list[str] = []

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH, on_output=seen.append
    )

    assert (code, log) == (0, PASSING)
    assert seen == ["compiling...\n\nnpm ERR! could not find a passwd entry\n"]


def test_whoever_asks_for_no_file_is_told_nothing_by_the_runner() -> None:
    # Without a report file the log is what the command printed: there is nothing else to tell.
    process = FakeProcess([(0, "dots", "warnings")])
    seen: list[str] = []

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, on_output=seen.append
    )

    assert (code, log) == (0, "dots\nwarnings")
    assert seen == []


@pytest.mark.parametrize(
    ("over", "kept"),
    [
        (
            subprocess.TimeoutExpired(
                "docker run", 420.0, output=b"test_one PASSED\n", stderr=b"a warning\n"
            ),
            "test_one PASSED\n\na warning\n",
        ),
        (subprocess.TimeoutExpired("docker run", 420.0), ""),
    ],
    ids=["printed", "nothing"],
)
def test_a_run_over_its_time_box_carries_what_the_command_printed_before_the_kill(
    over: Exception, kept: str
) -> None:
    process = FakeProcess([over, (0, "", ""), (0, "", "")])

    error = raised(
        lambda: DockerTestRunner(process=process).run(RUN_IMAGE, TREE, CMD, TIMEOUT),
        RunnerTimeout,
    )

    assert isinstance(error, RunnerTimeout)
    assert error.output == kept


def test_a_command_that_wrote_no_report_file_is_a_missing_report_and_the_container_is_removed() -> (
    None
):
    process = FakeProcess(
        [
            (0, "noise", ""),
            (
                1,
                "",
                "Error response from daemon: Could not find the file /tmp/junit.xml "
                "in container assay-x",
            ),
            (0, "", ""),
        ]
    )
    runner = DockerTestRunner(process=process)

    error = raised(
        lambda: runner.run(RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH),
        ReportFileMissing,
    )
    assert isinstance(error, ReportFileMissing)
    assert error.path == REPORT_PATH
    assert error.exit_code == 0
    assert error.log == "noise\n", error.log
    assert str(error) == f"the test command wrote no report file at {REPORT_PATH}"
    assert len(process.calls) == 3, process.calls
    assert process.calls[-1].argv == ("docker", "rm", "-f", _name_of(process.calls[0].argv))


def test_a_report_path_under_a_dash_is_never_an_option_to_the_docker_cli() -> None:
    process = FakeProcess([(0, "", ""), (0, _docker_cp_stream("-x", PASSING), ""), (0, "", "")])

    DockerTestRunner(process=process).run(RUN_IMAGE, TREE, CMD, TIMEOUT, report_path="/tmp/-x")

    assert len(process.calls) == 3, f"expected the run, the copy and the remove: {process.calls}"
    (run, copy, _remove) = process.calls
    assert copy.argv[1:3] == ("cp", f"{_name_of(run.argv)}:/tmp/-x"), copy.argv


def test_exit_125_of_the_run_reads_no_file_and_still_removes_the_container() -> None:
    process = FakeProcess(
        [(125, "", "docker: Error response from daemon: no such image"), (0, "", "")]
    )

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
    )

    assert code == 125
    assert [call.argv[1] for call in process.calls] == ["run", "rm"], process.calls


def test_a_run_over_its_time_box_with_a_report_path_kills_and_removes_as_before() -> None:
    process = FakeProcess(
        [subprocess.TimeoutExpired("docker run", 420.0), (0, "", ""), (0, "", "")]
    )

    raised(
        lambda: DockerTestRunner(process=process).run(
            RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
        ),
        RunnerTimeout,
    )

    assert [call.argv[1] for call in process.calls] == ["run", "kill", "rm"], process.calls


@pytest.mark.parametrize(
    ("trouble", "expected"),
    [
        (OSError("no docker"), RunnerInstallError),
        (subprocess.TimeoutExpired("docker cp", 60.0), RunnerTimeout),
    ],
)
def test_a_copy_that_fails_is_raised_and_the_container_is_removed(
    trouble: Exception, expected: type[Exception]
) -> None:
    process = FakeProcess([(0, "noise", ""), trouble, (0, "", "")])
    runner = DockerTestRunner(process=process)

    raised(lambda: runner.run(RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH), expected)

    assert process.calls[-1].argv[:3] == ("docker", "rm", "-f"), process.calls[-1].argv


def test_without_a_report_path_the_container_is_removed_by_docker_itself() -> None:
    process = FakeProcess([(0, "noise", "")])

    DockerTestRunner(process=process).run(RUN_IMAGE, TREE, CMD, TIMEOUT)

    assert len(process.calls) == 1, process.calls
    assert "--rm" in process.calls[0].argv


def test_the_remove_of_a_kept_container_has_its_own_time_box() -> None:
    process = FakeProcess(
        [(0, "", ""), (0, _docker_cp_stream("junit.xml", PASSING), ""), (0, "", "")]
    )

    DockerTestRunner(process=process).run(RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH)

    # A cleanup the daemon sits on is not waited out: the answer of the run is at hand.
    assert process.calls[-1].timeout == 10.0, process.calls[-1]


def test_exit_125_of_the_run_keeps_what_was_printed_joined_by_a_newline() -> None:
    process = FakeProcess([(125, "docker: permission denied", "see the daemon log"), (0, "", "")])

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
    )

    assert (code, log) == (125, "docker: permission denied\nsee the daemon log")


def test_a_report_file_ending_in_an_x_is_read_to_its_last_character() -> None:
    # The archive pads a short member with NULs to its block. The padding goes, and
    # nothing else does: an X is no padding.
    process = FakeProcess([(0, "", ""), (0, _docker_cp_stream("junit.xml", "X"), ""), (0, "", "")])

    code, log = DockerTestRunner(process=process).run(
        RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
    )

    assert (code, log) == (0, "X")


@pytest.mark.parametrize(
    ("trouble", "kind", "words"),
    [
        (
            subprocess.TimeoutExpired("docker cp", 60.0),
            RunnerTimeout,
            "the report file /tmp/junit.xml was not read back within 60s; "
            "container {name} was removed",
        ),
        (
            OSError("no docker"),
            RunnerInstallError,
            "the docker CLI could not be started: no docker",
        ),
    ],
)
def test_a_copy_that_fails_says_what_kept_the_report_from_being_read(
    trouble: Exception, kind: type[Exception], words: str
) -> None:
    process = FakeProcess([(0, "", ""), trouble, (0, "", "")])
    runner = DockerTestRunner(process=process)

    error = raised(lambda: runner.run(RUN_IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH), kind)

    assert isinstance(error, kind)
    assert str(error) == words.format(name=_name_of(process.calls[0].argv)), str(error)
