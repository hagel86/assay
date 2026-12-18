"""A setup command on the Docker backend. It runs in the trial's own sandbox, under the work
tree the agent will find, with no network whatever egress the trial has; what it changed there
comes back with how its run ended; and what a trial then names is left out of the copy it takes
of the tree. Where nothing ran and nothing is named, all is as it was."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from test_eval_docker_backend_run import _spec
from test_eval_docker_egress import _CANARY, _TOKEN_ENV, _UPSTREAM, _FakeGateway
from test_eval_docker_egress import _spec as _credentialed

from assay.docker import ProcessRunner
from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle

_IMAGE = "sha256:" + "a" * 64
_TIMEOUT = timedelta(seconds=30)
_PLACEHOLDER = "fake-placeholder-0123456789"


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


def _env_flags(argv: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i in range(len(argv) - 1):
        if argv[i] == "-e":
            key, _, value = argv[i + 1].partition("=")
            out[key] = value
    return out


def _work_of(argv: Sequence[str]) -> Path:
    """The tree a `docker run` mounts at `/work`."""
    (mount,) = [one for one in _flag_values(argv, "-v") if one.endswith(":/work:rw")]
    return Path(mount[: -len(":/work:rw")])


def _docker() -> ProcessRunner:
    """A docker CLI that declares no image environment and fails at nothing."""

    def process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "")
        return (0, "", "")

    return process


class _Runs:
    """What a test's docker CLI was asked: each `docker run`'s argv, and what its streaming
    was given."""

    def __init__(self) -> None:
        self.argv: list[list[str]] = []
        self.given: list[tuple[str | None, float, int]] = []


def _backend(
    runs: _Runs,
    what_it_does: Callable[[Path], None] | None = None,
    credentialed: bool = False,
    **answers: Any,
) -> DockerBackend:
    """A backend whose every `docker run` is written to ``runs`` and does, in the tree it
    mounts, what ``what_it_does`` says, then answers ``answers`` — the fields of an
    ``ExecResult``. ``credentialed``: the trial has a gateway of its own, on a network."""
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
        runs.argv.append(list(argv))
        runs.given.append((stdin, timeout, max_output_bytes))
        if what_it_does is not None:
            what_it_does(_work_of(argv))
        return said["code"], said["stdout"], said["stderr"], said["truncated"]

    of_the_gateway: dict[str, Any] = (
        {
            "upstreams": (_UPSTREAM,),
            "environ": {_TOKEN_ENV: _CANARY},
            "gateway_factory": _FakeGateway,
        }
        if credentialed
        else {}
    )
    return DockerBackend(stream=stream, process=_docker(), **of_the_gateway)


def _makes_dependencies(work: Path) -> None:
    """What a package manager does: a tree of its own under the work tree, links among it."""
    (work / "node_modules" / "pkg").mkdir(parents=True)
    (work / "node_modules" / "pkg" / "index.js").write_text("module\n", encoding="utf-8")
    os.symlink("../pkg/index.js", work / "node_modules" / "run.js")


# --- running the command ------------------------------------------------------------------------


def test_the_command_runs_in_the_trial_s_sandbox_under_its_work_tree(tmp_path: Path) -> None:
    # One container, as the agent's command gets one: the image, the limits and the mounts of
    # the trial's own sandbox, with the work tree as its working directory.
    ran = _Runs()
    backend = _backend(ran, _makes_dependencies)
    handle = cast(DockerHandle, backend.create(_spec(tmp_path / "w")))

    result, moved = backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    (argv,) = ran.argv
    assert argv[:2] == ["docker", "run"]
    assert argv[-3:] == [_IMAGE, "make", "deps"]
    assert f"{handle.spec.work_tree}:/work:rw" in _flag_values(argv, "-v")
    assert _flag_values(argv, "-w") == ["/work"]
    assert _flag_values(argv, "--memory") == ["512m"]
    assert ran.given == [(None, 30.0, 4096)]
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out) == (
        0,
        "set up",
        "",
        False,
    )
    assert moved == ("node_modules",)


def test_the_command_runs_with_no_network_even_where_the_trial_reaches_a_gateway(
    tmp_path: Path,
) -> None:
    # A credentialed trial's sandbox is on a network of its own, with the gateway on it: the
    # agent's command runs there and holds the placeholder. The setup command runs on no
    # network and holds no placeholder: nothing it starts can reach the provider or spend the
    # trial's tokens.
    ran = _Runs()
    backend = _backend(ran, credentialed=True)
    handle = cast(DockerHandle, backend.create(_credentialed(tmp_path / "w")))
    assert handle.network_enabled

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)
    backend.exec(handle, ["/bin/agent"], stdin=None, timeout=_TIMEOUT, max_output_bytes=4096)

    set_up, agent = ran.argv
    assert _flag_values(set_up, "--network") == ["none"]
    (trial_network,) = _flag_values(agent, "--network")
    assert trial_network.startswith("assay-eval-net-"), trial_network
    assert _PLACEHOLDER not in set_up
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in _env_flags(set_up)
    assert _env_flags(agent)["CLAUDE_CODE_OAUTH_TOKEN"] == _PLACEHOLDER


def test_exec_runs_on_no_network_when_asked_to_and_on_the_trial_s_otherwise(tmp_path: Path) -> None:
    ran = _Runs()
    backend = _backend(ran, credentialed=True)
    handle = cast(DockerHandle, backend.create(_credentialed(tmp_path / "w")))

    for offline in (True, False):
        backend.exec(
            handle,
            ["/bin/agent"],
            stdin=None,
            timeout=_TIMEOUT,
            max_output_bytes=4096,
            offline=offline,
        )

    without, with_ = ran.argv
    assert _flag_values(without, "--network") == ["none"]
    assert _flag_values(with_, "--network")[0].startswith("assay-eval-net-")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in _env_flags(without)
    assert _env_flags(with_)["CLAUDE_CODE_OAUTH_TOKEN"] == _PLACEHOLDER


def test_how_the_run_ended_comes_back_as_it_did(tmp_path: Path) -> None:
    # The backend judges nothing: a command that fails and one that is cut off are the
    # trial's to read.
    failing = _backend(_Runs(), code=1, stdout="", stderr="no such package")
    result, _ = failing.setup(
        failing.create(_spec(tmp_path / "one")),
        ["make", "deps"],
        timeout=_TIMEOUT,
        max_output_bytes=10,
    )
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out) == (
        1,
        "",
        "no such package",
        False,
    )
    cut = _backend(_Runs(), code=None, stdout="", truncated=True)
    result, _ = cut.setup(
        cut.create(_spec(tmp_path / "two")),
        ["make", "deps"],
        timeout=_TIMEOUT,
        max_output_bytes=10,
    )
    assert (result.exit_code, result.timed_out, result.truncated) == (None, True, True)


def test_what_the_command_changed_comes_back_by_its_outermost_paths_and_nothing_else(
    tmp_path: Path,
) -> None:
    def builds(work: Path) -> None:
        _makes_dependencies(work)
        (work / "lock.json").write_text("{}\n", encoding="utf-8")
        (work / "src" / "gen").mkdir(parents=True)
        (work / "src" / "gen" / "a.go").write_text("package gen\n", encoding="utf-8")

    (tmp_path / "w" / "src").mkdir(parents=True)
    (tmp_path / "w" / "README").write_text("read\n", encoding="utf-8")
    (tmp_path / "w" / "src" / "main.go").write_text("package main\n", encoding="utf-8")
    backend = _backend(_Runs(), builds)
    handle = cast(DockerHandle, backend.create(_spec(tmp_path / "w")))

    _, moved = backend.setup(handle, ["make", "all"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert moved == ("lock.json", "node_modules", "src/gen")


def test_a_command_that_changed_nothing_moved_nothing(tmp_path: Path) -> None:
    backend = _backend(_Runs())
    handle = cast(DockerHandle, backend.create(_spec(tmp_path / "w")))

    _, moved = backend.setup(handle, ["true"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert moved == ()


def test_the_handle_is_as_it_was_for_the_agent_after_the_command(tmp_path: Path) -> None:
    ran = _Runs()
    backend = _backend(ran, _makes_dependencies, credentialed=True)
    handle = cast(DockerHandle, backend.create(_credentialed(tmp_path / "w")))
    before = (dict(handle.vars), handle.network_enabled)

    backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)

    assert (dict(handle.vars), handle.network_enabled) == before
    assert backend.denials(handle) == ()


def test_a_run_that_cannot_start_is_the_sandbox_s_own_failure(tmp_path: Path) -> None:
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
    handle = cast(DockerHandle, backend.create(_spec(tmp_path / "w")))

    with pytest.raises(SandboxError, match="failed to start docker"):
        backend.setup(handle, ["make", "deps"], timeout=_TIMEOUT, max_output_bytes=4096)


# --- the copy of the tree -----------------------------------------------------------------------


def _tree_with_dependencies(tmp_path: Path) -> Path:
    work = tmp_path / "w"
    work.mkdir()
    (work / "README").write_text("read\n", encoding="utf-8")
    _makes_dependencies(work)
    (work / "packages" / "app" / "node_modules").mkdir(parents=True)
    (work / "packages" / "app" / "node_modules" / "x.js").write_text("x\n", encoding="utf-8")
    (work / "packages" / "app" / "keep.txt").write_text("kept\n", encoding="utf-8")
    return work


def _paths_of(root: Path) -> set[str]:
    return {one.relative_to(root).as_posix() for one in root.rglob("*")}


def _copied(work: Path, dest: Path, *exclude: str) -> None:
    backend = DockerBackend(stream=_never_runs, process=_docker())
    backend.copy_out(backend.create(_spec(work)), dest, exclude=exclude)


def _never_runs(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    stdin: str | None,
    max_output_bytes: int,
) -> tuple[int | None, str, str, bool]:
    raise AssertionError(f"a container was started: {argv}")


def test_what_the_trial_names_is_left_out_of_the_copy_by_its_roots(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    dest = tmp_path / "out"

    _copied(work, dest, "node_modules", "packages/app/node_modules")

    assert _paths_of(dest) == {"README", "packages", "packages/app", "packages/app/keep.txt"}


def test_a_file_named_is_left_out_and_what_beside_it_stays(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    dest = tmp_path / "out"

    _copied(work, dest, "packages/app/keep.txt")

    assert _paths_of(dest) == {
        "README",
        "node_modules",
        "node_modules/pkg",
        "node_modules/pkg/index.js",
        "node_modules/run.js",
        "packages",
        "packages/app",
        "packages/app/node_modules",
        "packages/app/node_modules/x.js",
    }


def test_a_name_that_begins_with_one_left_out_is_not_left_out_with_it(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    (work / "node_modules_extra").mkdir()
    (work / "src" / "node_modules").mkdir(parents=True)
    (work / "src" / "node_modules" / "y.js").write_text("y\n", encoding="utf-8")
    dest = tmp_path / "out"

    _copied(work, dest, "node_modules")

    assert "node_modules" not in _paths_of(dest)
    assert {"node_modules_extra", "src", "src/node_modules", "src/node_modules/y.js"} <= _paths_of(
        dest
    )


def test_where_nothing_is_named_the_copy_is_the_whole_tree_as_it_was(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    dest = tmp_path / "out"

    _copied(work, dest)

    assert _paths_of(dest) == _paths_of(work)
    assert (dest / "README").read_text(encoding="utf-8") == "read\n"
    assert (dest / "node_modules" / "run.js").is_symlink()
    assert os.readlink(dest / "node_modules" / "run.js") == "../pkg/index.js"
    (dest / "node_modules" / "pkg" / "index.js").write_text("another\n", encoding="utf-8")
    assert (work / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8") == "module\n"


def test_a_name_left_out_that_is_not_there_makes_no_difference(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    left_out, whole = tmp_path / "out", tmp_path / "whole"

    _copied(work, left_out, "gone", "node_modules/nothing.txt")
    _copied(work, whole)

    assert _paths_of(left_out) == _paths_of(whole)


def test_the_copy_replaces_what_stood_where_it_goes(tmp_path: Path) -> None:
    work = _tree_with_dependencies(tmp_path)
    dest = tmp_path / "out"
    (dest / "node_modules" / "old").mkdir(parents=True)
    (dest / "node_modules" / "old" / "stale.js").write_text("stale\n", encoding="utf-8")

    _copied(work, dest, "node_modules")

    assert "node_modules" not in _paths_of(dest)
    assert "README" in _paths_of(dest)


def test_the_copy_refuses_a_sandbox_that_is_gone(tmp_path: Path) -> None:
    backend = DockerBackend(stream=_never_runs, process=_docker())
    handle = backend.create(_spec(_tree_with_dependencies(tmp_path)))
    backend.destroy(handle)

    with pytest.raises(SandboxError, match="destroyed"):
        backend.copy_out(handle, tmp_path / "out", exclude=("node_modules",))
