"""A trial whose worker gave up to an interrupt while other trials ran beside it. The run is
interrupted, and that trial does not stay ``running``: it is put back as a trial still running
is, so that nothing is left claiming to be going on, and a resume runs it."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from test_eval_run import _AnsweringAdapter, _seed_env
from test_eval_run_outcomes import _BYE, _graded, _passes, _resume, _rows, _said, _status

from assay.eval.run import run_eval
from assay.eval.sandbox.base import ExecResult
from assay.eval.store import EvalStore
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
