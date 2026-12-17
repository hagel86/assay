"""What ``run_eval`` answers on each way out of a run, and what it leaves behind: the whole
``RunOutcome``, not its exit code alone.

``RunOutcome`` is what ``assay eval run`` prints and what its exit status is read off. A count
that is None, an arm left out, a message gone or a run named that is not the one asked about
would be read by whoever called the command, so each test here holds a whole outcome against
what the command was given — and, where the way out comes after something was made, the run's
rows in the store.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_eval_openshell_backend import _Docker
from test_eval_openshell_run import _PASSED, _config
from test_eval_openshell_run import _run as _gateway_run
from test_eval_openshell_run import _trees as _gateway_trees
from test_eval_run import (
    _adapter_factory,
    _AnsweringAdapter,
    _interrupted_run,
    _machine_of,
    _pass_log,
    _seed_env,
    _Together,
    _written,
)
from test_eval_smoke import _repo
from test_eval_smoke import _seed as _seed_gateway

import assay.eval.run as run_module
from assay import __version__
from assay.catalog.errors import CatalogUnwritable
from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.eval.adapters.base import AgentReport, Invocation, Usage
from assay.eval.config import (
    config_hash_without_budget,
    eval_config_hash,
    load_eval_config,
)
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, plan, run_eval
from assay.eval.sandbox.base import ExecResult, SandboxError, bundle_digest
from assay.eval.sandbox.openshell_backend import CliResult, OpenShellBackend
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalTrial
from assay.eval.tasks import select_tasks
from assay.eval.trees import TreeCache
from assay.eval.types import EvalConfig, arm_fingerprint, canonical_json
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
from assay.testing.fake_openshell import FakeOpenShell
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner

_ARMS = ("arm-a", "arm-b")


def _passes(n: int) -> FakeBackend:
    """A sandbox whose next ``n`` trials' commands succeed."""
    return FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))] * n)


def _graded(n: int) -> Grader:
    """A grader under which the next ``n`` trials pass their tests."""
    return Grader(FakeTestRunner([(0, _pass_log()) for _ in range(n)]))


def _nothing() -> dict[str, Any]:
    """What a way out before any trial needs: no step for a sandbox, a grader or an adapter."""
    return {
        "adapter_factory": _adapter_factory(0),
        "sandbox": FakeBackend(),
        "grader": _graded(0),
    }


def _said(
    exit_code: int,
    run_id: str | None,
    status: str,
    planned: int,
    completed: int,
    *,
    arms: tuple[str, ...] = _ARMS,
    backend: str = "docker",
    message: str = "",
) -> RunOutcome:
    """The outcome a run is expected to answer."""
    return RunOutcome(
        exit_code=exit_code,
        run_id=run_id,
        status=status,
        planned_trials=planned,
        completed_trials=completed,
        arms=arms,
        backend=backend,
        message=message,
    )


def test_a_catalog_that_cannot_be_opened_fails_before_anything_is_made(tmp_path: Path) -> None:
    cfg, _ = _seed_env(tmp_path, n_tasks=1)

    def unopenable(path: Path) -> FileCatalog:
        raise CatalogUnwritable(f"cannot open {path}")

    out = run_eval(cfg, catalog_factory=unopenable)
    assert out == _said(4, None, "failed", 0, 0, message=f"cannot open {cfg.catalog_path()}")


def test_a_plan_at_the_trial_cap_is_a_run_and_one_over_it_is_refused(tmp_path: Path) -> None:
    # Two tasks, two arms and two epochs make eight trials. At the cap that is a run; one
    # under it, the run is refused before anything is made, and the refusal says how many
    # trials and what cap.
    at_cap, trees = _seed_env(tmp_path, n_tasks=2, max_trials=8)
    ran = run_eval(
        at_cap,
        trees=trees,
        adapter_factory=_adapter_factory(8),
        sandbox=_passes(8),
        grader=_graded(8),
    )
    assert ran == _said(0, ran.run_id, "finished", 8, 8)

    over, trees_over = _seed_env(tmp_path / "over", n_tasks=2, max_trials=7)
    refused = run_eval(over, trees=trees_over)
    assert refused == _said(
        1, None, "failed", 8, 0, message="planned 8 trials exceeds budget.max_trials (7)"
    )


def test_a_dry_run_answers_the_plan_whole_and_makes_no_run(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=3)
    out = run_eval(cfg, limit=2, dry_run=True, trees=trees)
    assert out == _said(0, None, "dry_run", 8, 0)
    # One arm and one task asked for: two epochs of one arm, and that arm alone is the run's.
    assert run_eval(cfg, arms=["arm-b"], limit=1, dry_run=True, trees=trees) == _said(
        0, None, "dry_run", 2, 0, arms=("arm-b",)
    )
    # A plan with nothing in it is answered the same way, with nothing planned.
    nothing = replace(cfg, tasks=replace(cfg.tasks, ids=("github:org/repo:none",)))
    assert run_eval(nothing, dry_run=True, trees=trees) == _said(0, None, "dry_run", 0, 0)
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


def test_a_run_with_nothing_to_run_says_what_it_saw_of_the_selection(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    nothing = replace(cfg, tasks=replace(cfg.tasks, ids=("github:org/repo:none",)))
    out = run_eval(nothing, trees=trees, **_nothing())
    assert out == _said(
        1,
        None,
        "failed",
        0,
        0,
        message=(
            "nothing to run: 0 trials planned, 0 tasks selected and 4 excluded "
            "(budget.max_trials 50); `assay eval tasks` lists what was excluded, and why"
        ),
    )


@pytest.mark.parametrize(
    ("asked", "named", "arms"),
    [
        ({"arms": ["arm-a"]}, "--arm", ("arm-a",)),
        ({"limit": 1}, "--limit", _ARMS),
        ({"epochs": 1}, "--epochs", _ARMS),
        ({"arms": ["arm-b"], "limit": 1, "epochs": 3}, "--arm, --limit, --epochs", ("arm-b",)),
    ],
)
def test_a_resume_asked_for_another_plan_names_each_flag_and_runs_nothing(
    tmp_path: Path, asked: dict[str, Any], named: str, arms: tuple[str, ...]
) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    sandbox = FakeBackend()
    out = run_eval(
        cfg,
        resume=run_id,
        trees=trees,
        adapter_factory=_adapter_factory(0),
        sandbox=sandbox,
        grader=_graded(0),
        **asked,
    )
    assert out == _said(
        1,
        run_id,
        "failed",
        0,
        0,
        arms=arms,
        message=f"cannot resume with {named}: a resume runs the plan the run already stored",
    )
    assert sandbox.calls == []


def test_a_resume_of_a_run_nobody_recorded_is_named_so_with_no_arm_listed_either(
    tmp_path: Path,
) -> None:
    # A list of arms that names nothing asks for no other plan, as it asks for no arm to be
    # left out: the resume goes past that refusal and is refused for what is so — no run
    # of that id was recorded.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(cfg, resume="no-such-run", arms=[], trees=trees, **_nothing())
    assert out == _said(
        1, "no-such-run", "failed", 0, 0, arms=(), message="unknown run_id: 'no-such-run'"
    )


def test_a_dry_run_of_a_resume_answers_the_run_as_it_was_recorded(tmp_path: Path) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    said = _said(0, run_id, "dry_run", 4, 1)
    assert run_eval(cfg, resume=run_id, dry_run=True, trees=trees, **_nothing()) == said
    # Since the run started, the config gained an arm and moved to another backend. A resume
    # would run the plan the run stored, so the answer names the run's own arms and the
    # backend it was started on.
    moved = replace(
        cfg,
        arms=(*cfg.arms, replace(cfg.arms[0], id="arm-c", model="m3")),
        sandbox=replace(cfg.sandbox, backend="openshell"),
    )
    assert run_eval(moved, resume=run_id, dry_run=True, trees=trees, **_nothing()) == said


def test_a_resume_whose_trials_overtake_the_cap_is_refused_and_at_it_is_answered(
    tmp_path: Path,
) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    lowered = replace(cfg, budget=replace(cfg.budget, max_trials=3))
    refused = run_eval(lowered, resume=run_id, dry_run=True, trees=trees, **_nothing())
    assert refused == _said(
        1, run_id, "failed", 4, 1, message="run trials (4) exceed budget.max_trials"
    )
    at_cap = replace(cfg, budget=replace(cfg.budget, max_trials=4))
    assert run_eval(at_cap, resume=run_id, dry_run=True, trees=trees, **_nothing()) == _said(
        0, run_id, "dry_run", 4, 1
    )


# ---- What a new run leaves behind -------------------------------------------------------


def _read_again(cfg: EvalConfig, edit: Callable[[dict[str, Any]], None]) -> EvalConfig:
    """The config ``cfg`` was read from, read again once ``edit`` has had its document."""
    given = cfg.given_path
    assert given is not None, "a config read from a file"
    doc = yaml.safe_load(Path(given).read_text(encoding="utf-8"))
    edit(doc)
    return load_eval_config(_written(Path(given), doc))


def test_a_run_that_finishes_answers_its_count_and_leaves_its_record(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    with FileCatalog(cfg.catalog_path()) as cat:
        planned = plan(cfg, select_tasks(cat, cfg), epochs=1)
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(4),
        sandbox=_passes(4),
        trees=trees,
        grader=_graded(4),
    )
    assert out == _said(0, out.run_id, "finished", 4, 4)
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        recorded = store.get_run(out.run_id)
        assert recorded is not None
        assert replace(recorded, created_at="", finished_at="") == EvalRun(
            run_id=out.run_id,
            created_at="",
            finished_at="",
            status="finished",
            config_hash=eval_config_hash(cfg),
            config_blob=cat.put_blob(canonical_json(cfg).encode("utf-8")),
            task_set_hash=planned.task_set_hash,
            prompt_hash=planned.prompt_hash,
            seed=cfg.stats.seed,
            sandbox_backend="docker",
            budget_json=canonical_json(cfg.budget),
            assay_version=__version__,
            config_hash_no_budget=config_hash_without_budget(cfg),
        )
        # The blob the run keeps is the config it was given, as it was given it.
        assert cat.get_blob(recorded.config_blob) == canonical_json(cfg).encode("utf-8")
        assert [(row.arm_id, row.task_id, row.epoch) for row in store.trials(out.run_id)] == [
            (item.arm_id, item.task_id, item.epoch) for item in planned.items
        ]
        assert store.arms(out.run_id) == tuple(
            EvalArm(
                run_id=out.run_id,
                arm_id=arm.id,
                fingerprint=arm_fingerprint(cfg, arm, bundle_digest=None),
                harness="fake",
                harness_version="",
                bundle_digest=None,
                credential=None,
                model=arm.model,
                params_json="{}",
            )
            for arm in cfg.arms
        )


def test_each_arm_s_record_holds_what_the_config_says_of_it(tmp_path: Path) -> None:
    # The bundle the harness is read from, the credential the arm uses and its parameters; and
    # the fingerprint, which is over all three. The parameters are kept out of the order their
    # keys sort in, as a config made in code may keep them: the record sorts them.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle" / "agent").write_text("#!/bin/sh\n", encoding="utf-8")

    def said(doc: dict[str, Any]) -> None:
        doc["harnesses"]["fake"]["bundle"] = str(tmp_path / "bundle")

    cfg = _read_again(cfg, said)
    first, second = cfg.arms
    assert first.params == (), "a config's own parameters are sorted as it is read"
    cfg = replace(cfg, arms=(replace(first, params=(("z", "last"), ("a", "first"))), second))
    first, second = cfg.arms
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
        egress_preflight=lambda image: True,
    )
    assert out == _said(0, out.run_id, "finished", 2, 2)
    assert out.run_id is not None
    digest = bundle_digest(tmp_path / "bundle")
    assert digest.startswith("sha256:")
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).arms(out.run_id) == (
            EvalArm(
                run_id=out.run_id,
                arm_id="arm-a",
                fingerprint=arm_fingerprint(cfg, first, bundle_digest=digest),
                harness="fake",
                harness_version="",
                bundle_digest=digest,
                credential="sub",
                model="m1",
                params_json='{"a": "first", "z": "last"}',
            ),
            EvalArm(
                run_id=out.run_id,
                arm_id="arm-b",
                fingerprint=arm_fingerprint(cfg, second, bundle_digest=digest),
                harness="fake",
                harness_version="",
                bundle_digest=digest,
                credential=None,
                model="m2",
                params_json="{}",
            ),
        )
