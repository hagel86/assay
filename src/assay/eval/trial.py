"""Single-trial lifecycle: prepare, agent sandbox, patch extraction, grading, record (EV9)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.grader import Grader
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeCache
from assay.eval.types import ArmSpec, EvalConfig, PromptSpec
from assay.types import Outcome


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
    raise NotImplementedError


def effective_timeout(config: EvalConfig, arm: ArmSpec, task: EvalTask) -> timedelta:
    raise NotImplementedError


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
    raise NotImplementedError


def record_trial(
    store: EvalStore,
    catalog: FileCatalog,
    execution: TrialExecution,
) -> TrialOutcome:
    raise NotImplementedError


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
    raise NotImplementedError
