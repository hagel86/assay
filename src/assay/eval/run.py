"""Eval run planning, serial orchestration, resume, and caps (EV10a)."""

from __future__ import annotations

import contextlib
import json
import random
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from assay import __version__
from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.docker import DockerLimits, ProcessRunner, docker_child_env, subprocess_runner
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.adapters.registry import adapter_for
from assay.eval.config import eval_config_hash
from assay.eval.grader import Grader
from assay.eval.sandbox.base import SandboxBackend, bundle_digest
from assay.eval.sandbox.registry import backend_for
from assay.eval.store import EvalArm, EvalStore
from assay.eval.tasks import EvalTask, Selection, select_tasks, task_set_hash
from assay.eval.trees import TreeCache, provider_for_collector_config
from assay.eval.trial import execute_trial, record_trial
from assay.eval.types import (
    ArmSpec,
    EvalConfig,
    HarnessSpec,
    arm_fingerprint,
    canonical_json,
    prompt_hash,
)

_RETRYABLE_OUTCOMES = frozenset({"infra_error", "grader_error"})
_CLEANUP_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class PlanItem:
    arm_id: str
    task_id: str
    epoch: int


@dataclass(frozen=True)
class Plan:
    arms: tuple[ArmSpec, ...]
    tasks: tuple[EvalTask, ...]
    epochs: int
    items: tuple[PlanItem, ...]
    backend: str
    task_set_hash: str
    prompt_hash: str


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int
    run_id: str | None
    status: str
    planned_trials: int
    completed_trials: int
    arms: tuple[str, ...]
    backend: str
    message: str = ""


def plan(
    config: EvalConfig,
    selection: Selection,
    *,
    arms: Sequence[str] | None = None,
    limit: int | None = None,
    epochs: int | None = None,
) -> Plan:
    """Build a deterministic, seed-shuffled, arm-interleaved trial plan."""
    if arms is not None:
        wanted = set(arms)
        known = {a.id for a in config.arms}
        unknown = sorted(wanted - known)
        if unknown:
            raise ConfigError([f"arms: unknown arm id(s): {', '.join(unknown)}"])
        chosen_arms = tuple(a for a in config.arms if a.id in wanted)
    else:
        chosen_arms = config.arms

    tasks = selection.tasks[:limit] if limit is not None else selection.tasks
    k = epochs if epochs is not None else config.epochs
    if k < 1:
        raise ConfigError(["epochs: expected an integer >= 1"])

    rng = random.Random(config.stats.seed)
    items: list[PlanItem] = []
    for epoch in range(k):
        task_order = list(tasks)
        rng.shuffle(task_order)
        for task in task_order:
            arm_order = list(chosen_arms)
            rng.shuffle(arm_order)
            for arm in arm_order:
                items.append(PlanItem(arm_id=arm.id, task_id=task.task_id, epoch=epoch))

    return Plan(
        arms=chosen_arms,
        tasks=tasks,
        epochs=k,
        items=tuple(items),
        backend=config.sandbox.backend,
        task_set_hash=task_set_hash(tasks),
        prompt_hash=prompt_hash(config.prompt),
    )


def cleanup_leftover_docker(process: ProcessRunner = subprocess_runner) -> None:
    """Remove leftover ``assay-eval-*`` containers and networks before resuming a run."""
    env = docker_child_env()
    with contextlib.suppress(BaseException):
        code, stdout, _ = process(
            ["docker", "ps", "-aq", "--filter", "name=assay-eval-"], env, _CLEANUP_TIMEOUT_SECONDS
        )
        if code == 0:
            for cid in stdout.splitlines():
                if cid.strip():
                    with contextlib.suppress(BaseException):
                        process(["docker", "rm", "-f", cid.strip()], env, _CLEANUP_TIMEOUT_SECONDS)
    with contextlib.suppress(BaseException):
        code, stdout, _ = process(
            ["docker", "network", "ls", "-q", "--filter", "name=assay-eval-"],
            env,
            _CLEANUP_TIMEOUT_SECONDS,
        )
        if code == 0:
            for nid in stdout.splitlines():
                if nid.strip():
                    with contextlib.suppress(BaseException):
                        process(
                            ["docker", "network", "rm", nid.strip()], env, _CLEANUP_TIMEOUT_SECONDS
                        )


def _default_trees(config: EvalConfig) -> TreeCache:
    if config.collector_config is None:
        raise ConfigError(
            ["collector_config: required to clone repositories when trees not supplied"]
        )
    return TreeCache(
        Path(config.trees.cache or f"{config.workdir}/trees"),
        provider_for=provider_for_collector_config(config.collector_config),
        history=config.trees.history,
    )


def _default_grader(config: EvalConfig) -> Grader:
    return Grader(
        config=config.grading,
        limits=DockerLimits(
            cpus=config.sandbox.cpus,
            memory_mb=config.sandbox.memory_mb,
            pids=config.sandbox.pids,
        ),
        user=config.sandbox.user,
    )


def _count_done(store: EvalStore, run_id: str) -> tuple[int, bool]:
    rows = store.trials(run_id)
    done = sum(1 for r in rows if r.status == "done")
    has_platform_err = any(r.outcome in _RETRYABLE_OUTCOMES for r in rows)
    return done, has_platform_err


def run_eval(
    config: EvalConfig,
    *,
    arms: Sequence[str] | None = None,
    limit: int | None = None,
    epochs: int | None = None,
    resume: str | None = None,
    dry_run: bool = False,
    include_held_out: bool = False,
    keep_workdirs: bool = False,
    workers: int = 1,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
    store_factory: Callable[[FileCatalog], EvalStore] = EvalStore,
    adapter_factory: Callable[[HarnessSpec], HarnessAdapter] = adapter_for,
    sandbox: SandboxBackend | None = None,
    trees: TreeCache | None = None,
    grader: Grader | None = None,
    clock: Callable[[], float] = time.monotonic,
    docker_process: ProcessRunner = subprocess_runner,
    cleanup_hook: Callable[[], None] | None = None,
    egress_preflight: Callable[[], bool] | None = None,
    secrets: Sequence[str] = (),
) -> RunOutcome:
    """Plan and execute an eval run (serial in EV10a; parallel workers added in EV10b)."""
    _ = workers
    try:
        cat = catalog_factory(config.catalog_path())
    except CatalogError as exc:
        return RunOutcome(
            exit_code=4,
            run_id=None,
            status="failed",
            planned_trials=0,
            completed_trials=0,
            arms=tuple(a.id for a in config.arms),
            backend=config.sandbox.backend,
            message=str(exc),
        )

    with cat:
        store = store_factory(cat)
        selection = select_tasks(cat, config, include_held_out=include_held_out)
        planned = plan(config, selection, arms=arms, limit=limit, epochs=epochs)
        arm_ids = tuple(a.id for a in planned.arms)

        if resume is None:
            if len(planned.items) > config.budget.max_trials:
                return RunOutcome(
                    exit_code=1,
                    run_id=None,
                    status="failed",
                    planned_trials=len(planned.items),
                    completed_trials=0,
                    arms=arm_ids,
                    backend=planned.backend,
                    message=(
                        f"planned {len(planned.items)} trials exceeds "
                        f"budget.max_trials ({config.budget.max_trials})"
                    ),
                )
            if dry_run:
                return RunOutcome(
                    exit_code=0,
                    run_id=None,
                    status="dry_run",
                    planned_trials=len(planned.items),
                    completed_trials=0,
                    arms=arm_ids,
                    backend=planned.backend,
                )

        needs_egress = config.sandbox.backend == "docker" and any(
            a.credential is not None for a in planned.arms
        )
        if needs_egress and egress_preflight is not None and not egress_preflight():
            return RunOutcome(
                exit_code=1,
                run_id=resume,
                status="failed",
                planned_trials=len(planned.items),
                completed_trials=0,
                arms=arm_ids,
                backend=planned.backend,
                message="egress firewall preflight failed: host listener is reachable",
            )

        task_map = {t.task_id: t for t in selection.tasks}
        arm_map = {a.id: a for a in config.arms}
        adapters = {
            h.name: adapter_factory(h)
            for h in config.harnesses
            if any(a.harness == h.name for a in planned.arms)
        }
        active_sandbox = sandbox if sandbox is not None else backend_for(config.sandbox.backend)
        active_trees = trees if trees is not None else _default_trees(config)
        active_grader = grader if grader is not None else _default_grader(config)

        if resume is not None:
            if config.sandbox.backend == "docker":
                cleanup_leftover_docker(docker_process)
            if cleanup_hook is not None:
                cleanup_hook()
            existing_run = store.get_run(resume)
            if existing_run is None:
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=0,
                    completed_trials=0,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message=f"unknown run_id: {resume!r}",
                )
            existing_trials = store.trials(resume)
            for row in existing_trials:
                if row.status == "running" or row.outcome in _RETRYABLE_OUTCOMES:
                    store.requeue_trial(row.trial_id)
            total_trials = len(existing_trials)
            if total_trials > config.budget.max_trials:
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=total_trials,
                    completed_trials=sum(1 for r in existing_trials if r.status == "done"),
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message=f"run trials ({total_trials}) exceed budget.max_trials",
                )
            store.set_run_status(resume, "running")
            run_id = resume
            planned_total = total_trials
        else:
            run_id = str(uuid.uuid4())
            config_blob = cat.put_blob(canonical_json(config).encode("utf-8"))
            store.create_run(
                run_id=run_id,
                config_hash=eval_config_hash(config),
                config_blob=config_blob,
                task_set_hash=planned.task_set_hash,
                prompt_hash=planned.prompt_hash,
                seed=config.stats.seed,
                sandbox_backend=config.sandbox.backend,
                budget_json=canonical_json(config.budget),
                assay_version=__version__,
            )
            for arm in planned.arms:
                harness = config.harness_by_name(arm.harness)
                b_digest = (
                    bundle_digest(Path(harness.bundle))
                    if harness.bundle is not None and Path(harness.bundle).is_dir()
                    else None
                )
                store.add_arm(
                    EvalArm(
                        run_id=run_id,
                        arm_id=arm.id,
                        fingerprint=arm_fingerprint(config, arm, bundle_digest=b_digest),
                        harness=harness.name,
                        harness_version=harness.version,
                        bundle_digest=b_digest,
                        credential=arm.credential,
                        model=arm.model,
                        params_json=json.dumps(dict(arm.params), sort_keys=True),
                    )
                )
            store.plan_trials(
                run_id, [(item.arm_id, item.task_id, item.epoch) for item in planned.items]
            )
            planned_total = len(planned.items)

        deadline = clock() + config.budget.max_wall_hours * 3600.0
        while True:
            if clock() >= deadline:
                store.set_run_status(run_id, "interrupted")
                done, _ = _count_done(store, run_id)
                return RunOutcome(
                    exit_code=2,
                    run_id=run_id,
                    status="interrupted",
                    planned_trials=planned_total,
                    completed_trials=done,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message="stopped at budget.max_wall_hours",
                )
            trial = store.claim_trial(run_id)
            if trial is None:
                break
            arm = arm_map[trial.arm_id]
            task = task_map[trial.task_id]
            try:
                execution = execute_trial(
                    trial,
                    task,
                    arm,
                    adapters[arm.harness],
                    active_sandbox,
                    active_trees,
                    active_grader,
                    config,
                    workdir=Path(config.workdir),
                    keep_workdirs=keep_workdirs,
                    secrets=secrets,
                )
            except KeyboardInterrupt:
                store.requeue_trial(trial.trial_id)
                store.set_run_status(run_id, "interrupted")
                done, _ = _count_done(store, run_id)
                return RunOutcome(
                    exit_code=3,
                    run_id=run_id,
                    status="interrupted",
                    planned_trials=planned_total,
                    completed_trials=done,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message="interrupted by user",
                )
            record_trial(store, cat, execution)

        store.set_run_status(run_id, "finished")
        done, has_platform_err = _count_done(store, run_id)
        return RunOutcome(
            exit_code=2 if has_platform_err else 0,
            run_id=run_id,
            status="finished",
            planned_trials=planned_total,
            completed_trials=done,
            arms=arm_ids,
            backend=config.sandbox.backend,
        )


_CLI_SANDBOX_FACTORY: Callable[[EvalConfig], SandboxBackend] = lambda cfg: backend_for(
    cfg.sandbox.backend
)
_CLI_TREES_FACTORY: Callable[[EvalConfig], TreeCache] = _default_trees
_CLI_GRADER_FACTORY: Callable[[EvalConfig], Grader] = _default_grader
_CLI_ADAPTER_FACTORY: Callable[[HarnessSpec], HarnessAdapter] = adapter_for


def run_tasks(
    config: EvalConfig,
    *,
    include_held_out: bool = False,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    raise NotImplementedError


def run_status(
    config: EvalConfig,
    run_id: str,
    *,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    raise NotImplementedError


def run_cli_eval(
    config: EvalConfig,
    *,
    arms: Sequence[str] | None = None,
    limit: int | None = None,
    epochs: int | None = None,
    resume: str | None = None,
    dry_run: bool = False,
    include_held_out: bool = False,
    keep_workdirs: bool = False,
    as_json: bool = False,
    stream: TextIO | None = None,
) -> int:
    raise NotImplementedError
