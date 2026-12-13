"""The Docker runner reading a run's report back from a file, against a real daemon.

Opt-in (``pytest -m integration``), and skipped, saying why, when the docker CLI cannot
reach its daemon — where every test is to run (CI's Docker job), that skip fails the run.
The image is ``python:3.11-slim`` pinned by the digest the daemon itself reports, taken
as ``tests/test_docker_integration.py`` takes it. Each test command is a ``python -c`` one
that prints a runner's noisy output, writes a report where ``report_path`` says and exits
as the test chose. The calls the runner makes are kept by wrapping the real process
runner, so the container's name is known and its removal can be checked on the daemon.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from test_docker_integration import docker_ready, pinned_reference
from test_eval_verdict import _task

from assay.collect.validation import ReportFileMissing, RunnerTimeout
from assay.docker import DockerTestRunner, subprocess_runner
from assay.eval.grader import Grader
from assay.eval.tasks import EvalTask
from assay.types import Outcome

REPORT_PATH = "/tmp/junit.xml"
TIMEOUT = timedelta(minutes=5)
BURST_TEST = "example.com/acme/burst::TestLimit"
RATE_TEST = "example.com/acme/rate::TestAdd"


def _junit(*cases: tuple[str, str]) -> str:
    suites = []
    for test_id, status in cases:
        classname, _, name = test_id.partition("::")
        child = '<failure message="assert" type="">no</failure>' if status == "failed" else ""
        suites.append(
            f'<testsuite name="{classname}" tests="1" failures="{int(status == "failed")}">'
            f'<testcase classname="{classname}" name="{name}">{child}</testcase></testsuite>'
        )
    return "\n".join(suites) + "\n"


PASSING = _junit((BURST_TEST, "passed"), (RATE_TEST, "passed"))
# What the command prints holds a report too, one that says both tests failed: read
# instead of the file, it would grade the trial failed_tests.
NOISE = (
    "compiling 47 packages...\n"
    + _junit((BURST_TEST, "failed"), (RATE_TEST, "failed"))
    + "\nfinished in 3.2s\n"
)


def _command(report: bytes | None, *, exit_code: int = 0, noise: str = NOISE) -> tuple[str, ...]:
    """A test command that prints ``noise``, writes ``report`` (as bytes, so one that is
    not UTF-8 can be asked for) to the report file when one is given, and exits with
    ``exit_code``."""
    lines = ["import sys", f"sys.stdout.write({noise!r})", f"sys.exit({exit_code})"]
    if report is not None:
        lines.insert(2, f"open({REPORT_PATH!r}, 'wb').write({report!r})")
    return ("python", "-c", "\n".join(lines))


class _Recording:
    """The real process runner, keeping every argv it is handed."""

    __test__ = False

    def __init__(self) -> None:
        self.argvs: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        self.argvs.append(tuple(argv))
        return subprocess_runner(argv, env, timeout)


def _container(recording: _Recording) -> str:
    """The name the runner gave the container of its first call."""
    run = recording.argvs[0]
    return run[run.index("--name") + 1]


def _gone(name: str) -> bool:
    """Whether the daemon holds no container of that name."""
    done = subprocess.run(["docker", "inspect", name], capture_output=True, check=False)
    return done.returncode != 0


def _task_on(image: str) -> EvalTask:
    return replace(
        _task(f2p=(BURST_TEST,), p2p=(RATE_TEST,)),
        image=image,
        test_cmd=_command(PASSING.encode("utf-8")),
        log_parser="junit_xml",
        report_path=REPORT_PATH,
    )


@pytest.fixture(scope="module")
def image() -> str:
    """``python@sha256:<digest>`` as the daemon itself reports it."""
    return pinned_reference()


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_the_log_is_the_files_text_and_not_what_the_command_printed(
    tmp_path: Path, image: str
) -> None:
    recording = _Recording()

    code, log = DockerTestRunner(process=recording, harden=True).run(
        image,
        tmp_path,
        _command(PASSING.encode("utf-8"), exit_code=3),
        TIMEOUT,
        report_path=REPORT_PATH,
    )

    assert (code, log) == (3, PASSING), (code, log[:400])
    assert "compiling" not in log, log[:400]
    name = _container(recording)
    assert [argv[1] for argv in recording.argvs] == ["run", "cp", "rm"], recording.argvs
    assert recording.argvs[1] == ("docker", "cp", f"{name}:{REPORT_PATH}", "-"), recording.argvs[1]
    assert _gone(name), f"container {name} is still on the daemon"


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_an_empty_report_file_is_an_empty_log(tmp_path: Path, image: str) -> None:
    recording = _Recording()

    code, log = DockerTestRunner(process=recording, harden=True).run(
        image, tmp_path, _command(b""), TIMEOUT, report_path=REPORT_PATH
    )

    assert (code, log) == (0, ""), (code, log)
    assert _gone(_container(recording))


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_command_that_wrote_no_report_file_raises_missing_naming_it(
    tmp_path: Path, image: str
) -> None:
    recording = _Recording()
    runner = DockerTestRunner(process=recording, harden=True)

    with pytest.raises(ReportFileMissing) as missing:
        runner.run(image, tmp_path, _command(None, exit_code=1), TIMEOUT, report_path=REPORT_PATH)

    error = missing.value
    assert error.path == REPORT_PATH
    assert error.exit_code == 1
    assert error.log.strip() == NOISE.strip(), error.log[:400]
    assert str(error) == f"the test command wrote no report file at {REPORT_PATH}"
    assert _gone(_container(recording)), "the container of a run without its file stayed"


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_report_an_earlier_run_left_behind_is_never_read(tmp_path: Path, image: str) -> None:
    # The first run writes the report; the second, in a container of its own, writes
    # none — and answers with the first run's nothing. Nor is a report planted in the
    # tree read: the tree is mounted, the report file is not in it.
    runner = DockerTestRunner(harden=True)
    (tmp_path / "junit.xml").write_text(PASSING, encoding="utf-8")

    code, _ = runner.run(
        image, tmp_path, _command(PASSING.encode("utf-8")), TIMEOUT, report_path=REPORT_PATH
    )
    assert code == 0
    with pytest.raises(ReportFileMissing):
        runner.run(image, tmp_path, _command(None), TIMEOUT, report_path=REPORT_PATH)


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_report_file_that_is_not_utf8_is_read_with_its_bad_bytes_replaced(
    tmp_path: Path, image: str
) -> None:
    # The runner decodes as the output is decoded; a report in another encoding is
    # lossy by the same rule, and never an error.
    latin1 = (
        '<testsuite name="example.com/acme/caf\xe9">'
        '<testcase classname="a" name="b"/></testsuite>\n'
    )
    recording = _Recording()

    _code, log = DockerTestRunner(process=recording, harden=True).run(
        image, tmp_path, _command(latin1.encode("latin-1")), TIMEOUT, report_path=REPORT_PATH
    )

    assert log == latin1.encode("latin-1").decode("utf-8", errors="replace"), log
    assert "\ufffd" in log, log


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_run_over_its_time_box_with_a_report_path_is_killed_and_its_container_removed(
    tmp_path: Path, image: str
) -> None:
    recording = _Recording()
    runner = DockerTestRunner(process=recording, harden=True)
    sleep = ("python", "-c", "import time; time.sleep(120)")

    with pytest.raises(RunnerTimeout):
        runner.run(image, tmp_path, sleep, timedelta(seconds=3), report_path=REPORT_PATH)

    assert [argv[1] for argv in recording.argvs] == ["run", "kill", "rm"], recording.argvs
    assert _gone(_container(recording)), "the container of a run over its time box stayed"


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_a_grade_through_the_grader_is_made_from_the_file(tmp_path: Path, image: str) -> None:
    base = tmp_path / "base"
    base.mkdir()
    (base / "README.md").write_text("readme\n", encoding="utf-8")

    grade = Grader(process=_Recording()).grade(
        _task_on(image), base, "", workdir=tmp_path / "grade"
    )

    assert grade.outcome is Outcome.PASSED, (grade.outcome, grade.error_code, grade.log[:400])
    assert sorted(grade.passed_tests) == [BURST_TEST, RATE_TEST], grade.passed_tests
    assert grade.log == PASSING, grade.log[:400]
