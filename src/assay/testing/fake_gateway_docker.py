"""A docker CLI for tests of the gateway container (EV14b, option B, stub)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


class FakeGatewayDocker:
    """A docker CLI for the gateway container's tests. See the module."""

    __test__ = False

    def __init__(
        self,
        *,
        address: str = "127.0.0.1",
        fail: Sequence[str] = (),
        live: bool = True,
        die_with: str | None = None,
        deaf: bool = False,
    ) -> None:
        self.calls: list[list[str]] = []
        self.call_envs: list[dict[str, str]] = []
        self.networks: set[str] = set()
        self.containers: dict[str, Any] = {}
        self.opened: list[dict[str, Any]] = []
        self.state_reply: dict[str, Any] = {"open": False}
        self.fail = tuple(fail)
        _ = address, live, die_with, deaf

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        raise NotImplementedError

    def stream(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        raise NotImplementedError

    def starting(self, *prefix: str) -> list[list[str]]:
        raise NotImplementedError

    def alive(self, name: str) -> bool:
        raise NotImplementedError

    def logs(self, name: str) -> str:
        raise NotImplementedError

    def shutdown(self) -> None:
        return None
