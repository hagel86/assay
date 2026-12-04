"""Same-task paired comparison of two or more arms with the verdict table of 7.3 (EV13)."""

from __future__ import annotations

from dataclasses import dataclass

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig

UNMATCHED = "unmatched"


class EmptyComparisonError(ValueError):
    """Raised when two arms share no task that has a valid trial in both."""


@dataclass(frozen=True)
class ArmRef:
    """One arm of one run, written ``RUN_ID:ARM_ID`` on the command line."""

    run_id: str
    arm_id: str

    def __str__(self) -> str:
        raise NotImplementedError

    @classmethod
    def parse(cls, text: str) -> ArmRef:
        raise NotImplementedError


@dataclass(frozen=True)
class Comparison:
    """Arm ``a`` against arm ``b`` on the tasks valid in both."""

    a: ArmRef
    b: ArmRef
    verdict: str
    better: ArmRef | None
    unmatched_reason: str | None
    n_tasks: int
    dropped_a: tuple[str, ...]
    dropped_b: tuple[str, ...]
    pass_at_1_a: float | None
    pass_at_1_b: float | None
    a_pass_b_fail: int
    b_pass_a_fail: int
    both_pass: int
    both_fail: int
    discordance: float | None
    correlation: float | None
    delta: float | None
    ci: tuple[float, float] | None
    test: str | None
    p_raw: float | None
    p_adjusted: float | None
    mde: float | None
    status_a: str
    status_b: str
    valid_a: int
    planned_a: int
    valid_b: int
    planned_b: int
    incomplete: bool


@dataclass(frozen=True)
class ComparisonSet:
    """Every pair asked for, in order."""

    comparisons: tuple[Comparison, ...]


def decide_verdict(
    delta: float, ci: tuple[float, float], p_adjusted: float, mde: float
) -> tuple[str, str | None]:
    """The verdict of 7.3, and the side (``"a"`` or ``"b"``) it favours."""
    raise NotImplementedError


def compare(
    store: EvalStore,
    *arms: ArmRef | str,
    catalog: FileCatalog | None = None,
    config: EvalConfig | None = None,
) -> ComparisonSet:
    """Compare every pair of ``arms`` (two or more) on the tasks valid in both."""
    raise NotImplementedError
