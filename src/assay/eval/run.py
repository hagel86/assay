"""Eval run planning, serial orchestration, resume, and caps (EV10a)."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.docker import ProcessRunner, subprocess_runner
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.adapters.registry import adapter_for
from assay.eval.grader import Grader
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.store import EvalStore
from assay.eval.tasks import EvalTask, Selection
from assay.eval.trees import TreeCache
from assay.eval.types import ArmSpec, EvalConfig, HarnessSpec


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
    raise NotImplementedError


def cleanup_leftover_docker(process: ProcessRunner = subprocess_runner) -> None:
    raise NotImplementedError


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
    raise NotImplementedError
