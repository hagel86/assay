"""The run's caps on work, as the run goes (EV16)."""

from __future__ import annotations

from dataclasses import dataclass

from assay.eval.trial import TrialExecution
from assay.eval.types import BudgetSpec
from assay.types import Outcome

AT_TOKEN_CAP = "stopped at budget.max_tokens"
LIMITED_IN_A_ROW = "stopped after 3 consecutive provider_limit trials"
_MAX_CONSECUTIVE_LIMITS = 3


@dataclass(frozen=True)
class BudgetStatus:
    """What the guard knows of the run's spending."""

    tokens_used: int | None  # None until a trial has reported a count
    unmeasured_trials: int
    consecutive_limits: int
    stopped_for: str | None


class BudgetGuard:
    """Says whether a trial may start, from what the finished ones spent.

    Dollars cannot be counted under a subscription token (D4), so a run is capped by the
    tokens it uses, where they are measured. A trial that reports no count is a gap in the
    total and never a zero: the cap bites on what was measured, and ``status`` says how
    many trials are missing from it.
    """

    def __init__(self, budget: BudgetSpec) -> None:
        self._budget = budget
        self._tokens: int | None = None
        self._unmeasured = 0
        self._consecutive_limits = 0

    def count(self, input_tokens: int | None, output_tokens: int | None) -> None:
        """The tokens of one trial that is over, as its result or its stored row says them."""
        if input_tokens is None or output_tokens is None:
            self._unmeasured += 1
        else:
            self._tokens = (self._tokens or 0) + input_tokens + output_tokens

    def record(self, execution: TrialExecution) -> None:
        """One finished trial, in the order the run's trials complete."""
        self.count(execution.input_tokens, execution.output_tokens)
        limited = (
            execution.outcome is Outcome.INFRA_ERROR and execution.error_code == "provider_limit"
        )
        self._consecutive_limits = self._consecutive_limits + 1 if limited else 0

    def may_start(self) -> str | None:
        """Why no trial may start now, or None when one may."""
        cap = self._budget.max_tokens
        if self._consecutive_limits >= _MAX_CONSECUTIVE_LIMITS:
            return LIMITED_IN_A_ROW
        if cap is not None and self._tokens is not None and self._tokens >= cap:
            return AT_TOKEN_CAP
        return None

    def status(self) -> BudgetStatus:
        return BudgetStatus(
            self._tokens, self._unmeasured, self._consecutive_limits, self.may_start()
        )
