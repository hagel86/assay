"""A scripted ``TestRunner`` for tests of code that validates candidates.

Each ``run`` call is recorded and answered with the next scripted item in
order: either a ``(exit_code, log)`` tuple or an ``Exception`` to raise.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path


@dataclass(frozen=True)
class RunnerCall:
    image_digest: str
    tree: Path
    test_cmd: tuple[str, ...]
    timeout: timedelta


class FakeTestRunner:
    __test__ = False

    def __init__(self, script: Iterable[tuple[int, str] | Exception]) -> None:
        self.script = list(script)
        self.calls: list[RunnerCall] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        number = len(self.calls) + 1
        self.calls.append(RunnerCall(image_digest, tree, tuple(test_cmd), timeout))
        if number > len(self.script):
            raise AssertionError(
                f"the fake test runner was called {number} times"
                f" but its script has {len(self.script)} results"
            )
        item = self.script[number - 1]
        if isinstance(item, Exception):
            raise item
        return item
