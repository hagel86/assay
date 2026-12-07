"""The run's caps on work, as the run goes (EV16)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from assay.eval.gateway import provider_failure
from assay.eval.trial import TrialExecution
from assay.eval.types import BudgetSpec
from assay.types import Outcome

AT_TOKEN_CAP = "stopped at budget.max_tokens"
# Trials in a row cut off by the provider, by its limit or by an error of its own, that
# stop the run: the provider is down, and the trials after them would be more of the same.
MAX_CUT_OFF_IN_A_ROW = 3


@dataclass(frozen=True)
class BudgetStatus:
    """What the guard knows of the run's spending."""

    tokens_used: int | None  # None until a trial has reported a count
    unmeasured_trials: int
    consecutive_limits: int  # trials in a row cut off by the provider, by limit or by error
    stopped_for: str | None


class BudgetGuard:
    """Says whether a trial may start, from what the finished ones spent.

    Dollars cannot be counted under a subscription token (D4), so a run is capped by the
    tokens it uses, where they are measured. A trial that reports no count is a gap in the
    total and never a zero: the cap bites on what was measured, and ``status`` says how
    many trials are missing from it.

    The guard stops a run too when trial after trial is cut off by the provider, by its
    limit or by an error of its own (SPEC.md, 4.7), and nothing else finishes between.
    """

    def __init__(self, budget: BudgetSpec) -> None:
        self._budget = budget
        self._tokens: int | None = None
        self._unmeasured = 0
        # The trials in a row cut off by the provider, each by what.
        self._cut_off_by: list[str] = []

    def count(self, input_tokens: int | None, output_tokens: int | None) -> None:
        """The tokens of one trial that is over, as its result or its stored row says them."""
        if input_tokens is None or output_tokens is None:
            self._unmeasured += 1
        else:
            self._tokens = (self._tokens or 0) + input_tokens + output_tokens

    def record(self, execution: TrialExecution) -> None:
        """One finished trial, in the order the run's trials complete."""
        self.count(execution.input_tokens, execution.output_tokens)
        failed = (
            provider_failure(execution.error_code)
            if execution.outcome is Outcome.INFRA_ERROR
            else None
        )
        if failed is None:
            self._cut_off_by = []
        else:
            self._cut_off_by.append(failed)

    def may_start(self) -> str | None:
        """Why no trial may start now, or None when one may."""
        cap = self._budget.max_tokens
        if cap is not None and self._tokens is not None and self._tokens >= cap:
            return AT_TOKEN_CAP
        if len(self._cut_off_by) >= MAX_CUT_OFF_IN_A_ROW:
            return _stopped_after(self._cut_off_by)
        return None

    def status(self) -> BudgetStatus:
        return BudgetStatus(self._tokens, self._unmeasured, len(self._cut_off_by), self.may_start())


def _stopped_after(row: Sequence[str]) -> str:
    """Why the run stopped: the trials in a row cut off by the provider, said by what cut
    them off where it was one thing, and as the provider's doing where it was more."""
    count = len(row)
    if len(set(row)) == 1:
        return f"stopped after {count} consecutive {row[0]} trials"
    return f"stopped after {count} consecutive trials cut off by the provider"
