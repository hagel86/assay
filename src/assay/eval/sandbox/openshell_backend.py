"""The OpenShell SandboxBackend: one sandbox per trial, through the ``openshell`` CLI (EV19)."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from assay.docker import streaming_runner_bytes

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


# What an ``openshell`` CLI call is given of the host's environment: where its own config and
# its gateway are found, and nothing that could carry a token. The CLI's variables name a
# gateway, a workspace and how long to wait; none of them is a credential.
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "OPENSHELL_GATEWAY",
    "OPENSHELL_GATEWAY_ENDPOINT",
    "OPENSHELL_GATEWAY_INSECURE",
    "OPENSHELL_WORKSPACE",
    "OPENSHELL_COLOR",
    "OPENSHELL_PROVISION_TIMEOUT",
    "OPENSHELL_CREATE_RETRY_TIMEOUT",
)


def openshell_child_env() -> dict[str, str]:
    """The environment of an ``openshell`` CLI call: the allowlisted variables of the caller's
    environment, when set, and nothing else. No ``ASSAY_*`` variable, no token, no other
    secret reaches the CLI."""
    return {name: value for name in _CHILD_ENV_KEYS if (value := os.environ.get(name)) is not None}


def cli_runner(binary: str = "openshell") -> CliRunner:
    """Run ``binary``, with the allowlisted environment. Its output comes back as bytes.

    A missing binary is the system's error (``OSError``); the caller makes it the sandbox's.
    """

    def run(
        argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        code, out, err, truncated = streaming_runner_bytes(
            [binary, *argv], openshell_child_env(), timeout, stdin, max_output_bytes
        )
        return CliResult(code=code, stdout=out, stderr=err, truncated=truncated)

    return run
