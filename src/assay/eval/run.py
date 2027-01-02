"""Eval run planning, serial orchestration, resume, and caps (EV10a)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import random
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from assay import __version__
from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.config.redact import scrub
from assay.docker import DockerLimits, ProcessRunner, docker_child_env, subprocess_runner
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.adapters.registry import adapter_for
from assay.eval.budget import BudgetGuard
from assay.eval.compare import (
    UNMATCHED,
    ArmRef,
    EmptyComparisonError,
    compare,
)
from assay.eval.compare import (
    render_json as render_compare_json,
)
from assay.eval.compare import (
    render_text as render_compare_text,
)
from assay.eval.config import (
    budget_is_no_stricter,
    config_hash_without_budget,
    eval_config_hash,
)
from assay.eval.grader import Grader
from assay.eval.replay import (
    STDERR,
    STDOUT,
    TRANSCRIPT,
    BadTranscript,
    decode_events,
    load_transcript,
    render_timeline,
)
from assay.eval.report import (
    DenialCount,
    EmptyReportError,
    build_report,
    count_denials,
    denial_json,
    denial_line,
    render_json,
    render_text,
)
from assay.eval.sandbox.base import EgressDenial, SandboxBackend, SandboxError, bundle_digest
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.sandbox.openshell_backend import OpenShellBackend
from assay.eval.sandbox.openshell_gate import FINDINGS, gate_refusal
from assay.eval.sandbox.registry import backend_for
from assay.eval.store import (
    RETRYABLE_OUTCOMES,
    EvalArm,
    EvalStore,
    EvalStoreError,
    EvalTrial,
    RunStatus,
)
from assay.eval.tasks import EvalTask, Selection, select_tasks, task_set_hash
from assay.eval.trees import TreeCache, provider_for_collector_config
from assay.eval.trial import TrialExecution, execute_trial, record_trial
from assay.eval.types import (
    ArmSpec,
    BudgetSpec,
    EvalConfig,
    HarnessSpec,
    arm_fingerprint,
    canonical_json,
    prompt_hash,
)
from assay.types import Outcome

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

    if limit is not None and limit < 1:
        # A count of tasks: -1 would slice off the last one and plan the rest, silently.
        raise ConfigError(["limit: expected an integer >= 1"])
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
    has_platform_err = any(r.outcome in RETRYABLE_OUTCOMES for r in rows)
    return done, has_platform_err


def _has_pending(store: EvalStore, run_id: str) -> bool:
    return any(r.status == "pending" for r in store.trials(run_id))


def _put_back(store: EvalStore, run_id: str) -> None:
    """Put back every trial of the run that says it is running: the run was ended while it
    held them, and none is to be left saying it is going on. One whose result is recorded
    does not say so, and is left as it is: putting it back could only erase it."""
    for row in store.trials(run_id):
        if row.status == "running":
            store.requeue_trial(row.trial_id)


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
    egress_preflight: Callable[[str], bool] | None = None,
    secrets: Sequence[str] = (),
    findings: Path = FINDINGS,
) -> RunOutcome:
    """Plan and execute an eval run with bounded worker parallelism (EV10a + EV10b)."""
    effective_workers = _workers_for(config, workers)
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

        def not_started(message: str) -> RunOutcome:
            """The run ends here, before a trial: nothing was made or recorded."""
            return RunOutcome(
                exit_code=1,
                run_id=resume,
                status="failed",
                planned_trials=len(planned.items),
                completed_trials=0,
                arms=arm_ids,
                backend=config.sandbox.backend,
                message=message,
            )

        def the_dry_run_refusal() -> str | None:
            """What would refuse the run before any trial, asked of nothing that is made:
            the adapters a run of the planned arms would build, the config's own backend asked
            whether it can run a setup command, and the note of a setup command no selected
            task is from. None where the run would plan."""
            from assay.eval import setup as trial_setup
            from assay.eval import tools as arm_tools

            adapters = {
                h.name: adapter_factory(h)
                for h in config.harnesses
                if any(a.harness == h.name for a in planned.arms)
            }
            backend = (
                sandbox if sandbox is not None else backend_for(config.sandbox.backend, config)
            )
            trial_setup.note_unused(config, selection.tasks)
            for refusal in (
                arm_tools.unsupported(adapters, config.arms),
                trial_setup.unsupported(backend) if config.setup else None,
            ):
                if refusal is not None:
                    return refusal
            return None

        existing_trials: tuple[EvalTrial, ...] = ()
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
                refusal = the_dry_run_refusal()
                if refusal is not None:
                    return not_started(refusal)
                return RunOutcome(
                    exit_code=0,
                    run_id=None,
                    status="dry_run",
                    planned_trials=len(planned.items),
                    completed_trials=0,
                    arms=arm_ids,
                    backend=planned.backend,
                )
            if not planned.items:
                # Not a run that finished: nothing was measured. Easy to arrive at without
                # noticing, so it is said here rather than at `eval report`.
                return RunOutcome(
                    exit_code=1,
                    run_id=None,
                    status="failed",
                    planned_trials=0,
                    completed_trials=0,
                    arms=arm_ids,
                    backend=planned.backend,
                    message=(
                        f"nothing to run: 0 trials planned, {len(selection.tasks)} tasks"
                        f" selected and {len(selection.excluded)} excluded"
                        f" (budget.max_trials {config.budget.max_trials});"
                        " `assay eval tasks` lists what was excluded, and why"
                    ),
                )
        else:
            replanning = [
                f"--{name}"
                for name, given in (
                    ("arm", arms is not None and len(arms) > 0),
                    ("limit", limit is not None),
                    ("epochs", epochs is not None),
                )
                if given
            ]
            if replanning:
                # A resume runs the plan the run already stored. These describe a
                # different one, so they could only be ignored or mislead.
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=0,
                    completed_trials=0,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message=(
                        "cannot resume with "
                        + ", ".join(replanning)
                        + ": a resume runs the plan the run already stored"
                    ),
                )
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
            if existing_run.superseded:
                # A run that was set aside is not to be read, its results included: the resume
                # ends here, before any trial, with the mark said in full, on the backend the
                # run itself ran on, as the refusals beside it answer.
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=0,
                    completed_trials=0,
                    arms=arm_ids,
                    backend=existing_run.sandbox_backend,
                    message=f"cannot resume a superseded run: {existing_run.supersede_line}",
                )
            existing_trials = store.trials(resume)
            total_trials = len(existing_trials)
            completed_terminal = sum(
                1
                for r in existing_trials
                if r.status == "done" and r.outcome not in RETRYABLE_OUTCOMES
            )
            resume_arms = tuple(a.arm_id for a in store.arms(resume)) or arm_ids
            if total_trials > config.budget.max_trials:
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=total_trials,
                    completed_trials=completed_terminal,
                    arms=resume_arms,
                    backend=existing_run.sandbox_backend,
                    message=f"run trials ({total_trials}) exceed budget.max_trials",
                )
            if dry_run:
                refusal = the_dry_run_refusal()
                if refusal is not None:
                    return not_started(refusal)
                return RunOutcome(
                    exit_code=0,
                    run_id=resume,
                    status="dry_run",
                    planned_trials=total_trials,
                    completed_trials=completed_terminal,
                    arms=resume_arms,
                    backend=existing_run.sandbox_backend,
                )
            arm_ids = resume_arms

        needs_egress = config.sandbox.backend == "docker" and any(
            a.credential is not None for a in planned.arms
        )
        task_map = {t.task_id: t for t in selection.tasks}
        if needs_egress:
            # The probe's container runs in an image a credentialed trial will run in.
            credentialed = {a.id for a in planned.arms if a.credential is not None}
            probed = next(
                (item.task_id for item in planned.items if item.arm_id in credentialed), None
            )
            refusal = (
                _egress_refusal(egress_preflight, task_map[probed].image)
                if probed is not None
                else None
            )
            if refusal is not None:
                return not_started(refusal)

        arm_map = {a.id: a for a in config.arms}
        adapters = {
            h.name: adapter_factory(h)
            for h in config.harnesses
            if any(a.harness == h.name for a in planned.arms)
        }
        active_sandbox = (
            sandbox if sandbox is not None else backend_for(config.sandbox.backend, config)
        )
        active_trees = trees if trees is not None else _default_trees(config)
        active_grader = grader if grader is not None else _default_grader(config)
        if isinstance(active_sandbox, OpenShellBackend):
            refusal = _openshell_refusal(active_sandbox, findings)
            if refusal is not None:
                return not_started(refusal)

        # Imported here and not at the module's head: a line there has the mutation gate mutate
        # the whole of this file, and what it holds beside this function is as it was.
        from assay.eval import setup as trial_setup
        from assay.eval import tools as arm_tools

        trial_setup.note_unused(config, selection.tasks)
        # A run whose arm names an MCP server or a hook its harness's adapter has no way to give
        # is refused before any trial, as one whose backend cannot run a setup command is.
        for refusal in (
            arm_tools.unsupported(adapters, config.arms),
            trial_setup.unsupported(active_sandbox) if config.setup else None,
        ):
            if refusal is not None:
                return not_started(refusal)
        # Where a setup command is named, every trial runs through its arm's tools and through
        # the command, named or not: an arm that names none has the adapter it was given, and
        # the trial is the command's own, call for call. Where only tools are named, through
        # them. A config that names no tools and no command runs each trial as it always did.
        through_tools = any(a.tools.args or a.tools.named for a in config.arms)
        if config.setup:
            run_trial = arm_tools.execute_trial
            keep_trial = trial_setup.record_trial
        elif through_tools:
            run_trial, keep_trial = arm_tools.execute_trial, record_trial
        else:
            run_trial, keep_trial = execute_trial, record_trial

        if resume is not None:
            assert existing_run is not None
            done_now = sum(1 for r in existing_trials if r.status == "done")

            def refuse(message: str) -> RunOutcome:
                return RunOutcome(
                    exit_code=1,
                    run_id=resume,
                    status="failed",
                    planned_trials=len(existing_trials),
                    completed_trials=done_now,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message=message,
                )

            # The resume runs the plan the run stored, so the config must be one that
            # decides the same plan. Everything but the budget has to hash the same; the
            # budget only says when to stop, so it may be raised (a run stopped at a cap
            # is continued with a larger one) but not lowered, and never without saying.
            # A run recorded before the budget-less hash was stored has nothing to check
            # the config against, and is resumed as before, on the budget check alone.
            recorded = existing_run.config_hash_no_budget
            if recorded is not None and config_hash_without_budget(config) != recorded:
                return refuse(
                    "cannot resume: the config no longer matches the one the run started "
                    "with, so it would decide the run differently"
                )
            stored_budget = BudgetSpec(**json.loads(existing_run.budget_json))
            lowered = budget_is_no_stricter(config.budget, stored_budget)
            if lowered is not None:
                return refuse(f"cannot resume: the budget lowers {lowered} below the run's")

            # Before anything is cleaned up or written: every trial the resume still owes
            # must name a task the catalog still selects. One retired since the run
            # started cannot be run, and failing on it mid-run would leave the run half
            # resumed, so the whole resume is refused and names the task. Owed means what
            # claim_trial will hand out once the requeue below has run: pending rows,
            # running rows and the retryable outcomes. A terminal row is never claimed.
            to_requeue = [
                row
                for row in existing_trials
                if row.status == "running" or row.outcome in RETRYABLE_OUTCOMES
            ]
            owed = [
                row
                for row in existing_trials
                if row.status != "done" or row.outcome in RETRYABLE_OUTCOMES
            ]
            unloadable = next((row.task_id for row in owed if row.task_id not in task_map), None)
            if unloadable is not None:
                return refuse(
                    f"cannot resume: task {unloadable!r} is no longer selected "
                    "(retired, removed or excluded); the run's remaining trials name it"
                )
            if config.sandbox.backend == "docker":
                cleanup_leftover_docker(docker_process)
            if cleanup_hook is not None:
                cleanup_hook()
            for row in to_requeue:
                store.requeue_trial(row.trial_id)
            store.set_run_status(resume, "running")
            run_id = resume
            planned_total = len(existing_trials)
        else:
            run_id = str(uuid.uuid4())
            # Each arm's record is made before the run's row is: an adapter that cannot read
            # its bundle's version takes the run down here, with nothing half recorded.
            records: list[EvalArm] = []
            for arm in planned.arms:
                harness = config.harness_by_name(arm.harness)
                bundle = (
                    Path(harness.bundle)
                    if harness.bundle is not None and Path(harness.bundle).is_dir()
                    else None
                )
                b_digest = bundle_digest(bundle) if bundle is not None else None
                # The version is the config's and, where it gives none, what the harness's
                # adapter reads off its bundle; "" where neither says. The fingerprint is over
                # the config's harness, and none of this.
                version = harness.version
                if not version and bundle is not None:
                    version = adapters[harness.name].bundle_version(str(bundle)) or ""
                records.append(
                    EvalArm(
                        run_id=run_id,
                        arm_id=arm.id,
                        fingerprint=arm_fingerprint(config, arm, bundle_digest=b_digest),
                        harness=harness.name,
                        harness_version=version,
                        bundle_digest=b_digest,
                        credential=arm.credential,
                        model=arm.model,
                        params_json=json.dumps(dict(arm.params), sort_keys=True),
                    )
                )
            config_blob = cat.put_blob(canonical_json(config).encode("utf-8"))
            store.create_run(
                run_id=run_id,
                config_hash=eval_config_hash(config),
                config_hash_no_budget=config_hash_without_budget(config),
                config_blob=config_blob,
                task_set_hash=planned.task_set_hash,
                prompt_hash=planned.prompt_hash,
                seed=config.stats.seed,
                sandbox_backend=config.sandbox.backend,
                budget_json=canonical_json(config.budget),
                assay_version=__version__,
                # The rule the gateway counts the per-trial cap by, as a run records it; the
                # eval pages word it by the same name. It is no field of the config, so no hash
                # and no fingerprint takes it in.
                token_cap_rule="cache_read_tenth",
                # What the run's trials run as their setup, by hash: `eval compare` ranks two
                # runs' arms together only where it is the same. Over the tasks the run plans,
                # and not the tasks that were selected: a limit may leave none of a source the
                # config names a command for, and then no trial runs it.
                setup_hash=trial_setup.hash_of(config, planned.tasks),
            )
            for record in records:
                store.add_arm(record)
            # What each arm named as its tools, for whoever reads the run.
            store.note_tools(run_id, arm_tools.recorded(planned.arms))
            store.plan_trials(
                run_id, [(item.arm_id, item.task_id, item.epoch) for item in planned.items]
            )
            planned_total = len(planned.items)

        if isinstance(active_sandbox, OpenShellBackend):
            # Named for the run from here on; what a crashed start of it left is swept.
            try:
                active_sandbox.start_run(run_id)
            except SandboxError as exc:
                store.set_run_status(run_id, "failed")
                return RunOutcome(
                    exit_code=1,
                    run_id=run_id,
                    status="failed",
                    planned_trials=planned_total,
                    completed_trials=0,
                    arms=arm_ids,
                    backend=config.sandbox.backend,
                    message=f"cannot take away what the run left behind: {exc}",
                )

        deadline = clock() + config.budget.max_wall_hours * 3600.0

        def interrupted(message: str) -> RunOutcome:
            """End the run here. What was not started stays for a resume (6.4)."""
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
                message=message,
            )

        def by_user() -> RunOutcome:
            """The run as a user's interrupt leaves it, every trial it still held put back
            by the caller: none is left saying it is running, and a resume runs them."""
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

        # Set once a trial has said the run must not go on (a credential the provider
        # rejected). Nothing more is started; what is running finishes.
        # Tokens cannot be unspent, so a resume counts what the run has used so far: every
        # row that holds a count. A trial about to be run again keeps what its first
        # attempt spent, and that was spent as much as any other's.
        guard = BudgetGuard(config.budget)
        for row in store.trials(run_id):
            if row.input_tokens is not None or row.output_tokens is not None:
                guard.count(row.input_tokens, row.output_tokens)
        stopped_for: str | None = guard.may_start()
        if effective_workers == 1:
            while True:
                if stopped_for is not None and _has_pending(store, run_id):
                    return interrupted(stopped_for)
                if clock() >= deadline:
                    if not _has_pending(store, run_id):
                        break
                    return interrupted("stopped at budget.max_wall_hours")
                try:
                    trial = store.claim_trial(run_id)
                    if trial is None:
                        break
                    arm = arm_map[trial.arm_id]
                    task = task_map[trial.task_id]
                    try:
                        execution = run_trial(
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
                    except Exception as exc:
                        execution = TrialExecution(
                            trial_id=trial.trial_id,
                            outcome=Outcome.INFRA_ERROR,
                            error_code="worker_error",
                            agent_log=scrub(str(exc), secrets),
                        )
                    keep_trial(store, cat, execution, replay=config.replay)
                except KeyboardInterrupt:
                    _put_back(store, run_id)
                    return by_user()
                except BaseException:
                    # The trial is the run's until its result is recorded: anything else that
                    # ends the run here puts it back first, and says of the run that it failed.
                    _put_back(store, run_id)
                    store.set_run_status(run_id, "failed")
                    raise
                guard.record(execution)
                if stopped_for is None:
                    stopped_for = _stops_run(execution) or guard.may_start()
        else:
            wall_stopped = False
            in_flight: dict[concurrent.futures.Future[TrialExecution], EvalTrial] = {}
            # The futures in the order they completed. A batch of them is a set, and which
            # of its trials was cut off first is what the count of cut-off trials in a row
            # asks, be it by the provider's limit or by an error of its own.
            finished: list[concurrent.futures.Future[TrialExecution]] = []

            def let_go() -> None:
                """What the run does before an interrupt takes it down, or before anything else
                ends the run here: nothing more is started, and every trial of the run that
                says it is running is put back, so that none is left saying it is going on
                with nothing going on. A worker already on its trial runs to the end of it: the
                pool waits for it as the run leaves."""
                for fut in in_flight:
                    fut.cancel()
                _put_back(store, run_id)

            with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as pool:
                try:
                    while True:
                        while (
                            stopped_for is None
                            and not wall_stopped
                            and len(in_flight) < effective_workers
                        ):
                            if clock() >= deadline:
                                # Interrupted only while trials still wait to start (6.4).
                                wall_stopped = _has_pending(store, run_id)
                                break
                            trial = store.claim_trial(run_id)
                            if trial is None:
                                break
                            arm = arm_map[trial.arm_id]
                            task = task_map[trial.task_id]
                            fut = pool.submit(
                                run_trial,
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
                            fut.add_done_callback(finished.append)
                            in_flight[fut] = trial
                        if not in_flight:
                            break
                        done_futs, _ = concurrent.futures.wait(
                            in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                        )
                        for fut in [fut for fut in finished if fut in done_futs]:
                            finished.remove(fut)
                            # In flight until its result is at hand. A worker that gives up
                            # to an interrupt takes the run down from here, and the run then
                            # puts back every trial it still holds: this one with the rest,
                            # not left running with nothing going on.
                            trial = in_flight[fut]
                            try:
                                execution = fut.result()
                            except Exception as exc:
                                execution = TrialExecution(
                                    trial_id=trial.trial_id,
                                    outcome=Outcome.INFRA_ERROR,
                                    error_code="worker_error",
                                    agent_log=scrub(str(exc), secrets),
                                )
                            del in_flight[fut]
                            keep_trial(store, cat, execution, replay=config.replay)
                            guard.record(execution)
                            if stopped_for is None:
                                stopped_for = _stops_run(execution) or guard.may_start()
                except KeyboardInterrupt:
                    let_go()
                    return by_user()
                except BaseException:
                    # Anything else that ends the run here, a worker's leaving as an error of
                    # the run's own, goes on leaving once every trial still held is put back
                    # and the run is said to have failed.
                    let_go()
                    store.set_run_status(run_id, "failed")
                    raise
            # A rejected credential says how every trial left would end, so it comes first.
            if stopped_for is not None and _has_pending(store, run_id):
                return interrupted(stopped_for)
            if wall_stopped:
                return interrupted("stopped at budget.max_wall_hours")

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


def _openshell_refusal(sandbox: OpenShellBackend, findings: Path) -> str | None:
    """Why a run on the OpenShell backend may not start, or None when it may.

    Its gateway has to answer, and the spike's findings have to record the gate's items as
    passed (EV18's decision rule). Both are asked before anything is made or recorded.
    """
    try:
        sandbox.check_gateway()
    except SandboxError as exc:
        return f"the OpenShell gateway does not answer: {exc}"
    return gate_refusal(findings)


def _held_by_the_machine(config: EvalConfig) -> int:
    """How many trials at once the machine holds a trial's sandbox: one for every ``cpus`` of
    its processors and for every ``memory_mb`` of its memory, whichever holds fewer — and one
    at least. Memory the machine does not tell of bounds nothing."""
    sandbox = config.sandbox
    by_cpus = int(divmod(os.cpu_count() or 1, sandbox.cpus)[0])
    try:
        pages = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return max(1, by_cpus)
    memory_mb = pages // (1024 * 1024)
    return max(1, min(by_cpus, memory_mb // sandbox.memory_mb))


def _workers_for(config: EvalConfig, workers: int) -> int:
    """How many trials at once: what was asked, and on the OpenShell backend no more than its
    limit, with a note said when that is less. Asked for none (0) is what the backend holds:
    there the limit, since its sandboxes run on the gateway and not on this machine, and
    elsewhere what this machine holds."""
    sandbox = config.sandbox
    limit = sandbox.openshell.max_parallel
    on_gateway = sandbox.backend == "openshell"
    if workers == 0:
        wanted = limit if on_gateway else _held_by_the_machine(config)
    else:
        wanted = max(1, workers)
    if on_gateway and wanted > limit:
        print(
            f"assay: max_parallel {wanted} is above sandbox.openshell.max_parallel ({limit}):"
            f" running {limit} at once",
            file=sys.stderr,
        )
        return limit
    return wanted


def _egress_refusal(preflight: Callable[[str], bool] | None, image: str) -> str | None:
    """Why a run with egress may not start, or None when the host is known to hold.

    The probe is what shows the host firewall holds (5.3): a throwaway container in
    ``image`` has to fail to reach a listener on the host. No probe is not a passed one,
    there is no override, and a probe that could not finish has shown nothing.
    """
    if preflight is None:
        return (
            "egress needs the host firewall checked before any trial starts, "
            "and no preflight probe is set"
        )
    try:
        passed = preflight(image)
    except SandboxError as exc:
        return f"egress preflight probe could not run: {exc}"
    if not passed:
        return "egress firewall preflight failed: host listener is reachable"
    return None


def _default_egress_preflight(sandbox: SandboxBackend | None) -> Callable[[str], bool] | None:
    """The probe of the backend the run will use, when it has one."""
    return sandbox.probe_host_isolation if isinstance(sandbox, DockerBackend) else None


def _stops_run(execution: TrialExecution) -> str | None:
    """Why the run must not go on after this trial, or None when it may.

    A credential the provider rejected (D9) fails every trial of its arm the same way.
    Nothing is gained by spending the rest of the plan to learn it again.
    """
    if execution.outcome is Outcome.INFRA_ERROR and execution.error_code == "credential_rejected":
        return f"stopped at once: the provider rejected a credential (trial {execution.trial_id})"
    return None


def _default_sandbox(cfg: EvalConfig) -> SandboxBackend:
    return backend_for(cfg.sandbox.backend, cfg)


_CLI_SANDBOX_FACTORY: Callable[[EvalConfig], SandboxBackend] = _default_sandbox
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
    """List selected and excluded tasks without starting Docker."""
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        sel = select_tasks(cat, config, include_held_out=include_held_out)
    if as_json:
        payload = {
            "selected": [
                {
                    "task_id": t.task_id,
                    "tier": t.human_bucket,
                    "visibility": t.visibility,
                }
                for t in sel.tasks
            ],
            "excluded": [{"task_id": tid, "reason": reason} for tid, reason in sel.excluded],
        }
        print(json.dumps(payload, indent=2), file=out)
    else:
        print(f"selected: {len(sel.tasks)}", file=out)
        for t in sel.tasks:
            print(
                f"  {t.task_id}  tier={t.human_bucket or 'unlabelled'}  visibility={t.visibility}",
                file=out,
            )
        print(f"excluded: {len(sel.excluded)}", file=out)
        for tid, reason in sel.excluded:
            print(f"  {tid}  reason={reason}", file=out)
    return 0


def run_status(
    config: EvalConfig,
    run_id: str,
    *,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """Display trial counts by status/outcome, tokens, wall time, and egress denials."""
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            st = store.run_status(run_id)
        except EvalStoreError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    mark: dict[str, str | None] | None = None
    if st.run.superseded:
        at = st.run.superseded_at
        reason = st.run.supersede_reason
        assert at is not None and reason is not None
        mark = {
            "by": st.run.superseded_by,
            "at": at.isoformat(),
            "reason": reason,
        }
    if as_json:
        payload = {
            "run_id": st.run.run_id,
            "status": st.run.status,
            "superseded": mark,
            "by_status": dict(st.by_status),
            "by_outcome": dict(st.by_outcome),
            "total_wall_seconds": st.total_wall_seconds,
            "total_input_tokens": st.total_input_tokens,
            "total_output_tokens": st.total_output_tokens,
            "total_egress_denied": st.total_egress_denied,
            "egress_denials": [
                {"arm": arm_id, **denial_json(denial)}
                for arm_id, denials in _denials_by_arm(st)
                for denial in denials
            ],
        }
        print(json.dumps(payload, indent=2), file=out)
    else:
        print(f"run_id: {st.run.run_id}  status: {st.run.status}", file=out)
        if st.run.superseded:
            print(st.run.supersede_line, file=out)
        for outcome_name, count in sorted(st.by_outcome.items()):
            print(f"  {outcome_name}: {count}", file=out)
        print(
            f"wall_seconds: {st.total_wall_seconds:.2f}  "
            f"tokens: {st.total_input_tokens} in / {st.total_output_tokens} out  "
            f"egress_denied: {st.total_egress_denied}",
            file=out,
        )
        if st.denials:
            print("egress denials:", file=out)
            for arm_id, denials in _denials_by_arm(st):
                print(f"  {arm_id}: " + "; ".join(denial_line(d) for d in denials), file=out)
    return 0


def _denials_by_arm(st: RunStatus) -> list[tuple[str, tuple[DenialCount, ...]]]:
    """Each arm's refusals counted, the arms in the order their trials were planned."""
    kept: dict[str, list[EgressDenial]] = {}
    for row in st.denials:
        kept.setdefault(row.arm_id, []).append(row.denial)
    return [(arm_id, count_denials(denials)) for arm_id, denials in kept.items()]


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
    """CLI entry point for ``assay eval run``."""
    out = stream if stream is not None else sys.stdout
    sandbox = None if dry_run else _CLI_SANDBOX_FACTORY(config)
    trees = None if dry_run else _CLI_TREES_FACTORY(config)
    grader = None if dry_run else _CLI_GRADER_FACTORY(config)
    result = run_eval(
        config,
        arms=arms,
        limit=limit,
        epochs=epochs,
        resume=resume,
        dry_run=dry_run,
        include_held_out=include_held_out,
        keep_workdirs=keep_workdirs,
        workers=config.max_parallel,
        adapter_factory=_CLI_ADAPTER_FACTORY,
        sandbox=sandbox,
        trees=trees,
        grader=grader,
        egress_preflight=_default_egress_preflight(sandbox),
        secrets=known_secrets(config),
    )
    if as_json:
        print(
            json.dumps(
                {
                    "run_id": result.run_id,
                    "status": result.status,
                    "exit_code": result.exit_code,
                    "planned_trials": result.planned_trials,
                    "completed_trials": result.completed_trials,
                    "arms": list(result.arms),
                    "backend": result.backend,
                    "message": result.message,
                },
                indent=2,
            ),
            file=out,
        )
    else:
        if result.run_id is not None:
            print(f"run_id: {result.run_id}", file=out)
        print(
            f"status: {result.status}  planned: {result.planned_trials}  "
            f"completed: {result.completed_trials}  backend: {result.backend}",
            file=out,
        )
        if result.message:
            print(f"assay: {result.message}", file=sys.stderr)
    return result.exit_code


def run_report(
    config: EvalConfig,
    run_id: str,
    *,
    as_json: bool = False,
    baseline: str | bool | None = None,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """Render per-arm pass-rate report for ``run_id`` (exit 2 unreliable, 1 empty/unknown).

    ``baseline`` names the run the scorecard reads, is False where ``--no-baseline`` was
    given, and is None for the default: the newest baseline of the same task set.
    """
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            rep = build_report(store, run_id, catalog=cat, config=config, baseline=baseline)
            from assay.eval.drift import drift_section

            section = None if as_json else drift_section(store, config, run_id, catalog=cat)
        except (EvalStoreError, EmptyReportError) as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    rendered = render_json(rep) if as_json else render_text(rep)
    if section:
        rendered = rendered.rstrip("\n") + "\n\n" + section.rstrip("\n") + "\n"
    print(rendered, end="" if rendered.endswith("\n") else "\n", file=out)
    return 2 if rep.unreliable else 0


def _with_baseline_arm(store: EvalStore, refs: list[ArmRef]) -> list[ArmRef]:
    """The arms named, with the newest baseline's arm added where one of the same task set
    stands — finished recording, with the human arm — was not set aside, and is not among
    them already. A recording cut short is a run still going, and stands in no comparison."""
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.baseline import is_baseline

    for one in store.list_runs():
        if one.superseded or not is_baseline(store, one):
            continue
        if any(ref.run_id == one.run_id for ref in refs):
            return refs
        named = next(
            (store.get_run(ref.run_id) for ref in refs if store.get_run(ref.run_id) is not None),
            None,
        )
        if named is not None and named.task_set_hash == one.task_set_hash:
            return [*refs, ArmRef(one.run_id, "human")]
    return refs


def _arms_stored(config: EvalConfig, catalog_factory: Callable[[Path], FileCatalog]) -> str:
    """The arms the catalog holds, for an arm written some other way than ``RUN:ARM``. A
    catalog that was never written holds none, and is not made to learn that."""
    root = config.catalog_path()
    # the file a file catalog is kept in, as ``FileCatalog`` names it
    if not (root / "catalog.sqlite").exists():
        return "No arm is stored"
    try:
        with catalog_factory(root) as cat:
            return ArmRef.stored(EvalStore(cat))
    except CatalogError as error:
        return f"The catalog cannot be read: {error}"


def run_compare(
    config: EvalConfig,
    arms: Sequence[str],
    *,
    as_json: bool = False,
    include_superseded: bool = False,
    no_baseline: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """Compare every pair of ``arms`` (``RUN_ID:ARM_ID``, two or more).

    An arm of a run that was set aside as superseded is refused naming the run that replaces
    it, unless ``include_superseded`` asks for it.

    Exit 1 when a pair is unmatched, so that nothing is ranked, and for an arm that
    cannot be read: too few arms given, a malformed or unknown one, or two that share
    no task. What could be compared is printed either way.
    """
    out = stream if stream is not None else sys.stdout
    try:
        refs = [ArmRef.parse(text) for text in arms]
    except ValueError as exc:
        # written some other way than RUN:ARM: said with what there is to choose from, and
        # before the catalog is opened, so that nothing is made for a typo
        print(f"assay: {exc}. {_arms_stored(config, catalog_factory)}", file=sys.stderr)
        return 1
    if no_baseline and len(refs) < 2:
        print("assay: compare needs two arms or more (--a RUN:ARM --b RUN:ARM)", file=sys.stderr)
        return 1
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            if not no_baseline:
                # The newest baseline of the same task set stands in the comparison with
                # the arms named, unless --no-baseline refuses it.
                refs = _with_baseline_arm(store, refs)
                if len(refs) < 2:
                    print(
                        "assay: compare needs two arms or more (--a RUN:ARM --b RUN:ARM)",
                        file=sys.stderr,
                    )
                    return 1
            result = compare(
                store,
                *refs,
                catalog=cat,
                config=config,
                include_superseded=include_superseded,
            )
        except (EvalStoreError, EmptyComparisonError) as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    rendered = render_compare_json(result) if as_json else render_compare_text(result)
    print(rendered, end="" if rendered.endswith("\n") else "\n", file=out)
    return 1 if any(cmp.verdict == UNMATCHED for cmp in result.comparisons) else 0


def run_baseline_record(
    config: EvalConfig,
    *,
    file: Path,
    label: str,
    by: str | None = None,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """`assay eval baseline record`: record a person's results as a run of one arm.

    Exit 0 and the run's id; `--json` prints the id and the counts. A refusal of the
    reader's is one line at exit 1, and a catalog that cannot be opened raises the
    catalog error the command's caller maps to exit 4.
    """
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.baseline import BaselineError, read_results, record_baseline
    from assay.eval.tasks import select_tasks

    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            entries = read_results(file)
            run_id = record_baseline(
                store, cat, config, select_tasks(cat, config), entries, label=label, by=by
            )
            from assay.eval.baseline import read_record

            held_run = store.get_run(run_id)
            assert held_run is not None
            baseline = read_record(run_id, held_run.baseline_json)
        except BaselineError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    if as_json:
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "tasks": baseline["tasks"],
                    "passed": baseline["passed"],
                },
                indent=2,
            ),
            file=out,
        )
    else:
        print(run_id, file=out)
    return 0


def run_baseline_show(
    config: EvalConfig,
    run_id: str,
    *,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """`assay eval baseline show`: what a baseline run holds.

    Exit 0 and its lines; `--json` prints the blob. A run that is none, or that no catalog
    here holds, is one line at exit 1.
    """
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        run = store.get_run(run_id)
        if run is None or run.baseline_json is None:
            print(
                f"assay: run {run_id!r} is no baseline run"
                if run is not None
                else f"assay: unknown eval run: {run_id!r}",
                file=sys.stderr,
            )
            return 1
        from assay.eval.baseline import BaselineError, read_record

        try:
            baseline = read_record(run_id, run.baseline_json)
        except BaselineError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    if run.superseded:
        from assay.eval.store import superseded_line

        at = run.superseded_at
        if at is not None and run.supersede_reason is not None:
            mark = superseded_line(run.superseded_by, at, run.supersede_reason)
            print(f"SUPERSEDED ({mark})", file=out)
    if as_json:
        print(json.dumps(baseline, indent=2), file=out)
    else:
        print(f"label: {baseline['label']}", file=out)
        print(f"by: {baseline['by'] or 'nobody recorded'}", file=out)
        print(f"at: {baseline['at']}", file=out)
        print(f"tasks: {baseline['tasks']}", file=out)
        print(f"passed: {baseline['passed']}", file=out)
    return 0


def run_supersede(
    config: EvalConfig,
    run_id: str,
    *,
    reason: str,
    by: str | None = None,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """Mark a run set aside, for `assay eval supersede`.

    Exit 0 and one line; `--json` prints the mark's four keys. A refusal of the store's is
    one line at exit 1, and a catalog that cannot be opened raises the catalog error the
    command's caller maps to exit 4. The reason is scrubbed of the config's resolved
    credential values before it is stored, as a reviewer's free text is.
    """
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            run = store.supersede(run_id, reason=scrub(reason, known_secrets(config)), by=by)
        except EvalStoreError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
    at = run.superseded_at
    reason_stored = run.supersede_reason
    assert at is not None and reason_stored is not None
    if as_json:
        print(
            json.dumps(
                {
                    "run_id": run.run_id,
                    "superseded_at": at.isoformat(),
                    "superseded_by": run.superseded_by,
                    "supersede_reason": reason_stored,
                },
                indent=2,
            ),
            file=out,
        )
    else:
        print(f"{run_id}: {run.supersede_line}", file=out)
    return 0


def known_secrets(config: EvalConfig, env: Mapping[str, str] = os.environ) -> tuple[str, ...]:
    """The real value of each credential the config names a source variable for.

    The gateway reads the token from that variable, and nothing else knew it: a run from
    the CLI scrubbed what it kept with the placeholder alone. Sections 10 and 11 of the
    spec say the real token too. It is taken as the gateway takes it, without the
    whitespace at either end, since that is the value that reaches the provider.
    """
    return tuple(
        token
        for credential in config.credentials
        if credential.source_env and (token := env.get(credential.source_env, "").strip())
    )


def run_replay(
    config: EvalConfig,
    run_id: str,
    task_id: str,
    arm: str,
    *,
    epoch: int = 0,
    as_json: bool = False,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """Print what was kept for one trial, for ``assay eval replay``.

    Exit 1, saying what is missing, for an unknown run, a trial the run does not have,
    a trial with no transcript kept, or one that cannot be read. It reads blobs only: no
    Docker, no network, no process.
    """
    out = stream if stream is not None else sys.stdout
    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            rows = [row for row in store.trials(run_id, arm_id=arm) if row.task_id == task_id]
        except EvalStoreError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
        if not rows:
            print(
                f"assay: run {run_id} has no trial of arm {arm} for task {task_id}",
                file=sys.stderr,
            )
            return 1
        trial = next((row for row in rows if row.epoch == epoch), None)
        if trial is None:
            epochs = ", ".join(str(row.epoch) for row in rows)
            print(
                f"assay: run {run_id} has no trial of arm {arm} for task {task_id} at "
                f"epoch {epoch}. Its epochs are: {epochs}",
                file=sys.stderr,
            )
            return 1
        kept = store.artifacts(trial.trial_id)
        transcript = next((art for art in kept if art.kind == TRANSCRIPT), None)
        if transcript is None:
            streams = ", ".join(
                kind for kind in (STDOUT, STDERR) if any(art.kind == kind for art in kept)
            )
            print(
                f"assay: no transcript is stored for trial {trial.trial_id} of arm {arm}, "
                f"task {task_id}, epoch {epoch}. Its harness reported no events, or the run "
                f"kept none for it (replay.store). Stored for it: {streams or 'nothing'}.",
                file=sys.stderr,
            )
            return 1
        try:
            text = load_transcript(cat, transcript)
            events = () if as_json else decode_events(text)
        except (BadTranscript, UnicodeDecodeError) as exc:
            print(
                f"assay: the transcript stored for trial {trial.trial_id} cannot be read: {exc}",
                file=sys.stderr,
            )
            return 1
        if as_json:
            print(text, end="" if text.endswith("\n") else "\n", file=out)
            return 0
        patch = cat.get_blob(trial.patch_ref).decode("utf-8") if trial.patch_ref else ""
    timeline = render_timeline(trial, events, truncated=transcript.truncated, patch=patch)
    print(timeline, end="", file=out)
    return 0


def run_eval_drift(
    config: EvalConfig,
    run_ids: Sequence[str] | None = None,
    *,
    as_json: bool,
    fail_on_alert: bool,
    stream: TextIO | None = None,
    catalog_factory: Callable[[Path], FileCatalog] = FileCatalog,
) -> int:
    """`assay eval drift`: the drift alerts of the store's groups, or of the runs named.

    One line per alert, then the notes; exit 0, or exit 1 where ``--fail-on-alert`` asks
    and there is any alert, so a scheduled job can gate on it. ``--json`` carries the
    same numbers the lines say. A run named that the store does not hold, that was set
    aside, or that is a baseline, is refused: one line and exit 1.
    """
    out = stream if stream is not None else sys.stdout
    from assay.eval.drift import checked_runs, drift_alerts

    with catalog_factory(config.catalog_path()) as cat:
        store = EvalStore(cat)
        try:
            named = checked_runs(store, run_ids) if run_ids else None
        except EvalStoreError as exc:
            print(f"assay: {exc}", file=sys.stderr)
            return 1
        held = drift_alerts(store, config, named, catalog=cat)
    if as_json:
        print(
            json.dumps(
                {
                    "alerts": [
                        {
                            "kind": one.kind,
                            "run_id": one.run_id,
                            "arm_id": one.arm_id,
                            "baseline_id": one.baseline_id,
                            "direction": one.direction,
                            "delta": one.delta,
                            "ci": list(one.ci) if one.ci is not None else None,
                            "p": one.p,
                            "share": one.share,
                            "baseline_share": one.baseline_share,
                        }
                        for one in held.alerts
                    ],
                    "notes": [
                        {
                            "run_id": one.run_id,
                            "arm_id": one.arm_id,
                            "baseline_id": one.baseline_id,
                            "said": one.said,
                        }
                        for one in held.notes
                    ],
                },
                indent=2,
            ),
            file=out,
        )
    else:
        for alert in held.alerts:
            print(alert.said, file=out)
        for note in held.notes:
            print(note.said, file=out)
    return 1 if fail_on_alert and held.alerts else 0
