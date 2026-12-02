"""Validation and shape of the core types in SPEC section 3.1."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Any, cast

import pytest
from conftest import (
    make_capabilities,
    make_run_config,
    make_run_handle,
    make_run_result,
    make_task_record,
    make_task_spec,
)

from assay.catalog.records import TaskRecord
from assay.serde import from_json_dict, to_json_dict
from assay.types import (
    Event,
    EventKind,
    NetworkPolicy,
    Outcome,
    PreparedRun,
    Resources,
    RunConfig,
    RunResult,
    TaskSpec,
    TestAccess,
    Tier,
    TimeBudget,
    Timing,
    TokenUsage,
)

AWARE = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
NAIVE = datetime(2026, 11, 16, 15, 40)
DIGEST = "a" * 64

TOKEN_FIELDS = ("input", "output", "reasoning", "cache_read", "cache_write")
TIMING_FIELDS = (
    "wall_seconds",
    "working_seconds",
    "provider_wait_seconds",
    "permission_wait_seconds",
    "human_active_seconds",
)


# --- Enum wire values (the serialized contract) -------------------------------------


@pytest.mark.parametrize(
    ("enum_type", "expected"),
    [
        (Tier, {"easy", "medium", "hard", "unlabelled"}),
        (TestAccess, {"hidden", "read_only", "read_write"}),
        (NetworkPolicy, {"none", "model_api_only", "full"}),
        (
            EventKind,
            {
                "run_started",
                "run_ended",
                "turn_started",
                "model_request",
                "reasoning",
                "assistant_message",
                "tool_call",
                "tool_result",
                "permission_denied",
                "file_edit",
                "blocker_claimed",
                "flag_for_human",
            },
        ),
        (
            Outcome,
            {
                "passed",
                "failed_tests",
                "regression",
                "timeout",
                "blocked",
                "flagged_for_human",
                "harness_crash",
                "infra_error",
                "grader_error",
                "invalid",
            },
        ),
    ],
)
def test_enum_values_match_the_spec(enum_type: type[Enum], expected: set[str]) -> None:
    assert {member.value for member in enum_type} == expected


# --- Mutability ----------------------------------------------------------------------


def test_records_are_frozen(
    task_spec: TaskSpec, run_config: RunConfig, run_result: RunResult
) -> None:
    with pytest.raises(FrozenInstanceError):
        task_spec.task_id = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        run_config.epoch = 9  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        run_result.outcome = Outcome.FAILED_TESTS  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        task_spec.resources.cpu_limit = 99.0  # type: ignore[misc]


def test_run_handle_is_mutable() -> None:
    handle = make_run_handle()
    assert handle.exit_code is None
    assert handle.cancelled is False
    handle.exit_code = 0
    handle.cancelled = True
    assert handle.exit_code == 0
    assert handle.cancelled is True
    assert handle.prepared == PreparedRun(
        sandbox_id="sbx-01", workdir="/work", env={"ASSAY_TASK": "4821", "PYTHON": "python3"}
    )


# --- Resources -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "accepted", "offending"),
    [
        ({}, True, ""),
        ({"cpu_limit": 1.0}, True, ""),  # limit == guarantee is allowed
        ({"mem_limit_gb": 2.0}, True, ""),
        ({"mem_limit_gb": math.inf}, True, ""),  # no hard limit is legal
        ({"cpu_limit": 0.5}, False, "cpu_limit"),  # limit below the promise
        ({"mem_limit_gb": 1.99}, False, "mem_limit_gb"),
        ({"cpu_guaranteed": 0.0}, False, "cpu_guaranteed"),
        ({"mem_guaranteed_gb": 0.0}, False, "mem_guaranteed_gb"),
        ({"cpu_guaranteed": -1.0}, False, "cpu_guaranteed"),
        ({"cpu_limit": 0.0}, False, "cpu_limit"),
        ({"cpu_limit": math.nan}, False, "cpu_limit"),
    ],
)
def test_resources_limits_bound_the_guarantee(
    overrides: dict[str, float], accepted: bool, offending: str
) -> None:
    values = {
        "cpu_guaranteed": 1.0,
        "mem_guaranteed_gb": 2.0,
        "cpu_limit": 2.0,
        "mem_limit_gb": 4.0,
    }
    values.update(overrides)
    if accepted:
        assert Resources(**values) == Resources(**values)
    else:
        with pytest.raises(ValueError, match=offending):
            Resources(**values)


# --- TimeBudget ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("wall", "working", "accepted"),
    [
        (1800, 1500, True),
        (1800, 1800, True),  # working limit may equal the wall limit
        (1, 1, True),
        (1800, 1801, False),
        (0, 0, False),
        (1800, 0, False),
        (1800, -1, False),
        (-1, -1, False),
    ],
)
def test_time_budget_working_limit_fits_inside_wall_limit(
    wall: int, working: int, accepted: bool
) -> None:
    if accepted:
        assert TimeBudget(wall_seconds=wall, working_seconds=working).working_seconds == working
    else:
        with pytest.raises(ValueError, match="seconds"):
            TimeBudget(wall_seconds=wall, working_seconds=working)


# --- TaskSpec ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "accepted", "offending"),
    [
        ({}, True, ""),
        ({"image": "ghcr.io/acme/payments-core@sha256:" + DIGEST}, True, ""),  # no tag needed
        ({"pass_to_pass": ()}, True, ""),  # P2P may be empty
        ({"fail_to_pass": ()}, False, "fail_to_pass"),
        ({"fail_to_pass": ("tests/test_refund.py::test_success",)}, False, "fail_to_pass"),
        ({"image": "ghcr.io/acme/payments-core:latest"}, False, "image"),
        ({"image": "ghcr.io/acme/payments-core@sha256:" + "a" * 63}, False, "image"),
        ({"image": "ghcr.io/acme/payments-core@sha512:" + "a" * 128}, False, "image"),
        ({"created_at": NAIVE}, False, "created_at"),
        ({"merged_at": NAIVE}, False, "merged_at"),
        # Nested records are built from the fixture so an invalid one is not constructed at
        # collection time; replace() does not re-validate them, so building them must fail.
        (lambda spec: {"budget": replace(spec.budget, wall_seconds=60)}, False, "wall_seconds"),
        (lambda spec: {"resources": replace(spec.resources, cpu_limit=0.5)}, False, "cpu_limit"),
    ],
)
def test_task_spec_invariants(
    task_spec: TaskSpec,
    overrides: dict[str, Any] | Callable[[TaskSpec], dict[str, Any]],
    accepted: bool,
    offending: str,
) -> None:
    changes = overrides if callable(overrides) else lambda spec: overrides
    # Building an invalid nested record must fail too, so it happens inside the block.
    with nullcontext() if accepted else pytest.raises(ValueError, match=offending):
        replace(task_spec, **changes(task_spec))


# --- task_id (COLLECTOR 5.9) ---------------------------------------------------------

TASK_ID_HOLDERS: list[pytest.ParameterSet] = [
    pytest.param(make_task_spec, "TaskSpec.task_id", id="TaskSpec"),
    pytest.param(make_run_config, "RunConfig.task_id", id="RunConfig"),
    pytest.param(make_run_result, "RunResult.task_id", id="RunResult"),
]


@pytest.mark.parametrize(
    "task_id",
    [
        "",
        "garbage",
        "not-a-task-id",
        "github:acme/payments-core",  # no pull number
        "github:acme/payments-core:x",  # the pull number is not an integer
        "github:payments-core:4821",  # no owner/repo separator
        "acme/payments-core:4821",  # no provider
        "github:4821",  # no owner/repo
        None,
        4821,
    ],
)
@pytest.mark.parametrize(("build", "where"), TASK_ID_HOLDERS)
def test_task_id_must_have_the_provider_owner_repo_pull_shape(
    build: Callable[..., Any], where: str, task_id: object
) -> None:
    # The builder constructs the record, so validation runs inside the block.
    with pytest.raises(ValueError, match=f"^{re.escape(where)} "):
        build(task_id=task_id)


@pytest.mark.parametrize(
    "task_id",
    [
        "github:acme/payments-core:4821",
        "github:acme/payments-core:10",  # a later digit may be 0; the first may not
        "gitlab:platform/group/docs-site:12",  # nested groups
        "bitbucket_server:acme/payments_core:7",  # underscores, digits
    ],
)
@pytest.mark.parametrize(("build", "where"), TASK_ID_HOLDERS)
def test_task_id_accepts_well_formed_ids(
    build: Callable[..., Any], where: str, task_id: str
) -> None:
    record = build(task_id=task_id)
    assert record.task_id == task_id


@pytest.mark.parametrize(
    "task_id",
    [
        "GitHub:acme/payments-core:4821",  # the provider is lowercase
        "Github:acme/payments-core:4821",  # the first letter, not a later one
        "1github:acme/payments-core:4821",  # the provider starts with a letter
        " github:acme/payments-core:4821",  # leading whitespace
        "github:acme/payments-core:4821\n",  # the whole string must match, not a prefix
        "github:acme/payments-core:4821 ",
        "github: acme/payments-core:4821",  # whitespace after the provider
        "github:acme/payments-core:48x",
        "github:acme/payments-core:\u0664\u0668",  # Arabic-Indic digits are not [0-9]
        "github:acme/payments-core:4\u0668",  # a later Arabic-Indic digit is not [0-9]
        "github:acme/:4821",  # empty repo
        "github:/payments-core:4821",  # empty owner
        "github:/:4821",
        "github:acme//payments-core:4821",  # empty path segment
    ],
)
@pytest.mark.parametrize(("build", "where"), TASK_ID_HOLDERS)
def test_task_id_is_matched_whole_in_ascii_with_a_lowercase_provider(
    build: Callable[..., Any], where: str, task_id: str
) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(where)} "):
        build(task_id=task_id)


@pytest.mark.parametrize(
    "task_id",
    [
        "github:acme/payments-core:0",
        "github:acme/payments-core:00",
        "github:acme/payments-core:01",  # leading zeros are not a pull number
    ],
)
@pytest.mark.parametrize(("build", "where"), TASK_ID_HOLDERS)
def test_task_id_rejects_pull_number_zero(
    build: Callable[..., Any], where: str, task_id: str
) -> None:
    # Intended spec change: a pull number is a positive integer, so 0 is not a pull.
    with pytest.raises(ValueError, match=f"^{re.escape(where)} "):
        build(task_id=task_id)


@pytest.mark.parametrize(
    "task_id",
    [
        "github:Acme/Payments-Core:12",
        "github:Acme/payments-core:12",  # only the owner
        "github:acme/Payments-Core:12",  # only the repo
        "github:acme/group/Payments-Core:12",  # a nested segment
        "github:PowerShell/PowerShell:12",  # as config accepts it (schema.py)
    ],
)
@pytest.mark.parametrize(("build", "where"), TASK_ID_HOLDERS)
def test_task_id_accepts_mixed_case_owner_and_repo(
    build: Callable[..., Any], where: str, task_id: str
) -> None:
    # Deliberate spec reversal: owner and repo case is preserved exactly as
    # configured (config accepts PowerShell/PowerShell). These cases previously
    # expected rejection.
    record = build(task_id=task_id)
    assert record.task_id == task_id


def test_a_mixed_case_task_id_round_trips_through_construction_serde_and_equality() -> None:
    # The id is kept exactly, not lowercased, so construction, JSON and equality agree.
    task_id = "github:Acme/Payments-Core:12"
    holders: list[tuple[Callable[..., Any], type[object]]] = [
        (make_task_spec, TaskSpec),
        (make_run_config, RunConfig),
        (make_run_result, RunResult),
        (make_task_record, TaskRecord),
    ]
    for build, cls in holders:
        record = build(task_id=task_id)
        assert record.task_id == task_id
        loaded = from_json_dict(cls, to_json_dict(record))
        assert loaded == record
        assert loaded.task_id == task_id
        assert build(task_id=task_id) == record


# --- variant_of (SPEC 6.1) -----------------------------------------------------------

# When set, variant_of names another task and uses the same id shape as task_id.
# None is the unset value and is accepted.


@pytest.mark.parametrize(
    "variant_of",
    [
        "",
        "garbage",
        "not-a-task-id",
        "github:acme/payments-core",  # no pull number
        "github:acme/payments-core:x",  # the pull number is not an integer
        "github:acme/payments-core:0",  # a pull number is a positive integer
        "github:payments-core:4821",  # no owner/repo separator
        "acme/payments-core:4821",  # no provider
        "github:4821",  # no owner/repo
        4821,
    ],
)
def test_variant_of_must_have_the_provider_owner_repo_pull_shape(variant_of: object) -> None:
    with pytest.raises(ValueError, match=r"^TaskSpec\.variant_of "):
        make_task_spec(variant_of=variant_of)


@pytest.mark.parametrize(
    "variant_of",
    [
        None,
        "github:acme/payments-core:4821",
        "gitlab:platform/group/docs-site:12",
        "bitbucket_server:acme/payments_core:7",
        "github:Acme/Payments-Core:12",  # case is preserved, as on task_id
    ],
)
def test_variant_of_accepts_none_or_a_well_formed_id(variant_of: str | None) -> None:
    record = make_task_spec(variant_of=variant_of)
    assert record.variant_of == variant_of


# --- enum fields take members, not their string values ----------------------------------
# These enums subclass str, so "passed" == Outcome.PASSED and a plain string would slip past
# every ``is`` check below it (RunResult(outcome="passed", valid_reward=False) was accepted).


def make_event(**overrides: object) -> Event:
    fields: dict[str, object] = {
        "seq": 3,
        "ts": AWARE,
        "kind": EventKind.TOOL_RESULT,
        "span_id": "s3",
        "parent_span_id": "s0",
    }
    fields.update(overrides)
    return Event(**fields)  # type: ignore[arg-type]


ENUM_FIELDS: list[pytest.ParameterSet] = [
    pytest.param(make_task_spec, "TaskSpec.tier", "tier", Tier.MEDIUM, id="TaskSpec.tier"),
    pytest.param(
        make_task_spec,
        "TaskSpec.test_access",
        "test_access",
        TestAccess.READ_ONLY,
        id="TaskSpec.test_access",
    ),
    pytest.param(
        make_task_spec,
        "TaskSpec.network",
        "network",
        NetworkPolicy.MODEL_API_ONLY,
        id="TaskSpec.network",
    ),
    pytest.param(
        make_run_result,
        "RunResult.outcome",
        "outcome",
        Outcome.FAILED_TESTS,
        id="RunResult.outcome",
    ),
    pytest.param(make_event, "Event.kind", "kind", EventKind.TOOL_RESULT, id="Event.kind"),
]


@pytest.mark.parametrize(("build", "where", "field", "member"), ENUM_FIELDS)
def test_an_enum_field_rejects_the_plain_string_of_a_member(
    build: Callable[..., Any], where: str, field: str, member: Any
) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(where)} ") as exc:
        build(**{field: member.value})
    name = type(member).__name__
    article = "an" if name[0].lower() in "aeiou" else "a"
    assert f"be {article} {name} member" in str(exc.value)
    with pytest.raises(ValueError, match=f"^{re.escape(where)} "):
        build(**{field: "not-a-member"})
    assert getattr(build(**{field: member}), field) is member


def test_a_plain_passed_string_cannot_bypass_the_valid_reward_rule() -> None:
    with pytest.raises(ValueError, match=r"^RunResult\.outcome "):
        make_run_result(outcome="passed", valid_reward=False)


def test_task_id_error_shows_the_expected_shape_with_single_braces() -> None:
    with pytest.raises(ValueError) as exc:
        make_task_spec(task_id="garbage")
    assert "be a '{provider}:{owner}/{repo}:{pull_number}' task id" in str(exc.value)


# --- TokenUsage, Timing, Event -------------------------------------------------------


def test_token_usage_rejects_negative_counts() -> None:
    zeros = dict.fromkeys(TOKEN_FIELDS, 0)
    for field in TOKEN_FIELDS:
        with pytest.raises(ValueError, match=field):
            TokenUsage(**{**zeros, field: -1})
    assert TokenUsage(**zeros) == TokenUsage(0, 0, 0, 0, 0)


def test_timing_rejects_negative_and_nan_durations() -> None:
    ones = dict.fromkeys(TIMING_FIELDS, 1.0)
    for field in TIMING_FIELDS:
        for bad in (-0.001, math.nan):
            with pytest.raises(ValueError, match=field):
                Timing(**{**ones, field: bad})
        zeros = {**ones, field: 0.0}
        assert Timing(**zeros) == Timing(**zeros)


@pytest.mark.parametrize(
    ("overrides", "accepted"),
    [
        ({}, True),
        ({"seq": 0}, True),
        ({"seq": -1}, False),
        ({"ts": NAIVE}, False),
        ({"data": None}, True),
        ({"data": {"n": 1, "s": "x", "nested": {"k": [1, 2]}, "none": None}}, True),
    ],
)
def test_event_invariants(overrides: dict[str, object], accepted: bool) -> None:
    fields: dict[str, object] = {
        "seq": 3,
        "ts": AWARE,
        "kind": EventKind.TOOL_RESULT,
        "span_id": "s3",
        "parent_span_id": "s0",
    }
    fields.update(overrides)
    if accepted:
        assert Event(**fields).seq == fields["seq"]  # type: ignore[arg-type]
    else:
        with pytest.raises(ValueError):
            Event(**fields)  # type: ignore[arg-type]


# --- AdapterCapabilities -------------------------------------------------------------


def test_adapter_capabilities_rejects_values_outside_the_literal_set() -> None:
    for field, good_values in (
        ("transcript_source", ("native_stream", "api", "otel", "session_files", "recorded")),
        ("exposes_reasoning", ("raw", "summarized", "none")),
    ):
        with pytest.raises(ValueError, match=field):
            replace(make_capabilities(), **cast("dict[str, Any]", {field: "whatever"}))
        for good in good_values:
            assert (
                replace(make_capabilities(), **cast("dict[str, Any]", {field: good})).headless
                is True
            )


# --- RunResult -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad", "boundary"),
    [
        ("f2p_passed", 2, 1),  # more passes than tests
        ("p2p_passed", 3, 2),
        ("f2p_passed", -1, 0),
        ("p2p_passed", -1, 0),
        ("model_calls", -1, 0),
        ("tool_calls", -1, 0),
        ("turns", -1, 0),
        ("protocol_retries", -1, 0),
        ("files_changed", -1, 0),
        ("lines_changed", -1, 0),
        ("permission_denials", -1, 0),
        ("human_interventions", -1, 0),
        ("cost_usd", -0.01, 0.0),
    ],
)
def test_run_result_count_invariants(
    run_result: RunResult, field: str, bad: object, boundary: object
) -> None:
    with pytest.raises(ValueError, match=field):
        replace(run_result, **cast("dict[str, Any]", {field: bad}))
    at_boundary = replace(run_result, **cast("dict[str, Any]", {field: boundary}))
    assert getattr(at_boundary, field) == boundary
    # Zero tests means zero passes; the totals' boundary is reachable.
    if field.endswith("_total"):
        passed = replace(
            at_boundary, **cast("dict[str, Any]", {field.replace("_total", "_passed"): 0})
        )
        assert getattr(passed, field) == boundary


NON_PASSED_OUTCOMES = sorted(set(Outcome) - {Outcome.PASSED}, key=str)


def test_passed_run_with_an_invalid_reward_is_rejected(run_result: RunResult) -> None:
    # A passed trial always counts: dropping it from the mean would understate the score.
    with pytest.raises(ValueError, match=r"^RunResult\.valid_reward "):
        replace(run_result, valid_reward=False)


def test_passed_run_with_a_valid_reward_is_accepted() -> None:
    result = make_run_result(outcome=Outcome.PASSED, valid_reward=True)
    assert result.outcome is Outcome.PASSED and result.valid_reward is True


@pytest.mark.parametrize("outcome", NON_PASSED_OUTCOMES)
def test_other_outcomes_may_carry_an_invalid_reward(outcome: Outcome) -> None:
    # e.g. INFRA_ERROR is excluded from numerator and denominator [IN-15].
    result = make_run_result(outcome=outcome, valid_reward=False)
    assert result.outcome is outcome and result.valid_reward is False


@pytest.mark.parametrize("outcome", NON_PASSED_OUTCOMES)
def test_other_outcomes_may_carry_a_valid_reward(outcome: Outcome) -> None:
    # e.g. TIMEOUT is graded [IN-15].
    assert make_run_result(outcome=outcome).valid_reward is True


# --- Non-negative integer fields -----------------------------------------------------


@pytest.mark.parametrize(
    ("build", "field", "where"),
    [
        pytest.param(make_task_spec, "human_minutes", "TaskSpec.human_minutes", id="TaskSpec"),
        pytest.param(make_run_config, "epoch", "RunConfig.epoch", id="RunConfig"),
        pytest.param(make_run_result, "epoch", "RunResult.epoch", id="RunResult"),
    ],
)
def test_negative_counters_are_rejected_and_zero_is_allowed(
    build: Callable[..., Any], field: str, where: str
) -> None:
    # The builder constructs the record, so validation runs inside the block.
    with pytest.raises(ValueError, match=f"^{re.escape(where)} "):
        build(**{field: -1})
    at_boundary: Any = build(**{field: 0})
    assert getattr(at_boundary, field) == 0
    assert getattr(build(**{field: 1}), field) == 1


def test_run_result_error_is_optional(run_result: RunResult) -> None:
    crashed = replace(run_result, outcome=Outcome.HARNESS_CRASH, error="exit 139")
    assert crashed.error == "exit 139"
    assert run_result.error is None
