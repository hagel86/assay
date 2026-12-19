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
            token_cap_rule="cache_read_tenth",
            setup_hash="none",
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


# ---- A resume -------------------------------------------------------------------------


def _resume(
    cfg: EvalConfig,
    trees: TreeCache,
    run_id: str,
    *,
    sandbox: FakeBackend | None = None,
    **what: Any,
) -> RunOutcome:
    """Resume ``run_id`` with an adapter and a grader that can serve every trial of the runs
    here, on ``sandbox`` — one that can, where none is given."""
    return run_eval(
        cfg,
        resume=run_id,
        trees=trees,
        adapter_factory=_adapter_factory(16),
        sandbox=_passes(16) if sandbox is None else sandbox,
        grader=_graded(16),
        docker_process=lambda argv, env, timeout: (0, "", ""),
        **what,
    )


_OK = FakeExecStep(ExecResult(0, False, "", "", False, 0.1))
_CUT = FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=KeyboardInterrupt())


def _ran(cfg: EvalConfig, trees: TreeCache, steps: Sequence[FakeExecStep], **what: Any) -> str:
    """A run of one epoch over a sandbox scripted with ``steps``. Its id."""
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(16),
        sandbox=FakeBackend(script=list(steps)),
        trees=trees,
        grader=_graded(16),
        **what,
    )
    assert out.run_id is not None
    return out.run_id


def _blob_of(catalog: FileCatalog, ref: str | None) -> bytes:
    """The blob a row's ref names; a row that kept none is not one."""
    assert ref is not None
    return catalog.get_blob(ref)


def _rows(cfg: EvalConfig, run_id: str) -> tuple[EvalTrial, ...]:
    with FileCatalog(cfg.catalog_path()) as cat:
        return EvalStore(cat).trials(run_id)


def _status(cfg: EvalConfig, run_id: str) -> str:
    with FileCatalog(cfg.catalog_path()) as cat:
        recorded = EvalStore(cat).get_run(run_id)
        assert recorded is not None
        return recorded.status


def _retire(cfg: EvalConfig, task_id: str) -> None:
    with FileCatalog(cfg.catalog_path()) as cat:
        record = cat.get_record(task_id)
        assert record is not None
        cat.upsert_record(
            replace(
                record,
                admission_status=AdmissionStatus.RETIRED,
                retire_reason="dup",
                retired_at=datetime(2026, 12, 2, tzinfo=UTC),
            )
        )


def test_a_resume_that_finishes_answers_the_run_s_count(tmp_path: Path) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    out = _resume(cfg, trees, run_id)
    assert out == _said(0, run_id, "finished", 4, 4)
    assert _status(cfg, run_id) == "finished"
    assert [row.status for row in _rows(cfg, run_id)] == ["done"] * 4


def test_a_resume_whose_config_would_decide_the_run_differently_is_refused_and_says_so(
    tmp_path: Path,
) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    sandbox = FakeBackend()
    out = _resume(replace(cfg, epochs=cfg.epochs + 1), trees, run_id, sandbox=sandbox)
    assert out == _said(
        1,
        run_id,
        "failed",
        4,
        1,
        message=(
            "cannot resume: the config no longer matches the one the run started with, "
            "so it would decide the run differently"
        ),
    )
    assert sandbox.calls == []
    # Nothing was written: the run and its rows are as the interrupt left them.
    assert _status(cfg, run_id) == "interrupted"
    assert sorted(row.status for row in _rows(cfg, run_id)) == ["done"] + ["pending"] * 3


def test_a_resume_under_a_lower_budget_is_refused_and_names_the_cap(tmp_path: Path) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    lowered = replace(cfg, budget=replace(cfg.budget, max_wall_hours=cfg.budget.max_wall_hours / 2))
    sandbox = FakeBackend()
    out = _resume(lowered, trees, run_id, sandbox=sandbox)
    assert out == _said(
        1,
        run_id,
        "failed",
        4,
        1,
        message="cannot resume: the budget lowers max_wall_hours below the run's",
    )
    assert sandbox.calls == []


def _no_longer_selected(task_id: str) -> str:
    """Why a resume is refused over a task the catalog no longer selects."""
    return (
        f"cannot resume: task {task_id!r} is no longer selected "
        "(retired, removed or excluded); the run's remaining trials name it"
    )


def test_a_resume_whose_pending_trials_name_a_retired_task_is_refused_and_names_it(
    tmp_path: Path,
) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=3)
    rows = _rows(cfg, run_id)
    finished = {row.task_id for row in rows if row.status == "done"}
    doomed = sorted({row.task_id for row in rows if row.status != "done"} - finished)
    assert doomed, "a task that only trials still owed name"
    _retire(cfg, doomed[0])
    sandbox = FakeBackend()
    out = _resume(cfg, trees, run_id, sandbox=sandbox)
    assert out == _said(1, run_id, "failed", 6, 1, message=_no_longer_selected(doomed[0]))
    assert sandbox.calls == []
    assert _status(cfg, run_id) == "interrupted"


def test_a_resume_goes_on_though_the_task_of_a_finished_trial_was_retired_since(
    tmp_path: Path,
) -> None:
    # What a resume owes is what it will run again. A trial that finished is not owed, so its
    # task need not be selected any more.
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    run_id = _ran(cfg, trees, [_OK, _CUT], arms=["arm-a"])
    passed = next(row.task_id for row in _rows(cfg, run_id) if row.status == "done")
    _retire(cfg, passed)
    assert _resume(cfg, trees, run_id) == _said(0, run_id, "finished", 2, 2, arms=("arm-a",))


def test_a_resume_whose_trial_to_run_again_names_a_retired_task_is_refused(
    tmp_path: Path,
) -> None:
    # An infra error is run again by a resume, so its task has to be one the catalog selects.
    down = FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("down"))
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    run_id = _ran(cfg, trees, [down] * 3 + [_OK], arms=["arm-a"])
    rows = _rows(cfg, run_id)
    assert [(row.status, row.outcome) for row in rows] == [
        ("done", "infra_error"),
        ("done", "passed"),
    ]
    _retire(cfg, rows[0].task_id)
    sandbox = FakeBackend()
    out = _resume(cfg, trees, run_id, sandbox=sandbox)
    assert out == _said(
        1,
        run_id,
        "failed",
        2,
        2,
        arms=("arm-a",),
        message=_no_longer_selected(rows[0].task_id),
    )
    assert sandbox.calls == []


def test_a_resume_runs_again_a_trial_a_killed_run_left_running(tmp_path: Path) -> None:
    # A run killed outright — not interrupted — leaves the trial it was on claimed. Nothing
    # will finish it, so the resume puts it back with the ones not yet started.
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    left = next(row for row in _rows(cfg, run_id) if row.status == "pending")
    with FileCatalog(cfg.catalog_path()) as cat:
        with cat.transaction() as conn:
            conn.execute(
                "UPDATE eval_trials SET status = 'running' WHERE trial_id = ?", (left.trial_id,)
            )
    assert _resume(cfg, trees, run_id) == _said(0, run_id, "finished", 4, 4)
    assert [row.status for row in _rows(cfg, run_id)] == ["done"] * 4


# ---- A run with egress ----------------------------------------------------------------

_NO_PROBE = (
    "egress needs the host firewall checked before any trial starts, and no preflight probe is set"
)


def _credentialed(*arm_ids: str) -> Callable[[dict[str, Any]], None]:
    """An edit that gives the config one credential and each of ``arm_ids`` a use of it. The
    gateway a credentialed trial talks through runs in a container, and only the config can
    say which."""

    def said(doc: dict[str, Any]) -> None:
        doc["budget"].update(max_tokens=1_000_000, max_tokens_per_trial=100_000)
        doc["credentials"] = {
            "sub": {
                "env_var": "AGENT_TOKEN",
                "hosts": ["api.example.com"],
                "source_env": "ASSAY_AGENT_TOKEN",
            }
        }
        for arm in doc["arms"]:
            if arm["id"] in arm_ids:
                arm["credential"] = "sub"
        doc["sandbox"] = {"gateway_image": GATEWAY_IMAGE}

    return said


def _to_the_gateway(doc: dict[str, Any]) -> None:
    doc["sandbox"] = {"backend": "openshell"}
    doc["credentials"]["sub"]["openshell_provider"] = "example"


def test_a_credentialed_run_with_no_probe_to_check_the_firewall_is_refused_before_a_run_is_made(
    tmp_path: Path,
) -> None:
    # Every arm credentialed: the probe cannot be left out for want of one that is not.
    cfg, trees = _seed_env(tmp_path, n_tasks=2, with_cred=True)
    cfg = _read_again(cfg, _credentialed(*_ARMS))
    with FileCatalog(cfg.catalog_path()) as cat:
        planned = plan(cfg, select_tasks(cat, cfg), epochs=1)
    assert {arm.credential for arm in planned.arms} == {"sub"}
    sandbox = FakeBackend()
    out = run_eval(
        cfg,
        epochs=1,
        trees=trees,
        sandbox=sandbox,
        adapter_factory=_adapter_factory(0),
        grader=_graded(0),
    )
    assert out == _said(1, None, "failed", 4, 0, message=_NO_PROBE)
    assert sandbox.calls == []
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


def test_a_credentialed_resume_with_no_probe_is_refused_and_names_the_run(tmp_path: Path) -> None:
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    credentialed = _read_again(cfg, _credentialed("arm-a"))
    sandbox = FakeBackend()
    out = run_eval(
        credentialed,
        resume=run_id,
        trees=trees,
        sandbox=sandbox,
        adapter_factory=_adapter_factory(0),
        grader=_graded(0),
    )
    assert out == _said(1, run_id, "failed", 8, 0, message=_NO_PROBE)
    assert sandbox.calls == []
    assert _status(cfg, run_id) == "interrupted"


def test_a_credentialed_run_on_another_backend_than_docker_asks_for_no_probe(
    tmp_path: Path,
) -> None:
    # The probe is a throwaway container on the host's own Docker, so it is Docker's alone.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    cfg = _read_again(cfg, _to_the_gateway)
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
    )
    assert out == _said(0, out.run_id, "finished", 2, 2, backend="openshell")


def test_a_resume_of_a_credentialed_run_whose_config_now_selects_nothing_is_refused_as_changed(
    tmp_path: Path,
) -> None:
    # No task selected leaves the plan with no trial for a probe to be asked about. The resume
    # is not stopped there: it goes on to be refused for what is so, the changed config.
    cfg, trees = _seed_env(tmp_path, n_tasks=2, with_cred=True)
    run_id = _ran(cfg, trees, [_OK, _CUT], egress_preflight=lambda image: True)
    moved = replace(cfg, tasks=replace(cfg.tasks, ids=("github:org/repo:none",)))
    with FileCatalog(cfg.catalog_path()) as cat:
        assert plan(moved, select_tasks(cat, moved), epochs=1).items == ()
    sandbox = FakeBackend()
    out = run_eval(
        moved,
        resume=run_id,
        trees=trees,
        sandbox=sandbox,
        adapter_factory=_adapter_factory(0),
        grader=_graded(0),
    )
    assert out == _said(
        1,
        run_id,
        "failed",
        4,
        1,
        message=(
            "cannot resume: the config no longer matches the one the run started with, "
            "so it would decide the run differently"
        ),
    )
    assert sandbox.calls == []


def test_the_probe_is_asked_about_the_image_of_a_credentialed_arm_s_first_trial(
    tmp_path: Path,
) -> None:
    """The probe is a throwaway container, and runs in an image a credentialed trial will run
    in: the image of the task of the credentialed arm's first trial. Kills the mutant that asks
    the probe about no image."""
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    with FileCatalog(cfg.catalog_path()) as cat:
        image = select_tasks(cat, cfg).tasks[0].image
    asked: list[str | None] = []

    def passes(asked_for: str) -> bool:
        asked.append(asked_for)
        return True

    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
        egress_preflight=passes,
    )

    assert out == _said(0, out.run_id, "finished", 2, 2)
    assert asked == [image]


# ---- What a run makes for itself when none is given ------------------------------------


def test_a_run_asks_for_an_adapter_by_its_harness_once_for_each_harness_the_arms_use(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    given: list[Any] = []

    def factory(spec: Any) -> Any:
        given.append(spec)
        return _AnsweringAdapter(script=[])

    out = run_eval(
        cfg, epochs=1, adapter_factory=factory, sandbox=_passes(2), trees=trees, grader=_graded(2)
    )
    assert given == [cfg.harness_by_name("fake")]  # both arms run on the one harness
    assert out == _said(0, out.run_id, "finished", 2, 2)


def test_a_run_given_no_sandbox_builds_the_one_its_config_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    built: list[tuple[Any, Any]] = []

    def backend_for(name: str, config: EvalConfig) -> FakeBackend:
        built.append((name, config))
        return _passes(2)

    monkeypatch.setattr(run_module, "backend_for", backend_for)
    out = run_eval(
        cfg, epochs=1, adapter_factory=_adapter_factory(2), trees=trees, grader=_graded(2)
    )
    assert built == [("docker", cfg)]
    assert out == _said(0, out.run_id, "finished", 2, 2)


def test_a_run_given_no_grader_grades_by_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    built: list[Any] = []

    def grader_for(config: EvalConfig) -> Grader:
        built.append(config)
        return _graded(2)

    monkeypatch.setattr(run_module, "_default_grader", grader_for)
    out = run_eval(
        cfg, epochs=1, adapter_factory=_adapter_factory(2), sandbox=_passes(2), trees=trees
    )
    assert built == [cfg]
    assert out == _said(0, out.run_id, "finished", 2, 2)


def test_a_run_given_no_trees_needs_the_collector_s_config_and_says_so(tmp_path: Path) -> None:
    cfg, _ = _seed_env(tmp_path, n_tasks=1)
    assert cfg.collector_config is None
    with pytest.raises(ConfigError) as raised:
        run_eval(
            cfg,
            epochs=1,
            adapter_factory=_adapter_factory(2),
            sandbox=_passes(2),
            grader=_graded(2),
        )
    assert raised.value.problems == (
        "collector_config: required to clone repositories when trees not supplied",
    )
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()  # refused before a run was made


# ---- What a run is asked to keep and to leave out --------------------------------------


def test_held_out_tasks_are_left_out_unless_a_run_is_asked_for_them(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    with FileCatalog(cfg.catalog_path()) as cat:
        held = cat.list_records()[0]
        cat.upsert_record(replace(held, visibility="held_out"))
    # Three tasks, two arms and two epochs: the held-out task is not run.
    assert run_eval(cfg, dry_run=True, trees=trees) == _said(0, None, "dry_run", 12, 0)
    assert run_eval(cfg, dry_run=True, include_held_out=True, trees=trees) == _said(
        0, None, "dry_run", 16, 0
    )


@pytest.mark.parametrize("workers", [1, 2])
def test_a_run_takes_its_trials_directories_away_unless_asked_to_keep_them(
    tmp_path: Path, workers: int
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    trials = Path(cfg.workdir) / "trials"

    def run(**what: Any) -> RunOutcome:
        return run_eval(
            cfg,
            epochs=1,
            workers=workers,
            adapter_factory=lambda spec: _AnsweringAdapter(spec),
            sandbox=_passes(4),
            trees=trees,
            grader=_graded(4),
            **what,
        )

    out = run()
    assert out == _said(0, out.run_id, "finished", 4, 4)
    assert list(trials.iterdir()) == []

    kept = run(keep_workdirs=True)
    assert kept == _said(0, kept.run_id, "finished", 4, 4)
    assert kept.run_id is not None
    assert sorted(place.name for place in trials.iterdir()) == sorted(
        row.trial_id for row in _rows(cfg, kept.run_id)
    )


# ---- The wall clock -------------------------------------------------------------------

_AT_WALL_CAP = "stopped at budget.max_wall_hours"
_AT_TOKEN_CAP = "stopped at budget.max_tokens"


def test_the_wall_cap_is_reached_on_the_hour_it_names_not_a_second_past_it(tmp_path: Path) -> None:
    # One hour, and a clock that has spent exactly that when the run looks: the cap is
    # reached. Nothing more is started.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, max_wall_hours=1.0)
    ticks = iter([0.0, 3600.0])
    sandbox = _passes(2)
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=sandbox,
        trees=trees,
        grader=_graded(2),
        clock=lambda: next(ticks, 3600.0),
    )
    assert out == _said(2, out.run_id, "interrupted", 2, 0, message=_AT_WALL_CAP)
    assert out.run_id is not None
    assert sandbox.calls == []
    assert _status(cfg, out.run_id) == "interrupted"


@pytest.mark.parametrize(
    ("workers", "ticks"), [(1, [0.0, 10.0, 20.0, 4000.0]), (2, [0.0, 10.0, 10.0])]
)
def test_the_cap_passing_as_the_last_trial_ends_leaves_the_run_finished(
    tmp_path: Path, workers: int, ticks: list[float]
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1, max_wall_hours=1.0)
    seen = iter(ticks)
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
        clock=lambda: next(seen, 4000.0),
    )
    assert out == _said(0, out.run_id, "finished", 2, 2)
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "finished"


@pytest.mark.parametrize(
    ("workers", "ticks", "started"), [(1, [0.0, 10.0, 4000.0], 1), (2, [0.0, 10.0, 10.0], 2)]
)
def test_the_cap_passing_with_trials_still_waiting_ends_the_run_once_they_started_finish(
    tmp_path: Path, workers: int, ticks: list[float], started: int
) -> None:
    # Four trials. What was started finishes and is recorded; nothing more starts; the run is
    # interrupted, so a resume goes on from there.
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_wall_hours=1.0)
    seen = iter(ticks)
    sandbox = _passes(4)
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=sandbox,
        trees=trees,
        grader=_graded(4),
        clock=lambda: next(seen, 4000.0),
    )
    assert out == _said(2, out.run_id, "interrupted", 4, started, message=_AT_WALL_CAP)
    assert out.run_id is not None
    assert len([call for call in sandbox.calls if call[0] == "create"]) == started
    assert _status(cfg, out.run_id) == "interrupted"
    assert sorted(row.status for row in _rows(cfg, out.run_id)) == ["done"] * started + [
        "pending"
    ] * (4 - started)


def test_the_wall_cap_is_reached_on_the_hour_with_a_second_trial_about_to_start(
    tmp_path: Path,
) -> None:
    # Two at once. The clock has spent the hour as the second trial is about to start: it is
    # not started, the one running finishes and is recorded, and nothing more is.
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_wall_hours=1.0)
    ticks = iter([0.0, 10.0, 3600.0])
    sandbox = _passes(4)
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=sandbox,
        trees=trees,
        grader=_graded(4),
        clock=lambda: next(ticks, 3600.0),
    )
    assert out == _said(2, out.run_id, "interrupted", 4, 1, message=_AT_WALL_CAP)
    assert len([call for call in sandbox.calls if call[0] == "create"]) == 1


def test_a_trial_is_recorded_as_soon_as_it_ends_while_another_still_runs(tmp_path: Path) -> None:
    # Two at once, and one ends at once: its row is written while the other is still in its
    # sandbox, where whoever reads the catalog sees the run move. The sandbox of the second
    # ends only once a row is written.
    recorded = threading.Event()

    class _Recorded(EvalStore):
        def finish_trial(self, *args: Any, **what: Any) -> Any:
            finished = super().finish_trial(*args, **what)
            recorded.set()
            return finished

    class _SecondWaits(FakeBackend):
        def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
            if handle.spec.allowed_models == ("m2",):
                assert recorded.wait(timeout=5), "ended before any trial was recorded"
            return ExecResult(0, False, "", "", False, 0.0)

    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        store_factory=_Recorded,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_SecondWaits(script=[]),
        trees=trees,
        grader=_graded(4),
    )
    assert out == _said(0, out.run_id, "finished", 4, 4)


def test_as_many_trials_run_at_once_as_were_asked_whatever_the_machine_s_processors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Eight trials, eight at once, each waiting in its sandbox until all eight run together.
    # The machine tells of one processor, where a pool asked for no size would hold five: the
    # eight run together still, since the run asked for eight.
    _machine_of(monkeypatch, cpus=1, memory_mb=None)
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    together = _Together(at_once=8)
    out = run_eval(
        cfg,
        epochs=1,
        workers=8,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=together,
        trees=trees,
        grader=_graded(8),
    )
    assert out == _said(0, out.run_id, "finished", 8, 8)
    assert together.most_at_once == 8


# ---- Interrupts and what a worker raised ----------------------------------------------


_BYE = "interrupted by user"


def test_an_interrupt_ends_the_run_and_leaves_what_was_not_finished_for_a_resume(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(4),
        sandbox=FakeBackend(script=[_OK, _CUT]),
        trees=trees,
        grader=_graded(4),
    )
    assert out == _said(3, out.run_id, "interrupted", 4, 1, message=_BYE)
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "interrupted"
    # The trial that was cut off is put back with the two never started.
    assert sorted(row.status for row in _rows(cfg, out.run_id)) == ["done"] + ["pending"] * 3


def test_an_interrupt_heard_while_another_trial_runs_puts_that_one_back_and_records_none(
    tmp_path: Path,
) -> None:
    # Two at once: the sandbox of one arm gives up to the interrupt, and the other trial is
    # still running when the run hears of it. That one is put back to be run again, and is
    # not recorded when it ends after the run.
    freed = threading.Event()

    class _Interrupted(EvalStore):
        def set_run_status(self, run_id: str, status: str, **what: Any) -> None:
            super().set_run_status(run_id, status, **what)
            if status == "interrupted":
                freed.set()

    class _OneIsCut(FakeBackend):
        def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
            if handle.spec.allowed_models == ("m1",):
                raise KeyboardInterrupt()
            assert freed.wait(timeout=20), "this trial ended before the run was interrupted"
            return ExecResult(0, False, "", "", False, 0.0)

    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        store_factory=_Interrupted,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_OneIsCut(script=[]),
        trees=trees,
        grader=_graded(4),
    )
    assert out == _said(3, out.run_id, "interrupted", 4, 0, message=_BYE)
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "interrupted"
    rows = _rows(cfg, out.run_id)
    assert [row.status for row in rows if row.status == "done"] == []
    assert [row.status for row in rows if row.arm_id == "arm-b"] == ["pending", "pending"]


@pytest.mark.parametrize("workers", [1, 2])
def test_a_sandbox_that_raises_something_else_ends_its_trial_in_an_infra_error_that_keeps_no_secret(
    tmp_path: Path, workers: int
) -> None:
    class _GivesUp(FakeBackend):
        def exec(self, handle: Any, argv: Sequence[str], **what: Any) -> ExecResult:
            raise RuntimeError("the sandbox gave up on s3cret")

    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_GivesUp(script=[]),
        trees=trees,
        grader=_graded(2),
        secrets=("s3cret",),
    )
    assert out == _said(2, out.run_id, "finished", 2, 2)
    assert out.run_id is not None
    rows = _rows(cfg, out.run_id)
    assert [(row.outcome, row.error_code) for row in rows] == [("infra_error", "worker_error")] * 2
    with FileCatalog(cfg.catalog_path()) as cat:
        assert [_blob_of(cat, row.agent_log_ref) for row in rows] == [
            b"the sandbox gave up on ***"
        ] * 2


@pytest.mark.parametrize("workers", [1, 2])
def test_what_a_trial_prints_is_kept_without_the_secrets_the_run_was_given(
    tmp_path: Path, workers: int
) -> None:
    said = FakeExecStep(ExecResult(0, False, "the agent printed s3cret", "", False, 0.1))
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=FakeBackend(script=[said, said]),
        trees=trees,
        grader=_graded(2),
        secrets=("s3cret",),
    )
    assert out == _said(0, out.run_id, "finished", 2, 2)
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        kept = [_blob_of(cat, row.agent_log_ref) for row in _rows(cfg, out.run_id)]
    assert kept == [b"the agent printed ***"] * 2


@pytest.mark.parametrize("workers", [1, 2])
def test_a_run_configured_to_keep_no_transcript_keeps_none(tmp_path: Path, workers: int) -> None:
    """A run keeps what each trial printed and said as its ``replay`` block says: asked for
    none it keeps none, and asked for all it keeps the output and the error of each trial."""
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    cfg = _read_again(cfg, lambda doc: doc.update(replay={"store": "none"}))
    out = run_eval(
        cfg,
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
    )
    assert out == _said(0, out.run_id, "finished", 2, 2)
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        assert [store.artifacts(row.trial_id) for row in store.trials(out.run_id)] == [(), ()]
    # Asked to keep every transcript, a run keeps what each trial printed.
    kept = run_eval(
        replace(cfg, replay=replace(cfg.replay, store="all")),
        epochs=1,
        workers=workers,
        adapter_factory=lambda spec: _AnsweringAdapter(spec),
        sandbox=_passes(2),
        trees=trees,
        grader=_graded(2),
    )
    assert kept.exit_code == 0 and kept.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        kinds = [
            sorted(art.kind for art in EvalStore(cat).artifacts(row.trial_id))
            for row in EvalStore(cat).trials(kept.run_id)
        ]
    assert kinds == [["agent_stderr", "agent_stdout"]] * 2


# ---- A run on the gateway -------------------------------------------------------------


class _StopsAnswering(FakeOpenShell):
    """The gateway answers the run's first asking — whether it is there — and to the next,
    its sandboxes, says it cannot."""

    def __init__(self) -> None:
        super().__init__()
        self.askings = 0

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        if argv[:2] == ["sandbox", "list"]:
            self.askings += 1
            if self.askings > 1:
                return CliResult(1, b"", b"the gateway is busy", False)
        return super().__call__(
            argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes
        )


def test_a_run_on_the_gateway_that_cannot_sweep_what_was_left_is_failed_and_says_what(
    tmp_path: Path,
) -> None:
    # The run's row was made before the backend was asked to start the run, so the run is
    # marked failed where a reader of the catalog will see it.
    repo, base_sha, test_patch, gold_patch = _repo(tmp_path)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed_gateway(cat, base_sha, test_patch, gold_patch)
    config = _config(cat_dir, tmp_path / "work")
    passed = tmp_path / "OPENSHELL.md"
    passed.write_text(_PASSED, encoding="utf-8")
    cli = _StopsAnswering()
    out = _gateway_run(
        config,
        _gateway_trees(tmp_path, repo),
        OpenShellBackend(cli=cli, docker=_Docker()),
        passed,
    )
    assert out == _said(
        1,
        out.run_id,
        "failed",
        3,
        0,
        arms=("idle",),
        backend="openshell",
        message="cannot take away what the run left behind: "
        "cannot list the gateway's sandboxes: the gateway is busy",
    )
    assert out.run_id is not None
    with FileCatalog(config.catalog_path()) as cat:
        recorded = EvalStore(cat).get_run(out.run_id)
    assert recorded is not None and recorded.status == "failed"
    assert cli.sandboxes == {}


# ---- The budgets a run is held to -----------------------------------------------------


def test_a_resume_counts_what_the_run_spent_before_it_was_stopped(tmp_path: Path) -> None:
    # Tokens cannot be unspent: the cap is reached by what the first trial used, and a
    # resume sees the same and starts nothing.
    spent = FakeAdapterStep(
        invocation=Invocation(argv=("/bin/ok",), env={}, stdin=None, files={}),
        report=AgentReport(
            usage=Usage(input_tokens=600, output_tokens=400), events=(), crashed=False
        ),
    )
    shared = FakeAdapter(script=[spent] * 8)
    cfg, trees = _seed_env(tmp_path, n_tasks=2)
    cfg = _read_again(cfg, lambda doc: doc["budget"].update(max_tokens=1_000))
    stopped = run_eval(
        cfg,
        epochs=1,
        adapter_factory=lambda spec: shared,
        sandbox=_passes(4),
        trees=trees,
        grader=_graded(4),
    )
    assert stopped == _said(2, stopped.run_id, "interrupted", 4, 1, message=_AT_TOKEN_CAP)
    sandbox = FakeBackend()
    resumed = run_eval(
        cfg,
        resume=stopped.run_id,
        trees=trees,
        sandbox=sandbox,
        adapter_factory=_adapter_factory(0),
        grader=_graded(0),
        docker_process=lambda argv, env, timeout: (0, "", ""),
    )
    assert resumed == stopped
    assert sandbox.calls == []


_REJECTED = ExecResult(0, False, "", "", False, 0.0, provider_signal="credential_rejected")
_AT_CREDENTIAL = "stopped at once: the provider rejected a credential (trial {})"


@pytest.mark.parametrize("workers", [1, 2])
def test_a_rejected_credential_on_the_run_s_last_trial_leaves_the_run_finished(
    tmp_path: Path, workers: int
) -> None:
    # Nothing is left to start, so there is nothing to interrupt: the run finished, and
    # badly — the platform's error is in its exit code.
    cfg, trees = _seed_env(tmp_path, n_tasks=1)
    out = run_eval(
        cfg,
        epochs=1,
        arms=["arm-a"],
        workers=workers,
        adapter_factory=_adapter_factory(2),
        sandbox=FakeBackend(script=[FakeExecStep(_REJECTED)] * 2),
        trees=trees,
        grader=_graded(2),
    )
    assert out == _said(2, out.run_id, "finished", 1, 1, arms=("arm-a",))
    assert out.run_id is not None
    assert _status(cfg, out.run_id) == "finished"


@pytest.mark.parametrize(("workers", "ended"), [(1, 1), (2, 2)])
def test_a_rejected_credential_stops_the_run_at_once_and_names_the_trial(
    tmp_path: Path, workers: int, ended: int
) -> None:
    # Every trial of the arm would end the same way. The ones started finish and are
    # recorded; the rest are not started, and the run is interrupted for a resume.
    cfg, trees = _seed_env(tmp_path, n_tasks=3)
    sandbox = FakeBackend(script=[FakeExecStep(_REJECTED)] * 6)
    out = run_eval(
        cfg,
        epochs=1,
        arms=["arm-a"],
        workers=workers,
        adapter_factory=_adapter_factory(6),
        sandbox=sandbox,
        trees=trees,
        grader=_graded(6),
    )
    assert out.exit_code == 2 and out.run_id is not None
    rows = _rows(cfg, out.run_id)
    refused = [row for row in rows if row.outcome == "infra_error"]
    assert [(row.status, row.error_code) for row in refused] == [
        ("done", "credential_rejected")
    ] * ended
    assert replace(out, message="") == _said(
        2, out.run_id, "interrupted", 3, ended, arms=("arm-a",)
    )
    assert out.message in {_AT_CREDENTIAL.format(row.trial_id) for row in refused}
    assert _status(cfg, out.run_id) == "interrupted"
    assert len([call for call in sandbox.calls if call[0] == "create"]) == ended
