"""A run whose config names a setup command: each trial of a task from that source has the
command run on a fresh copy of its tree before the agent's sandbox is made, and what was kept
of the command is kept with its row. A config that names no command runs as it always did. On
a backend that cannot run the command the run is refused before any trial, and nothing is
recorded. A command that fails leaves the trial an infra error, which a resume runs again. A
command named for a source no selected task is from is said of, for no trial runs it."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from test_eval_run import _adapter_factory, _pass_log, _seed_env

from assay.catalog.store import FileCatalog
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import ExecResult
from assay.eval.setup import SETUP_FAILED
from assay.eval.store import EvalStore, SetupRecord
from assay.eval.types import SETUP_TIMEOUT, EvalConfig, SourceSetup
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend
from assay.testing.fake_testrunner import FakeTestRunner

_INSTALL = ("make", "deps")
# Two arms over four tasks, each twice: the trials a seeded catalog plans.
_TRIALS = 16
_ARMS = ("arm-a", "arm-b")
# What the sandbox is asked for each trial: with a setup command, and without one.
_OF_A_TRIAL = ["create", "setup", "destroy", "create", "exec", "copy_out", "destroy"]
_AS_ALWAYS = ["create", "exec", "copy_out", "destroy"]


def _installed(work: Path) -> None:
    (work / "deps").mkdir()
    (work / "deps" / "index.js").write_text("module\n", encoding="utf-8")


def _passes(n: int, *, setup: bool) -> FakeSetupBackend:
    """A sandbox whose next ``n`` trials end well: each with a setup command before the agent's
    where ``setup`` says so."""
    script: list[FakeExecStep] = []
    for _ in range(n):
        if setup:
            script.append(FakeExecStep(ExecResult(0, False, "", "", False, 1.0), _installed))
        script.append(FakeExecStep(ExecResult(0, False, "", "", False, 0.1)))
    return FakeSetupBackend(script=script)


def _fails(n: int) -> FakeSetupBackend:
    """A sandbox whose next ``n`` setup commands fail; the agent's command never runs after
    one, so none is scripted."""
    failing = FakeExecStep(ExecResult(1, False, "", "no such package\n", False, 2.0))
    return FakeSetupBackend(script=[failing] * n)


def _config(cfg: EvalConfig, *sources: str) -> EvalConfig:
    """The config with a setup command named for each of ``sources``, or none."""
    return replace(cfg, setup=tuple(SourceSetup(one, _INSTALL, SETUP_TIMEOUT) for one in sources))


def _run(cfg: EvalConfig, trees: object, sandbox: object, **what: object) -> RunOutcome:
    n = _TRIALS
    return run_eval(
        cfg,
        adapter_factory=_adapter_factory(n),
        sandbox=sandbox,  # type: ignore[arg-type]
        trees=trees,  # type: ignore[arg-type]
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(n)])),
        # A resume sweeps what an earlier run left at the Docker daemon; none is asked of it.
        docker_process=lambda argv, env, timeout: (0, "", ""),
        **what,  # type: ignore[arg-type]
    )


def _kept(run_id: str, cfg: EvalConfig) -> tuple[SetupRecord, ...]:
    with FileCatalog(cfg.catalog_path()) as cat:
        return EvalStore(cat).setup_records(run_id)


def test_each_trial_of_a_source_with_a_setup_command_has_it_run_before_the_agent(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    sandbox = _passes(_TRIALS, setup=True)

    out = _run(_config(plain, "src1"), trees, sandbox)

    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", _TRIALS)
    assert out.run_id is not None
    kept = _kept(out.run_id, plain)
    assert all((one.seconds, one.held) == (1.0, ("deps",)) for one in kept)
    with FileCatalog(plain.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
    # One record for each trial, and each trial passed with the agent's time its own.
    assert {row.trial_id for row in rows} == {one.trial_id for one in kept}
    assert len(kept) == _TRIALS
    assert all(row.outcome == "passed" and row.agent_wall_seconds == 0.1 for row in rows)
    # Each trial: a sandbox for the command, made and gone, and then the agent's.
    assert [name for name, _ in sandbox.calls] == _OF_A_TRIAL * _TRIALS


def test_on_several_workers_each_trial_has_the_command_run_and_its_record_kept(
    tmp_path: Path,
) -> None:
    # Trials take the sandbox's steps in whatever order they come, so every step is the same:
    # a command that ends well in half a second and changes nothing.
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    nothing = FakeExecStep(ExecResult(0, False, "", "", False, 0.5))
    sandbox = FakeSetupBackend(script=[nothing] * (2 * _TRIALS))

    out = _run(_config(plain, "src1"), trees, sandbox, workers=3)

    assert (out.exit_code, out.completed_trials) == (0, _TRIALS)
    assert out.run_id is not None
    kept = _kept(out.run_id, plain)
    assert len(kept) == _TRIALS
    assert all((one.seconds, one.held) == (0.5, ()) for one in kept)
    assert Counter(name for name, _ in sandbox.calls) == Counter(_OF_A_TRIAL * _TRIALS)


def test_a_config_that_names_no_setup_command_runs_as_it_always_did(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    sandbox = _passes(_TRIALS, setup=False)

    out = _run(plain, trees, sandbox)

    assert (out.exit_code, out.completed_trials) == (0, _TRIALS)
    assert out.run_id is not None
    assert _kept(out.run_id, plain) == ()
    assert [name for name, _ in sandbox.calls] == _AS_ALWAYS * _TRIALS


def test_a_setup_command_named_for_a_source_no_task_is_from_runs_in_no_trial(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    sandbox = _passes(_TRIALS, setup=False)

    out = _run(_config(plain, "other/repo"), trees, sandbox)

    assert (out.exit_code, out.completed_trials) == (0, _TRIALS)
    assert out.run_id is not None
    assert _kept(out.run_id, plain) == ()


def test_a_command_named_for_a_source_no_selected_task_is_from_is_said_of(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)

    _run(_config(plain, "src1", "other/repo"), trees, _passes(_TRIALS, setup=True))

    (said,) = capsys.readouterr().err.splitlines()
    assert said == (
        "assay: a setup command is named for source 'other/repo', and no selected task is from"
        " it: no trial runs it"
    )


def test_nothing_is_said_where_every_command_s_source_has_a_selected_task(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)

    _run(_config(plain, "src1"), trees, _passes(_TRIALS, setup=True))

    assert capsys.readouterr().err == ""


def test_a_run_on_a_backend_that_cannot_run_a_setup_command_is_refused_before_any_trial(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    sandbox = FakeBackend()

    out = _run(_config(plain, "src1"), trees, sandbox)

    assert out == RunOutcome(
        exit_code=1,
        run_id=None,
        status="failed",
        planned_trials=_TRIALS,
        completed_trials=0,
        arms=_ARMS,
        backend="docker",
        message="the fake backend cannot run a setup command",
    )
    assert sandbox.calls == []
    with FileCatalog(plain.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


def test_a_backend_that_cannot_run_a_setup_command_keeps_a_run_that_names_none(
    tmp_path: Path,
) -> None:
    # The backend is asked of only where there is a command to run.
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    sandbox = FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))] * 16)

    out = _run(plain, trees, sandbox)

    assert (out.exit_code, out.completed_trials) == (0, _TRIALS)


def test_a_command_that_fails_in_every_trial_leaves_each_an_infra_error_a_resume_runs_again(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)
    with_setup = _config(plain, "src1")

    out = _run(with_setup, trees, _fails(_TRIALS))

    assert (out.exit_code, out.status, out.completed_trials) == (2, "finished", _TRIALS)
    assert out.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
    assert [(row.outcome, row.error_code) for row in rows] == [("infra_error", SETUP_FAILED)] * (
        _TRIALS
    )
    assert all((one.seconds, one.held) == (2.0, ()) for one in _kept(out.run_id, plain))

    # The command ends well now: a resume runs each trial again, and what was kept of the
    # command's last run gives way to what is kept of this one.
    again = _run(with_setup, trees, _passes(_TRIALS, setup=True), resume=out.run_id)

    assert (again.exit_code, again.completed_trials) == (0, _TRIALS)
    with FileCatalog(plain.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
    assert [row.outcome for row in rows] == ["passed"] * _TRIALS
    assert all((one.seconds, one.held) == (1.0, ("deps",)) for one in _kept(out.run_id, plain))


def test_the_time_a_setup_command_took_is_no_part_of_the_run_s_wall_time_or_tokens(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=4)

    out = _run(_config(plain, "src1"), trees, _passes(_TRIALS, setup=True))

    assert out.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        status = EvalStore(cat).run_status(out.run_id)
    # The agent's commands took 0.1 seconds each and reported no token; the setup commands
    # took a second each, and are not in it.
    assert status.total_wall_seconds == pytest.approx(_TRIALS * 0.1)
    assert (status.total_input_tokens, status.total_output_tokens) == (0, 0)
