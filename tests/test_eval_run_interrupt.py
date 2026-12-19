"""A trial whose worker gave up to an interrupt while other trials ran beside it, and an
interrupt that lands anywhere else in the run's loop. The run is interrupted, and no trial it
still holds stays ``running``: each is put back as a trial still running is, so that nothing is
left claiming to be going on, and a resume runs it. A trial whose result was recorded stands."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from test_eval_run import _AnsweringAdapter, _seed_env
from test_eval_run_outcomes import _BYE, _graded, _passes, _resume, _rows, _said, _status

from assay.catalog.store import FileCatalog
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import ExecResult
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.trees import TreeCache
from assay.eval.trial import TrialExecution, record_trial
from assay.eval.types import EvalConfig
from assay.testing.fake_sandbox import FakeBackend


def test_a_trial_whose_worker_was_interrupted_after_the_beside_one_was_recorded_is_put_back(
    tmp_path: Path,
) -> None:
    # Two at once, one task. Arm-b's trial is run and recorded; the sandbox of arm-a's trial
    # gives up to the interrupt once that has happened, so that nothing else is running when
    # the run hears of it.
    recorded = threading.Event()

    class _Noted(EvalStore):
        def finish_trial(self, trial_id: str, outcome: Any, **what: Any) -> Any:
            row = super().finish_trial(trial_id, outcome, **what)
            if row.arm_id == "arm-b":
                recorded.set()
            return row

    class _Cut(FakeBackend):
        def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
            if handle.spec.allowed_models == ("m1",):
                assert recorded.wait(timeout=20), (
                    "arm-a's trial was cut before arm-b's was recorded"
                )
                raise KeyboardInterrupt()
            return ExecResult(0, False, "", "", False, 0.0)

    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        store_factory=_Noted,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_Cut(script=[]),
        trees=trees,
        grader=_graded(1),
    )
    assert out == _said(3, out.run_id, "interrupted", 2, 1, message=_BYE)
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "interrupted"
    rows = _rows(cfg, out.run_id)
    assert sorted((row.arm_id, row.status, row.outcome) for row in rows) == [
        ("arm-a", "pending", None),
        ("arm-b", "done", "passed"),
    ]

    # What was put back is run by a resume, and the run finishes with nothing left running.
    assert _resume(cfg, trees, out.run_id, sandbox=_passes(2), workers=2) == _said(
        0, out.run_id, "finished", 2, 2
    )
    assert sorted((row.arm_id, row.status, row.outcome) for row in _rows(cfg, out.run_id)) == [
        ("arm-a", "done", "passed"),
        ("arm-b", "done", "passed"),
    ]


def test_a_trial_whose_worker_was_interrupted_while_another_ran_beside_it_is_put_back_too(
    tmp_path: Path,
) -> None:
    # Two at once. Arm-a's sandbox gives up to the interrupt at once; arm-b's trial is still
    # running when the run hears of it. Both are put back, the one cut off as the one beside it.
    freed = threading.Event()

    class _Noted(EvalStore):
        def set_run_status(self, run_id: str, status: str, **what: Any) -> None:
            super().set_run_status(run_id, status, **what)
            if status == "interrupted":
                freed.set()

    class _Cut(FakeBackend):
        def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
            if handle.spec.allowed_models == ("m1",):
                raise KeyboardInterrupt()
            assert freed.wait(timeout=20), "arm-b's trial ended before the run was interrupted"
            return ExecResult(0, False, "", "", False, 0.0)

    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        store_factory=_Noted,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_Cut(script=[]),
        trees=trees,
        grader=_graded(2),
    )
    assert out == _said(3, out.run_id, "interrupted", 2, 0, message=_BYE)
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "interrupted"
    rows = _rows(cfg, out.run_id)
    assert sorted((row.arm_id, row.status) for row in rows) == [
        ("arm-a", "pending"),
        ("arm-b", "pending"),
    ]


# --- where else an interrupt can land -----------------------------------------------------------


def _raising(monkeypatch: pytest.MonkeyPatch, *, after_recording: bool) -> list[str]:
    """Make recording a trial's result give up to an interrupt: before anything is written, or
    after the whole of it is. The trials it was called for are kept."""
    real = record_trial
    recorded: list[str] = []

    def recording(
        store: EvalStore, catalog: FileCatalog, execution: TrialExecution, **what: Any
    ) -> Any:
        recorded.append(execution.trial_id)
        if not after_recording:
            raise KeyboardInterrupt()
        real(store, catalog, execution, **what)
        raise KeyboardInterrupt()

    monkeypatch.setattr("assay.eval.run.record_trial", recording)
    return recorded


def _ran(
    cfg: EvalConfig, trees: TreeCache, *, workers: int, **given: Any
) -> tuple[str, RunOutcome]:
    """A run of the catalog's two trials, ``workers`` at once, every trial passing: the run's
    id and what it answered."""
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
        **given,
    )
    assert out.run_id is not None
    return out.run_id, out


class _Handing(EvalStore):
    """A store that gives up to the interrupt as it hands the first trial out — its row
    already saying running."""

    def __init__(self, *args: Any, **what: Any) -> None:
        super().__init__(*args, **what)
        self.handed = 0

    def claim_trial(self, run_id: str, *, trial_id: str | None = None) -> Any:
        trial = super().claim_trial(run_id, trial_id=trial_id)
        self.handed += 1
        if self.handed == 1:
            raise KeyboardInterrupt()
        return trial


@pytest.mark.parametrize("workers", [2, 1], ids=["two at once", "one worker"])
def test_an_interrupt_landing_as_a_trial_is_handed_out_puts_it_back(
    tmp_path: Path, workers: int
) -> None:
    # The row says running and the run does not hold the trial yet: it is put back as one the
    # run held.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)

    run_id, out = _ran(cfg, trees, workers=workers, store_factory=_Handing)

    assert out == _said(3, run_id, "interrupted", 2, 0, message=_BYE)
    assert _status(cfg, run_id) == "interrupted"
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("pending", None),
        ("pending", None),
    ]


def test_an_interrupt_landing_as_a_result_is_recorded_puts_the_trial_back_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two at once, both workers done. The run is recording the first result when the interrupt
    # comes: that trial, whose result was never written, is put back with the one still waiting.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    recorded = _raising(monkeypatch, after_recording=False)

    run_id, out = _ran(cfg, trees, workers=2)

    assert out == _said(3, run_id, "interrupted", 2, 0, message=_BYE)
    assert len(recorded) == 1
    assert _status(cfg, run_id) == "interrupted"
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("pending", None),
        ("pending", None),
    ]


def test_a_result_recorded_whole_stands_when_the_interrupt_comes_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The interrupt lands after the row was written: its score is recorded, and putting the
    # trial back could only erase it. The other trial, claimed and not recorded, is put back.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    recorded = _raising(monkeypatch, after_recording=True)

    run_id, out = _ran(cfg, trees, workers=2)

    assert out == _said(3, run_id, "interrupted", 2, 1, message=_BYE)
    assert len(recorded) == 1
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("done", "passed"),
        ("pending", None),
    ]


class _Submitting(ThreadPoolExecutor):
    """A pool whose first submission gives up to the interrupt before it is made."""

    def __init__(self, *args: Any, **what: Any) -> None:
        super().__init__(*args, **what)
        self.submitted = 0

    def submit(self, *args: Any, **what: Any) -> Any:
        self.submitted += 1
        if self.submitted == 1:
            raise KeyboardInterrupt()
        return super().submit(*args, **what)


def test_an_interrupt_between_a_trial_s_claim_and_its_submission_puts_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The trial is claimed, its row saying running, and the interrupt comes before any worker
    # has it. It is put back as one a worker was still on.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    monkeypatch.setattr("concurrent.futures.ThreadPoolExecutor", _Submitting)

    run_id, out = _ran(cfg, trees, workers=2)

    assert out == _said(3, run_id, "interrupted", 2, 0, message=_BYE)
    assert _status(cfg, run_id) == "interrupted"
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("pending", None),
        ("pending", None),
    ]


class _Leaving(FakeBackend):
    """A sandbox whose command for arm-a ends the process it runs in; the command of arm-b
    ends once the run has put its trials back, not before."""

    def __init__(self, freed: threading.Event, **what: Any) -> None:
        super().__init__(**what)
        self._freed = freed

    def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
        if handle.spec.allowed_models == ("m1",):
            raise SystemExit("the worker was asked to end")
        assert self._freed.wait(timeout=20), "this trial ended before the run put its trials back"
        return ExecResult(0, False, "", "", False, 0.0)


class _PuttingBack(EvalStore):
    """A store that says when it is asked to put a trial back."""

    def __init__(self, freed: threading.Event, *args: Any, **what: Any) -> None:
        super().__init__(*args, **what)
        self._freed = freed

    def requeue_trial(self, trial_id: str) -> None:
        super().requeue_trial(trial_id)
        self._freed.set()


def _every_row(cfg: EvalConfig) -> list[EvalTrial]:
    """The rows of every run of the catalog, as whatever ended the run left them."""
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        return [row for run in store.list_runs() for row in store.trials(run.run_id)]


def _the_run_says(cfg: EvalConfig) -> str:
    """The status of the catalog's one run, as whatever ended the run left it."""
    with FileCatalog(cfg.catalog_path()) as cat:
        (run,) = EvalStore(cat).list_runs()
        return str(run.status)


def test_what_ends_the_run_other_than_an_interrupt_puts_the_trials_back_before_it_leaves(
    tmp_path: Path,
) -> None:
    # Not an interrupt: what leaves is `SystemExit`, and it goes on leaving once every trial
    # the run still holds is put back, so that none says it is running. Two at once, and the
    # trial beside the one that ended the run is still waiting when the run lets go.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    freed = threading.Event()

    with pytest.raises(SystemExit, match="the worker was asked to end"):
        run_eval(
            cfg,
            epochs=1,
            workers=2,
            store_factory=lambda cat: _PuttingBack(freed, cat),
            sandbox=_Leaving(freed, script=[]),
            trees=trees,
            grader=_graded(2),
            adapter_factory=lambda spec: _AnsweringAdapter(spec),
        )

    assert sorted((row.status, row.outcome) for row in _every_row(cfg)) == [
        ("pending", None),
        ("pending", None),
    ]
    # The run itself does not say it is going on either.
    assert _the_run_says(cfg) == "failed"


def test_what_ends_the_run_other_than_an_interrupt_puts_the_trial_back_with_one_worker(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)

    freed = threading.Event()
    freed.set()
    with pytest.raises(SystemExit, match="the worker was asked to end"):
        run_eval(
            cfg,
            epochs=1,
            workers=1,
            sandbox=_Leaving(freed, script=[]),
            trees=trees,
            grader=_graded(2),
            adapter_factory=lambda spec: _AnsweringAdapter(spec),
        )

    assert sorted((row.status, row.outcome) for row in _every_row(cfg)) == [
        ("pending", None),
        ("pending", None),
    ]
    # The run itself does not say it is going on either.
    assert _the_run_says(cfg) == "failed"


def test_an_interrupt_landing_as_a_result_is_recorded_puts_the_trial_back_with_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    _raising(monkeypatch, after_recording=False)

    run_id, out = _ran(cfg, trees, workers=1)

    assert out == _said(3, run_id, "interrupted", 2, 0, message=_BYE)
    assert _status(cfg, run_id) == "interrupted"
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("pending", None),
        ("pending", None),
    ]


def test_a_result_recorded_whole_stands_with_one_worker_when_the_interrupt_comes_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    _raising(monkeypatch, after_recording=True)

    run_id, out = _ran(cfg, trees, workers=1)

    assert out == _said(3, run_id, "interrupted", 2, 1, message=_BYE)
    assert sorted((row.status, row.outcome) for row in _rows(cfg, run_id)) == [
        ("done", "passed"),
        ("pending", None),
    ]
