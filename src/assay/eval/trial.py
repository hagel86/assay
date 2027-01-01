"""Single-trial lifecycle: prepare, agent sandbox, patch extraction, grading, record (EV9)."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.config.redact import scrub
from assay.docker import DOCKER_EXIT
from assay.eval.adapters.base import (
    AgentProcessResult,
    HarnessAdapter,
    ReplayEvent,
    TrialContext,
)
from assay.eval.gateway import provider_failure
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, Rejected, extract_patch
from assay.eval.replay import store_transcript
from assay.eval.sandbox.base import (
    CredentialBinding,
    EgressDenial,
    EgressDenials,
    EgressRule,
    ExecResult,
    SandboxBackend,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeBuildError, TreeCache
from assay.eval.types import ArmSpec, EvalConfig, PromptSpec, ReplaySpec
from assay.types import Outcome


class TrialError(Exception):
    """A trial whose sandbox failed in a way that is not a ``SandboxError``.
    Its message holds no credential."""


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
    # What the sandbox was refused, scrubbed: kept with the trial. The first of them one
    # by one, and every refusal counted where the sandbox counts the rest.
    denials: EgressDenials = EgressDenials()
    patch_text: str | None = None
    agent_log: str | None = None
    grade_log: str | None = None
    flags: tuple[str, ...] = ()
    provider_signal: str | None = None
    # What the agent printed and did, scrubbed, to be kept for replay (EV15). The streams
    # are None when no agent ran.
    agent_stdout: str | None = None
    agent_stderr: str | None = None
    events: tuple[ReplayEvent, ...] = ()

    @property
    def egress_denied(self) -> int:
        """How many connections the sandbox was refused, the ones it only counted included."""
        return self.denials.total


def _kept(denials: EgressDenials, secrets: Sequence[str]) -> EgressDenials:
    """The denials as they are kept, with what the sandbox counted of the rest. The agent
    chose each host it asked for, so their text is scrubbed like all that is kept of what
    the sandbox said."""
    return EgressDenials(
        (
            EgressDenial(
                time=refusal.time,
                host=scrub(refusal.host, secrets),
                port=refusal.port,
                reason=scrub(refusal.reason, secrets),
                binary=scrub(refusal.binary, secrets),
            )
            for refusal in denials
        ),
        tuple((scrub(reason, secrets), count) for reason, count in denials.counted),
    )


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


@dataclass(frozen=True)
class _AgentRun:
    """What the agent's run left, once it has ended and before anything is decided."""

    result: ExecResult
    in_tok: int | None
    out_tok: int | None
    denials: EgressDenials
    agent_log: str
    flags: tuple[str, ...]
    # For replay: the streams apart, and what the adapter made of them. Scrubbed.
    stdout: str
    stderr: str
    events: tuple[ReplayEvent, ...] = ()

    def ended(
        self, trial_id: str, outcome: Outcome, error_code: str, *, patch: str | None = None
    ) -> TrialExecution:
        """The trial, ended here without being graded."""
        return TrialExecution(
            trial_id=trial_id,
            outcome=outcome,
            error_code=error_code,
            agent_wall_seconds=self.result.wall_seconds,
            agent_exit_code=self.result.exit_code,
            input_tokens=self.in_tok,
            output_tokens=self.out_tok,
            denials=self.denials,
            patch_text=patch,
            agent_log=self.agent_log,
            flags=self.flags,
            provider_signal=self.result.provider_signal,
            agent_stdout=self.stdout,
            agent_stderr=self.stderr,
            events=self.events,
        )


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
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.trees import open_again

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
            # The first rendering fills the spec. Two of the template variables are the
            # sandbox's to give, the gateway's address and the session's placeholder, and
            # do not exist yet; the rendering the agent runs with comes after `create`.
            first = adapter.invocation(ctx)
            spec = SandboxSpec(
                name=f"assay-eval-{trial.trial_id}-{attempt}",
                image=task.image,
                work_tree=work_tree,
                input_files=first.files,
                bundle=bundle,
                env=first.env,
                limits=limits,
                egress=egress,
                credentials=credentials,
                # What the gateway will answer for: the arm's list, or the arm's model.
                allowed_models=arm.allowed_models or (arm.model,),
                # Where there is a gateway it enforces the per-trial cap, one 429 past it.
                token_budget=config.budget.max_tokens_per_trial,
                # The harness's binary, as the invocation names it: what a policy lets reach
                # the credential's hosts.
                agent_binary=first.argv[0] if first.argv else "",
            )

            handle: SandboxHandle | None = None
            try:
                handle = sandbox.create(spec)
                placeholder = handle.vars.get("credential", "")
                if placeholder:
                    secret_list.append(placeholder)
                inv = adapter.invocation(replace(ctx, vars={**ctx.vars, **handle.vars}))
                exec_res = sandbox.exec(
                    handle,
                    inv.argv,
                    stdin=inv.stdin,
                    timeout=timeout,
                    max_output_bytes=max_output_bytes,
                    env=inv.env,
                )
                denials = _kept(sandbox.denials(handle), secret_list)
                # What a run before left standing where the tree is taken back to is opened
                # again before it is copied over, as the work tree is where it is made.
                open_again(out_tree)
                sandbox.copy_out(handle, out_tree)
            except SandboxError as exc:
                last_infra_error = scrub(str(exc), secret_list)
                continue
            except Exception as exc:
                # Whatever else the sandbox did, it leaves without a credential in it.
                raise TrialError(scrub(str(exc), secret_list)) from exc
            finally:
                if handle is not None:
                    sandbox.destroy(handle)

            agent_log = scrub(
                exec_res.stdout + ("\n" + exec_res.stderr if exec_res.stderr else ""),
                secret_list,
            )
            # Kept for replay, each on its own and scrubbed, as the patch below is: the
            # agent may have written its placeholder anywhere.
            kept_out = scrub(exec_res.stdout, secret_list)
            kept_err = scrub(exec_res.stderr, secret_list)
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
            # The adapter reads what the agent printed, so its transcript may hold it too.
            events = tuple(
                ReplayEvent(seq=event.seq, kind=event.kind, text=scrub(event.text, secret_list))
                for event in report.events
            )
            in_tok: int | None = None
            out_tok: int | None = None
            flags: list[str] = []
            # The provider's limit, or an error of its own, is what the trial ended on.
            cut_off = provider_failure(exec_res.provider_signal)
            if exec_res.truncated:
                flags.append("log_truncated")
            if denials:
                flags.append("egress_denied")
            if cut_off is not None:
                flags.append(f"{cut_off}_seen")
            if exec_res.usage is not None:
                if exec_res.usage.known:
                    in_tok = exec_res.usage.input_tokens
                    out_tok = exec_res.usage.output_tokens
                else:
                    flags.append("usage_unknown")
            elif report.usage is not None:
                in_tok = report.usage.input_tokens
                out_tok = report.usage.output_tokens
            # The gateway stops a trial at its cap as the trial runs. A harness whose usage
            # comes from its adapter alone cannot be stopped, so its count is checked here.
            cap = config.budget.max_tokens_per_trial
            over_budget = exec_res.provider_signal == "token_budget_exceeded" or (
                cap is not None
                and exec_res.usage is None
                and in_tok is not None
                and out_tok is not None
                and in_tok + out_tok > cap
            )
            if over_budget:
                flags.append("token_budget_exceeded")

            run = _AgentRun(
                exec_res,
                in_tok,
                out_tok,
                denials,
                agent_log,
                tuple(flags),
                kept_out,
                kept_err,
                events,
            )

            if _tree_size_bytes(out_tree) > config.sandbox.max_tree_mb * 1024 * 1024:
                return run.ended(trial.trial_id, Outcome.INVALID, "tree_too_large")

            extracted = extract_patch(
                base_tree,
                out_tree,
                allow_binary=config.patch.allow_binary,
                max_kb=config.patch.max_kb,
            )
            # Kept to look at, scrubbed: the agent may have written its placeholder
            # anywhere. What is graded is what the agent wrote.
            kept_patch = (
                scrub(extracted.patch, secret_list) if isinstance(extracted, Extracted) else None
            )
            patch = extracted.patch if isinstance(extracted, Extracted) else ""

            if exec_res.provider_signal == "credential_rejected":
                # The provider would not take the credential. Nothing written after that
                # can be trusted as the agent's work, patch or no patch, and the run stops.
                return run.ended(
                    trial.trial_id, Outcome.INFRA_ERROR, "credential_rejected", patch=kept_patch
                )

            if over_budget and not (isinstance(extracted, Extracted) and extracted.patch.strip()):
                # The trial spent its cap before it produced anything. Its own doing and
                # not the platform's: scored, and a resume does not run it again (6.4).
                return run.ended(
                    trial.trial_id, Outcome.TIMEOUT, "token_budget_exceeded", patch=kept_patch
                )

            if cut_off is not None and (exec_res.timed_out or not patch.strip()):
                # Cut off by the provider, by its limit or by an error of its own: before it
                # produced anything, or with its time spent on the provider's refusals, which
                # is not time spent working (SPEC.md, 4.5). The platform's doing, which a
                # resume retries, and not the harness's crash or a timeout of the agent's. A
                # patch is kept to look at, and is not graded.
                return run.ended(
                    trial.trial_id, Outcome.INFRA_ERROR, cut_off, patch=kept_patch or None
                )

            if isinstance(extracted, Rejected):
                return run.ended(trial.trial_id, Outcome.INVALID, extracted.code)

            if exec_res.exit_code == DOCKER_EXIT and not exec_res.timed_out:
                # Docker's own failure: the container never ran, so nothing the harness
                # did. Infrastructure, which a resume retries, not a harness crash.
                return run.ended(
                    trial.trial_id, Outcome.INFRA_ERROR, "docker_daemon_error", patch=kept_patch
                )

            if report.crashed and not patch.strip() and not exec_res.timed_out:
                return run.ended(
                    trial.trial_id, Outcome.HARNESS_CRASH, "harness_crash", patch=kept_patch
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
                denials=denials,
                patch_text=kept_patch,
                agent_log=agent_log,
                grade_log=grade.log,
                flags=tuple(flags),
                provider_signal=exec_res.provider_signal,
                agent_stdout=kept_out,
                agent_stderr=kept_err,
                events=events,
            )

        return TrialExecution(
            trial_id=trial.trial_id,
            outcome=Outcome.INFRA_ERROR,
            error_code="sandbox_infra",
            agent_log=last_infra_error,
        )
    finally:
        if not keep_workdirs:
            # What the agent left closed is opened again before the attempt's directory is
            # taken away, so that it is really gone and the trial's next run finds nothing.
            open_again(trial_dir)
            shutil.rmtree(trial_dir, ignore_errors=True)


def record_trial(
    store: EvalStore,
    catalog: FileCatalog,
    execution: TrialExecution,
    *,
    replay: ReplaySpec | None = None,
) -> TrialOutcome:
    """Persist blobs and finish a trial row (must run on the orchestrator thread)."""
    policy = replay if replay is not None else ReplaySpec()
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
    if execution.agent_stdout is not None:
        # Before the row is finished, so that a finished trial has everything kept for it.
        store_transcript(
            store,
            execution.trial_id,
            outcome=execution.outcome,
            stdout=execution.agent_stdout,
            stderr=execution.agent_stderr or "",
            events=execution.events,
            replay=policy,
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
        denials=execution.denials,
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
    replay: ReplaySpec | None = None,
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
    return record_trial(store, catalog, execution, replay=replay)
