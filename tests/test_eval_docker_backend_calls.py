"""What the Docker backend asks of the docker CLI for a trial's container, and what it does when
a run cannot start, is cut off, or its gateway will not say what it saw: each said exactly — the
working directory, the files a container may open, the user it runs as, what the stream is
given, the words of each refusal, and the container taken away under the CLI's own environment."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_eval_docker_backend import _DIGEST, _flag_values, _spec
from test_eval_docker_egress import _CANARY, _TOKEN_ENV, _UPSTREAM, _FakeGateway, _FakeSession
from test_eval_docker_egress import _spec as _credentialed

from assay.docker import docker_child_env
from assay.eval.sandbox.base import BackendUnsupported, SandboxError
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle, agent_argv

_TIMEOUT = timedelta(seconds=1, milliseconds=500)
_RUN: dict[str, object] = {"stdin": "the prompt", "timeout": _TIMEOUT, "max_output_bytes": 7}
_GONE = "cannot exec on a docker sandbox that is gone"
_SILENT = "the trial's gateway would not say what it saw of the run"


def _changed_mounts(changed: dict[str, Path]) -> Any:
    """``changed`` without the input directory, which is not a field of the spec."""
    return {key: value for key, value in changed.items() if key != "input_dir"}


def _asked(tmp_path: Path, **given: object) -> tuple[tuple[str, ...], dict[str, str]]:
    """The argv and the child environment asked for a trial with no egress, ``given`` being what
    `agent_argv` takes by keyword."""
    in_dir = tmp_path / "in"
    in_dir.mkdir(exist_ok=True)
    return agent_argv(_spec(tmp_path), in_dir, "assay-eval-asked", **given)  # type: ignore[arg-type]


# --- what a container is asked for --------------------------------------------------------------


def test_the_container_runs_in_the_work_tree_after_every_mount(tmp_path: Path) -> None:
    (argv, _) = _asked(tmp_path)

    assert _flag_values(argv, "-w") == ["/work"]
    # The working directory stands after the last mount and before the environment, and the
    # image is named last, where a command would follow it.
    assert argv.index("-w") > len(argv) - 1 - argv[::-1].index("-v")
    assert argv.index("-w") < argv.index("-e")
    assert argv[-1] == _DIGEST


def test_a_container_may_open_a_thousand_and_twenty_four_files(tmp_path: Path) -> None:
    (argv, _) = _asked(tmp_path)

    assert _flag_values(argv, "--ulimit") == ["nofile=1024:1024", "fsize=524288000"]


@pytest.mark.parametrize("user", ["root", "1000:1000", "nobody"])
def test_a_user_the_backend_is_given_is_the_container_s(tmp_path: Path, user: str) -> None:
    (argv, _) = _asked(tmp_path, user=user)

    assert _flag_values(argv, "--user") == [user]


_NOT_A_MOUNT = [
    ("work_tree", {"work_tree": Path("relative/work")}),
    ("work_tree", {"work_tree": Path("/has:a:colon")}),
    ("input_dir", {"input_dir": Path("relative/in")}),
    ("input_dir", {"input_dir": Path("/has:a:colon")}),
    ("bundle", {"bundle": Path("relative/bundle")}),
    ("bundle", {"bundle": Path("/has:a:colon")}),
]


@pytest.mark.parametrize(
    ("label", "changed"), _NOT_A_MOUNT, ids=[str(list(c.values())[0]) for _, c in _NOT_A_MOUNT]
)
def test_what_cannot_be_mounted_is_refused_naming_what_it_is(
    tmp_path: Path, label: str, changed: dict[str, Path]
) -> None:
    (path,) = list(changed.values())
    in_dir = changed.get("input_dir", tmp_path / "in")
    spec = replace(_spec(tmp_path), **_changed_mounts(changed))

    with pytest.raises(ValueError) as raised:
        agent_argv(spec, in_dir, "assay-eval-mount")

    assert str(raised.value) == f"{label} mount {str(path)!r} must be an absolute path without ':'"


def test_egress_asked_for_on_no_network_is_refused_in_these_words(tmp_path: Path) -> None:
    with pytest.raises(BackendUnsupported) as raised:
        agent_argv(
            _credentialed(tmp_path / "w"), tmp_path / "in", "assay-eval-egress", network="none"
        )

    assert str(raised.value) == "egress asked for on a container given no network"


# --- what a run is given and what it leaves -----------------------------------------------------


class _Seen:
    """The docker CLI and the streamed runner as a test gives them to the backend: every call
    is kept, with what it was given."""

    def __init__(self, code: int | None = 0, raises: BaseException | None = None) -> None:
        self.code, self.raises = code, raises
        self.calls: list[tuple[list[str], Mapping[str, str] | None]] = []
        self.stream: list[tuple[tuple[str, ...], float, str | None, int]] = []

    def process(
        self, argv: Sequence[str], env: Mapping[str, str] | None, timeout: float
    ) -> tuple[int, str, str]:
        _ = timeout
        self.calls.append((list(argv), env))
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "")
        return (0, "", "")

    def run(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        _ = env
        self.stream.append((tuple(argv), timeout, stdin, max_output_bytes))
        if self.raises is not None:
            raise self.raises
        return self.code, "", "", False

    def backend(self, **what: object) -> DockerBackend:
        return DockerBackend(stream=self.run, process=self.process, **what)  # type: ignore[arg-type]

    def took_away(self, name: str) -> bool:
        """Whether the container was taken away as the backend takes one: killed, then removed,
        each under the environment the docker CLI is given and no other."""
        asked = [(call, dict(env) if env is not None else None) for call, env in self.calls]
        return (["docker", "kill", name], docker_child_env()) in asked and (
            ["docker", "rm", "-f", name],
            docker_child_env(),
        ) in asked


def _handle(backend: DockerBackend, tmp_path: Path) -> DockerHandle:
    handle = backend.create(_spec(tmp_path))
    assert isinstance(handle, DockerHandle)
    return handle


def _run(backend: DockerBackend, handle: DockerHandle, **what: object) -> None:
    backend.exec(handle, ["/bin/agent"], **{**_RUN, **what})  # type: ignore[arg-type]


def test_the_stream_is_given_the_run_s_time_box_its_input_and_its_cap(tmp_path: Path) -> None:
    seen = _Seen()
    backend = seen.backend()

    _run(backend, _handle(backend, tmp_path))

    assert [tuple(given) for _, *given in seen.stream] == [(1.5, "the prompt", 7)]


def test_the_user_the_backend_was_made_with_is_who_the_container_runs_as(tmp_path: Path) -> None:
    seen = _Seen()
    backend = seen.backend(user="root")

    _run(backend, _handle(backend, tmp_path))

    ((argv, _, _, _),) = seen.stream
    assert _flag_values(argv, "--user") == ["root"]


def test_a_sandbox_that_is_destroyed_is_refused_in_these_words(tmp_path: Path) -> None:
    seen = _Seen()
    backend = seen.backend()
    handle = _handle(backend, tmp_path)
    backend.destroy(handle)

    with pytest.raises(SandboxError) as raised:
        _run(backend, handle)

    assert str(raised.value) == _GONE
    assert seen.stream == [], "no container was started"


def test_a_sandbox_whose_run_could_not_start_is_taken_away_and_refused_thence(
    tmp_path: Path,
) -> None:
    seen = _Seen(raises=OSError("no docker"))
    backend = seen.backend()
    handle = _handle(backend, tmp_path)

    with pytest.raises(SandboxError) as raised:
        _run(backend, handle)

    assert str(raised.value) == "failed to start docker: no docker"
    assert seen.took_away(handle.container_name)
    with pytest.raises(SandboxError) as raised_again:
        _run(backend, handle)
    assert str(raised_again.value) == _GONE
    assert len(seen.stream) == 1


def test_a_run_cut_off_takes_its_container_away(tmp_path: Path) -> None:
    seen = _Seen(code=None)
    backend = seen.backend()
    handle = _handle(backend, tmp_path)

    result = backend.exec(handle, ["/bin/agent"], **_RUN)  # type: ignore[arg-type]

    assert (result.exit_code, result.timed_out) == (None, True)
    assert seen.took_away(handle.container_name)


def test_a_stream_that_raises_anything_else_takes_the_sandbox_away_and_raises_it(
    tmp_path: Path,
) -> None:
    seen = _Seen(raises=RuntimeError("the runner broke"))
    backend = seen.backend()
    handle = _handle(backend, tmp_path)

    with pytest.raises(RuntimeError, match="the runner broke"):
        _run(backend, handle)

    assert handle.torn_down
    assert seen.took_away(handle.container_name)


class _SilentSession(_FakeSession):
    def refresh(self) -> bool:
        return False


class _SilentGateway(_FakeGateway):
    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> _SilentSession:
        self.session = _SilentSession()
        return self.session


def test_a_gateway_that_will_not_say_what_it_saw_takes_the_sandbox_away(
    tmp_path: Path,
) -> None:
    seen = _Seen()
    backend = seen.backend(
        upstreams=(_UPSTREAM,), environ={_TOKEN_ENV: _CANARY}, gateway_factory=_SilentGateway
    )
    handle = backend.create(_credentialed(tmp_path / "w"))
    assert isinstance(handle, DockerHandle)

    with pytest.raises(SandboxError) as raised:
        _run(backend, handle)

    assert str(raised.value) == _SILENT
    assert handle.torn_down
    assert seen.took_away(handle.container_name)


def test_a_clock_that_steps_back_leaves_no_negative_wall(tmp_path: Path) -> None:
    ticks = iter([10.0, 9.25])
    backend = _Seen().backend(clock=lambda: next(ticks))

    result = backend.exec(_handle(backend, tmp_path), ["/bin/agent"], **_RUN)  # type: ignore[arg-type]

    assert result.wall_seconds == 0.0


# --- the copy of the tree -----------------------------------------------------------------------


def test_the_copy_keeps_a_link_a_link(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "target.txt").write_text("read\n", encoding="utf-8")
    os.symlink("target.txt", work / "link")
    os.symlink("nowhere", work / "dangling")
    backend = _Seen().backend()
    dest = tmp_path / "out"

    backend.copy_out(_handle(backend, tmp_path), dest)

    assert os.readlink(dest / "link") == "target.txt"
    assert os.readlink(dest / "dangling") == "nowhere"
    assert (dest / "link").is_symlink()


def test_the_copy_replaces_what_stood_where_it_goes(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "README").write_text("read\n", encoding="utf-8")
    backend = _Seen().backend()
    handle = _handle(backend, tmp_path)
    dest = tmp_path / "out"
    (dest / "old").mkdir(parents=True)
    (dest / "old" / "stale.txt").write_text("stale\n", encoding="utf-8")

    backend.copy_out(handle, dest)

    assert {one.relative_to(dest).as_posix() for one in dest.rglob("*")} == {"README"}


def test_a_copy_from_a_sandbox_that_is_gone_is_refused_in_these_words(tmp_path: Path) -> None:
    backend = _Seen().backend()
    handle = _handle(backend, tmp_path)
    backend.destroy(handle)

    with pytest.raises(SandboxError) as raised:
        backend.copy_out(handle, tmp_path / "out")

    assert str(raised.value) == "cannot copy_out from destroyed docker sandbox"
