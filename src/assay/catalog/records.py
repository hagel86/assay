"""Catalog task record and its status, difficulty and provenance fields (COLLECTOR section 8).

These are the record shapes only. Storing, querying and loading records into a
:class:`~assay.types.TaskSpec` live elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal


class AdmissionStatus(StrEnum):
    """Lifecycle of a task in the catalog. A removed source does not change it."""

    CANDIDATE = "candidate"  # being validated
    PENDING_REVIEW = "pending_review"  # waits in the queue
    ADMITTED = "admitted"  # in default evaluation sets
    REJECTED = "rejected"  # failed a gate or review, with a rejection_code
    RETIRED = "retired"  # kept but excluded
    ORPHANED = "orphaned"  # a required artifact can no longer be resolved


@dataclass(frozen=True)
class SourceInfo:
    source_id: str
    provider: str
    host: str
    owner: str
    repo: str
    pull_id: int
    base_commit: str
    merge_commit: str
    created_at: datetime  # pull creation time
    merged_at: datetime  # merge time
    first_commit_at: datetime | None


@dataclass(frozen=True)
class TrackerInfo:
    kind: str
    host: str
    ticket_id: str | None
    ticket_created_at: datetime | None
    statement_source: Literal["ticket", "pull_request"]
    link_sources: tuple[str, ...]


@dataclass(frozen=True)
class EnvironmentRef:
    environment_id: str
    image_digest: str
    dockerfile_ref: str | None
    test_cmd: tuple[str, ...]
    log_parser: str


@dataclass(frozen=True)
class GateResults:
    g1_oracle: bool
    g2_pre_fix_failure: bool
    g3_flake_runs: int
    g4_exploit: Literal["pass", "fail", "not_run"]
    leak_flags: tuple[str, ...]
    redactions: int


@dataclass(frozen=True)
class Difficulty:
    """Size is automatic; the human fields stay None until a reviewer labels the task."""

    size: Literal["xs", "s", "m", "l", "xl"]
    human_bucket: str | None = None
    human_minutes: int | None = None
    human_origin: Literal["estimated", "measured"] | None = None


@dataclass(frozen=True)
class Watermark:
    """Per-source resume point for the candidate miner (COLLECTOR 5.8)."""

    last_merged_at: datetime | None  # consider merges strictly after this instant
    last_pull_number: int  # tie-breaker within one second


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    content_hash: str
    source: SourceInfo
    tracker: TrackerInfo
    environment: EnvironmentRef
    problem_statement_ref: str
    hints_ref: str | None
    test_patch_ref: str
    gold_patch_ref: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    difficulty: Difficulty
    gates: GateResults
    admission_status: AdmissionStatus
    rejection_code: str | None
    tenant: str
    visibility: Literal["public", "private", "held_out"]
    source_status: Literal["active", "removed"]
    collector_version: str
    config_hash: str
    canary_id: str
    watermark: Watermark
    flake_runs: int
    collected_at: datetime
    updated_at: datetime
    data_classification: str = ""  # read by the runner's hosted-agent check (section 11)


__all__ = [
    "AdmissionStatus",
    "Difficulty",
    "EnvironmentRef",
    "GateResults",
    "SourceInfo",
    "TaskRecord",
    "TrackerInfo",
    "Watermark",
]
