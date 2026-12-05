"""How the harness talks to a gateway container's control endpoint (EV14b, stub)."""

from __future__ import annotations

from typing import Any


class ControlError(Exception):
    """A control call that came back with nothing the harness can read."""


def control_argv(
    container: str, port: int, method: str, *, path: str = "/session", timeout: float = 10.0
) -> list[str]:
    raise NotImplementedError


def control_stdin(body: object | None) -> str | None:
    raise NotImplementedError


def read_control(code: int | None, stdout: str, stderr: str) -> tuple[int, Any]:
    raise NotImplementedError
