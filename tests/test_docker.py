"""The docker ``TestRunner`` behind a fake process runner (COLLECTOR 5.4, 5.5)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from assay.collect.validation import (
    RunnerInstallError,
    RunnerTimeout,
    TestRunner,
    Trees,
    Validated,
    validate,
)
from assay.docker import (
    DockerTestRunner,
    build_image,
    freeze_output,
    image_present,
    overlay_install,
    resolve_image_digest,
    subprocess_runner,
)
from assay.parsers.pytest_json import TestStatus, UnparseableLog, parse

TIMEOUT = timedelta(minutes=15)
DIGEST = "sha256:" + "5c9d" * 16
TAG = "assay-payments-core-setup"
OTHER = "sha256:" + "ee07" * 16
IMAGE = "registry.invalid/acme/payments-core@" + DIGEST
TREE = Path("/trees/candidate")
OVERLAY = ("pip", "install", "-e", ".")


def raised(call: Callable[[], object], kind: type[BaseException]) -> BaseException:
    """The exception ``call`` raises, so a missing raise is an assertion failure."""
    try:
        call()
    except BaseException as error:
        assert type(error) is kind, error
        return error
    pytest.fail(f"expected {kind.__name__}, nothing was raised")


@dataclass(frozen=True)
class ProcessCall:
    """One docker CLI call the code under test made: its argv, env and time box."""

    argv: tuple[str, ...]
    env: dict[str, str]
    timeout: float


class FakeProcess:
    """A scripted process runner: records every call, answers with the next script item.

    An item is a ``(code, stdout, stderr)`` answer or an exception to raise; a call
    past the script's end fails loudly, so a test sees any docker call it did not
    script — including calls a timeout was supposed to make.
    """

    __test__ = False

    def __init__(self, script: Iterable[tuple[int, str, str] | Exception]) -> None:
        self.script = list(script)
        self.calls: list[ProcessCall] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        number = len(self.calls) + 1
        self.calls.append(ProcessCall(tuple(argv), dict(env), timeout))
        if number > len(self.script):
            raise AssertionError(
                f"the fake process runner was called {number} times"
                f" but its script has {len(self.script)} results"
            )
        item = self.script[number - 1]
        if isinstance(item, BaseException):
            raise item
        return item


def run_once(
    fake: FakeProcess,
    image: str = IMAGE,
    tree: Path = TREE,
    test_cmd: Sequence[str] = ("true",),
) -> tuple[int, str]:
    return DockerTestRunner(process=fake).run(image, tree, test_cmd, TIMEOUT)


# the argv and the child environment


def test_the_run_argv_is_docker_run_with_the_documented_flags() -> None:
    fake = FakeProcess([(0, "", "")])

    run_once(fake)

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    argv = fake.calls[0].argv
    name = argv[argv.index("--name") + 1]
    assert re.fullmatch(r"assay-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", name)
    assert list(argv) == [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--name",
        name,
        "-v",
        f"{TREE}:/work",
        "-w",
        "/work",
        IMAGE,
        "true",
    ]


def test_the_image_by_digest_and_the_test_command_are_separate_argv_items() -> None:
    fake = FakeProcess([(0, "", "")])

    run_once(fake, test_cmd=("python", "-c", "print(1)"))

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    call = fake.calls[0]
    assert call.argv[-4:] == (IMAGE, "python", "-c", "print(1)")


def test_a_bare_digest_image_is_passed_verbatim() -> None:
    fake = FakeProcess([(0, "", "")])

    run_once(fake, image=DIGEST)

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    call = fake.calls[0]
    assert call.argv[-2:] == (DIGEST, "true")


def test_the_child_env_is_only_the_docker_plumbing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    monkeypatch.setenv("HOME", "/home/collector")
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/docker.sock")
    monkeypatch.setenv("DOCKER_CONFIG", "/home/collector/.docker")
    fake = FakeProcess([(0, "", "")])

    run_once(fake)

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    call = fake.calls[0]
    assert call.env == {
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/home/collector",
        "DOCKER_HOST": "unix:///run/docker.sock",
        "DOCKER_CONFIG": "/home/collector/.docker",
    }


def test_no_assay_variable_and_no_secret_reaches_the_child_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", "/home/collector")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    monkeypatch.setenv("ASSAY_TASK_ID", "github:acme/payments-core:4821")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_distinctive-token-7f3a9c1e5b2d8f6a")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "distinctive-aws-secret-0d4e8c2a6b9f1e3d")
    fake = FakeProcess([(0, "", "")])

    run_once(fake)

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    call = fake.calls[0]
    assert set(call.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}
    assert not [name for name in call.env if name.startswith("ASSAY_")]
    rendered = " ".join(f"{name}={value}" for name, value in call.env.items())
    assert "ghp_distinctive-token-7f3a9c1e5b2d8f6a" not in rendered
    assert "distinctive-aws-secret-0d4e8c2a6b9f1e3d" not in rendered


def test_the_time_box_reaches_the_process_runner_in_seconds() -> None:
    fake = FakeProcess([(0, "", "")])

    run_once(fake)

    assert len(fake.calls) == 1, f"expected one docker call, got {fake.calls}"
    call = fake.calls[0]
    assert call.timeout == 900.0


def test_the_kill_and_the_remove_get_the_pinned_kill_time_box() -> None:
    expired = subprocess.TimeoutExpired("docker run", 900.0)
    fake = FakeProcess([expired, (0, "", ""), (0, "", "")])

    raised(lambda: run_once(fake), RunnerTimeout)

    assert len(fake.calls) == 3, f"expected the run, the kill and the remove, got {fake.calls}"
    assert fake.calls[1].timeout == 10.0
    assert fake.calls[2].timeout == 10.0


def test_the_inspect_gets_the_pinned_inspect_time_box() -> None:
    fake = FakeProcess([(0, inspect_stdout("python", DIGEST), "")])

    resolve_image_digest(IMAGE, process=fake)

    assert len(fake.calls) == 1, f"expected one inspect call, got {fake.calls}"
    assert fake.calls[0].timeout == 60.0


@pytest.mark.parametrize(
    "tree",
    [Path("relative/tree"), Path("/odd:colon/tree")],
    ids=["relative", "colon"],
)
def test_a_tree_that_is_not_an_absolute_path_without_a_colon_is_refused_before_any_process(
    tree: Path,
) -> None:
    # A relative tree becomes a docker named volume and a ':' breaks the mount spec:
    # refused before any docker call, naming the tree.
    fake = FakeProcess([])

    error = raised(lambda: run_once(fake, tree=tree), ValueError)

    assert fake.calls == [], f"a process ran for tree {tree}: {fake.calls}"
    assert str(tree) in str(error)


# the time box kills the container


def test_a_run_over_its_time_box_kills_then_removes_its_container_and_raises_timeout() -> None:
    expired = subprocess.TimeoutExpired("docker run", 900.0)
    fake = FakeProcess([expired, (0, "", ""), (0, "", "")])

    raised(lambda: run_once(fake), RunnerTimeout)

    assert len(fake.calls) == 3, f"expected the run, the kill and the remove, got {fake.calls}"
    run_call, kill_call, remove_call = fake.calls
    container = run_call.argv[run_call.argv.index("--name") + 1]
    assert container.startswith("assay-")
    assert kill_call.argv == ("docker", "kill", container)
    assert remove_call.argv == ("docker", "rm", "-f", container)


def test_a_kill_that_cannot_start_is_not_a_second_error_on_top_of_the_timeout() -> None:
    fake = FakeProcess(
        [
            subprocess.TimeoutExpired("docker run", 900.0),
            OSError("docker: not found"),
            (1, "", "no such container"),
        ]
    )

    raised(lambda: run_once(fake), RunnerTimeout)

    assert len(fake.calls) == 3, f"expected the run, the kill and the remove, got {fake.calls}"


def test_a_kill_that_exits_nonzero_is_not_a_second_error_on_top_of_the_timeout() -> None:
    fake = FakeProcess(
        [
            subprocess.TimeoutExpired("docker run", 900.0),
            (1, "", "cannot kill container: already dead"),
            (1, "", "no such container"),
        ]
    )

    raised(lambda: run_once(fake), RunnerTimeout)


def test_a_run_within_its_time_box_kills_nothing() -> None:
    fake = FakeProcess([(0, "", "")])

    run_once(fake)

    assert len(fake.calls) == 1, f"expected only the docker run, got {fake.calls}"


@pytest.mark.parametrize(
    "error",
    [KeyboardInterrupt(), RuntimeError("the process runner exploded")],
    ids=["keyboard-interrupt", "runtime-error"],
)
def test_any_exception_from_the_run_still_kills_then_removes_its_container(
    error: BaseException,
) -> None:
    fake = FakeProcess([cast("tuple[int, str, str] | Exception", error), (0, "", ""), (0, "", "")])

    raised(lambda: run_once(fake), type(error))

    assert len(fake.calls) == 3, f"expected the run, the kill and the remove, got {fake.calls}"
    run_call, kill_call, remove_call = fake.calls
    container = run_call.argv[run_call.argv.index("--name") + 1]
    assert kill_call.argv == ("docker", "kill", container)
    assert remove_call.argv == ("docker", "rm", "-f", container)


@pytest.mark.parametrize(
    ("original", "from_cleanup"),
    [
        (RuntimeError("the docker run was interrupted"), KeyboardInterrupt()),
        (KeyboardInterrupt(), RuntimeError("the cleanup exploded")),
    ],
    ids=["second-ctrl-c", "cleanup-error"],
)
def test_an_exception_from_the_cleanup_does_not_replace_the_original_error(
    original: BaseException,
    from_cleanup: BaseException,
) -> None:
    # The best-effort kill runs inside the handling of the run's own error: even a
    # second Ctrl-C mid-kill, or any other cleanup failure, must surface the original.
    fake = FakeProcess(
        [
            cast("tuple[int, str, str] | Exception", original),
            cast("tuple[int, str, str] | Exception", from_cleanup),
            (0, "", ""),
        ]
    )

    raised(lambda: run_once(fake), type(original))

    assert len(fake.calls) == 3, f"expected the run, the kill and the remove, got {fake.calls}"


# resolving environment.image to the digest the daemon holds


def inspect_stdout(repo: str, ident: str, *repo_digests: str) -> str:
    """A ``docker image inspect`` document: one record whose Id and RepoDigests are given."""
    return json.dumps(
        [{"Id": ident, "RepoDigests": [f"{repo}@{digest}" for digest in repo_digests]}]
    )


def test_resolve_returns_the_pinned_digest_the_daemon_reports_by_repo_digest() -> None:
    fake = FakeProcess(
        [(0, inspect_stdout("registry.invalid/acme/payments-core", OTHER, DIGEST), "")]
    )

    assert resolve_image_digest(IMAGE, process=fake) == DIGEST

    assert len(fake.calls) == 1, f"expected one inspect call, got {fake.calls}"
    call = fake.calls[0]
    assert call.argv == ("docker", "image", "inspect", IMAGE)
    assert set(call.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}


def test_resolve_accepts_a_bare_digest_and_matches_it_against_the_inspect_id() -> None:
    fake = FakeProcess([(0, inspect_stdout("python", DIGEST), "")])

    assert resolve_image_digest(DIGEST, process=fake) == DIGEST


@pytest.mark.parametrize(
    "image",
    [
        "python",
        "python:3.11-slim",
        "registry.invalid/acme/payments-core:3.2",
        "registry.invalid/acme/payments-core@sha256:abc123",
        "sha256:" + "AB" * 32,
        "sha256:" + "a" * 63,
    ],
)
def test_an_image_not_pinned_by_digest_is_refused_before_any_process_runs(image: str) -> None:
    fake = FakeProcess([])

    raised(lambda: resolve_image_digest(image, process=fake), ValueError)
    raised(lambda: run_once(fake, image=image), ValueError)

    assert fake.calls == [], f"a process ran for {image!r}: {fake.calls}"


@pytest.mark.parametrize(
    "image",
    [
        "-" + IMAGE,
        "--privileged@" + DIGEST,
    ],
)
def test_an_image_ref_starting_with_a_dash_is_refused_before_any_process_runs(image: str) -> None:
    fake = FakeProcess([])

    raised(lambda: resolve_image_digest(image, process=fake), ValueError)
    raised(lambda: run_once(fake, image=image), ValueError)

    assert fake.calls == [], f"a process ran for {image!r}: {fake.calls}"


def test_an_inspect_that_reports_a_different_digest_is_an_install_error() -> None:
    fake = FakeProcess([(0, inspect_stdout("registry.invalid/acme/payments-core", OTHER), "")])

    raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (
            (1, "", "No such image: registry.invalid/acme/payments-core@sha256:5c9d…"),
            "inspect exits 1",
        ),
        (OSError("No such file or directory: 'docker'"), "the docker CLI is missing"),
        ((0, "unable to prepare context…", ""), "the output is not JSON"),
        ((0, "[]", ""), "the record list is empty"),
    ],
    ids=["exit-1", "no-cli", "not-json", "empty-list"],
)
def test_a_failed_or_unreadable_inspect_is_an_install_error(
    answer: tuple[int, str, str] | Exception, why: str
) -> None:
    fake = FakeProcess([answer])

    raised(lambda: resolve_image_digest(DIGEST, process=fake), RunnerInstallError)


def test_a_docker_cli_that_cannot_start_is_an_install_error() -> None:
    fake = FakeProcess([OSError("No such file or directory: 'docker'")])

    raised(lambda: run_once(fake), RunnerInstallError)


def test_exit_125_passes_through_as_exit_125() -> None:
    fake = FakeProcess([(125, "docker: Error response from daemon: container start failed", "")])

    code, log = run_once(fake)

    assert (code, log) == (125, "docker: Error response from daemon: container start failed\n")


# the log: merged streams and a report that starts a line


def report(*entries: tuple[str, str]) -> str:
    """A pytest-json report one-liner with the given ``(nodeid, outcome)`` entries."""
    return json.dumps(
        {"tests": [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in entries]}
    )


def test_the_log_is_stdout_then_stderr_with_a_newline_between() -> None:
    fake = FakeProcess([(0, "progress dots and a summary", "a warning on stderr")])

    code, log = run_once(fake)

    assert (code, log) == (0, "progress dots and a summary\na warning on stderr")


def test_a_report_after_progress_dots_is_found_by_the_real_parser() -> None:
    body = "..F." + report(("tests/test_refund.py::test_retry_twice", "failed"))
    fake = FakeProcess([(1, body, "a warning on stderr\n")])

    _code, log = run_once(fake, test_cmd=("python", "-m", "pytest", "-q"))

    try:
        parsed = parse(log)
    except UnparseableLog as error:
        pytest.fail(f"the report was not found on its own line: {error}")
    assert parsed.statuses == {"tests/test_refund.py::test_retry_twice": TestStatus.FAILED}


def test_a_report_the_dots_would_swallows_still_validates(tmp_path: Path) -> None:
    before = "..F." + report(
        ("tests/test_refund.py::test_retry_twice", "failed"),
        ("tests/test_refund.py::test_void", "passed"),
    )
    after = "..." + report(
        ("tests/test_refund.py::test_retry_twice", "passed"),
        ("tests/test_refund.py::test_void", "passed"),
    )
    fake = FakeProcess([(0, "smoke run", ""), (1, before, ""), (0, after, "")])
    trees = Trees(base=tmp_path / "a", with_tests=tmp_path / "b", with_fix=tmp_path / "c")

    result = validate(
        cast(TestRunner, DockerTestRunner(process=fake)),
        image_digest=DIGEST,
        trees=trees,
        test_cmd=("python", "-m", "pytest", "-q"),
        timeout=TIMEOUT,
        flake_runs=1,
    )

    assert isinstance(result, Validated), result
    assert result.fail_to_pass == ("tests/test_refund.py::test_retry_twice",)
    assert result.f2p_from == {"tests/test_refund.py::test_retry_twice": "failed"}
    assert result.pass_to_pass == ("tests/test_refund.py::test_void",)
    assert len(fake.calls) == 3, f"expected the smoke run, B and C, got {fake.calls}"


def test_a_report_already_on_its_own_line_is_left_alone() -> None:
    body = report(("tests/test_refund.py::test_void", "passed"))
    fake = FakeProcess([(0, body, "stderr text")])

    _code, log = run_once(fake)

    assert log == body + "\nstderr text"


# the default process runner: real subprocesses, no docker needed


def alive(pid: int) -> bool:
    """Whether ``pid`` is still a live process (a not-yet-reaped zombie counts)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_the_default_runner_runs_argv_without_a_shell_and_captures_both_streams() -> None:
    code, stdout, stderr = subprocess_runner(
        [
            sys.executable,
            "-c",
            "print('on stdout', end=''); import sys; sys.stderr.write('on stderr')",
        ],
        {},
        60.0,
    )

    assert (code, stdout, stderr) == (0, "on stdout", "on stderr")


def test_a_byte_that_is_not_utf8_becomes_the_replacement_character() -> None:
    code, stdout, _stderr = subprocess_runner(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xffb')"],
        {},
        60.0,
    )

    assert (code, stdout) == (0, "a�b")


def test_a_call_over_its_time_box_kills_its_whole_process_group(tmp_path: Path) -> None:
    """The call is run in a thread and the pids are checked while it is still blocked:
    a kill that is dropped would otherwise only show after the child's script ends
    naturally, which the ``with`` block's bounded-then-unbounded wait rides out."""
    pidfile, childfile = tmp_path / "pid", tmp_path / "child"
    script = (
        "import os, pathlib, subprocess, time;"
        "pathlib.Path(os.environ['PIDFILE']).write_text(str(os.getpid()));"
        "child = subprocess.Popen(['sleep', '30']);"
        "pathlib.Path(os.environ['CHILDFILE']).write_text(str(child.pid));"
        "time.sleep(45)"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PIDFILE": str(pidfile), "CHILDFILE": str(childfile)}
    outcome: list[BaseException | tuple[int, str, str]] = []

    def call() -> None:
        try:
            outcome.append(subprocess_runner([sys.executable, "-c", script], env, 3.0))
        except BaseException as error:  # the timeout itself is the expected outcome
            outcome.append(error)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    for _ in range(50):  # the child writes both pids long before the time box fires
        if pidfile.exists() and childfile.exists():
            break
        time.sleep(0.1)
    assert pidfile.exists() and childfile.exists(), "the child never started"
    python_pid, sleep_pid = int(pidfile.read_text()), int(childfile.read_text())

    for _ in range(100):  # the group kill is asynchronous; wait for both pids to be gone
        if not alive(python_pid) and not alive(sleep_pid):
            break
        time.sleep(0.1)
    assert not alive(python_pid), "the docker CLI itself survived the timeout"
    assert not alive(sleep_pid), "a process the CLI started survived the timeout"
    thread.join(10)
    assert not thread.is_alive(), "the call never came back"
    assert isinstance(outcome[0], subprocess.TimeoutExpired), outcome


# --- the install overlay (COLLECTOR 5.4, reuse before rebuild) ----------------------


def overlay(
    fake: FakeProcess,
    image: str = DIGEST,
    tree: Path = TREE,
    command: Sequence[str] = OVERLAY,
    timeout: timedelta = TIMEOUT,
) -> str:
    return overlay_install(image, tree, command, timeout=timeout, process=fake)


def test_the_overlay_creates_by_digest_mounts_the_tree_and_runs_the_words_as_written() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),  # create
            (0, "", ""),  # start -a
            (0, OTHER, ""),  # commit answers the image's own Id
            (0, "", ""),  # rm
        ]
    )

    digest = overlay(fake)

    assert digest == OTHER
    assert len(fake.calls) == 4, f"expected create, start, commit, rm, got {fake.calls}"
    create, start, commit, remove = fake.calls
    name = create.argv[create.argv.index("--name") + 1]
    assert re.fullmatch(r"assay-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", name)
    assert list(create.argv) == [
        "docker",
        "create",
        "--name",
        name,
        "-v",
        f"{TREE}:/work",
        "-w",
        "/work",
        DIGEST,  # by digest, never a tag
        "pip",
        "install",
        "-e",
        ".",
    ]
    assert set(create.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}
    assert list(start.argv) == ["docker", "start", "-a", name]
    assert list(commit.argv) == ["docker", "commit", name]  # untagged: no name to move
    assert list(remove.argv) == ["docker", "rm", "-f", name]


def test_the_overlay_time_boxes_are_the_pinned_ones() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),
            (0, "", ""),
            (0, OTHER, ""),
            (0, "", ""),
        ]
    )

    overlay(fake, timeout=timedelta(minutes=10))

    create, start, commit, remove = fake.calls
    assert create.timeout == 60.0
    assert start.timeout == 600.0  # the caller's box, in seconds
    assert commit.timeout == 1800.0
    assert remove.timeout == 10.0


@pytest.mark.parametrize(
    ("script", "where"),
    [
        (
            [(0, "", ""), (1, "Collecting requests", "ERROR: pip install died"), (1, "", "gone")],
            "start exits non-zero",
        ),
        (
            [(0, "", ""), subprocess.TimeoutExpired("docker start", 600.0), (1, "", "gone")],
            "start runs past its box",
        ),
        ([(0, "", ""), OSError("the docker CLI is missing"), (1, "", "gone")], "start cannot run"),
        (
            [(0, "", ""), (0, "", ""), (1, "", "cannot commit"), (1, "", "gone")],
            "commit exits non-zero",
        ),
        (
            [(0, "", ""), (0, "", ""), (0, "[]", ""), (1, "", "gone")],
            "the commit answers no readable Id",
        ),
    ],
    ids=["start-exit-1", "start-timeout", "start-no-cli", "commit-exit-1", "commit-no-id"],
)
def test_a_failed_overlay_removes_the_container_and_raises_the_install_error(
    script: list[object], where: str
) -> None:
    # The tail the error carries is what the failing call printed; the removal alone
    # follows it, and nothing else runs.
    answers = [cast("tuple[int, str, str] | Exception", item) for item in script]
    fake = FakeProcess(answers)

    error = raised(lambda: overlay(fake), RunnerInstallError)

    assert len(fake.calls) == len(script), f"{where}: {fake.calls}"
    assert fake.calls[-1].argv[:3] == ("docker", "rm", "-f"), f"{where}: {fake.calls[-1].argv}"
    assert error is not None


def test_the_overlay_s_log_tail_is_scrubbed_of_secrets() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),
            (1, "Collecting ghp_side-effect-free-token", ""),
            (1, "", "no such container"),
        ]
    )

    error = raised(
        lambda: overlay_install(
            DIGEST,
            TREE,
            OVERLAY,
            timeout=TIMEOUT,
            process=fake,
            secrets=("ghp_side-effect-free-token",),
        ),
        RunnerInstallError,
    )

    assert "ghp_side-effect-free-token" not in str(error)
    assert "***" in str(error)


def test_an_exception_between_the_overlay_s_calls_still_removes_the_container() -> None:
    error = RuntimeError("the commit exploded")
    fake = FakeProcess(
        [
            (0, "", ""),
            (0, "", ""),
            cast("tuple[int, str, str] | Exception", error),
            (0, "", ""),
        ]
    )

    raised(lambda: overlay(fake), RuntimeError)

    assert len(fake.calls) == 4, f"expected create, start, commit, rm, got {fake.calls}"
    assert fake.calls[-1].argv[:2] == ("docker", "rm")


def test_a_container_that_started_and_exited_zero_is_committed_and_the_digest_is_pinned() -> None:
    # Success: the digest is the Id the commit itself answered, pushed through the pin
    # check.
    fake = FakeProcess([(0, "", ""), (0, "", ""), (0, OTHER, ""), (0, "", "")])

    assert overlay(fake) == OTHER


def test_an_overlay_image_not_pinned_by_digest_is_refused_before_any_process() -> None:
    fake = FakeProcess([])

    raised(lambda: overlay(fake, image="registry.invalid/acme:3.2"), ValueError)
    raised(lambda: overlay(fake, tree=Path("relative/tree")), ValueError)

    assert fake.calls == []


# --- is the image still there? ------------------------------------------------------


def test_image_present_is_one_inspect_of_the_digest() -> None:
    fake = FakeProcess([(0, inspect_stdout("python", DIGEST), "")])

    assert image_present(DIGEST, process=fake) is True
    assert len(fake.calls) == 1
    assert fake.calls[0].argv == ("docker", "image", "inspect", DIGEST)
    assert fake.calls[0].timeout == 60.0


@pytest.mark.parametrize(
    "answer",
    [(1, "", "No such image"), (0, "[]", "")],
    ids=["exit-1", "no-readable-record"],
)
def test_an_image_the_daemon_does_not_hold_is_absent(
    answer: tuple[int, str, str],
) -> None:
    fake = FakeProcess([answer])

    assert image_present(DIGEST, process=fake) is False


@pytest.mark.parametrize(
    "failure",
    [OSError("the docker CLI is missing"), subprocess.TimeoutExpired("docker image inspect", 60.0)],
    ids=["no-cli", "timeout"],
)
def test_an_inspect_that_cannot_run_reads_as_absent(failure: BaseException) -> None:
    fake = FakeProcess([cast("tuple[int, str, str] | Exception", failure)])

    assert image_present(DIGEST, process=fake) is False


# --- the freeze's own calls (COLLECTOR 5.4, freeze and mirror) -----------------------


def freeze(
    fake: FakeProcess,
    image: str = DIGEST,
    tree: Path = TREE,
    command: Sequence[str] = ("pip", "freeze"),
    timeout: timedelta = TIMEOUT,
) -> tuple[int, str]:
    return freeze_output(image, tree, command, timeout=timeout, process=fake)


def test_the_freeze_creates_by_digest_mounts_the_tree_and_answers_the_stdout() -> None:
    fake = FakeProcess([(0, "", ""), (0, "package==1.0\nother==2.0\n", ""), (0, "", "")])

    code, stdout = freeze(fake)

    assert (code, stdout) == (0, "package==1.0\nother==2.0\n")
    assert len(fake.calls) == 3, f"expected create, start -a, rm, got {fake.calls}"
    create, start, remove = fake.calls
    name = create.argv[create.argv.index("--name") + 1]
    assert list(create.argv) == [
        "docker",
        "create",
        "--name",
        name,
        "-v",
        f"{TREE}:/work",
        "-w",
        "/work",
        DIGEST,
        "pip",
        "freeze",
    ]
    assert set(create.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}
    # the container's own name: assay's, and one of a kind, so a freeze beside other
    # docker work never lands on a container that exists
    assert re.fullmatch(r"assay-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", name)
    assert list(start.argv) == ["docker", "start", "-a", name]
    assert list(remove.argv) == ["docker", "rm", "-f", name]


def test_the_freeze_time_boxes_are_the_pinned_ones() -> None:
    fake = FakeProcess([(0, "", ""), (0, "", ""), (0, "", "")])

    freeze(fake, timeout=timedelta(minutes=10))

    create, start, remove = fake.calls
    assert create.timeout == 60.0
    assert start.timeout == 600.0
    assert remove.timeout == 10.0


def test_a_freeze_that_exits_non_zero_answers_its_code_and_what_it_printed() -> None:
    fake = FakeProcess([(0, "", ""), (1, "pip: no such command", "on stderr"), (0, "", "")])

    code, stdout = freeze(fake)

    assert (code, stdout) == (1, "pip: no such command")


def test_a_freeze_over_its_time_box_answers_124_and_what_was_printed() -> None:
    """124 is the box's answer, and the output is whatever the freeze managed to
    print before it was killed — either answer is the collector's to say on stderr."""
    fake = FakeProcess(
        [
            (0, "", ""),
            subprocess.TimeoutExpired(
                "docker start", 600.0, output=b"package==1.0\n", stderr=b"warmup"
            ),
            (0, "", ""),
        ]
    )

    code, stdout = freeze(fake)

    assert (code, stdout) == (124, "package==1.0\n\nwarmup")


def test_a_freeze_whose_start_cannot_run_answers_1_and_no_output() -> None:
    """A start that exits non-zero and a start the CLI cannot even start are the same
    no-reference answer: 1, and nothing of what was printed — stdout is the freeze's."""
    fake = FakeProcess([(0, "", ""), (1, "", "no such image"), (0, "", "")])
    assert freeze(fake) == (1, "")

    gone = FakeProcess([(0, "", ""), OSError("the docker CLI is gone"), (0, "", "")])

    assert freeze(gone) == (1, "")


def test_a_freeze_whose_create_fails_answers_1_and_no_output() -> None:
    fake = FakeProcess([(1, "", "cannot create a container of that digest"), (0, "", "")])

    code, stdout = freeze(fake)

    assert (code, stdout) == (1, "")
    assert [call.argv[1] for call in fake.calls] == ["create", "rm"]


def test_a_freeze_image_not_pinned_by_digest_is_refused_before_any_process() -> None:
    fake = FakeProcess([])

    raised(lambda: freeze(fake, image="registry.invalid/acme:3.2"), ValueError)
    raised(lambda: freeze(fake, tree=Path("relative/tree")), ValueError)

    assert fake.calls == []


def test_a_timeout_tail_names_the_step_carries_the_output_and_scrubs_it() -> None:
    expired = subprocess.TimeoutExpired(
        "docker start",
        600.0,
        output=b"Collecting ghp_timeout-tail-secret\n",
        stderr=b"warmup line",
    )
    fake = FakeProcess(
        [
            (0, "", ""),
            expired,
            (0, "", ""),
        ]
    )

    error = raised(
        lambda: overlay_install(
            DIGEST,
            TREE,
            OVERLAY,
            timeout=TIMEOUT,
            process=fake,
            secrets=("ghp_timeout-tail-secret",),
        ),
        RunnerInstallError,
    )

    said = str(error)
    assert "docker start" in said, said  # names the step and its container
    assert "went over its time box" in said, said
    assert "warmup line" in said, said  # stdout and stderr are both in the tail
    assert "ghp_timeout-tail-secret" not in said, said
    assert "***" in said, said
    assert "None" not in said, said


def test_a_failed_create_names_the_step_and_scrubs_the_tail() -> None:
    fake = FakeProcess(
        [
            (1, "would send ghp_create-tail-secret to the registry", ""),
            (0, "", ""),
        ]
    )

    error = raised(
        lambda: overlay_install(
            DIGEST,
            TREE,
            OVERLAY,
            timeout=TIMEOUT,
            process=fake,
            secrets=("ghp_create-tail-secret",),
        ),
        RunnerInstallError,
    )

    said = str(error)
    assert "docker create" in said, said
    assert "ghp_create-tail-secret" not in said, said
    assert "***" in said, said


def test_a_failed_commit_names_the_step_and_scrubs_the_tail() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),
            (0, "", ""),
            (1, "", "would pull ghp_commit-tail-secret"),
            (0, "", ""),
        ]
    )

    error = raised(
        lambda: overlay_install(
            DIGEST,
            TREE,
            OVERLAY,
            timeout=TIMEOUT,
            process=fake,
            secrets=("ghp_commit-tail-secret",),
        ),
        RunnerInstallError,
    )

    said = str(error)
    assert "docker commit" in said, said
    assert "ghp_commit-tail-secret" not in said, said
    assert "***" in said, said


def test_a_no_id_commit_names_the_container_and_the_cli_cannot_start_names_the_error() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),
            (0, "", ""),
            (0, "[]", ""),
            (0, "", ""),
        ]
    )
    error = raised(lambda: overlay(fake), RunnerInstallError)
    assert "assay-" in str(error), str(error)

    cannot_start = FakeProcess([(0, "", ""), OSError("docker: not found"), (0, "", "")])
    error = raised(lambda: overlay(cannot_start), RunnerInstallError)
    assert "docker: not found" in str(error), str(error)


def test_a_nonzero_start_tail_is_joined_from_both_streams() -> None:
    fake = FakeProcess(
        [
            (0, "", ""),
            (1, "from stdout: ghp_join-tail-secret", "from stderr"),
            (0, "", ""),
        ]
    )

    error = raised(
        lambda: overlay_install(
            DIGEST,
            TREE,
            OVERLAY,
            timeout=TIMEOUT,
            process=fake,
            secrets=("ghp_join-tail-secret",),
        ),
        RunnerInstallError,
    )

    said = str(error)
    assert "from stdout" in said and "from stderr" in said, said
    assert "ghp_join-tail-secret" not in said and "***" in said, said


def test_an_overlay_tree_with_a_colon_is_refused_naming_the_tree() -> None:
    fake = FakeProcess([])

    for tree in (Path("relative/tree"), Path("/odd:colon/tree")):
        try:
            overlay(fake, tree=tree)
        except ValueError as error:
            assert str(tree) in str(error), str(error)
            assert "must be an absolute path" in str(error), str(error)
        else:
            pytest.fail(f"{tree} was not refused")

    assert fake.calls == []


# --- the mirror reaches the build's argv --------------------------------------------


def test_a_build_with_a_mirror_gets_the_build_arg_before_the_file() -> None:
    fake = FakeProcess([(0, "", ""), (0, inspect_stdout("python", DIGEST), "")])
    mirror = "https://mirror.example.invalid/"

    build_image(Path("/env/a.Dockerfile"), Path("/env"), TAG, mirror=mirror, process=fake)

    build = fake.calls[0]
    assert list(build.argv) == [
        "docker",
        "build",
        "--build-arg",
        f"ASSAY_MIRROR={mirror}",
        "--file",
        "/env/a.Dockerfile",
        "--tag",
        TAG,
        "/env",
    ]


def test_a_build_without_a_mirror_passes_no_build_arg() -> None:
    fake = FakeProcess([(0, "", ""), (0, inspect_stdout("python", DIGEST), "")])

    build_image(Path("/env/a.Dockerfile"), Path("/env"), TAG, process=fake)

    build = fake.calls[0]
    assert "--build-arg" not in build.argv
    assert list(build.argv) == [
        "docker",
        "build",
        "--file",
        "/env/a.Dockerfile",
        "--tag",
        TAG,
        "/env",
    ]


def test_the_fake_docker_answers_every_verb_and_runs_its_hooks() -> None:
    from assay.testing.fake_docker import FakeDocker
    from assay.testing.fake_docker import inspect_record as _ir

    seen: list[str] = []
    fake = FakeDocker(
        build_results=[(0, "built", "")],
        inspect_results=[(0, _ir(DIGEST), "")],
        create_results=[(0, "created", "")],
        start_results=[(0, "started", "")],
        commit_results=[(0, "committed", "")],
        rm_results=[(0, "removed", "")],
        on_call={"start": lambda call: seen.append("hooked " + call.argv[3])},
    )

    assert fake(["docker", "build", "--file", "x"], {}, 5.0) == (0, "built", "")
    assert fake(["docker", "image", "inspect", DIGEST], {}, 5.0)[1] == _ir(DIGEST)
    assert fake(["docker", "create", "--name", "n"], {}, 5.0) == (0, "created", "")
    assert fake(["docker", "start", "-a", "container-x"], {}, 5.0) == (0, "started", "")
    assert seen == ["hooked container-x"]
    assert fake(["docker", "commit", "n", "t"], {}, 5.0) == (0, "committed", "")
    assert fake(["docker", "rm", "-f", "n"], {}, 5.0) == (0, "removed", "")


def test_the_fake_docker_fails_loudly_past_its_script() -> None:
    from assay.testing.fake_docker import FakeDocker

    fake = FakeDocker(create_results=[(0, "", "")])
    fake(["docker", "create", "--name", "n"], {}, 5.0)

    with pytest.raises(AssertionError) as exc:
        fake(["docker", "create", "--name", "n"], {}, 5.0)
    assert "past its script" in str(exc.value), str(exc.value)
    assert "docker" in str(exc.value), str(exc.value)
    assert "create" in str(exc.value), str(exc.value)


def test_the_fake_docker_refuses_an_unscripted_verb_and_hooks_a_scripted_one() -> None:
    from assay.testing.fake_docker import FakeDocker

    fake = FakeDocker(rm_results=[(0, "", "")])
    with pytest.raises(AssertionError) as exc:
        fake(["docker", "kill", "n"], {}, 5.0)
    assert "unscripted command" in str(exc.value), str(exc.value)
    assert "kill" in str(exc.value), str(exc.value)

    seen: list[str] = []
    hooked = FakeDocker(
        rm_results=[(0, "", "")], on_call={"rm": lambda call: seen.append(call.argv[3])}
    )
    hooked(["docker", "rm", "-f", "container-y"], {}, 5.0)
    assert seen == ["container-y"]


def test_a_commit_that_answers_no_digest_names_the_call_and_the_pin() -> None:
    """A commit whose answer pins nothing is refused, the message naming the call it
    made and the pin's own refusal whole. Kills
    ``assay.docker.x_overlay_install__mutmut_73``."""
    fake = FakeProcess([(0, "", ""), (0, "", ""), (0, "not a digest", ""), (0, "", "")])

    with pytest.raises(RunnerInstallError) as raised:
        overlay_install(IMAGE, TREE, ("pip", "install"), timeout=TIMEOUT, process=fake)

    create, _start, _commit, remove = fake.calls
    name = list(create.argv)[list(create.argv).index("--name") + 1]
    assert str(raised.value) == (
        f"docker commit {name} pins nothing: image must be pinned by digest —"
        " 'name@sha256:<64 hex digits>' or 'sha256:<64 hex digits>' — got 'not a digest'"
    )
    assert [call.argv[1] for call in fake.calls] == ["create", "start", "commit", "rm"]


def test_a_freeze_tree_holding_a_colon_is_refused_naming_the_tree() -> None:
    """A ``:`` in the tree breaks the mount spec, and the refusal names the tree that
    holds it. Kills ``assay.docker.x_freeze_output__mutmut_5``, ``_7``, ``_8`` and
    ``_9``."""
    fake = FakeProcess([])

    with pytest.raises(ValueError) as raised:
        freeze(fake, tree=Path("/trees/one:two"))

    assert fake.calls == []
    assert str(raised.value) == "tree '/trees/one:two' must be an absolute path without ':'"
