"""A/B/C validation of one candidate (COLLECTOR 5.5, 5.6): the runner contract and results.

This module is a stub: only the types exist; ``validate`` is not written yet.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol


class RunnerTimeout(Exception):
    """The runner killed a run that went over its time box."""


class RunnerInstallError(Exception):
    """The runner could not install or start the environment for a run."""


class TestRunner(Protocol):
    """Runs the test command on a tree in an image: ``(exit_code, log)``.

    A run over its time box raises :class:`RunnerTimeout`; an install failure raises
    :class:`RunnerInstallError` or exits 125.
    """

    __test__: ClassVar[bool] = False

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]: ...


@dataclass(frozen=True)
class Trees:
    """The three trees of COLLECTOR 5.5: A base, B base + test patch, C base + both patches."""

    base: Path
    with_tests: Path
    with_fix: Path


@dataclass(frozen=True)
class Validated:
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    fail_to_fail: tuple[str, ...]
    pass_to_fail: tuple[str, ...]
    varying: tuple[str, ...]
    flake_runs: int
    flake_policy: str
    g1_oracle: bool
    g2_pre_fix_failure: bool
    g3_flakiness: bool


@dataclass(frozen=True)
class Rejected:
    code: str
    step: str
    detail: str


def validate(
    runner: TestRunner,
    *,
    image_digest: str,
    trees: Trees,
    test_cmd: Sequence[str],
    timeout: timedelta,
    flake_runs: int,
    flake_policy: str = "instance",
) -> Validated | Rejected:
    """Not written yet: always rejects."""
    return Rejected("stub", "A", "")
