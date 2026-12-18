"""A sandbox that can run a setup command, for tests: the fake backend as the Docker one is
where a setup command runs. The command's step changes the tree the sandbox mounts; what it
changed is read off that tree, on the host; and the copy of the tree leaves out what a trial
names."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Sequence
from datetime import timedelta
from pathlib import Path

from assay.eval.sandbox.base import ExecResult, SandboxHandle
from assay.eval.sandbox.changes import changed, describe, roots
from assay.testing.fake_sandbox import FakeBackend, FakeHandle


class FakeSetupBackend(FakeBackend):
    """``FakeBackend`` that answers ``setup`` as the Docker backend does. The command takes the
    next step of the script: what that step's ``mutate`` does to the work tree is what the
    command changed. Each call is kept in ``calls``: ``("setup", (argv, "none", timeout,
    max_output_bytes))``, the network named as the one it ran on."""

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        assert isinstance(handle, FakeHandle), "the fake's own handles alone"
        assert not handle.destroyed, "cannot run a setup command on a destroyed sandbox"
        self.calls.append(("setup", (tuple(argv), "none", timeout, max_output_bytes)))
        work = handle.spec.work_tree
        before = describe(work)
        try:
            return self.exec(
                handle,
                argv,
                stdin=None,
                timeout=timeout,
                max_output_bytes=max_output_bytes,
                env=None,
            ), roots(changed(before, describe(work)))
        finally:
            self.calls.pop()  # `exec` kept its own call: it was the setup command's

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        assert isinstance(handle, FakeHandle), "the fake's own handles alone"
        assert not handle.destroyed, "cannot copy_out from destroyed sandbox"
        self.calls.append(("copy_out", dest))
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(
            handle.spec.work_tree,
            dest,
            symlinks=True,
            ignore=_leaving_out(exclude) if exclude else None,
        )


def _leaving_out(paths: Sequence[str]) -> Callable[[str, list[str]], list[str]]:
    """What ``shutil.copytree`` is to leave out at each directory it reaches: the names that,
    as paths from the tree's root, are among ``paths``."""
    left_out = set(paths)
    root: list[str] = []

    def ignore(where: str, names: list[str]) -> list[str]:
        if not root:
            root.append(where)
        under = os.path.relpath(where, root[0])
        return [one for one in names if (one if under == "." else f"{under}/{one}") in left_out]

    return ignore
