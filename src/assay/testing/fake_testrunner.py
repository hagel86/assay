"""A scripted ``TestRunner`` for tests of code that validates candidates.

This module is a stub: it records nothing and answers every call with ``(0, "")``.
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
        self.calls: list[RunnerCall] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        return 0, ""
