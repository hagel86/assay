"""Fresh-container grader with test reset and report integrity checks (EV8)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from assay.collect.validation import TestRunner
from assay.docker import DockerLimits, DockerTestRunner, ProcessRunner, subprocess_runner
from assay.eval.tasks import EvalTask
from assay.eval.types import GradingSpec
from assay.types import Outcome


@dataclass(frozen=True)
class Grade:
    outcome: Outcome
    error_code: str | None
    f2p_passed: int
    f2p_total: int
    p2p_passed: int
    p2p_total: int
    exit_code: int | None
    log: str
    flags: tuple[str, ...] = ()
    dropped_test_paths: tuple[str, ...] = ()
    dropped_protected_paths: tuple[str, ...] = ()
    passed_tests: tuple[str, ...] = ()
    failed_tests: tuple[str, ...] = ()


class Grader:
    """Grades an extracted patch in a fresh hardened Docker container with no network."""

    def __init__(
        self,
        runner: TestRunner | None = None,
        *,
        config: GradingSpec = GradingSpec(),
        limits: DockerLimits | None = None,
        user: str = "host",
        process: ProcessRunner = subprocess_runner,
    ) -> None:
        self._config = config
        self._runner: TestRunner = (
            runner
            if runner is not None
            else DockerTestRunner(process=process, harden=True, limits=limits, user=user)
        )

    def grade(
        self,
        task: EvalTask,
        base_tree: Path,
        patch: str,
        *,
        workdir: Path,
        secrets: Sequence[str] = (),
    ) -> Grade:
        raise NotImplementedError
