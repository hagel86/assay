"""Single-trial lifecycle: prepare, agent sandbox, patch extraction, grading, record (EV9)."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.config.redact import scrub
from assay.docker import DOCKER_EXIT
from assay.eval.adapters.base import AgentProcessResult, HarnessAdapter, TrialContext
from assay.eval.grader import Grader
from assay.eval.patch import Rejected, extract_patch
from assay.eval.sandbox.base import (
    CredentialBinding,
    EgressRule,
    SandboxBackend,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeBuildError, TreeCache
from assay.eval.types import ArmSpec, EvalConfig, PromptSpec
from assay.types import Outcome


class TrialError(Exception):
    """A trial that could not be run to an outcome. Its message holds no credential."""


@dataclass(frozen=True)
class TrialExecution:
    """Thread-safe result returned by ``execute_trial`` for orchestrator-thread persistence."""

    trial_id: str
    outcome: Outcome
    error_code: str | None = None
    agent_wall_seconds: float | None = None
    agent_exit_code: int | None = None
    f2p_passed: int | None = None
    f2p_total: int | None = None
    p2p_passed: int | None = None
    p2p_total: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    egress_denied: int = 0
    patch_text: str | None = None
    agent_log: str | None = None
    grade_log: str | None = None
    flags: tuple[str, ...] = ()
    provider_signal: str | None = None


@dataclass(frozen=True)
class TrialOutcome:
    trial: EvalTrial
    outcome: Outcome
    score: int | None
    error_code: str | None


def render_prompt(prompt_spec: PromptSpec, task: EvalTask, *, workdir: str = "/work") -> str:
    """Render the arm-invariant prompt from the configured template and task statement."""
    rendered = prompt_spec.template.format(
        workdir=workdir, problem_statement=task.problem_statement
    )
    if prompt_spec.include_hints and task.hints:
        rendered = f"{rendered}\n\nHints:\n{task.hints}\n"
    return rendered


def effective_timeout(config: EvalConfig, arm: ArmSpec, task: EvalTask) -> timedelta:
    """Per-trial wall timeout: arm override, clamp(20 * human_minutes, 5m, 60m), or default."""
    if arm.timeout is not None:
        return arm.timeout
    if task.human_minutes is not None:
        minutes = max(5.0, min(60.0, 20.0 * task.human_minutes))
        return timedelta(minutes=minutes)
    return config.sandbox.default_timeout


def _tree_size_bytes(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            total += p.stat().st_size
    return total


def _egress_and_creds(
    config: EvalConfig, arm: ArmSpec
) -> tuple[tuple[EgressRule, ...], tuple[CredentialBinding, ...]]:
    if arm.credential is None:
        return (), ()
    spec = config.credential_by_name(arm.credential)
    rules = tuple(EgressRule(host=h, port=443) for h in spec.hosts)
    binding = CredentialBinding(
        name=spec.name,
        env_var=spec.env_var,
        hosts=spec.hosts,
        shape=spec.shape,
        source_env=spec.source_env,
        openshell_provider=spec.openshell_provider,
        placeholder_prefix=spec.placeholder_prefix,
    )
    return rules, (binding,)


def execute_trial(
    trial: EvalTrial,
    task: EvalTask,
    arm: ArmSpec,
    adapter: HarnessAdapter,
    sandbox: SandboxBackend,
    trees: TreeCache,
    grader: Grader,
    config: EvalConfig,
    *,
    workdir: Path,
    keep_workdirs: bool = False,
    secrets: Sequence[str] = (),
    infra_max_attempts: int = 3,
) -> TrialExecution:
    """Run one trial end-to-end without touching EvalStore (safe for worker threads)."""
    trial_dir = Path(workdir) / "trials" / trial.trial_id
    prompt = render_prompt(config.prompt, task)
    timeout = effective_timeout(config, arm, task)
    harness = config.harness_by_name(arm.harness)
    bundle = Path(harness.bundle) if harness.bundle is not None else None
    egress, credentials = _egress_and_creds(config, arm)
    limits = SandboxLimits(
        cpus=config.sandbox.cpus,
        memory_mb=config.sandbox.memory_mb,
        pids=config.sandbox.pids,
        tmp_mb=config.sandbox.tmp_size_mb,
        max_tree_mb=config.sandbox.max_tree_mb,
    )
    max_output_bytes = config.sandbox.max_log_mb * 1024 * 1024
    secret_list = list(secrets)

    try:
        try:
            base_tree = trees.base_tree(task)
        except TreeBuildError as exc:
            return TrialExecution(
                trial_id=trial.trial_id,
                outcome=Outcome.INFRA_ERROR,
                error_code="tree_build_failed",
                agent_log=scrub(str(exc), secret_list),
            )

        last_infra_error = "sandbox_error"
        for attempt in range(max(1, infra_max_attempts)):
            attempt_dir = trial_dir / f"attempt-{attempt}"
            work_tree = attempt_dir / "work"
            out_tree = attempt_dir / "out"
            trees.copy_for_trial(task, work_tree)

            ctx = TrialContext(
                task_id=task.task_id,
                arm_id=arm.id,
                model=arm.model,
                params=dict(arm.params),
                prompt=prompt,
                workdir="/work",
                input_dir="/assay/in",
                vars={"bundle_dir": "/opt/harness"},
            )
            inv = adapter.invocation(ctx)
            spec = SandboxSpec(
                name=f"assay-eval-{trial.trial_id}-{attempt}",
                image=task.image,
                work_tree=work_tree,
                input_files=inv.files,
                bundle=bundle,
                env=inv.env,
                limits=limits,
                egress=egress,
                credentials=credentials,
            )

            handle: SandboxHandle | None = None
            try:
                handle = sandbox.create(spec)
                placeholder = handle.vars.get("credential", "")
                if placeholder:
                    secret_list.append(placeholder)
                exec_res = sandbox.exec(
                    handle,
                    inv.argv,
                    stdin=inv.stdin,
                    timeout=timeout,
                    max_output_bytes=max_output_bytes,
                )
                denials = sandbox.denials(handle)
                sandbox.copy_out(handle, out_tree)
            except SandboxError as exc:
                last_infra_error = scrub(str(exc), secret_list)
                continue
            finally:
                if handle is not None:
                    sandbox.destroy(handle)

            agent_log = scrub(
                exec_res.stdout + ("\n" + exec_res.stderr if exec_res.stderr else ""),
                secret_list,
            )
            report = adapter.report(
                ctx,
                AgentProcessResult(
                    exit_code=exec_res.exit_code,
                    timed_out=exec_res.timed_out,
                    stdout=exec_res.stdout,
                    stderr=exec_res.stderr,
                    wall_seconds=exec_res.wall_seconds,
                ),
            )
            in_tok: int | None = None
            out_tok: int | None = None
            flags: list[str] = []
            if exec_res.truncated:
                flags.append("log_truncated")
            if exec_res.usage is not None:
                if exec_res.usage.known:
                    in_tok = exec_res.usage.input_tokens
                    out_tok = exec_res.usage.output_tokens
                else:
                    flags.append("usage_unknown")
            elif report.usage is not None:
                in_tok = report.usage.input_tokens
                out_tok = report.usage.output_tokens

            if _tree_size_bytes(out_tree) > config.sandbox.max_tree_mb * 1024 * 1024:
                return TrialExecution(
                    trial_id=trial.trial_id,
                    outcome=Outcome.INVALID,
                    error_code="tree_too_large",
                    agent_wall_seconds=exec_res.wall_seconds,
                    agent_exit_code=exec_res.exit_code,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    egress_denied=len(denials),
                    agent_log=agent_log,
                    flags=tuple(flags),
                    provider_signal=exec_res.provider_signal,
                )

            extracted = extract_patch(
                base_tree,
                out_tree,
                allow_binary=config.patch.allow_binary,
                max_kb=config.patch.max_kb,
            )
            if isinstance(extracted, Rejected):
                return TrialExecution(
                    trial_id=trial.trial_id,
                    outcome=Outcome.INVALID,
                    error_code=extracted.code,
                    agent_wall_seconds=exec_res.wall_seconds,
                    agent_exit_code=exec_res.exit_code,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    egress_denied=len(denials),
                    agent_log=agent_log,
                    flags=tuple(flags),
                    provider_signal=exec_res.provider_signal,
                )

            if exec_res.exit_code == DOCKER_EXIT and not exec_res.timed_out:
                # Docker's own failure: the container never ran, so nothing the harness
                # did. Infrastructure, which a resume retries, not a harness crash.
                return TrialExecution(
                    trial_id=trial.trial_id,
                    outcome=Outcome.INFRA_ERROR,
                    error_code="docker_daemon_error",
                    agent_wall_seconds=exec_res.wall_seconds,
                    agent_exit_code=exec_res.exit_code,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    egress_denied=len(denials),
                    patch_text=extracted.patch,
                    agent_log=agent_log,
                    flags=tuple(flags),
                    provider_signal=exec_res.provider_signal,
                )

            if report.crashed and not extracted.patch.strip() and not exec_res.timed_out:
                return TrialExecution(
                    trial_id=trial.trial_id,
                    outcome=Outcome.HARNESS_CRASH,
                    error_code="harness_crash",
                    agent_wall_seconds=exec_res.wall_seconds,
                    agent_exit_code=exec_res.exit_code,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    egress_denied=len(denials),
                    patch_text=extracted.patch,
                    agent_log=agent_log,
                    flags=tuple(flags),
                    provider_signal=exec_res.provider_signal,
                )

            grade = grader.grade(
                task,
                base_tree,
                extracted.patch,
                workdir=attempt_dir / "grade",
                secrets=secret_list,
            )
            flags.extend(grade.flags)
            final_outcome = Outcome.TIMEOUT if exec_res.timed_out else grade.outcome
            final_err = "agent_timeout" if exec_res.timed_out else grade.error_code
            return TrialExecution(
                trial_id=trial.trial_id,
                outcome=final_outcome,
                error_code=final_err,
                agent_wall_seconds=exec_res.wall_seconds,
                agent_exit_code=exec_res.exit_code,
                f2p_passed=grade.f2p_passed,
                f2p_total=grade.f2p_total,
                p2p_passed=grade.p2p_passed,
                p2p_total=grade.p2p_total,
                input_tokens=in_tok,
                output_tokens=out_tok,
                egress_denied=len(denials),
                patch_text=extracted.patch,
                agent_log=agent_log,
                grade_log=grade.log,
                flags=tuple(flags),
                provider_signal=exec_res.provider_signal,
            )

        return TrialExecution(
            trial_id=trial.trial_id,
            outcome=Outcome.INFRA_ERROR,
            error_code="sandbox_infra",
            agent_log=last_infra_error,
        )
    finally:
        if not keep_workdirs:
            shutil.rmtree(trial_dir, ignore_errors=True)


def record_trial(
    store: EvalStore,
    catalog: FileCatalog,
    execution: TrialExecution,
) -> TrialOutcome:
    """Persist blobs and finish a trial row (must run on the orchestrator thread)."""
    patch_ref = (
        catalog.put_blob(execution.patch_text.encode("utf-8"))
        if execution.patch_text is not None
        else None
    )
    agent_log_ref = (
        catalog.put_blob(execution.agent_log.encode("utf-8"))
        if execution.agent_log is not None
        else None
    )
    grade_log_ref = (
        catalog.put_blob(execution.grade_log.encode("utf-8"))
        if execution.grade_log is not None
        else None
    )
    finished = store.finish_trial(
        execution.trial_id,
        execution.outcome,
        error_code=execution.error_code,
        agent_wall_seconds=execution.agent_wall_seconds,
        agent_exit_code=execution.agent_exit_code,
        f2p_passed=execution.f2p_passed,
        f2p_total=execution.f2p_total,
        p2p_passed=execution.p2p_passed,
        p2p_total=execution.p2p_total,
        input_tokens=execution.input_tokens,
        output_tokens=execution.output_tokens,
        egress_denied=execution.egress_denied,
        patch_ref=patch_ref,
        agent_log_ref=agent_log_ref,
        grade_log_ref=grade_log_ref,
        flags=execution.flags,
        provider_signal=execution.provider_signal,
    )
    return TrialOutcome(
        trial=finished,
        outcome=Outcome(finished.outcome),
        score=finished.score,
        error_code=finished.error_code,
    )


def run_trial(
    trial: EvalTrial,
    task: EvalTask,
    arm: ArmSpec,
    adapter: HarnessAdapter,
    sandbox: SandboxBackend,
    trees: TreeCache,
    grader: Grader,
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    *,
    workdir: Path,
    keep_workdirs: bool = False,
    secrets: Sequence[str] = (),
    infra_max_attempts: int = 3,
) -> TrialOutcome:
    """Execute and persist one trial, skipping idempotently if already ``done``."""
    if trial.status == "done" and trial.outcome is not None:
        return TrialOutcome(
            trial=trial,
            outcome=Outcome(trial.outcome),
            score=trial.score,
            error_code=trial.error_code,
        )
    execution = execute_trial(
        trial,
        task,
        arm,
        adapter,
        sandbox,
        trees,
        grader,
        config,
        workdir=workdir,
        keep_workdirs=keep_workdirs,
        secrets=secrets,
        infra_max_attempts=infra_max_attempts,
    )
    return record_trial(store, catalog, execution)
