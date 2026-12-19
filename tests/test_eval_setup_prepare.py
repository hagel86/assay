"""A trial's setup command before any sandbox of the agent's is made: ``prepare``, on the
Docker backend and on the fake backend that stands in for it. The command runs on the work
tree a trial has just copied, in the task's image and under the trial's limits, and in a
sandbox made from those three alone: no network, no credential, no gateway, none of what the
harness is given. How the run ended comes back as it did, with the outermost paths the command
changed; the sandbox is gone when it returns, whatever came of the command."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_eval_docker_backend_run import _spec
from test_eval_docker_backend_setup import (
    _docker,
    _env_flags,
    _flag_values,
    _makes_dependencies,
    _Runs,
)
from test_eval_docker_egress import _CANARY, _UPSTREAM, _FakeGateway
from test_eval_docker_egress import _spec as _credentialed

from assay.docker import ProcessRunner
from assay.eval.sandbox.base import ExecResult, SandboxError, SandboxSpec
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.sandbox.setup import TreeNotBroughtBack
from assay.testing.fake_sandbox import FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend

_TIMEOUT = timedelta(seconds=30)
_IMAGE = "sha256:" + "a" * 64
# What a container is given by the backend alone: where home is, what may be run and how text
# is read. The image's settings come over these, and the spec's over those.
_OWN = {
    "HOME": "/tmp/home",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}


def _loaded(work: Path) -> SandboxSpec:
    """A spec carrying every thing a trial's sandbox is given: egress, a credential, the models
    it may ask for, its token cap, the harness's binary, inputs, a bundle and an environment."""
    bundle = work.parent / "harness"
    bundle.mkdir(exist_ok=True)
    (bundle / "agent").write_text("#!/bin/sh\n", encoding="utf-8")
    return _credentialed(
        work,
        input_files={"prompt.txt": b"solve it"},
        bundle=bundle,
        env={"MODE": "eval", "CLAUDE_CODE_OAUTH_TOKEN": "written over by the sandbox"},
        token_budget=1000,
        agent_binary="/opt/harness/agent",
    )


def _baked() -> ProcessRunner:
    """A docker CLI whose image bakes in a tool's setting, a value that looks like a credential
    and the credential's own variable, and that fails at nothing else."""

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        if argv[:3] == ["docker", "image", "inspect"]:
            said = ["TOOL=1", "MY_TOKEN=" + _CANARY, "CLAUDE_CODE_OAUTH_TOKEN=baked"]
            return 0, "[" + ", ".join(f'"{one}"' for one in said) + "]", ""
        return (0, "", "")

    return process


def _backend(
    ran: _Runs,
    what_it_does: Callable[[Path], None] | None = None,
    *,
    gateways: list[str] | None = None,
    process: ProcessRunner | None = None,
    inputs: list[list[str]] | None = None,
    **answers: Any,
) -> DockerBackend:
    """A backend whose every `docker run` is written to ``ran`` and does, in the tree it
    mounts, what ``what_it_does`` says, then answers ``answers`` — the fields of an
    ``ExecResult``. A gateway is made for a sandbox that has egress, and each made is noted in
    ``gateways`` by the network it was made for. What the input directory holds as each
    container starts is kept in ``inputs``: the directory is gone with the sandbox."""
    said: dict[str, Any] = {"code": 0, "stdout": "set up", "stderr": "", "truncated": False}
    said.update(answers)

    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = env
        ran.argv.append(list(argv))
        ran.given.append((stdin, timeout, max_output_bytes))
        if inputs is not None:
            inputs.append(sorted(one.name for one in _mounted(argv, "/assay/in:ro").iterdir()))
        if what_it_does is not None:
            what_it_does(_mounted(argv, "/work:rw"))
        return said["code"], said["stdout"], said["stderr"], said["truncated"]

    def factory(credential: Any, upstream: Any, network: str) -> _FakeGateway:
        if gateways is not None:
            gateways.append(network)
        return _FakeGateway(credential, upstream, network)

    return DockerBackend(
        stream=stream,
        process=_docker() if process is None else process,
        upstreams=(_UPSTREAM,),
        environ={"ASSAY_TEST_MODEL_TOKEN": _CANARY},
        gateway_factory=factory,
    )


def _mounted(argv: Sequence[str], where: str) -> Path:
    """The directory a `docker run` mounts at ``where``."""
    (mount,) = [one for one in _flag_values(argv, "-v") if one.endswith(f":{where}")]
    return Path(mount[: -len(f":{where}")])


def test_the_command_runs_on_the_work_tree_in_the_task_image_under_the_trial_s_limits(
    tmp_path: Path,
) -> None:
    ran = _Runs()
    backend = _backend(ran, _makes_dependencies)
    spec = _loaded(tmp_path / "w")

    result, moved = backend.prepare(spec, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    (argv,) = ran.argv
    assert argv[:2] == ["docker", "run"] and argv[-3:] == [_IMAGE, "make", "deps"]
    assert _mounted(argv, "/work:rw") == spec.work_tree
    assert _flag_values(argv, "-w") == ["/work"]
    assert _flag_values(argv, "--cpus") == ["1.0"]
    assert _flag_values(argv, "--memory") == ["512m"]
    assert ran.given == [(None, 30.0, 4096)]
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out) == (
        0,
        "set up",
        "",
        False,
    )
    assert moved == ("node_modules",)


def test_no_gateway_is_made_for_the_command_however_much_the_trial_has(tmp_path: Path) -> None:
    # The spec asks for egress and names a credential: a sandbox made of it is on a network of
    # the trial's own, with a gateway on it and a session open. None of that is made for the
    # setup command, which runs on no network and can reach nothing.
    ran = _Runs()
    gateways: list[str] = []
    backend = _backend(ran, gateways=gateways)
    spec = _loaded(tmp_path / "w")

    backend.prepare(spec, ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    (argv,) = ran.argv
    assert _flag_values(argv, "--network") == ["none"]
    assert gateways == []

    agent = backend.create(spec)
    assert len(gateways) == 1 and gateways[0].startswith("assay-eval-net-")
    assert agent.vars["credential"]


def test_a_command_that_ended_and_left_a_tree_that_cannot_be_read_is_said_to_have_run(
    tmp_path: Path,
) -> None:
    # The command ran and ended well; the tree it left cannot be read to say what it changed.
    # How the command ended goes back with the refusal, for the trial keeps the command's time.
    def blinds(work: Path) -> None:
        os.chmod(work, 0o000)

    spec = _spec(tmp_path / "w")
    backend = _backend(_Runs(), blinds)
    try:
        with pytest.raises(TreeNotBroughtBack, match="^cannot read the work tree$") as refused:
            backend.prepare(spec, ["make"], timeout=_TIMEOUT, max_output_bytes=4096)
    finally:
        os.chmod(spec.work_tree, 0o700)

    assert (refused.value.result.exit_code, refused.value.result.stdout) == (0, "set up")
    assert refused.value.result.timed_out is False
    # The sandbox is gone after it, as after a command whose tree was read.
    assert backend.active_handles == 0


def test_none_of_what_the_harness_is_given_reaches_the_command(tmp_path: Path) -> None:
    ran = _Runs()
    inputs: list[list[str]] = []
    backend = _backend(ran, process=_baked(), inputs=inputs)
    spec = _loaded(tmp_path / "w")

    backend.prepare(spec, ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    (argv,) = ran.argv
    # Only the container's own defaults are given on the command line, with what the image
    # bakes in blanked where it looks like a credential or sits in the credential's variable;
    # the image's other settings reach the container through the image, as they do for the
    # agent. Nothing the spec put in its environment is given.
    assert _env_flags(argv) == {**_OWN, "MY_TOKEN": "", "CLAUDE_CODE_OAUTH_TOKEN": ""}
    # An input directory of the command's own, holding nothing: the prompt is the agent's.
    assert inputs == [[]]
    assert not [one for one in _flag_values(argv, "-v") if ":/opt/harness:" in one]


def test_how_the_run_ended_comes_back_as_it_did(tmp_path: Path) -> None:
    failing = _backend(_Runs(), code=1, stdout="", stderr="no such package")
    result, _ = failing.prepare(
        _spec(tmp_path / "one"), ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=10
    )
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out) == (
        1,
        "",
        "no such package",
        False,
    )

    cut = _backend(_Runs(), code=None, stdout="", truncated=True)
    result, _ = cut.prepare(
        _spec(tmp_path / "two"), ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=10
    )
    assert (result.exit_code, result.timed_out, result.truncated) == (None, True, True)


def test_what_the_command_changed_comes_back_by_its_outermost_paths(tmp_path: Path) -> None:
    def builds(work: Path) -> None:
        _makes_dependencies(work)
        (work / "lock.json").write_text("{}\n", encoding="utf-8")
        (work / "src" / "gen").mkdir(parents=True)
        (work / "src" / "gen" / "a.go").write_text("package gen\n", encoding="utf-8")

    (tmp_path / "w" / "src").mkdir(parents=True)
    (tmp_path / "w" / "README").write_text("read\n", encoding="utf-8")
    backend = _backend(_Runs(), builds)
    spec = _loaded(tmp_path / "w")

    _, moved = backend.prepare(spec, ["make", "all"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert moved == ("lock.json", "node_modules", "src/gen")


def test_the_sandbox_is_gone_when_the_command_has_run(tmp_path: Path) -> None:
    backend = _backend(_Runs(), _makes_dependencies)

    backend.prepare(_spec(tmp_path / "w"), ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert backend.active_handles == 0


def test_the_sandbox_is_gone_and_the_sandbox_s_own_failure_is_raised_when_nothing_could_start(
    tmp_path: Path,
) -> None:
    def dead(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = argv, env, timeout, stdin, max_output_bytes
        raise OSError("no docker")

    backend = DockerBackend(stream=dead, process=_docker())

    with pytest.raises(SandboxError, match="failed to start docker"):
        backend.prepare(_spec(tmp_path / "w"), ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert backend.active_handles == 0


# --- the fake backend ---------------------------------------------------------------------------


def _fake(work: Path, step: FakeExecStep) -> FakeSetupBackend:
    for name, text in {"README": "read\n", "src/main.go": "package main\n"}.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return FakeSetupBackend(script=[step])


def test_the_fake_backend_prepares_a_tree_as_the_docker_backend_does(tmp_path: Path) -> None:
    def makes(work: Path) -> None:
        (work / "deps").mkdir()
        (work / "deps" / "a.js").write_text("module\n", encoding="utf-8")

    backend = _fake(tmp_path / "w", FakeExecStep(ExecResult(0, False, "ok", "", False, 1.5), makes))
    spec = _loaded(tmp_path / "w")

    result, moved = backend.prepare(spec, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert (result.exit_code, result.stdout, result.wall_seconds) == (0, "ok", 1.5)
    assert moved == ("deps",)
    assert (spec.work_tree / "deps" / "a.js").read_text(encoding="utf-8") == "module\n"
    # A sandbox with no egress and no credential, on the spec's tree, image and limits; the
    # command as it was given; and the sandbox gone.
    (made, bare), _, (gone, _) = backend.calls[0], backend.calls[1], backend.calls[-1]
    assert made == "create"
    assert isinstance(bare, SandboxSpec)
    assert (bare.egress, bare.credentials, bare.env, bare.input_files, bare.bundle) == (
        (),
        (),
        {"CLAUDE_CODE_OAUTH_TOKEN": ""},
        {},
        None,
    )
    assert (bare.work_tree, bare.image, bare.limits) == (
        spec.work_tree,
        spec.image,
        spec.limits,
    )
    assert backend.calls[1] == (
        "setup",
        (("make", "deps"), "none", _TIMEOUT, 4096),
    )
    assert gone == "destroy" and backend.active_handles == 0


def test_the_fake_backend_takes_the_sandbox_away_when_the_command_cannot_run(
    tmp_path: Path,
) -> None:
    backend = _fake(
        tmp_path / "w",
        FakeExecStep(ExecResult(0, False, "", "", False, 0.1), raise_error=SandboxError("gone")),
    )

    with pytest.raises(SandboxError, match="gone"):
        backend.prepare(_spec(tmp_path / "w"), ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert backend.active_handles == 0
    assert backend.calls[-1][0] == "destroy"


def test_the_record_taken_out_of_a_setup_command_s_run_is_that_one_and_no_other_command_s(
    tmp_path: Path,
) -> None:
    # Where several trials run at once, another command's record may come between a setup
    # command's own and its end. `setup` keeps the one record of the run, and takes out that one.
    agent: Any = None

    def meanwhile(work: Path) -> None:
        # Another trial's command, run before this one's run has ended.
        _ = work
        backend.exec(agent, ("/bin/agent",), stdin="prompt", timeout=_TIMEOUT, max_output_bytes=64)

    backend = FakeSetupBackend(
        script=[
            FakeExecStep(ExecResult(0, False, "", "", False, 0.1), meanwhile),
            FakeExecStep(ExecResult(0, False, "", "", False, 0.2)),
        ]
    )
    spec = _spec(tmp_path / "w")
    agent = backend.create(_spec(tmp_path / "other"))
    handle = backend.create(spec)

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert backend.calls[2:] == [
        ("setup", (("make", "deps"), "none", _TIMEOUT, 4096)),
        ("exec", (("/bin/agent",), "prompt", _TIMEOUT, 64)),
    ]
