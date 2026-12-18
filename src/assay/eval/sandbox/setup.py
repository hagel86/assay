"""A sandbox backend that can run a setup command for a trial.

``SandboxBackend`` is the six operations every backend offers a trial. A backend that offers a
seventh, :class:`SetupSandbox`, can be given a setup command to run in the trial's sandbox
before the agent's; a trial that names one asks for a backend that can, and one that cannot
says so before anything is made. The Docker backend and the OpenShell backend both can.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from assay.eval.sandbox.base import ExecResult, SandboxBackend, SandboxHandle


@runtime_checkable
class SetupSandbox(SandboxBackend, Protocol):
    """A sandbox backend that runs a setup command, and leaves what a trial names out of the
    copy it takes of the tree."""

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run ``argv`` in the sandbox's work tree, on no network, before the agent's command.
        Said: how the run ended, and the outermost paths the command created, changed or
        removed under the work tree."""
        ...

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        """The work tree put at ``dest`` without the paths ``exclude`` names, from the tree's
        root, and all that is under them."""
        ...
