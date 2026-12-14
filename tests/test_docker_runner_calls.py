"""The docker runner's calls, messages and bounded waits, held exactly.

The existing docker tests stand on :class:`test_docker.FakeProcess` and a few real
short-lived subprocesses; this file holds the survivors' side of the same contracts:
the words of every error, the argv flags and their values, the time boxes handed to
each call, the log tail's rule, the report line rule, and the decodes and stdin of the
real runners — with no docker and no network anywhere.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from test_docker import (
    DIGEST,
    IMAGE,
    OTHER,
    TIMEOUT,
    TREE,
    FakeProcess,
    inspect_stdout,
    raised,
    report,
    run_once,
)

from assay.collect.validation import RunnerInstallError, RunnerTimeout
from assay.docker import (
    DockerLimits,
    DockerTestRunner,
    build_image,
    docker_child_env,
    pinned_ref,
    resolve_image_digest,
    streaming_runner,
    streaming_runner_bytes,
    subprocess_runner,
)

TAG = "assay-payments"
DOCKERFILE = Path("/recipes/payments/a.Dockerfile")
CONTEXT = Path("/recipes/payments")


def inspect_id_record(image_id: str) -> str:
    """A ``docker image inspect`` document whose one record names only an ``Id``."""
    return json.dumps([{"Id": image_id, "RepoDigests": []}])


def records_with_junk_first(good: Mapping[str, object]) -> str:
    """An inspect document whose first record is no record at all."""
    return json.dumps(["junk", good])


def kill_recorded(pidfile: Path) -> None:
    """Kill the process that wrote its pid into ``pidfile``, if it did."""
    if pidfile.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGKILL)


# the pinned reference: the words of the two refusals ---------------------------------


def test_a_dash_image_refusal_names_the_image_and_the_dash() -> None:
    image = "-" + IMAGE

    error = raised(lambda: pinned_ref(image), ValueError)

    assert image in str(error) and "starts with '-'" in str(error), str(error)


def test_an_unpinned_image_refusal_says_it_must_be_pinned_by_digest() -> None:
    error = raised(lambda: pinned_ref("python:3.11-slim"), ValueError)

    assert (
        str(error) == "image must be pinned by digest — 'name@sha256:<64 hex digits>' or"
        " 'sha256:<64 hex digits>' — got 'python:3.11-slim'"
    ), str(error)


# the run: hardening flags, an explicit user, and the words of the two errors ----------


def test_hardening_defaults_the_pids_limit_to_512() -> None:
    fake = FakeProcess([(0, "", "")])

    DockerTestRunner(process=fake, harden=True).run(IMAGE, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert argv[argv.index("--pids-limit") + 1] == "512", argv


def test_limits_pids_get_their_own_flag_when_not_hardening() -> None:
    fake = FakeProcess([(0, "", "")])
    runner = DockerTestRunner(process=fake, limits=DockerLimits(pids=64))

    runner.run(IMAGE, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert argv[argv.index("--pids-limit") + 1] == "64", argv
    assert "--cap-drop" not in argv, argv


def test_an_explicit_user_reaches_docker_verbatim_when_hardening() -> None:
    fake = FakeProcess([(0, "", "")])
    runner = DockerTestRunner(process=fake, harden=True, user="root")

    runner.run(IMAGE, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert argv[argv.index("--user") + 1] == "root", argv


def test_a_run_over_its_time_box_names_the_box_and_the_killed_container() -> None:
    expired = subprocess.TimeoutExpired("docker run", 900.0)
    fake = FakeProcess([expired, (0, "", ""), (0, "", "")])

    error = raised(lambda: run_once(fake), RunnerTimeout)

    message = str(error)
    container = fake.calls[0].argv[fake.calls[0].argv.index("--name") + 1]
    assert "went over its 0:15:00 time box" in message, message
    assert container in message and "was killed" in message, message


def test_a_docker_cli_that_cannot_start_is_reported_with_the_os_error() -> None:
    fake = FakeProcess([OSError("No such file or directory: 'docker'")])

    error = raised(lambda: run_once(fake), RunnerInstallError)

    message = str(error)
    assert "could not be started" in message, message
    assert "No such file or directory: 'docker'" in message, message


# resolving environment.image: the words of every inspect refusal ----------------------


def test_an_inspect_failure_names_its_exit_code_and_stderr() -> None:
    fake = FakeProcess([(2, "", "No such image: payments-core")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    message = str(error)
    assert "failed (exit 2)" in message, message
    assert "No such image: payments-core" in message, message


def test_an_inspect_failure_with_empty_stderr_appends_nothing_after_the_colon() -> None:
    fake = FakeProcess([(2, "", "")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    assert str(error) == f"docker image inspect {IMAGE} failed (exit 2): ", str(error)


def test_an_inspect_that_cannot_start_names_the_os_error() -> None:
    fake = FakeProcess([OSError("permission denied")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    message = str(error)
    assert "could not be started" in message and "permission denied" in message, message


def test_an_inspect_over_its_time_box_says_so() -> None:
    fake = FakeProcess([subprocess.TimeoutExpired("docker", 60.0)])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    assert str(error) == f"docker image inspect {IMAGE} went over its time box", str(error)


def test_an_unreadable_inspect_record_names_the_inspected_reference() -> None:
    fake = FakeProcess([(0, "not json at all", "")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    message = str(error)
    assert message.startswith(f"docker image inspect {IMAGE} printed a record that is not JSON"), (
        message
    )


def test_junk_records_before_the_image_record_are_skipped() -> None:
    good = {"Id": DIGEST, "RepoDigests": []}
    fake = FakeProcess([(0, records_with_junk_first(good), "")])

    assert resolve_image_digest(IMAGE, process=fake) == DIGEST


def test_an_inspect_with_no_digests_says_its_record_was_unreadable() -> None:
    fake = FakeProcess([(0, "[]", "")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    assert str(error) == f"docker image inspect {IMAGE} printed no readable image record"


def test_a_repo_digest_entry_is_read_past_its_last_at_sign() -> None:
    # A user-info '@' in the registry path must not fool the digest: what counts is
    # what follows the LAST '@'.
    record = inspect_stdout("user@registry.invalid/acme/payments-core", OTHER, DIGEST)
    fake = FakeProcess([(0, record, "")])

    assert resolve_image_digest(IMAGE, process=fake) == DIGEST


def test_a_mismatched_digest_error_names_what_was_reported() -> None:
    fake = FakeProcess([(0, inspect_stdout("registry.invalid/acme/payments-core", OTHER), "")])

    error = raised(lambda: resolve_image_digest(IMAGE, process=fake), RunnerInstallError)

    message = str(error)
    assert f"does not report {DIGEST}" in message, message
    assert f"it reports {sorted([OTHER])}" in message, message


# the build: its messages, its inspect's time box, and the read-back pin ---------------


def test_a_failed_build_joins_the_log_streams_with_a_newline() -> None:
    fake = FakeProcess([(7, "boom", "warn")])

    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=fake), RunnerInstallError)

    assert str(error) == f"docker build {TAG} failed (exit 7); log tail:\nboom\nwarn", str(error)


def test_the_log_tail_strips_only_newlines_and_keeps_the_rest_of_the_margin() -> None:
    # Leading spaces survive the strip (only newlines go), and a leading X is no margin.
    spaced = FakeProcess([(7, "   \nboom", "")])
    error = raised(
        lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=spaced), RunnerInstallError
    )
    assert "log tail:\n   \nboom" in str(error), str(error)

    crossed = FakeProcess([(7, "X\nboom", "")])
    error = raised(
        lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=crossed), RunnerInstallError
    )
    assert "log tail:\nX\nboom" in str(error), str(error)


def test_a_build_over_its_time_box_or_without_a_cli_says_which() -> None:
    timeout = FakeProcess([subprocess.TimeoutExpired("docker build", 1800.0)])
    error = raised(
        lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=timeout), RunnerInstallError
    )
    assert str(error) == f"docker build {TAG} went over its time box", str(error)

    dead = FakeProcess([OSError("docker: not found")])
    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=dead), RunnerInstallError)
    assert str(error) == "the docker CLI could not be started: docker: not found", str(error)


def test_the_inspect_after_a_build_gets_the_inspect_time_box() -> None:
    fake = FakeProcess([(0, "", ""), (0, inspect_id_record(DIGEST), "")])

    assert build_image(DOCKERFILE, CONTEXT, TAG, process=fake) == DIGEST

    assert len(fake.calls) == 2, f"expected a build and an inspect, got {fake.calls}"
    assert fake.calls[1].timeout == 60.0, fake.calls


def test_an_inspect_over_time_or_without_a_cli_after_a_build_says_which() -> None:
    timeout = FakeProcess([(0, "", ""), subprocess.TimeoutExpired("docker", 60.0)])
    error = raised(
        lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=timeout), RunnerInstallError
    )
    assert str(error) == f"docker image inspect {TAG} went over its time box", str(error)

    dead = FakeProcess([(0, "", ""), OSError("docker: not found")])
    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=dead), RunnerInstallError)
    assert str(error) == "the docker CLI could not be started: docker: not found", str(error)


def test_a_failed_inspect_after_a_build_names_the_exit_and_stderr() -> None:
    loud = FakeProcess([(0, "", ""), (2, "", "no such image")])
    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=loud), RunnerInstallError)
    assert str(error) == f"docker image inspect {TAG} failed (exit 2): no such image", str(error)

    silent = FakeProcess([(0, "", ""), (2, "", "")])
    error = raised(
        lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=silent), RunnerInstallError
    )
    assert str(error) == f"docker image inspect {TAG} failed (exit 2): ", str(error)


def test_an_inspect_record_without_an_id_names_the_inspected_reference() -> None:
    fake = FakeProcess([(0, "", ""), (0, "[]", "")])

    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=fake), RunnerInstallError)

    assert str(error) == f"docker image inspect {TAG} printed no image Id", str(error)


def test_an_inspect_record_that_is_not_json_names_the_inspected_reference() -> None:
    fake = FakeProcess([(0, "", ""), (0, "not json", "")])

    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=fake), RunnerInstallError)

    message = str(error)
    assert message.startswith(f"docker image inspect {TAG} printed a record that is not JSON"), (
        message
    )


def test_junk_records_before_the_built_image_are_skipped() -> None:
    good = {"Id": DIGEST, "RepoDigests": []}
    fake = FakeProcess([(0, "", ""), (0, records_with_junk_first(good), "")])

    assert build_image(DOCKERFILE, CONTEXT, TAG, process=fake) == DIGEST


def test_an_id_that_is_not_a_string_is_refused_by_the_record_rule() -> None:
    fake = FakeProcess([(0, "", ""), (0, '[{"Id": 123}]', "")])

    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=fake), RunnerInstallError)

    assert str(error).startswith(f"docker image inspect {TAG} printed no image Id"), str(error)


def test_an_id_that_pins_nothing_is_refused_with_what_the_record_said() -> None:
    fake = FakeProcess([(0, "", ""), (0, inspect_id_record(TAG), "")])

    error = raised(lambda: build_image(DOCKERFILE, CONTEXT, TAG, process=fake), RunnerInstallError)

    message = str(error)
    assert message.startswith(f"docker image inspect {TAG} pins nothing: "), message
    assert TAG in message, message


# the report starts a line: every cut the rule makes -----------------------------------
# run() returns _report_lines(stdout + "\\n" + stderr): with nothing on stderr the log
# ends in one newline.


def test_a_report_after_an_unparseable_brace_still_starts_a_line() -> None:
    body = "{oops} " + report(("tests/test_refund.py::test_retry_twice", "failed"))
    fake = FakeProcess([(0, body, "")])

    _code, log = run_once(fake)

    assert log == (
        "{oops} \n" + report(("tests/test_refund.py::test_retry_twice", "failed")) + "\n"
    ), log


def test_a_report_one_character_in_still_starts_a_line() -> None:
    body = "x" + report(("tests/test_refund.py::test_void", "passed"))
    fake = FakeProcess([(0, body, "")])

    _code, log = run_once(fake)

    assert log == "x\n" + report(("tests/test_refund.py::test_void", "passed")) + "\n", log


def test_a_brace_right_after_a_failed_brace_still_gets_its_own_line() -> None:
    fake = FakeProcess([(0, '{{"tests": []}}', "")])

    _code, log = run_once(fake)

    assert log == '{\n{"tests": []}}\n', log


def test_a_report_on_its_own_line_after_other_output_is_untouched() -> None:
    body = "dots\n" + report(("tests/test_refund.py::test_void", "passed"))
    fake = FakeProcess([(0, body, "")])

    _code, log = run_once(fake)

    assert log == body + "\n", log


# the default runner: a null stdin for the child, and the words of its decodes ----------


def test_the_default_runner_gives_the_child_a_null_stdin_not_the_callers_pipe() -> None:
    read_stdin = "import sys; sys.stdout.write('got ' + str(len(sys.stdin.read())) + '\\n')"
    read_fd, write_fd = os.pipe()
    saved = os.dup(0)
    outcome: tuple[int, str, str] | None = None
    try:
        # fd 0 is a pipe nobody writes to and nobody closes: a child reading it blocks,
        # so only a child given /dev/null answers at all.
        os.dup2(read_fd, 0)
        os.close(read_fd)
        outcome = subprocess_runner([sys.executable, "-c", read_stdin], {}, 10.0)
    finally:
        os.close(write_fd)
        os.dup2(saved, 0)
        os.close(saved)

    assert outcome == (0, "got 0\n", ""), outcome


def test_a_non_utf8_stderr_becomes_replacement_characters() -> None:
    outcome = subprocess_runner(
        [sys.executable, "-c", "import sys; sys.stderr.buffer.write(b'a\\xffb')"], {}, 60.0
    )

    assert outcome == (0, "", "a\ufffdb"), outcome


def test_a_time_box_over_an_orphan_holding_the_pipes_names_the_original_box(
    tmp_path: Path,
) -> None:
    """communicate() waits on the pipes: when a child leaves an orphan holding them, the
    time box ends with the child still inside it, the kill lands, and the bounded wait on
    the orphan's pipes gives up — the caller sees its own time box, not the cleanup's."""
    pidfile = tmp_path / "gc.pid"
    child_script = (
        "import os, pathlib, subprocess, sys, time;"
        "gc = subprocess.Popen("
        "    [sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True);"
        "pathlib.Path(os.environ['PIDFILE']).write_text(str(gc.pid));"
        "time.sleep(30)"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PIDFILE": str(pidfile)}

    try:
        error = raised(
            lambda: subprocess_runner([sys.executable, "-c", child_script], env, 2.0),
            subprocess.TimeoutExpired,
        )
        assert isinstance(error, subprocess.TimeoutExpired)
        assert error.timeout == 2.0, error.timeout
    finally:
        kill_recorded(pidfile)


# the streaming runner: text in and out, over both streams ------------------------------


def test_a_run_going_on_another_thread_is_killed_when_the_runner_is_told_to_stop_it() -> None:
    # A run set beside another, on another thread, outlives the thread that ordered it only
    # until that thread stops the validation: its container is killed and removed, and
    # `stop` returns once the run has ended. The thread is then let go.
    going = threading.Event()
    killed = threading.Event()
    calls: list[list[str]] = []
    lock = threading.Lock()

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        with lock:
            calls.append(list(argv))
        if argv[1] == "run" and not going.is_set():  # the run set beside, the first
            going.set()
            assert killed.wait(10)
            return 137, "", ""  # what docker answers for a container that was killed
        if argv[1] == "kill":
            killed.set()
        return 0, "", ""

    runner = DockerTestRunner(process=process)
    answers: list[tuple[int, str]] = []
    beside = threading.Thread(
        target=lambda: answers.append(runner.run(IMAGE, TREE, ("sleep", "99"), TIMEOUT))
    )
    beside.start()
    try:
        assert going.wait(10)
        stop = getattr(runner, "stop", None)
        if stop is None:
            pytest.fail("the runner cannot stop a run going on another thread")
        stop(beside.ident)
    finally:
        killed.set()
    beside.join(10)

    assert not beside.is_alive()
    assert [answer[0] for answer in answers] == [137]  # the exit code of a killed container
    names = {argv[argv.index("--name") + 1] for argv in calls if "--name" in argv}
    assert len(names) == 1
    (name,) = names
    assert ["docker", "kill", name] in calls
    assert ["docker", "rm", "-f", name] in calls
    # Let go, the thread runs again as before.
    unstop = getattr(runner, "unstop", None)
    if unstop is None:
        pytest.fail("the runner cannot let a stopped thread go again")
    unstop(beside.ident)
    assert runner.run(IMAGE, TREE, ("true",), TIMEOUT)[0] == 0
    assert len([argv for argv in calls if argv[1] == "run"]) == 2


def test_the_kill_of_a_stopped_run_reaches_the_docker_cli_with_the_child_environment_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A stop kills and removes the container through the docker CLI, as a run does: with the
    # child environment — PATH, HOME and the docker variables — and nothing else of the
    # caller's, so no token or secret reaches the CLI that way either.
    monkeypatch.setenv("ASSAY_TOKEN", "a-token-the-cli-must-not-see")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    going, killed = threading.Event(), threading.Event()
    envs: list[Mapping[str, str] | None] = []
    lock = threading.Lock()

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        if argv[1] == "kill":
            with lock:
                envs.append(env)
            killed.set()
        elif argv[1] == "run" and not going.is_set():
            going.set()
            assert killed.wait(10)
            return 137, "", ""  # what docker answers for a container that was killed
        return 0, "", ""

    runner = DockerTestRunner(process=process)
    beside = threading.Thread(target=runner.run, args=(IMAGE, TREE, ("sleep", "99"), TIMEOUT))
    beside.start()
    try:
        assert going.wait(10)
        assert beside.ident is not None
        runner.stop(beside.ident)
    finally:
        killed.set()
    beside.join(10)

    # Killed as often as it takes for the run to end: each kill with the child environment.
    assert envs and all(env == docker_child_env() for env in envs)
    first = envs[0]
    assert first is not None and "ASSAY_TOKEN" not in first
    assert first["DOCKER_HOST"] == "unix:///var/run/docker.sock"


def test_a_thread_whose_run_has_ended_is_stopped_without_killing_anything() -> None:
    # A run's end forgets its container. Told to stop a thread whose run is over, the runner
    # finds nothing going there and kills nothing.
    calls: list[list[str]] = []

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        return 0, "", ""

    runner = DockerTestRunner(process=process)
    thread = threading.Thread(target=runner.run, args=(IMAGE, TREE, ("true",), TIMEOUT))
    thread.start()
    thread.join(10)

    assert thread.ident is not None
    runner.stop(thread.ident)
    runner.unstop(thread.ident)

    assert [argv[1] for argv in calls] == ["run"]  # the container removes itself: no report file


def test_a_run_a_kill_does_not_end_is_killed_again_fifty_times_at_most() -> None:
    # A container docker has not made yet cannot be killed, so the runner kills again until
    # the run ends — and gives up after fifty kills rather than never return. The run's own
    # time box ends it.
    going = threading.Event()
    let_go = threading.Event()
    calls: list[list[str]] = []
    lock = threading.Lock()

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        with lock:
            calls.append(list(argv))
        if argv[1] == "run":
            going.set()
            assert let_go.wait(10)
            return 137, "", ""
        return 0, "", ""  # a kill that ends nothing: the container is not there yet

    runner = DockerTestRunner(process=process)
    answers: list[tuple[int, str]] = []
    thread = threading.Thread(
        target=lambda: answers.append(runner.run(IMAGE, TREE, ("sleep", "99"), TIMEOUT))
    )
    thread.start()
    try:
        assert going.wait(10)
        assert thread.ident is not None
        runner.stop(thread.ident)
        assert thread.is_alive()  # given up: the run is still going
    finally:
        let_go.set()
    thread.join(10)

    assert [answer[0] for answer in answers] == [137]
    assert len([argv for argv in calls if argv[1] == "kill"]) == 50


def test_a_thread_told_to_stop_starts_no_container() -> None:
    # Told to stop before it asks for a run, a thread gets the answer of a killed container
    # and starts nothing: nothing is left for a later stop to hunt.
    calls: list[list[str]] = []

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        return 0, "", ""

    runner = DockerTestRunner(process=process)

    runner.stop(threading.get_ident())
    try:
        assert runner.run(IMAGE, TREE, ("true",), TIMEOUT) == (137, "")
    finally:
        runner.unstop(threading.get_ident())

    assert calls == []
    assert runner.run(IMAGE, TREE, ("true",), TIMEOUT)[0] == 0
    assert len([argv for argv in calls if argv[1] == "run"]) == 1


def test_the_streaming_runner_returns_text_from_both_streams() -> None:
    outcome = streaming_runner(
        [sys.executable, "-c", "print('on stdout'); import sys; sys.stderr.write('on stderr')"],
        {},
        60.0,
        None,
        4096,
    )

    assert outcome == (0, "on stdout\n", "on stderr", False), outcome


def test_a_non_utf8_stdout_stream_still_decodes_with_replacement() -> None:
    outcome = streaming_runner(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xffb')"],
        {},
        60.0,
        None,
        4096,
    )

    assert outcome == (0, "a\ufffdb", "", False), outcome


def test_a_non_utf8_stderr_stream_still_decodes_with_replacement() -> None:
    outcome = streaming_runner(
        [sys.executable, "-c", "import sys; sys.stderr.buffer.write(b'a\\xffb')"],
        {},
        60.0,
        None,
        4096,
    )

    assert outcome == (0, "", "a\ufffdb", False), outcome


def test_a_call_without_stdin_gives_the_child_a_closed_stdin() -> None:
    outcome = streaming_runner(
        [sys.executable, "-c", "import sys; sys.stdout.write('got ' + str(len(sys.stdin.read())))"],
        {},
        5.0,
        None,
        4096,
    )

    assert outcome == (0, "got 0", "", False), outcome


# the streaming runner's bytes: bounded capture over competing streams -----------------


def test_bounded_capture_takes_whole_reads_while_the_budget_lasts() -> None:
    # The drains read block-sized reads: whichever stream's read lands while the budget
    # still runs keeps its whole block, and the stream that comes after the budget is
    # spent gets nothing but the truncated flag.
    script = (
        "import sys, time;"
        "sys.stdout.write('a' * 8192); sys.stdout.flush();"
        "time.sleep(0.5);"
        "sys.stderr.write('c' * 8192); sys.stderr.flush();"
        "time.sleep(0.5);"
        "sys.stdout.write('b' * 8192); sys.stdout.flush()"
    )

    outcome = streaming_runner_bytes([sys.executable, "-c", script], {}, 60.0, None, 12288)

    assert outcome == (0, b"a" * 8192, b"c" * 4096, True), outcome


def test_a_zero_byte_output_budget_captures_nothing_but_stays_truncated() -> None:
    outcome = streaming_runner_bytes(
        [sys.executable, "-c", "print('hello there')"], {}, 60.0, None, 0
    )

    assert outcome == (0, b"", b"", True), outcome


def test_a_one_byte_budget_captures_exactly_one_byte() -> None:
    outcome = streaming_runner_bytes([sys.executable, "-c", "print('hi')"], {}, 60.0, None, 1)

    assert outcome == (0, b"h", b"", True), outcome


def test_stderr_chunks_are_joined_without_a_seam() -> None:
    outcome = streaming_runner_bytes(
        [sys.executable, "-c", "import sys; sys.stderr.write('e' * 9000)"], {}, 60.0, None, 100000
    )

    assert outcome == (0, b"", b"e" * 9000, False), outcome


def test_a_ctrl_c_mid_run_kills_the_group_and_surfaces_the_interrupt(tmp_path: Path) -> None:
    """A second Ctrl-C — here a SIGALRM standing in for one — must come back out of the
    call, with the whole group it started already dead."""
    pidfile = tmp_path / "pid"
    script = (
        "import os, pathlib, time;"
        "pathlib.Path(os.environ['PIDFILE']).write_text(str(os.getpid()));"
        "time.sleep(30)"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PIDFILE": str(pidfile)}

    def interrupt(signum: int, frame: object) -> None:
        # Our own watchdog: alarm() replaced pytest-timeout's timer for this test, so
        # the next alarm is what fails a cleanup that hangs.
        signal.alarm(30)
        raise KeyboardInterrupt

    old_handler = signal.signal(signal.SIGALRM, interrupt)
    signal.alarm(3)
    child_pid: int | None = None
    try:
        try:
            streaming_runner_bytes([sys.executable, "-c", script], env, 60.0, None, 4096)
        except KeyboardInterrupt:
            pass
        else:
            pytest.fail("the call was not interrupted")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)
        if pidfile.exists():
            child_pid = int(pidfile.read_text(encoding="utf-8"))
        kill_recorded(pidfile)

    assert child_pid is not None, "the child never started"
    for _ in range(40):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"the child {child_pid} survived the interrupt's group kill")


# --- what the runners wait for after a kill, and the threads they leave --------------------


class _Stream:
    """A pipe that is at its end: nothing more to read."""

    def read(self, _size: int) -> bytes:
        return b""


class _ClosedStdin:
    """A stdin the child has closed: writing to it, and closing it, both fail."""

    def write(self, _payload: bytes) -> int:
        raise BrokenPipeError

    def close(self) -> None:
        raise OSError("already closed")


class _Stuck:
    """A process that outlives its kill: every wait made on it raises what it was given
    to raise, in order. Every communicate and wait on it is noted with its time box."""

    pid = 2_000_000_000
    returncode: int | None = None

    def __init__(self, *waits: BaseException) -> None:
        self.communicates: list[float | None] = []
        self.waits_given: list[float | None] = []
        self._waits = list(waits)
        self.stdout: _Stream | None = None
        self.stderr: _Stream | None = None
        self.stdin: _ClosedStdin | None = None

    def __enter__(self) -> _Stuck:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        self.communicates.append(timeout)
        if len(self.communicates) == 1:
            raise subprocess.TimeoutExpired("cmd", 0.0 if timeout is None else timeout)
        return (b"", b"")

    def wait(self, timeout: float | None = None) -> int:
        self.waits_given.append(timeout)
        raise self._waits.pop(0)


class _InlineThread:
    """A thread that runs where it is started, so what it raises reaches the caller. The
    time box of each join is noted."""

    made: list[_InlineThread] = []

    def __init__(self, *, target: object, args: tuple[object, ...], daemon: bool = False) -> None:
        self.daemon = daemon
        self.joined: float | None = None
        _InlineThread.made.append(self)
        target(*args)  # type: ignore[operator]

    def start(self) -> None:
        pass

    def join(self, timeout: float | None = None) -> None:
        self.joined = timeout


def _stuck(
    monkeypatch: pytest.MonkeyPatch, stuck: _Stuck, refusal: type[OSError]
) -> list[tuple[int, int]]:
    """Make both runners start ``stuck`` and script the kill of its group: each kill is
    noted, and refused as ``refusal`` says, as the kill of a group that is gone already
    or not the caller's is. The kills made."""
    kills: list[tuple[int, int]] = []

    def killpg(pid: int, sig: int) -> None:
        kills.append((pid, sig))
        raise refusal

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: stuck)
    monkeypatch.setattr(os, "killpg", killpg)
    _InlineThread.made.clear()
    monkeypatch.setattr(threading, "Thread", _InlineThread)
    return kills


def test_the_default_runner_waits_a_bounded_time_for_a_group_that_outlives_its_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stuck = _Stuck()
    kills = _stuck(monkeypatch, stuck, ProcessLookupError)

    error = raised(lambda: subprocess_runner(["docker", "run"], {}, 1.5), subprocess.TimeoutExpired)

    # A group that is gone by the time the kill lands is no error, and the caller gets
    # its own time box back after a bounded wait on the pipes.
    assert isinstance(error, subprocess.TimeoutExpired), error
    assert stuck.communicates == [1.5, 5.0], stuck.communicates
    assert kills == [(stuck.pid, signal.SIGKILL)]


@pytest.mark.parametrize("refusal", [ProcessLookupError, PermissionError])
@pytest.mark.parametrize(
    ("first", "joins"),
    [
        (subprocess.TimeoutExpired("cmd", 3.0), [5.0, 5.0, 1.0]),
        # An interrupt goes straight back to the caller once the group is killed.
        (KeyboardInterrupt(), [None, None, None]),
    ],
    ids=["box", "ctrl-c"],
)
def test_the_streaming_runner_waits_a_bounded_time_after_the_kill_and_leaves_daemons(
    monkeypatch: pytest.MonkeyPatch,
    refusal: type[OSError],
    first: BaseException,
    joins: list[float | None],
) -> None:
    stuck = _Stuck(first, subprocess.TimeoutExpired("cmd", 5.0))
    stuck.stdout, stuck.stderr, stuck.stdin = _Stream(), _Stream(), _ClosedStdin()
    kills = _stuck(monkeypatch, stuck, refusal)

    def call() -> tuple[int | None, bytes, bytes, bool]:
        return streaming_runner_bytes(["docker", "run"], {}, 3.0, b"payload", 4096)

    if isinstance(first, KeyboardInterrupt):
        assert isinstance(raised(call, KeyboardInterrupt), KeyboardInterrupt)
    else:
        assert call() == (None, b"", b"", False)

    assert kills == [(stuck.pid, signal.SIGKILL)]
    # Every wait after the kill is bounded, and gives up quietly when the time is up.
    assert stuck.waits_given == [3.0, 5.0], stuck.waits_given
    out_thread, err_thread, in_thread = _InlineThread.made
    # The threads are daemons: a process that outlives its kill cannot keep assay alive.
    assert [t.daemon for t in (out_thread, err_thread, in_thread)] == [True, True, True]
    assert [t.joined for t in (out_thread, err_thread, in_thread)] == joins
