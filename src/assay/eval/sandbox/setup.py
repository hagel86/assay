"""A sandbox backend that can run a setup command for a trial.

``SandboxBackend`` is the six operations every backend offers a trial. ``SetupSandbox`` adds
three that the Docker backend and the OpenShell backend both offer: ``setup``, a command run in
the trial's sandbox before the agent's and answered with how it ended and with what it changed
in the work tree; ``prepare``, which makes a sandbox of its own for such a command and takes it
away again; and a ``copy_out`` that leaves the paths it is given out of the copy. A trial runs
a setup command where the eval config names one for its task's source (`assay.eval.setup`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from assay.eval.sandbox.base import (
    CredentialBinding,
    ExecResult,
    SandboxBackend,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)


def setup_spec(
    name: str,
    image: str,
    work_tree: Path,
    limits: SandboxLimits,
    credentials: Sequence[CredentialBinding] = (),
) -> SandboxSpec:
    """The spec a setup command's sandbox is made from: a name, the image, the limits and the
    work tree, and nothing else — no egress, no inputs, no bundle, none of the environment the
    harness is given. Each credential's variable is in it empty, over anything the image bakes
    in under its name. A setup command is no harness's and no arm's: it does the same to the
    tree whatever agent is to work in it."""
    return SandboxSpec(
        name=name,
        image=image,
        work_tree=work_tree,
        input_files={},
        bundle=None,
        env={binding.env_var: "" for binding in credentials},
        limits=limits,
    )


def bare_spec(spec: SandboxSpec) -> SandboxSpec:
    """:func:`setup_spec` for ``spec``: its image, limits and work tree, and of its credentials
    the variables' names alone."""
    return setup_spec(spec.name, spec.image, spec.work_tree, spec.limits, spec.credentials)


class TreeNotBroughtBack(SandboxError):
    """A setup command ran, and the tree it left in its sandbox could not be taken back as it
    lies: refused on its way out, or left so that it cannot be read to say what it changed.
    The sandbox's refusal is the message; ``result`` is how the command ended."""

    def __init__(self, said: str, result: ExecResult) -> None:
        super().__init__(said)
        self.result = result


@runtime_checkable
class SetupSandbox(SandboxBackend, Protocol):
    """A sandbox backend that runs a setup command, and leaves what a trial names out of the
    copy it takes of the tree."""

    def prepare(
        self,
        spec: SandboxSpec,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run the setup command ``argv`` on ``spec``'s work tree before any sandbox of the
        agent's is made, and answer as ``setup`` does.

        The sandbox the command runs in is made from the spec's image, limits and work tree
        alone, and is gone when this returns, whatever came of the command: no network, no
        credential, no gateway, none of the inputs, the bundle or the environment the harness
        is given. On the Docker backend the tree is the host's, mounted; on the OpenShell
        backend it is the sandbox's own, and the tree the sandbox hands back stands on the host
        in place of the one sent. What cannot be run, listed or brought back is the sandbox's
        own refusal (``SandboxError``); how the command ended is the trial's to read."""
        ...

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
