"""The run's token cap and the provider-limit stop: ``BudgetGuard``, and the run using it.

This is EV16, 2 of 3. The per-trial cap is the first part; the report is the third.
"""

from __future__ import annotations

import concurrent.futures
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_eval_run import _pass_log, _seed_env

from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    Invocation,
    TrialContext,
)
from assay.eval.budget import BudgetGuard
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import ExecResult, UsageMeter
from assay.eval.store import EvalStore
from assay.eval.trees import TreeCache
from assay.eval.trial import TrialExecution, TrialOutcome, record_trial
from assay.eval.types import BudgetSpec, EvalConfig, ReplaySpec
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_X, _P = Outcome.INFRA_ERROR, Outcome.PASSED
_AT_CAP = "stopped at budget.max_tokens"
_LIMITED = "stopped after 3 consecutive provider_limit trials"
_ERRORED = "stopped after 3 consecutive provider_error trials"
_CUT_OFF = "stopped after 3 consecutive trials cut off by the provider"


def _spent(tokens: int) -> FakeExecStep:
    """A trial that used ``tokens`` and is graded without a patch."""
    return FakeExecStep(
        ExecResult(0, False, "", "", False, 0.1, usage=UsageMeter(tokens - 50, 50, True))
    )


def _limited() -> FakeExecStep:
    """A trial the provider cut off before it produced anything."""
    return FakeExecStep(ExecResult(1, False, "", "", False, 0.1, provider_signal="provider_limit"))


def _errored() -> FakeExecStep:
    """A trial the provider answered with its own errors until the agent gave up."""
    return FakeExecStep(ExecResult(1, False, "", "", False, 0.1, provider_signal="provider_error"))


def _fix(work: Path) -> None:
    (work / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")


def _fixed() -> FakeExecStep:
    """A trial that produced a patch, so is graded."""
    return FakeExecStep(ExecResult(0, False, "", "", False, 0.1), mutate=_fix)


def _graded_once(a_trial_is_over: threading.Event) -> FakeExecStep:
    """A trial graded, once another trial's future is done: that one completed first."""

    def _then(work: Path) -> None:
        a_trial_is_over.wait(timeout=30)
        _fix(work)

    return FakeExecStep(ExecResult(0, False, "", "", False, 0.1), mutate=_then)


def _finished(input_tokens: int | None, output_tokens: int | None, **what: Any) -> TrialExecution:
    """What ``execute_trial`` hands back for one trial that used that many tokens."""
    fields: dict[str, Any] = {
        "trial_id": "t",
        "outcome": Outcome.PASSED,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    return TrialExecution(**{**fields, **what})


class _ThreadSafe(FakeAdapter):
    """The scripted adapter, with the step it is on made safe for worker threads."""

    def __init__(self, steps: Sequence[FakeAdapterStep]) -> None:
        super().__init__(script=steps)
        self._lock = threading.Lock()

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        with self._lock:
            return super().report(ctx, result)


def _run(
    cfg: EvalConfig,
    trees: TreeCache,
    steps: Sequence[FakeExecStep],
    *,
    workers: int = 1,
    resume: str | None = None,
    one_arm: bool = True,
) -> RunOutcome:
    """Run ``cfg`` on the scripted sandbox, one epoch, as many trials as it plans."""
    step = FakeAdapterStep(
        invocation=Invocation(argv=("/bin/ok",), env={}, stdin=None, files={}),
        report=AgentReport(usage=None, events=(), crashed=False),
    )
    return run_eval(
        cfg,
        # A resume runs the plan the run stored: it takes neither the arms nor the epochs.
        arms=None if resume is not None else (["arm-a"] if one_arm else None),
        epochs=None if resume is not None else 1,
        workers=workers,
        resume=resume,
        # A resume sweeps what an earlier run left in the daemon. It asks this runner and
        # not the docker of the machine, which no test of this suite is to call: nothing
        # is left.
        docker_process=lambda argv, env, timeout: (0, "", ""),
        adapter_factory=lambda _spec: _ThreadSafe([step] * 8),
        sandbox=FakeBackend(script=steps),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log())] * 8)),
    )


def _capped(cfg: EvalConfig, max_tokens: int | None) -> EvalConfig:
    return replace(cfg, budget=replace(cfg.budget, max_tokens=max_tokens))


_Fut = concurrent.futures.Future[TrialExecution]


def _in_one_batch(
    a_trial_is_over: threading.Event,
) -> Callable[..., tuple[list[_Fut], set[_Fut]]]:
    """``concurrent.futures.wait`` for a run that looks only once every trial is over.

    It hands the whole batch over at once, as the real one does when trials finish while
    the run is writing another down. A batch there is a set, in an order of its own: this
    one comes in the order opposite to the order the trials completed in. Each future's
    end is told to ``a_trial_is_over``.
    """
    real_wait = concurrent.futures.wait

    def wait(futures: Iterable[_Fut], **_: Any) -> tuple[list[_Fut], set[_Fut]]:
        order: list[_Fut] = []

        def note(fut: _Fut) -> None:
            order.append(fut)
            a_trial_is_over.set()

        for fut in futures:
            fut.add_done_callback(note)
        real_wait(list(futures))
        return order[::-1], set()

    return wait


def test_the_guard_stops_a_run_once_its_measured_tokens_reach_the_cap() -> None:
    guard = BudgetGuard(BudgetSpec(max_trials=10, max_wall_hours=1.0, max_tokens=400))
    assert guard.may_start() is None
    guard.record(_finished(100, 50))
    guard.record(_finished(100, 50))
    assert guard.may_start() is None
    guard.record(_finished(100, 50))
    assert guard.may_start() == _AT_CAP
    assert guard.status().tokens_used == 450


def test_the_guard_never_takes_unmeasured_tokens_for_zero() -> None:
    # Nothing measured: the cap has nothing to bite on, and that is a gap, not a zero.
    guard = BudgetGuard(BudgetSpec(max_trials=10, max_wall_hours=1.0, max_tokens=400))
    guard.record(_finished(None, None))
    assert guard.status().tokens_used is None
    assert guard.status().unmeasured_trials == 1
    assert guard.may_start() is None
    # Measured afterwards, the count is what was measured. Reached is stopped.
    guard.record(_finished(350, 50))
    assert guard.status().tokens_used == 400
    assert guard.status().unmeasured_trials == 1
    assert guard.may_start() == _AT_CAP


def test_three_limits_in_a_row_stop_the_run_and_any_other_trial_resets_the_count() -> None:
    guard = BudgetGuard(BudgetSpec(max_trials=10, max_wall_hours=1.0))
    limited: dict[str, Any] = {"outcome": Outcome.INFRA_ERROR, "error_code": "provider_limit"}
    for _ in range(2):
        guard.record(_finished(None, None, **limited))
        assert guard.may_start() is None
    # A graded trial is one that got through, flagged as cut off or not.
    guard.record(_finished(10, 5, flags=("provider_limit_seen",), provider_signal="provider_limit"))
    assert guard.status().consecutive_limits == 0
    guard.record(_finished(None, None, **limited))
    guard.record(_finished(None, None, **limited))
    assert guard.may_start() is None
    # Any other trial breaks the row too: consecutive means one after another.
    guard.record(_finished(None, None, outcome=Outcome.INFRA_ERROR, error_code="sandbox_infra"))
    guard.record(_finished(None, None, **limited))
    guard.record(_finished(None, None, **limited))
    assert guard.may_start() is None
    guard.record(_finished(None, None, **limited))
    assert guard.may_start() == _LIMITED
    assert guard.status().consecutive_limits == 3


def test_three_provider_errors_in_a_row_stop_the_run_and_a_mix_with_limits_does_too() -> None:
    # The provider's own errors are counted with its limits (SPEC.md, 4.7, lists "rate
    # limit, 5xx" alike): three trials in a row cut off by either stop the run, and the
    # message says by which.
    guard = BudgetGuard(BudgetSpec(max_trials=10, max_wall_hours=1.0))
    limited: dict[str, Any] = {"outcome": Outcome.INFRA_ERROR, "error_code": "provider_limit"}
    errored: dict[str, Any] = {"outcome": Outcome.INFRA_ERROR, "error_code": "provider_error"}
    for _ in range(2):
        guard.record(_finished(None, None, **errored))
        assert guard.may_start() is None
    guard.record(_finished(None, None, **errored))
    assert guard.may_start() == _ERRORED
    assert guard.status().consecutive_limits == 3

    # A graded trial is one that got through, flagged as having weathered an error or not.
    guard.record(_finished(10, 5, flags=("provider_error_seen",), provider_signal="provider_error"))
    assert guard.status().consecutive_limits == 0
    # Neither kind of being cut off is "any other trial" to the other: they are one row.
    guard.record(_finished(None, None, **limited))
    guard.record(_finished(None, None, **errored))
    assert guard.may_start() is None
    guard.record(_finished(None, None, **limited))
    assert guard.may_start() == _CUT_OFF


def test_a_run_stops_after_three_provider_errors_in_a_row(tmp_path: Path) -> None:
    # Through the trial layer: the agent is answered with the provider's own errors until
    # it gives up. Each such trial is the provider's failure and not the harness's crash,
    # so the third in a row stops the run, as a third limit does.
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    out = _run(cfg, trees, [_errored()] * 4)
    assert (out.exit_code, out.status, out.completed_trials) == (2, "interrupted", 3), out
    assert out.message == _ERRORED
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id, "arm-a")
    assert [(row.status, row.outcome, row.error_code) for row in rows] == [
        ("done", Outcome.INFRA_ERROR, "provider_error")
    ] * 3 + [("pending", None, None)]


def test_a_run_stops_after_three_trials_in_a_row_that_ran_out_of_time_in_a_storm(
    tmp_path: Path,
) -> None:
    # The clock ran out while the provider was refusing, in trial after trial, each with a
    # patch on disk. Each is the provider's doing and not the agent's timeout, so the third
    # in a row stops the run, as a third trial cut off before it produced anything does.
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    stormed = FakeExecStep(
        ExecResult(None, True, "", "503", False, 30.0, provider_signal="provider_error"),
        mutate=_fix,
    )

    out = _run(cfg, trees, [stormed] * 4)

    assert (out.exit_code, out.status, out.completed_trials) == (2, "interrupted", 3), out
    assert out.message == _ERRORED


def test_a_run_stops_at_its_token_cap_and_a_resume_with_a_larger_cap_goes_on(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    out = _run(_capped(cfg, 400), trees, [_spent(150)] * 4)
    assert (out.exit_code, out.status, out.completed_trials) == (2, "interrupted", 3)
    assert out.message == _AT_CAP
    run_id = out.run_id
    assert run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(run_id, "arm-a")
    assert [row.status for row in rows] == ["done"] * 3 + ["pending"]

    # A resume counts what the run has already spent. At the same cap it starts nothing.
    out = _run(_capped(cfg, 400), trees, [], resume=run_id)
    assert (out.exit_code, out.completed_trials, out.message) == (2, 3, _AT_CAP)

    # Under a larger cap it goes on, and finishes.
    out = _run(_capped(cfg, 1000), trees, [_spent(150)], resume=run_id)
    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", 4)


def test_a_resume_counts_what_the_trials_it_runs_again_had_already_spent(tmp_path: Path) -> None:
    # A trial the provider cut off is run again on a resume. What its first attempt had
    # spent was spent all the same. It is not left out because its row is no longer done:
    # tokens cannot be unspent, and a resume at the same cap starts nothing.
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    cut_off_after_spending = FakeExecStep(
        ExecResult(
            1,
            False,
            "",
            "",
            False,
            0.1,
            usage=UsageMeter(150, 50, True),
            provider_signal="provider_limit",
        )
    )
    out = _run(_capped(cfg, 400), trees, [cut_off_after_spending] * 4)
    assert (out.exit_code, out.status, out.message) == (2, "interrupted", _AT_CAP), out.message
    assert out.completed_trials == 2
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id, "arm-a")
    assert [(row.outcome, row.input_tokens, row.output_tokens) for row in rows[:2]] == [
        (Outcome.INFRA_ERROR, 150, 50)
    ] * 2

    # At the same cap it starts nothing: the two that are owed are still pending, so
    # nothing is completed by the resume. (Had one started, it would have finished.)
    out = _run(_capped(cfg, 400), trees, [_spent(1)] * 4, resume=out.run_id)
    assert (out.exit_code, out.completed_trials, out.message) == (2, 0, _AT_CAP)


def test_a_run_stops_after_three_provider_limits_in_a_row_whatever_their_arms(
    tmp_path: Path,
) -> None:
    # Both arms, one epoch. The limits fall on whichever arm they fall on: three of them
    # in a row, in completion order, stop the run.
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    out = _run(cfg, trees, [_limited()] * 4, one_arm=False)
    assert (out.exit_code, out.status, out.completed_trials) == (2, "interrupted", 3)
    assert out.message == _LIMITED
    assert out.arms == ("arm-a", "arm-b")


def test_a_graded_trial_between_limits_lets_the_run_go_on(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=5)
    out = _run(cfg, trees, [_limited(), _limited(), _fixed(), _limited(), _limited()])
    assert (out.exit_code, out.status, out.completed_trials) == (2, "finished", 5)
    assert out.message == ""


def test_trials_on_parallel_workers_are_counted_as_they_complete(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    out = _run(cfg, trees, [_limited()] * 8, workers=2, one_arm=False)
    assert (out.exit_code, out.status, out.message) == (2, "interrupted", _LIMITED)
    # What was running when the third limit was recorded is allowed to finish.
    assert 3 <= out.completed_trials <= 4


def test_trials_finishing_together_are_counted_as_they_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two workers. Trial A is graded and waits for trial B, which the provider cut off,
    # to be over, so B completed first. The run gets both at once, as it does when they
    # finish while it is writing another down. In the order they completed that is a
    # limit, a graded trial, then two limits: two in a row, and the run goes on to the
    # fifth trial. Taken the other way round it is three limits in a row, and it stops.
    a_trial_is_over = threading.Event()
    steps = [_limited(), _graded_once(a_trial_is_over), _limited(), _limited(), _fixed()]
    recorded: list[Outcome] = []

    def noting(
        store: EvalStore,
        catalog: FileCatalog,
        execution: TrialExecution,
        *,
        replay: ReplaySpec | None = None,
    ) -> TrialOutcome:
        recorded.append(execution.outcome)
        return record_trial(store, catalog, execution, replay=replay)

    monkeypatch.setattr("assay.eval.run.record_trial", noting)
    monkeypatch.setattr(concurrent.futures, "wait", _in_one_batch(a_trial_is_over))
    cfg, trees = _seed_env(tmp_path, n_tasks=5)
    out = _run(cfg, trees, steps, workers=2)
    assert recorded == [_X, _P, _X, _X, _P]
    assert (out.exit_code, out.status, out.completed_trials, out.message) == (
        2,
        "finished",
        5,
        "",
    )
