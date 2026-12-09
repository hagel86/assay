"""Task selection and EvalTask loading from the catalog (EV3)."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from assay.catalog.records import AdmissionStatus, RecordFilter, TaskRecord
from assay.eval.types import EvalConfig
from assay.parsers import parser_for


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
    report_path: str | None = None


@dataclass(frozen=True)
class Selection:
    tasks: tuple[EvalTask, ...]
    excluded: tuple[tuple[str, str], ...]


def load_task(catalog: TaskCatalog, record: TaskRecord, *, include_hints: bool = False) -> EvalTask:
    """Materialize an EvalTask from a catalog record without ever touching gold_patch_ref."""
    statement = catalog.get_blob(record.problem_statement_ref).decode("utf-8")
    test_patch = catalog.get_blob(record.test_patch_ref).decode("utf-8")
    hints: str | None = None
    if include_hints and record.hints_ref is not None:
        hints = catalog.get_blob(record.hints_ref).decode("utf-8")
    hm = (
        float(record.difficulty.human_minutes)
        if record.difficulty.human_minutes is not None
        else None
    )
    return EvalTask(
        task_id=record.task_id,
        content_hash=record.content_hash,
        source_id=record.source.source_id,
        base_commit=record.source.base_commit,
        image=record.environment.image_digest,
        test_cmd=record.environment.test_cmd,
        log_parser=record.environment.log_parser,
        report_path=record.environment.report_path,
        problem_statement=statement,
        test_patch=test_patch,
        fail_to_pass=record.fail_to_pass,
        pass_to_pass=record.pass_to_pass,
        human_minutes=hm,
        human_bucket=record.difficulty.human_bucket,
        hints=hints,
        visibility=record.visibility,
    )


def _exclusion_reason(
    record: TaskRecord, config: EvalConfig, *, include_held_out: bool
) -> str | None:
    if record.tenant != config.tasks.tenant:
        return "wrong_tenant"
    if record.admission_status is not AdmissionStatus.ADMITTED:
        return f"status:{record.admission_status.value}"
    if record.source_status != "active":
        return "source_removed"
    if record.visibility == "private":
        if not config.tasks.allow_private:
            return "private_excluded"
    elif record.visibility == "held_out":
        if not include_held_out:
            return "held_out_excluded"
    elif record.visibility not in config.tasks.visibility:
        return "visibility_excluded"
    if parser_for(record.environment.log_parser) is None:
        return "unsupported_log_parser"
    if config.tasks.tiers and record.difficulty.human_bucket not in config.tasks.tiers:
        return "tier_excluded"
    return None


def select_tasks(
    catalog: TaskCatalog, config: EvalConfig, *, include_held_out: bool = False
) -> Selection:
    """Deterministically select eligible tasks from the catalog and record exclusion reasons."""
    eligible: list[TaskRecord] = []
    excluded: list[tuple[str, str]] = []
    for record in catalog.list_records(RecordFilter()):
        reason = _exclusion_reason(record, config, include_held_out=include_held_out)
        if reason is not None:
            excluded.append((record.task_id, reason))
        else:
            eligible.append(record)

    if config.tasks.ids:
        wanted = set(config.tasks.ids)
        kept: list[TaskRecord] = []
        for record in eligible:
            if record.task_id in wanted:
                kept.append(record)
            else:
                excluded.append((record.task_id, "not_in_ids"))
        chosen = kept
    elif config.tasks.sample is not None and len(eligible) > config.tasks.sample.n:
        rng = random.Random(config.tasks.sample.seed)
        picked_ids = {r.task_id for r in rng.sample(eligible, config.tasks.sample.n)}
        chosen = []
        for record in eligible:
            if record.task_id in picked_ids:
                chosen.append(record)
            else:
                excluded.append((record.task_id, "not_sampled"))
    else:
        chosen = eligible

    tasks = tuple(load_task(catalog, r, include_hints=config.prompt.include_hints) for r in chosen)
    return Selection(tasks=tasks, excluded=tuple(excluded))


def task_set_hash(tasks: Sequence[EvalTask] | Sequence[TaskRecord]) -> str:
    """Deterministic SHA-256 over the sorted (task_id, content_hash) pairs."""
    pairs = sorted((t.task_id, t.content_hash) for t in tasks)
    canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
