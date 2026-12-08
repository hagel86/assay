"""What must hold of every run of the budget guard, held over what Hypothesis draws.

Item 5 of the testing-methods brief. ``test_eval_budget.py`` pins the guard's behaviour on
cases written by hand. Here a run is any sequence of finished trials, measured or not, cut
off by the provider or not, under any cap or none, and before and after each trial the
guard is checked against what it was given:

- its count is the sum of the tokens of the measured trials, and nothing else moves it: a
  trial that gave no count is a gap in the total and never a zero;
- it says the cap exactly when the count stands at the cap, and not one token before it;
- it says the limits exactly when the last three trials were cut off in a row.

And of two budgets: the one that lowers no cap is the one a run may be resumed under, a
lowered cap is named, and a cap that was never set cannot be lowered.
"""

from __future__ import annotations

from dataclasses import replace

from hypothesis import assume, example, given
from hypothesis import strategies as st

from assay.eval.budget import AT_TOKEN_CAP, MAX_CUT_OFF_IN_A_ROW, BudgetGuard
from assay.eval.config import budget_is_no_stricter
from assay.eval.trial import TrialExecution
from assay.eval.types import BudgetSpec
from assay.types import Outcome

# A trial: what it used, input and output (``None``: it gave no count), and what cut it off
# (``None`` when it was not cut off by the provider).
_TOKENS = st.none() | st.integers(min_value=0, max_value=5000)
_CUT_OFF = st.sampled_from((None, "provider_limit", "provider_error"))
_TRIAL = st.tuples(_TOKENS, _TOKENS, _CUT_OFF)
_RUN = st.lists(_TRIAL, max_size=12)
_CAP = st.none() | st.integers(min_value=1, max_value=20_000)

_BUDGET = st.builds(
    BudgetSpec,
    max_trials=st.integers(min_value=2, max_value=10**6),
    max_wall_hours=st.floats(min_value=2.0, max_value=10**6, allow_nan=False),
    max_tokens=st.integers(min_value=1, max_value=10**6),
    max_tokens_per_trial=st.integers(min_value=1, max_value=10**6),
)
_NAMED = ("max_trials", "max_wall_hours", "max_tokens", "max_tokens_per_trial")
_A_TRIAL = tuple[int | None, int | None, str | None]


def _execution(trial: _A_TRIAL) -> TrialExecution:
    measured, cut_off = trial[0] is not None and trial[1] is not None, trial[2]
    return TrialExecution(
        trial_id="t",
        outcome=Outcome.INFRA_ERROR if cut_off is not None else Outcome.PASSED,
        error_code=cut_off,
        input_tokens=trial[0] if measured else None,
        output_tokens=trial[1] if measured else None,
    )


def _graded(used_in: int | None, used_out: int | None) -> _A_TRIAL:
    """A trial that used so much and was not cut off."""
    return (used_in, used_out, None)


def _guard(cap: int | None) -> BudgetGuard:
    return BudgetGuard(BudgetSpec(max_trials=50, max_wall_hours=1.0, max_tokens=cap))


def _why(cap: int | None, counted: int | None, row: list[str]) -> str | None:
    """Why no trial may start, from what the run spent: the cap comes before the limits."""
    if cap is not None and counted is not None and counted >= cap:
        return AT_TOKEN_CAP
    if len(row) < MAX_CUT_OFF_IN_A_ROW:
        return None
    if len(set(row)) == 1:
        return f"stopped after {len(row)} consecutive {row[0]} trials"
    return f"stopped after {len(row)} consecutive trials cut off by the provider"


# The cap met and three cut off in a row at once: only then does it show which of the two
# the guard says first. Drawn at random, that came in three runs of four.
@example(
    cap=5,
    run=[(3, 2, "provider_limit"), (3, 2, "provider_limit"), (3, 2, "provider_limit")],
)
@given(cap=_CAP, run=_RUN)
def test_the_guard_counts_what_it_was_given_and_says_why_no_trial_may_start(
    cap: int | None, run: list[_A_TRIAL]
) -> None:
    guard = _guard(cap)
    counted: int | None = None
    gaps = 0
    row: list[str] = []
    for trial in run:
        # Before it, what the guard says follows from what it was given before.
        assert guard.may_start() == _why(cap, counted, row)
        guard.record(_execution(trial))
        if trial[0] is None or trial[1] is None:
            gaps += 1
        else:
            counted = (counted or 0) + trial[0] + trial[1]
        if trial[2] is not None:
            row.append(trial[2])
        else:
            row = []
        status = guard.status()
        assert (status.tokens_used, status.unmeasured_trials) == (counted, gaps)
        assert (status.consecutive_limits, status.stopped_for) == (
            len(row),
            _why(cap, counted, row),
        )
        # With no cap set, no count can reach one.
        if cap is None:
            assert status.stopped_for != AT_TOKEN_CAP


@given(
    total=st.integers(min_value=1, max_value=10**6),
    spends=st.lists(st.tuples(st.integers(0, 10**4), st.integers(0, 10**4)), max_size=6),
)
def test_the_cap_bites_on_the_token_and_not_one_token_before(
    total: int, spends: list[tuple[int, int]]
) -> None:
    # A run that spends exactly the cap, and the same run under a cap one token above it.
    rest = total - sum(a + b for a, b in spends)
    assume(rest >= 0)
    run = [_graded(a, b) for a, b in spends]
    run.append(_graded(rest, 0))
    on_it, above_it = _guard(total), _guard(total + 1)
    for nth, trial in enumerate(run):
        if nth < len(run) - 1 and rest > 0:
            # Before the last trial has spent its part, the count is still under the cap.
            assert on_it.may_start() is None
        on_it.record(_execution(trial))
        above_it.record(_execution(trial))
    assert on_it.may_start() == AT_TOKEN_CAP
    assert above_it.may_start() is None


def _moved(was: int | None, name: str, raised: set[str], lowered: set[str]) -> int | None:
    """A token cap with one change: up one, or down one. One that was never set cannot go down."""
    if name in raised:
        return (was or 0) + 1
    if name in lowered:
        return None if was is None else was - 1
    return was


@given(
    old=_BUDGET,
    raised=st.sets(st.sampled_from(_NAMED)),
    lowered=st.sets(st.sampled_from(_NAMED)),
)
def test_a_budget_that_lowers_no_cap_may_resume_a_run_and_a_lowered_cap_is_named(
    old: BudgetSpec, raised: set[str], lowered: set[str]
) -> None:
    assume(not raised & lowered)
    trials = old.max_trials + 1 if "max_trials" in raised else old.max_trials
    wall = old.max_wall_hours + 1.0 if "max_wall_hours" in raised else old.max_wall_hours
    if "max_trials" in lowered:
        trials = old.max_trials - 1
    if "max_wall_hours" in lowered:
        wall = old.max_wall_hours / 2.0
    new = BudgetSpec(
        max_trials=trials,
        max_wall_hours=wall,
        max_tokens=_moved(old.max_tokens, "max_tokens", raised, lowered),
        max_tokens_per_trial=_moved(
            old.max_tokens_per_trial, "max_tokens_per_trial", raised, lowered
        ),
    )
    assert budget_is_no_stricter(new, old) == (
        ", ".join(name for name in _NAMED if name in lowered) or None
    )


@given(
    old=st.builds(
        BudgetSpec,
        max_trials=st.integers(min_value=1, max_value=10**6),
        max_wall_hours=st.floats(min_value=1.0, max_value=10**6, allow_nan=False),
    ),
    tokens=st.integers(min_value=0, max_value=10**6),
)
def test_a_token_cap_that_was_never_set_is_no_cap_to_lower(old: BudgetSpec, tokens: int) -> None:
    assert budget_is_no_stricter(replace(old, max_tokens=tokens), old) is None
    set_then = replace(old, max_tokens=tokens + 1)
    # Set, it is a cap: taking it off again lowers it, and that is said.
    assert budget_is_no_stricter(old, set_then) == "max_tokens"


@given(before=_BUDGET, then=_BUDGET, later=_BUDGET)
def test_resuming_is_an_order_on_budgets(
    before: BudgetSpec, then: BudgetSpec, later: BudgetSpec
) -> None:
    # Nothing lowered either way: the same budget. And what a run may be resumed under, it
    # may be resumed under again.
    if budget_is_no_stricter(then, before) is None and budget_is_no_stricter(before, then) is None:
        assert before == then
    if budget_is_no_stricter(then, before) is None and budget_is_no_stricter(later, then) is None:
        assert budget_is_no_stricter(later, before) is None
