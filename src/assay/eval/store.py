"""SQLite persistence for eval runs, arms, trials, and artifacts over FileCatalog."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from assay.catalog.store import FileCatalog
from assay.types import Outcome


class EvalStoreError(Exception):
    """Raised on invalid eval-store state or arguments."""


@dataclass(frozen=True)
class EvalRun:
    run_id: str
    created_at: str
    finished_at: str | None
    status: str
    config_hash: str
    config_blob: str
    task_set_hash: str
    prompt_hash: str
    seed: int
    sandbox_backend: str
    budget_json: str
    assay_version: str


@dataclass(frozen=True)
class EvalArm:
    run_id: str
    arm_id: str
    fingerprint: str
    harness: str
    harness_version: str
    bundle_digest: str | None
    credential: str | None
    model: str
    params_json: str


@dataclass(frozen=True)
class EvalTrial:
    trial_id: str
    run_id: str
    arm_id: str
    task_id: str
    epoch: int
    status: str
    outcome: str | None = None
    score: int | None = None
    error_code: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    agent_wall_seconds: float | None = None
    agent_exit_code: int | None = None
    f2p_passed: int | None = None
    f2p_total: int | None = None
    p2p_passed: int | None = None
    p2p_total: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    egress_denied: int = 0
    patch_ref: str | None = None
    agent_log_ref: str | None = None
    grade_log_ref: str | None = None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalArtifact:
    trial_id: str
    kind: str
    blob_ref: str
    redacted: bool
    truncated: bool


@dataclass(frozen=True)
class RunStatus:
    run: EvalRun
    by_status: Mapping[str, int]
    by_outcome: Mapping[str, int]
    total_wall_seconds: float
    total_input_tokens: int
    total_output_tokens: int
    total_egress_denied: int


class EvalStore:
    """Stores eval runs, arms, trials, and artifact references in the catalog database."""

    def __init__(self, catalog: FileCatalog) -> None:
        self._catalog = catalog

    def create_run(
        self,
        *,
        run_id: str,
        config_hash: str,
        config_blob: str,
        task_set_hash: str,
        prompt_hash: str,
        seed: int,
        sandbox_backend: str,
        budget_json: str,
        assay_version: str,
        status: str = "running",
    ) -> EvalRun:
        raise NotImplementedError

    def get_run(self, run_id: str) -> EvalRun | None:
        raise NotImplementedError

    def set_run_status(
        self, run_id: str, status: str, *, finished_at: datetime | None = None
    ) -> None:
        raise NotImplementedError

    def add_arm(self, arm: EvalArm) -> None:
        raise NotImplementedError

    def arms(self, run_id: str) -> tuple[EvalArm, ...]:
        raise NotImplementedError

    def plan_trials(
        self, run_id: str, items: Sequence[tuple[str, str, int]]
    ) -> tuple[EvalTrial, ...]:
        raise NotImplementedError

    def claim_trial(self, run_id: str, *, trial_id: str | None = None) -> EvalTrial | None:
        raise NotImplementedError

    def requeue_trial(self, trial_id: str) -> None:
        raise NotImplementedError

    def finish_trial(
        self,
        trial_id: str,
        outcome: Outcome | str,
        *,
        error_code: str | None = None,
        agent_wall_seconds: float | None = None,
        agent_exit_code: int | None = None,
        f2p_passed: int | None = None,
        f2p_total: int | None = None,
        p2p_passed: int | None = None,
        p2p_total: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        egress_denied: int = 0,
        patch_ref: str | None = None,
        agent_log_ref: str | None = None,
        grade_log_ref: str | None = None,
        flags: Sequence[str] = (),
    ) -> EvalTrial:
        raise NotImplementedError

    def trials(self, run_id: str, arm_id: str | None = None) -> tuple[EvalTrial, ...]:
        raise NotImplementedError

    def run_status(self, run_id: str) -> RunStatus:
        raise NotImplementedError

    def put_artifact(
        self,
        trial_id: str,
        kind: str,
        data: bytes,
        *,
        redacted: bool = True,
        truncated: bool = False,
    ) -> EvalArtifact:
        raise NotImplementedError

    def artifacts(self, trial_id: str) -> tuple[EvalArtifact, ...]:
        raise NotImplementedError
