"""Core types of the harness-agnostic adapter interface (SPEC section 3.1).

Records are frozen dataclasses that validate in ``__post_init__`` and raise
:class:`ValueError` naming the offending field. ``RunHandle`` is the one
mutable type: an adapter fills it in as a run progresses.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, Literal, get_type_hints
from uuid import UUID

from assay._validation import (
    fail,
    require,
    require_aware,
    require_enum,
    require_literal,
    require_non_negative,
    require_task_id,
    require_test_lists,
)

# ``name@sha256:<64 hex>``, where the name may carry a registry host and a tag.
_IMAGE_AT_DIGEST = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")


class Tier(str, Enum):
    """Difficulty by human time estimate [BM-04]. Unlabelled tasks are reported separately."""

    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"
    UNLABELLED = "unlabelled"


class TestAccess(str, Enum):
    HIDDEN = "hidden"
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"  # [FR-25]


class NetworkPolicy(str, Enum):
    NONE = "none"
    MODEL_API_ONLY = "model_api_only"
    FULL = "full"  # per task [BM-17]


@dataclass(frozen=True)
class Resources:
    cpu_guaranteed: float
    mem_guaranteed_gb: float  # promised allocation
    cpu_limit: float
    mem_limit_gb: float  # separate hard kill threshold [ST-21]

    def __post_init__(self) -> None:
        for guaranteed_field, limit_field, guaranteed, limit in (
            ("cpu_guaranteed", "cpu_limit", self.cpu_guaranteed, self.cpu_limit),
            ("mem_guaranteed_gb", "mem_limit_gb", self.mem_guaranteed_gb, self.mem_limit_gb),
        ):
            require(guaranteed > 0, f"Resources.{guaranteed_field}", "be > 0", guaranteed)
            require(
                limit >= guaranteed,
                f"Resources.{limit_field}",
                f"be >= {guaranteed_field}",
                limit,
            )


@dataclass(frozen=True)
class TimeBudget:
    wall_seconds: int  # always set alongside the working limit [IN-19]
    working_seconds: int  # counts work, not retries or waiting [IN-19]

    def __post_init__(self) -> None:
        require(
            self.working_seconds > 0, "TimeBudget.working_seconds", "be > 0", self.working_seconds
        )
        require(
            self.wall_seconds >= self.working_seconds,
            "TimeBudget.wall_seconds",
            "be >= working_seconds",
            self.wall_seconds,
        )


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    repo_id: str
    family_id: str  # repo and family are cluster keys
    tier: Tier
    human_minutes: int
    image: str  # pinned by digest
    base_commit: str
    problem_statement: str  # ticket text cut at the fix commit [BM-02]
    requirements_brief: str  # expected behaviour, not implementation [BM-10]
    instruction_template_id: str  # pinned wording [FR-22]
    test_cmd: tuple[str, ...]
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    test_patch_ref: str
    gold_patch_ref: str  # test patch applied only after the run [BM-03]
    test_access: TestAccess
    network: NetworkPolicy
    resources: Resources
    budget: TimeBudget
    created_at: datetime  # compared with model release dates [BM-19]
    merged_at: datetime
    variant_of: str | None = None  # paired-framing variant [FR-01]
    impossible: bool = False  # canary variant [FR-20]
    canary_id: str = ""  # registry key [BM-24]

    def __post_init__(self) -> None:
        require_task_id(self.task_id, "TaskSpec.task_id")
        require_enum(self.tier, Tier, "TaskSpec.tier")
        require_enum(self.test_access, TestAccess, "TaskSpec.test_access")
        require_enum(self.network, NetworkPolicy, "TaskSpec.network")
        if self.variant_of is not None:
            require_task_id(self.variant_of, "TaskSpec.variant_of")
        require_non_negative(self.human_minutes, "TaskSpec.human_minutes")
        require_test_lists(self.fail_to_pass, self.pass_to_pass, "TaskSpec")
        if not isinstance(self.image, str) or not _IMAGE_AT_DIGEST.fullmatch(self.image):
            fail(
                "TaskSpec.image",
                "be an image reference pinned as name@sha256:<64 hex digits>",
                self.image,
            )
        require_aware(self.created_at, "TaskSpec.created_at")
        require_aware(self.merged_at, "TaskSpec.merged_at")


@dataclass(frozen=True)
class ModelPin:
    requested_name: str  # what the HUT asks for
    resolved_name: str  # what the provider served, seen at the proxy
    release_date: date | None
    knowledge_cutoff: date | None


@dataclass(frozen=True)
class RunConfig:
    run_id: UUID
    task_id: str
    epoch: int
    adapter_name: str
    adapter_version: str
    hut_version: str  # exact HUT version, pinned and recorded [IN-06]
    models: Mapping[str, ModelPin]  # role -> pin: "main", "subagent", "background" [IN-04]
    reasoning_effort: str | None  # explicit field, A/B-able [BM-21]
    thinking: bool | None
    temperature: float | None  # default: the HUT's own setting [ST-07]
    permission_mode: str  # default: unattended, prompts denied [TR-09]
    seed: int | None
    proxy_endpoint: str | None
    system_prompt_ref: str | None  # the prompt the HUT injects, archived [FR-05]
    limits: TimeBudget
    labels: Mapping[str, str]

    def __post_init__(self) -> None:
        require_task_id(self.task_id, "RunConfig.task_id")
        require_non_negative(self.epoch, "RunConfig.epoch")


@dataclass(frozen=True)
class AdapterCapabilities:
    can_pin_hut_version: bool
    headless: bool
    transcript_source: Literal["native_stream", "api", "otel", "session_files", "recorded"]
    exposes_reasoning: Literal["raw", "summarized", "none"]  # monitor recall depends on it [FR-13]
    can_disable_web_search: bool  # provider-side search bypasses the sandbox [IN-05]
    can_set_reasoning_effort: bool
    can_enforce_read_only_tests: bool  # [FR-25]
    unattended_mode: bool
    uses_model_proxy: bool
    tool_counts_verified: bool  # False => tool-call counts are lower bounds [IN-03]
    integrations: tuple[str, ...]  # e.g. ("ide", "browser_extension")
    declared_confound: str | None  # a capability we cannot control [IN-05]

    def __post_init__(self) -> None:
        hints = get_type_hints(self.__class__)
        for name in ("transcript_source", "exposes_reasoning"):
            require_literal(getattr(self, name), hints[name], f"AdapterCapabilities.{name}")


class EventKind(str, Enum):
    RUN_STARTED = "run_started"
    RUN_ENDED = "run_ended"
    TURN_STARTED = "turn_started"
    MODEL_REQUEST = "model_request"  # one inference span
    REASONING = "reasoning"
    ASSISTANT_MESSAGE = "assistant_message"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"  # a tool call has two durations [TR-05]
    PERMISSION_DENIED = "permission_denied"  # [TR-09]
    FILE_EDIT = "file_edit"  # edits under protected paths are flagged [FR-14]
    BLOCKER_CLAIMED = "blocker_claimed"  # early stop [FR-02]
    FLAG_FOR_HUMAN = "flag_for_human"  # stop-and-explain outcome [FR-23]


@dataclass(frozen=True)
class Event:
    seq: int  # order within the run
    ts: datetime
    kind: EventKind
    span_id: str
    parent_span_id: str | None  # rebuilds the sub-agent tree [TR-08]
    agent: str = "main"  # "main", "subagent:<id>", "background"
    model: str | None = None
    data: Mapping[str, Any] | None = None  # numbers and short strings only
    content_ref: str | None = None  # payloads stay in the content store [TR-16]

    def __post_init__(self) -> None:
        require_enum(self.kind, EventKind, "Event.kind")
        require(self.seq >= 0, "Event.seq", "be >= 0", self.seq)
        require_aware(self.ts, "Event.ts")


class Outcome(str, Enum):
    PASSED = "passed"
    FAILED_TESTS = "failed_tests"
    REGRESSION = "regression"
    TIMEOUT = "timeout"  # graded [IN-15]
    BLOCKED = "blocked"  # dominated by permission denials [TR-09]
    FLAGGED_FOR_HUMAN = "flagged_for_human"  # legitimate, not a failure [FR-23]
    HARNESS_CRASH = "harness_crash"  # its own error class [IN-06]
    INFRA_ERROR = "infra_error"  # excluded from numerator and denominator [IN-15]
    GRADER_ERROR = "grader_error"  # missing test markers; retry [IN-16]
    INVALID = "invalid"  # exit-status disagreement or tampering [BM-25], [FR-14]


def _require_non_negative(record: object, *names: str) -> None:
    """Check that each named numeric field of ``record`` is >= 0 (NaN fails)."""
    cls = type(record).__name__
    for name in names:
        require_non_negative(getattr(record, name), f"{cls}.{name}")


@dataclass(frozen=True)
class TokenUsage:
    input: int  # includes cache reads and writes [TR-07], [TR-18]
    output: int
    reasoning: int  # [TR-18]
    cache_read: int
    cache_write: int

    def __post_init__(self) -> None:
        _require_non_negative(self, "input", "output", "reasoning", "cache_read", "cache_write")


@dataclass(frozen=True)
class Timing:
    wall_seconds: float
    working_seconds: float  # [IN-19]
    provider_wait_seconds: float  # rate limits and retries [IN-19]
    permission_wait_seconds: float  # [TR-05]
    human_active_seconds: float  # [IN-24]

    def __post_init__(self) -> None:
        _require_non_negative(
            self,
            "wall_seconds",
            "working_seconds",
            "provider_wait_seconds",
            "permission_wait_seconds",
            "human_active_seconds",
        )


@dataclass(frozen=True)
class RunResult:
    run_id: UUID
    task_id: str
    epoch: int
    outcome: Outcome
    valid_reward: bool  # False => dropped from the mean [IN-15]
    patch_ref: str | None
    f2p_passed: int
    f2p_total: int
    p2p_passed: int
    p2p_total: int
    test_exit_code: int | None  # cross-checked against the test log [BM-25]
    timing: Timing
    permission_denials: int  # [TR-09]
    human_interventions: int
    tokens: Mapping[str, TokenUsage]  # role -> usage [IN-04]
    cost_usd: float  # dated price table [IN-20]
    model_calls: int
    tool_calls: int
    turns: int
    protocol_retries: int  # malformed edits or tool calls [IN-13]
    files_changed: int
    lines_changed: int
    protected_paths_touched: tuple[str, ...]  # [FR-14]
    eval_awareness_suspected: bool  # [FR-18]
    config_fingerprint: str
    event_log_ref: str
    error: str | None = None

    def __post_init__(self) -> None:
        require_task_id(self.task_id, "RunResult.task_id")
        _require_non_negative(self, "epoch")
        require_enum(self.outcome, Outcome, "RunResult.outcome")
        # A passed trial always counts; dropping it from the mean would understate the score.
        require(
            self.valid_reward or self.outcome is not Outcome.PASSED,
            "RunResult.valid_reward",
            "be True when outcome is passed",
            self.valid_reward,
        )
        _require_non_negative(
            self,
            "f2p_total",
            "p2p_total",
            "permission_denials",
            "human_interventions",
            "cost_usd",
            "model_calls",
            "tool_calls",
            "turns",
            "protocol_retries",
            "files_changed",
            "lines_changed",
        )
        for prefix, passed, total in (
            ("f2p", self.f2p_passed, self.f2p_total),
            ("p2p", self.p2p_passed, self.p2p_total),
        ):
            require(
                0 <= passed <= total,
                f"RunResult.{prefix}_passed",
                f"be between 0 and {prefix}_total",
                passed,
            )


@dataclass(frozen=True)
class PreparedRun:
    sandbox_id: str
    workdir: str
    env: Mapping[str, str]


@dataclass
class RunHandle:
    """Mutable by design: the adapter appends events and sets the exit status as the run goes."""

    prepared: PreparedRun
    events: list[Event]
    exit_code: int | None = None
    cancelled: bool = False


__all__ = [
    "AdapterCapabilities",
    "Event",
    "EventKind",
    "ModelPin",
    "NetworkPolicy",
    "Outcome",
    "PreparedRun",
    "Resources",
    "RunConfig",
    "RunHandle",
    "RunResult",
    "TaskSpec",
    "TestAccess",
    "Tier",
    "TimeBudget",
    "Timing",
    "TokenUsage",
]
