"""A sandbox that can run a setup command, for tests: the fake backend as the Docker one is
where a setup command runs. The command's step changes the tree the sandbox mounts; what it
changed is read off that tree, on the host; and the copy of the tree leaves out what a trial
names, as the Docker backend's copy does."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

from assay.eval.sandbox.base import ExecResult, SandboxError, SandboxHandle, SandboxSpec
from assay.eval.sandbox.changes import changed, describe, roots
from assay.eval.sandbox.docker_backend import _leaving_out
from assay.eval.sandbox.setup import TreeNotBroughtBack, bare_spec
from assay.testing.fake_sandbox import FakeBackend, FakeHandle


class FakeSetupBackend(FakeBackend):
    """``FakeBackend`` that answers ``setup`` as the Docker backend does. The command takes the
    next step of the script: what that step's ``mutate`` does to the work tree is what the
    command changed. Each call is kept in ``calls``: ``("setup", (argv, "none", timeout,
    max_output_bytes))``, the network named as the one it ran on."""

    def prepare(
        self,
        spec: SandboxSpec,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """The Docker backend's ``prepare``: a sandbox of the spec's image, limits and work tree
        alone, the command run in it by ``setup``, and the sandbox gone after, whatever came
        of the command."""
        bare = bare_spec(spec)
        handle = self.create(bare)
        try:
            return self.setup(handle, argv, timeout=timeout, max_output_bytes=max_output_bytes)
        finally:
            self.destroy(handle)

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        assert isinstance(handle, FakeHandle)
        if handle.destroyed:
            raise SandboxError("cannot run a setup command on a destroyed sandbox")
        self.calls.append(("setup", (tuple(argv), "none", timeout, max_output_bytes)))
        work = handle.spec.work_tree
        before = describe(work)
        try:
            result = self.exec(
                handle,
                argv,
                stdin=None,
                timeout=timeout,
                max_output_bytes=max_output_bytes,
                env=None,
            )
            return result, roots(changed(before, self._after(tree=work, ended=result)))
        finally:
            # `exec` kept its own record of the run. It was the setup command's, and the one
            # above is the record of it: taken out by what it is, for where several trials run
            # at once another command's record may have come after it.
            self.calls.remove(("exec", (tuple(argv), None, timeout, max_output_bytes)))

    def _after(self, tree: Path, ended: ExecResult) -> dict[str, str]:
        """The tree as the command left it, as the Docker backend reads it after the command;
        a tree that cannot be read is refused as that backend refuses it, with how the command
        ended."""
        try:
            return describe(tree)
        except SandboxError as error:
            raise TreeNotBroughtBack(
                f"the tree the command left cannot be read: {error}", ended
            ) from None

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        assert isinstance(handle, FakeHandle)
        if handle.destroyed:
            raise SandboxError("cannot copy_out from destroyed sandbox")
        self.calls.append(("copy_out", dest))
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(handle.spec.work_tree, dest, symlinks=True, ignore=_leaving_out(exclude))
