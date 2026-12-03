"""Task selection and EvalTask loading from the catalog (EV3)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from assay.catalog.records import RecordFilter, TaskRecord
from assay.eval.types import EvalConfig


class TaskCatalog(Protocol):
    """Read-only slice of FileCatalog needed for task selection and loading."""

    def list_records(self, record_filter: RecordFilter | None = None) -> tuple[TaskRecord, ...]: ...
    def get_blob(self, ref: str) -> bytes: ...


@dataclass(frozen=True)
class EvalTask:
    task_id: str
    content_hash: str
    source_id: str
    base_commit: str
    image: str
    test_cmd: tuple[str, ...]
    log_parser: str
    problem_statement: str
    test_patch: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    human_minutes: float | None
    human_bucket: str | None
    hints: str | None
    visibility: str


@dataclass(frozen=True)
class Selection:
    tasks: tuple[EvalTask, ...]
    excluded: tuple[tuple[str, str], ...]


def load_task(
    catalog: TaskCatalog, record: TaskRecord, *, include_hints: bool = False
) -> EvalTask:
    raise NotImplementedError


def select_tasks(
    catalog: TaskCatalog, config: EvalConfig, *, include_held_out: bool = False
) -> Selection:
    raise NotImplementedError


def task_set_hash(tasks: Sequence[EvalTask] | Sequence[TaskRecord]) -> str:
    raise NotImplementedError
