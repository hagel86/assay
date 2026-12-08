"""Acceptance tests for EV6c: DockerBackend execution, timeout, cleanup, and streaming_runner."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from assay.docker import ProcessRunner, streaming_runner
from assay.eval.sandbox.base import (
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
    check_backend_contract,
)
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle

_DIGEST = "sha256:" + "a" * 64
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)


def _spec(work: Path, name: str = "t1") -> SandboxSpec:
    work.mkdir(parents=True, exist_ok=True)
    return SandboxSpec(
        name=name,
        image=_DIGEST,
        work_tree=work,
        input_files={"prompt.txt": b"solve it"},
        bundle=None,
        env={},
        limits=_LIMITS,
    )


def test_docker_backend_passes_contract_with_fake_streaming_runner(tmp_path: Path) -> None:
    def fake_stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = env, timeout, stdin, max_output_bytes
        # Locate /work mount and write a per-handle file to verify isolation.
        for i, tok in enumerate(argv):
            if tok == "-v" and argv[i + 1].endswith(":/work:rw"):
                work = Path(argv[i + 1].split(":/work:rw", 1)[0])
                (work / f"{work.name}.txt").write_text("ok", encoding="utf-8")
        return (0, "out", "", False)

    check_backend_contract(
        lambda: DockerBackend(stream=fake_stream, process=_no_env_docker),
        tmp_path / "contract",
        active_count=lambda b: getattr(b, "active_handles", 0),
    )


def test_exec_passes_stdin_clock_wall_seconds_and_truncation(tmp_path: Path) -> None:
    seen: list[tuple[str | None, int]] = []
    ticks = iter([100.0, 103.25])

    def fake_stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = argv, env, timeout
        seen.append((stdin, max_output_bytes))
        return (0, "hello", "warn", True)

    backend = DockerBackend(
        stream=fake_stream,
        process=_no_env_docker,
        clock=lambda: next(ticks),
    )
    h = backend.create(_spec(tmp_path / "w"))
    res = backend.exec(
        h, ["/bin/agent"], stdin="prompt body", timeout=timedelta(seconds=30), max_output_bytes=2048
    )
    assert seen == [("prompt body", 2048)]
    assert res.exit_code == 0
    assert res.timed_out is False
    assert res.stdout == "hello"
    assert res.stderr == "warn"
    assert res.truncated is True
    assert res.wall_seconds == pytest.approx(3.25)
    backend.destroy(h)


_BAKED_IN_SECRET = "sk-ant-api03-BakedIntoTheImage987654321"


def _inspecting_process(
    inspect: Sequence[str] | tuple[int, str, str] | Exception,
    seen: list[list[str]] | None = None,
) -> ProcessRunner:
    """A docker CLI that fails at nothing but its `image inspect`, which answers `inspect`.

    A list is the image's Config.Env, reported the way `--format '{{json .Config.Env}}'`
    does; a tuple is the inspect's (exit code, stdout, stderr); an exception is raised.
    """

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        if seen is not None:
            seen.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            if isinstance(inspect, Exception):
                raise inspect
            if isinstance(inspect, tuple):
                return inspect
            return (0, json.dumps(list(inspect)), "")
        return (0, "", "")

    return process


# A docker CLI whose image declares no environment at all.
_no_env_docker: ProcessRunner = _inspecting_process([])


def _env_flags(argv: Sequence[str]) -> dict[str, str]:
    return {
        argv[i + 1].split("=", 1)[0]: argv[i + 1].split("=", 1)[1]
        for i in range(len(argv) - 1)
        if argv[i] == "-e"
    }


def _docker_backend(
    inspect: Sequence[str] | tuple[int, str, str] | Exception,
    seen: list[list[str]],
    ran: list[list[str]],
) -> DockerBackend:
    """A backend over a docker CLI whose inspect answers ``inspect``.

    Every ``docker run`` it is asked for is recorded in ``ran``.
    """

    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = env, timeout, stdin, max_output_bytes
        ran.append(list(argv))
        return (0, "", "", False)

    return DockerBackend(stream=stream, process=_inspecting_process(inspect, seen))


def _exec_and_destroy(backend: DockerBackend, handle: SandboxHandle) -> None:
    try:
        backend.exec(
            handle,
            ["/bin/agent"],
            stdin=None,
            timeout=timedelta(seconds=5),
            max_output_bytes=1024,
        )
    finally:
        backend.destroy(handle)


def test_exec_scrubs_a_credential_baked_into_the_image_environment(tmp_path: Path) -> None:
    # A credential an image bakes in with ENV reaches the container through the image,
    # never through SandboxSpec, so the spec's own check cannot see it. The scrub for it
    # existed in agent_argv but nothing ever passed it the image's environment. It must
    # run on the real path: create inspects the image, exec scrubs what it found.
    seen: list[list[str]] = []
    ran: list[list[str]] = []
    backend = _docker_backend(
        [f"ANTHROPIC_API_KEY={_BAKED_IN_SECRET}", "PATH=/usr/bin", "SAFE_SETTING=1"], seen, ran
    )
    _exec_and_destroy(backend, backend.create(_spec(tmp_path / "w")))

    assert any(a[:3] == ["docker", "image", "inspect"] for a in seen)
    flags = _env_flags(ran[0])
    # The credential-shaped value is emptied, not passed and not dropped: the variable
    # still exists, so the agent sees it set and empty rather than unset.
    assert "ANTHROPIC_API_KEY=" in ran[0]
    assert flags["ANTHROPIC_API_KEY"] == ""
    assert _BAKED_IN_SECRET not in " ".join(ran[0])
    # A variable the image bakes in that holds no credential is left to the image.
    assert "SAFE_SETTING" not in flags
    # The harness passes its own PATH, so the image's cannot replace it.
    assert flags["PATH"] == "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def test_an_images_environment_is_read_once_however_many_sandboxes_use_it(
    tmp_path: Path,
) -> None:
    # An image is pinned by digest, so its environment cannot change under a run of it:
    # reading it once per image, not once per sandbox, loses nothing.
    other_image = "sha256:" + "b" * 64
    seen: list[list[str]] = []
    ran: list[list[str]] = []
    backend = _docker_backend([f"ANTHROPIC_API_KEY={_BAKED_IN_SECRET}"], seen, ran)
    handles = [
        backend.create(_spec(tmp_path / "a")),
        backend.create(_spec(tmp_path / "b")),
        backend.create(replace(_spec(tmp_path / "c"), image=other_image)),
    ]
    for handle in handles:
        _exec_and_destroy(backend, handle)

    inspects = [a[-1] for a in seen if a[:3] == ["docker", "image", "inspect"]]
    assert inspects == [_DIGEST, other_image]
    assert len(ran) == 3
    for argv in ran:
        assert "ANTHROPIC_API_KEY=" in argv
        assert _BAKED_IN_SECRET not in " ".join(argv)


def test_create_refuses_when_docker_cannot_find_the_image(tmp_path: Path) -> None:
    # The refusal names the image, and carries docker's own complaint about it.
    seen: list[list[str]] = []
    ran: list[list[str]] = []
    backend = _docker_backend((1, "", "Error: No such image: " + _DIGEST), seen, ran)
    with pytest.raises(SandboxError, match="cannot read the environment of image") as refused:
        backend.create(_spec(tmp_path / "w"))
    assert _DIGEST in str(refused.value)
    assert "No such image" in str(refused.value)
    assert [a[:3] for a in seen] == [["docker", "image", "inspect"]]
    assert ran == []
    assert backend.active_handles == 0


@pytest.mark.parametrize(
    "answer",
    [
        (0, "", ""),
        (0, "not json", ""),
        (0, '{"PATH": "/usr/bin"}', ""),
        (0, '"PATH=/usr/bin"', ""),
        (0, '["PATH=/usr/bin", 7]', ""),
        FileNotFoundError(2, "No such file or directory: 'docker'"),
        subprocess.TimeoutExpired(["docker", "image", "inspect"], 60.0),
    ],
    ids=[
        "nothing",
        "not-json",
        "object",
        "string",
        "not-all-strings",
        "no-docker-cli",
        "over-its-time-box",
    ],
)
def test_create_fails_closed_on_an_environment_it_cannot_read(
    tmp_path: Path, answer: tuple[int, str, str] | Exception
) -> None:
    # However the environment goes unreadable, it is one situation: whether the image
    # holds a credential is unknown, so the sandbox refuses rather than run unscrubbed.
    # An exit status of 0 is not proof of anything; what came back still has to be an
    # environment.
    seen: list[list[str]] = []
    ran: list[list[str]] = []
    backend = _docker_backend(answer, seen, ran)
    with pytest.raises(SandboxError, match="cannot read the environment of image " + _DIGEST):
        backend.create(_spec(tmp_path / "w"))
    assert [a[:3] for a in seen] == [["docker", "image", "inspect"]]
    assert ran == []
    assert backend.active_handles == 0


@pytest.mark.parametrize("answer", ["null", "[]"], ids=["no-env-in-the-config", "empty-env"])
def test_an_image_that_declares_no_environment_is_not_an_unreadable_one(
    tmp_path: Path, answer: str
) -> None:
    # `{{json .Config.Env}}` prints null for an image whose config has no Env at all, and
    # [] for one whose Env is empty. Neither is an environment that failed to be read:
    # each was read, and holds nothing, so there is nothing to scrub and the sandbox runs.
    seen: list[list[str]] = []
    ran: list[list[str]] = []
    backend = _docker_backend((0, answer, ""), seen, ran)
    _exec_and_destroy(backend, backend.create(_spec(tmp_path / "w")))
    assert [a[-1] for a in seen if a[:3] == ["docker", "image", "inspect"]] == [_DIGEST]
    assert len(ran) == 1
    assert _env_flags(ran[0]) == {
        "HOME": "/tmp/home",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
    }


def test_exec_forwards_stdin_with_docker_interactive_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_argv: list[list[str]] = []

    def spy_stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        seen_argv.append(list(argv))
        return streaming_runner(argv, env, timeout, stdin, max_output_bytes)

    # Mimic real `docker run`: stdin only reaches the container process when -i/--interactive
    # is passed before the image reference.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "if not args or args[0] != 'run':\n"
        "    raise SystemExit(0)\n"
        f"idx = args.index({_DIGEST!r})\n"
        "run_flags = args[1:idx]\n"
        "cmd = args[idx + 1:]\n"
        "interactive = '-i' in run_flags or '--interactive' in run_flags\n"
        "proc = subprocess.run(cmd, stdin=None if interactive else subprocess.DEVNULL)\n"
        "raise SystemExit(proc.returncode)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    backend = DockerBackend(stream=spy_stream, process=_no_env_docker)
    h = backend.create(_spec(tmp_path / "w"))
    try:
        res = backend.exec(
            h,
            [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
            stdin="prompt via stdin",
            timeout=timedelta(seconds=10),
            max_output_bytes=4096,
        )
    finally:
        backend.destroy(h)

    assert res.exit_code == 0
    assert res.stdout == "prompt via stdin"
    assert len(seen_argv) == 1
    docker_flags = seen_argv[0][: seen_argv[0].index(_DIGEST)]
    assert "-i" in docker_flags or "--interactive" in docker_flags


def test_timeout_kills_and_rm_f_even_when_kill_fails_and_copy_out_works(tmp_path: Path) -> None:
    work = tmp_path / "w"
    work.mkdir()
    proc_calls: list[tuple[list[str], float]] = []

    def fake_stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = argv, env, timeout, stdin, max_output_bytes
        (work / "partial.py").write_text("partial = 1\n", encoding="utf-8")
        return (None, "partial out", "", False)

    def fake_proc(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env
        proc_calls.append((list(argv), timeout))
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "")  # this image declares no environment
        if argv[:2] == ["docker", "kill"]:
            raise RuntimeError("kill failed")
        return (0, "", "")

    backend = DockerBackend(stream=fake_stream, process=fake_proc)
    h = backend.create(_spec(work))
    res = backend.exec(
        h, ["/bin/sleep"], stdin=None, timeout=timedelta(seconds=1), max_output_bytes=1024
    )
    assert res.timed_out is True
    assert res.exit_code is None

    verbs = [(a[:2], t) for a, t in proc_calls]
    assert (["docker", "kill"], 10.0) in verbs
    assert (["docker", "rm"], 10.0) in verbs
    assert any("-f" in a for a, _ in proc_calls if a[:2] == ["docker", "rm"])

    out = tmp_path / "out"
    backend.copy_out(h, out)
    assert (out / "partial.py").read_text(encoding="utf-8") == "partial = 1\n"

    backend.destroy(h)
    backend.destroy(h)
    with pytest.raises(SandboxError):
        backend.copy_out(h, tmp_path / "out2")


def test_failed_create_after_network_create_removes_network(tmp_path: Path) -> None:
    proc_calls: list[list[str]] = []

    def fake_proc(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        proc_calls.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "")  # this image declares no environment
        return (0, "", "")

    def alloc_then_fail(spec: SandboxSpec) -> str | None:
        net = f"assay-eval-net-{spec.name}"
        fake_proc(["docker", "network", "create", "--internal", net], {}, 10.0)
        return net

    # Trigger failure after network allocation via an invalid input filename ("../escape")
    spec = SandboxSpec(
        name="failnet",
        image=_DIGEST,
        work_tree=tmp_path / "w",
        input_files={"../escape": b"bad"},
        bundle=None,
        env={},
        limits=_LIMITS,
    )
    (tmp_path / "w").mkdir()
    backend = DockerBackend(
        stream=lambda a, e, t, s, m: (0, "", "", False),
        process=fake_proc,
        setup_network=alloc_then_fail,
    )
    with pytest.raises(SandboxError):
        backend.create(spec)
    assert ["docker", "network", "rm", "assay-eval-net-failnet"] in proc_calls
    assert backend.active_handles == 0


def test_streaming_runner_caps_output_echoes_stdin_and_kills_process_group(tmp_path: Path) -> None:
    # 1. Echo stdin
    code, out, err, trunc = streaming_runner(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
        {"PATH": os.environ.get("PATH", "")},
        5.0,
        "hello-stdin-42",
        4096,
    )
    assert code == 0
    assert out == "hello-stdin-42"
    assert err == ""
    assert trunc is False

    # 2. Cap 10 MB stdout
    code, out, _, trunc = streaming_runner(
        [sys.executable, "-c", "import sys; sys.stdout.write('A' * (10 * 1024 * 1024))"],
        {"PATH": os.environ.get("PATH", "")},
        15.0,
        None,
        65536,
    )
    assert code == 0
    assert trunc is True
    assert len(out.encode("utf-8")) <= 65536

    # 3. Sleeping child + grandchild killed together at timeout
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(30)"
    )
    code, _, _, _ = streaming_runner(
        [sys.executable, "-c", script],
        {"PATH": os.environ.get("PATH", "")},
        0.5,
        None,
        4096,
    )
    assert code is None
    if pid_file.exists():
        gpid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        if alive:
            os.kill(gpid, signal.SIGKILL)
        assert not alive, f"grandchild {gpid} survived timeout kill"


def _recording_docker(
    calls: list[tuple[list[str], Mapping[str, str] | None]],
) -> ProcessRunner:
    """A docker CLI that fails at nothing and remembers each call with its environment."""

    def process(
        argv: Sequence[str], env: Mapping[str, str] | None, timeout: float
    ) -> tuple[int, str, str]:
        _ = timeout
        calls.append((list(argv), env))
        return (0, "[]" if argv[:3] == ["docker", "image", "inspect"] else "", "")

    return process


def test_an_images_environment_is_read_by_its_pinned_reference_and_not_its_bare_digest(
    tmp_path: Path,
) -> None:
    seen: list[list[str]] = []
    backend = _docker_backend([], seen, [])
    digest = "sha256:" + "b" * 64
    image = "python@" + digest

    backend.destroy(backend.create(replace(_spec(tmp_path / "w"), image=image)))

    inspects = [argv for argv in seen if argv[:3] == ["docker", "image", "inspect"]]
    assert [argv[-1] for argv in inspects] == [image]


def test_a_sandbox_that_needs_no_egress_is_given_no_network_and_no_gateway(
    tmp_path: Path,
) -> None:
    backend = _docker_backend([], [], [])
    try:
        handle = backend.create(_spec(tmp_path / "w"))

        assert isinstance(handle, DockerHandle)
        assert (handle.network_name, handle.network_enabled, handle.gateway) == (
            None,
            False,
            None,
        )
    finally:
        backend.destroy(handle)


def test_a_container_whose_run_could_not_start_is_taken_away_by_its_name(
    tmp_path: Path,
) -> None:
    calls: list[tuple[list[str], Mapping[str, str] | None]] = []
    run_env: list[Mapping[str, str]] = []

    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = argv, timeout, stdin, max_output_bytes
        run_env.append(env)
        raise OSError("docker: command not found")

    backend = DockerBackend(stream=stream, process=_recording_docker(calls))
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        with pytest.raises(SandboxError, match="failed to start docker"):
            backend.exec(
                handle,
                ["/bin/agent"],
                stdin=None,
                timeout=timedelta(seconds=5),
                max_output_bytes=1024,
            )

        assert isinstance(handle, DockerHandle)
        removed = [(argv, env) for argv, env in calls if argv[1:3] == ["rm", "-f"]]
        assert [argv for argv, _ in removed] == [["docker", "rm", "-f", handle.container_name]]
        # With the environment the run was given, and no other.
        assert [env for _, env in removed] == run_env
    finally:
        # The handle's input directory is the backend's, outside pytest's own, and only
        # taking the handle away removes it.
        backend.destroy(handle)
