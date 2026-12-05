"""What runs inside a sandbox for the backend, and what comes back from it (EV19)."""

from __future__ import annotations

from pathlib import Path

from assay.eval.sandbox.base import EgressDenial, SandboxSpec

# Every command the backend runs in a sandbox for itself starts with this line, so that
# a double can tell it from the agent's.
HELPER_MARK = "# assay:"
# What such a command says, one fact to a line.
PLACEHOLDER_LINE = "assay:placeholder="
GROUPS_LINE = "assay:groups="
KILLED_LINE = "assay:killed="


# Arguments: the archive's path and the credential's variable. Unpacks the archive under the
# root and says what the variable holds inside and which process groups are the sandbox's own.
SETTLE = HELPER_MARK + "none\n"

# The work tree as an archive on stdout.
TREE = HELPER_MARK + "none\n"

# Arguments: the process groups to keep. Kills every process outside them and its own.
KILL_LEFT = HELPER_MARK + "none\n"


def denials_in(log: str) -> tuple[EgressDenial, ...]:
    """The connections the sandbox's log says were denied."""
    raise NotImplementedError


def pack(archive: Path, spec: SandboxSpec) -> None:
    """Write one archive of what goes into the trial's sandbox."""
    raise NotImplementedError
