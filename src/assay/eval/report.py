"""Per-arm pass-rate report with intervals, tiers, coverage, and banners (EV12)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig


class EmptyReportError(ValueError):
    """Raised when a run has zero finished trials to report."""


@dataclass(frozen=True)
class TierSummary:
    tier: str
    n_tasks: int
    pass_at_1: float


@dataclass(frozen=True)
class ArmReport:
    arm_id: str
    fingerprint: str
    harness: str
    harness_version: str
    bundle_digest: str | None
    model: str
    credential: str | None
    egress_hosts: tuple[str, ...]
    declared_confound: str | None
    n_tasks: int
    k_epochs: int
    planned_trials: int
    valid_trials: int
    finished_trials: int
    excluded_trials: int
    excluded_rate: float
    unreliable: bool
    pass_at_1: float | None
    bootstrap_ci: tuple[float, float] | None
    wilson_ci: tuple[float, float] | None
    crash_adjusted_pass_at_1: float | None
    outcome_counts: Mapping[str, int]
    mean_wall_seconds: float | None
    egress_denied: int
    dropped_tasks: tuple[str, ...]
    tiers: tuple[TierSummary, ...]


@dataclass(frozen=True)
class Report:
    run_id: str
    status: str
    task_set_hash: str
    prompt_hash: str
    seed: int
    sandbox_backend: str
    max_excluded_share: float
    incomplete: bool
    unreliable: bool
    arms: tuple[ArmReport, ...]


def build_report(
    store: EvalStore,
    run_id: str,
    *,
    catalog: FileCatalog | None = None,
    config: EvalConfig | None = None,
    max_excluded_share: float | None = None,
    bootstrap_resamples: int | None = None,
) -> Report:
    raise NotImplementedError


def render_text(report: Report) -> str:
    raise NotImplementedError


def render_json(report: Report) -> str:
    raise NotImplementedError
