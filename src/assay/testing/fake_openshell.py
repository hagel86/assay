"""A scripted ``openshell`` CLI for the OpenShell backend's tests (EV19)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from assay.eval.sandbox.openshell_backend import CliResult


@dataclass
class FakeSandbox:
    """What the fake keeps of a sandbox it made: what it was told, and what it holds."""

    name: str
    image: str
    env: dict[str, str] = field(default_factory=dict)
    providers: list[str] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)


class FakeOpenShell:
    """The ``openshell`` CLI, as the backend's tests give it one."""

    __test__ = False

    def __init__(
        self,
        *,
        log: str = "",
        placeholder: str = "openshell:resolve:env:fake-placeholder-0123456789",
        groups: tuple[int, ...] = (1, 72),
        fail: dict[str, tuple[int, str]] | None = None,
        agent: CliResult | Callable[[Sequence[str]], CliResult] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.stdins: list[bytes | None] = []
        self.agent_commands: list[list[str]] = []
        self.sandboxes: dict[str, FakeSandbox] = {}
        self.log = log
        self.fail = {} if fail is None else fail
        self.agent = agent

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        argv = list(argv)
        self.calls.append(argv)
        self.stdins.append(stdin)
        raise NotImplementedError
