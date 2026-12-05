"""The OpenShell SandboxBackend: one sandbox per trial, through the ``openshell`` CLI (EV19)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

# Every command the backend runs in a sandbox for itself starts with this line, so that
# a double can tell it from the agent's.
HELPER_MARK = "# assay:"
# What such a command says, one fact to a line.
PLACEHOLDER_LINE = "assay:placeholder="
GROUPS_LINE = "assay:groups="
KILLED_LINE = "assay:killed="


@dataclass(frozen=True)
class CliResult:
    """What one ``openshell`` command came back with."""

    code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool


class CliRunner(Protocol):
    """One ``openshell`` command, each of its streams kept up to ``max_output_bytes``."""

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult: ...


def openshell_child_env() -> dict[str, str]:
    """The environment of an ``openshell`` CLI call."""
    raise NotImplementedError


def cli_runner(binary: str = "openshell") -> CliRunner:
    """The runner that runs ``binary``."""
    raise NotImplementedError
