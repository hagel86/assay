"""The fake backend that can run a setup command: the tree copied out of it leaves out what a
trial names, as the Docker backend's copy does, and keeps links as links."""

from __future__ import annotations

import os
from pathlib import Path

from assay.eval.sandbox.base import SandboxHandle, SandboxLimits, SandboxSpec
from assay.testing.fake_setup import FakeSetupBackend

_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)


def _backend(work: Path) -> tuple[FakeSetupBackend, SandboxHandle]:
    """The backend, and a handle to a sandbox mounting ``work``: three files, one of them under
    a directory, and a link beside it."""
    for name, text in {"a.txt": "one\n", "held/deep/b.txt": "two\n", "c/c.txt": "three\n"}.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    os.symlink("../a.txt", work / "held" / "link")
    os.symlink("a.txt", work / "top-link")
    backend = FakeSetupBackend()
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
