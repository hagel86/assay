"""The fake backend that can run a setup command: the tree copied out of it leaves out what a
trial names, as the Docker backend's copy does, and keeps links as links; a setup command is
recorded and run as the agent's command is; and a sandbox that is gone answers neither."""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from assay.eval.sandbox.base import (
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)
from assay.testing.fake_sandbox import FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend

_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)


def _backend(
    work: Path, backend: FakeSetupBackend | None = None
) -> tuple[FakeSetupBackend, SandboxHandle]:
    """The backend, and a handle to a sandbox mounting ``work``: three files, one of them under
    a directory, and a link beside it."""
    for name, text in {"a.txt": "one\n", "held/deep/b.txt": "two\n", "c/c.txt": "three\n"}.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    os.symlink("../a.txt", work / "held" / "link")
    os.symlink("a.txt", work / "top-link")
    backend = backend if backend is not None else FakeSetupBackend()
    return backend, backend.create(
        SandboxSpec(
            name="one",
            image="sha256:" + "a" * 64,
            work_tree=work,
            input_files={},
            bundle=None,
            env={},
            limits=_LIMITS,
        )
    )


def _paths_of(tree: Path) -> list[str]:
    return sorted(str(one.relative_to(tree)) for one in tree.rglob("*"))


def test_the_tree_is_copied_out_without_what_is_named_and_its_links_as_links(
    tmp_path: Path,
) -> None:
    backend, handle = _backend(tmp_path / "work")

    backend.copy_out(handle, tmp_path / "out", exclude=("held",))

    out = tmp_path / "out"
    assert _paths_of(out) == ["a.txt", "c", "c/c.txt", "top-link"]
    assert os.readlink(out / "top-link") == "a.txt"
    assert backend.calls[-1:] == [("copy_out", out)]


def test_where_nothing_is_named_the_whole_tree_is_copied_out(tmp_path: Path) -> None:
    backend, handle = _backend(tmp_path / "work")

    backend.copy_out(handle, tmp_path / "out")

    out = tmp_path / "out"
    assert _paths_of(out) == [
        "a.txt",
        "c",
        "c/c.txt",
        "held",
        "held/deep",
        "held/deep/b.txt",
        "held/link",
        "top-link",
    ]
    assert os.readlink(out / "held" / "link") == "../a.txt"
    assert os.readlink(out / "top-link") == "a.txt"


def test_a_setup_command_is_recorded_and_run_as_the_agent_s_command_is(tmp_path: Path) -> None:
    work = tmp_path / "work"
    done = ExecResult(
        exit_code=0, timed_out=False, stdout="", stderr="", truncated=False, wall_seconds=0.0
    )
    backend, handle = _backend(work, FakeSetupBackend(script=[FakeExecStep(result=done)]))
    waited = timedelta(minutes=5)
    asked: list[tuple[Sequence[str], dict[str, Any]]] = []
    run = backend.exec

    def through(given: SandboxHandle, argv: Sequence[str], **what: Any) -> ExecResult:
        asked.append((argv, what))
        return run(given, argv, **what)

    backend.exec = through  # type: ignore[assignment]
    backend.setup(handle, ("make", "deps"), timeout=waited, max_output_bytes=4096)

    assert backend.calls[-1:] == [("setup", (("make", "deps"), "none", waited, 4096))]
    assert asked == [
        (
            ("make", "deps"),
            {"stdin": None, "timeout": waited, "max_output_bytes": 4096, "env": None},
        )
    ]


def test_a_setup_command_on_a_sandbox_that_is_gone_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    backend, handle = _backend(tmp_path / "work")
    backend.destroy(handle)

    with pytest.raises(SandboxError) as raised:
        backend.setup(handle, ["make"], timeout=timedelta(seconds=1), max_output_bytes=64)

    assert str(raised.value) == "cannot run a setup command on a destroyed sandbox"
    assert backend.calls[-1:] == [("destroy", "one")]


def test_the_tree_of_a_sandbox_that_is_gone_is_not_copied_out(tmp_path: Path) -> None:
    backend, handle = _backend(tmp_path / "work")
    backend.destroy(handle)

    with pytest.raises(SandboxError) as raised:
        backend.copy_out(handle, tmp_path / "out")

    assert str(raised.value) == "cannot copy_out from destroyed sandbox"
    assert backend.calls[-1:] == [("destroy", "one")]
    assert not (tmp_path / "out").exists()


def test_a_destination_that_stands_already_is_replaced_whole(tmp_path: Path) -> None:
    backend, handle = _backend(tmp_path / "work")
    out = tmp_path / "out"
    (out / "stale").mkdir(parents=True)
    (out / "stale" / "old.txt").write_text("old\n", encoding="utf-8")

    backend.copy_out(handle, out)

    assert _paths_of(out) == _paths_of(tmp_path / "work")
    assert (out / "a.txt").read_text(encoding="utf-8") == "one\n"
