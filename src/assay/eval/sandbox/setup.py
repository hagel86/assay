"""A sandbox backend that can run a setup command for a trial.

``SandboxBackend`` is the six operations every backend offers a trial. ``SetupSandbox`` adds two
that the Docker backend and the OpenShell backend both offer: ``setup``, a command run in the
trial's sandbox before the agent's and answered with how it ended and with what it changed in
the work tree, and a ``copy_out`` that leaves the paths it is given out of the copy. No trial
runs a setup command: the eval config names none.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from assay.eval.sandbox.base import ExecResult, SandboxBackend, SandboxHandle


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
        """Run ``argv`` in the sandbox's work tree before the agent's command. Said: how the
        run ended, and the outermost paths the command created, changed or removed under the
        work tree.

        What the command can reach is the backend's to say, and each says: the Docker
        backend's runs on no network and holds none of the trial's credentials; the OpenShell
        backend's runs as the agent's command does, under the sandbox's own policy, and what
        that policy refuses it is logged with the agent's refusals."""
        ...

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        """The work tree put at ``dest`` without the paths ``exclude`` names, from the tree's
        root, and all that is under them. A later copy of the same tree is the caller's to
        name them for again: a backend may have taken them out of the sandbox's own tree with
        the first copy, or have left them there."""
        ...
