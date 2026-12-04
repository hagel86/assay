"""The run's caps on work, as the run goes (EV16)."""

from __future__ import annotations

from assay.eval.trial import TrialExecution
from assay.eval.types import BudgetSpec


class BudgetStatus:
    """What the guard knows of the run's spending. All of it unknown or none so far."""

    tokens_used: int | None = None
    unmeasured_trials: int = 0
    consecutive_limits: int = 0
    stopped_for: str | None = None


class BudgetGuard:
    """Says whether a trial may start, from what the finished ones spent."""

    def __init__(self, budget: BudgetSpec) -> None:
        self._budget = budget

    def record(self, execution: TrialExecution) -> None:
        """One finished trial, in completion order."""
        _ = execution

    def may_start(self) -> str | None:
        """Why no trial may start now, or None when one may."""
        return None

    def status(self) -> BudgetStatus:
        return BudgetStatus()
