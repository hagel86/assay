"""JSON serialization of the SPEC 3.1 dataclasses."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

import pytest

from assay.serde import from_json_dict, to_json_dict
from assay.types import (
    Event,
    EventKind,
    ModelPin,
    RunConfig,
    RunHandle,
    RunResult,
    TaskSpec,
    Tier,
)

DIGEST = "5c9d" * 16
TASK_JSON = (
    '{"task_id": "github:acme/payments-core:4821",'
    ' "repo_id": "github:acme/payments-core",'
    ' "family_id": "github:acme/payments-core",'
    ' "tier": "medium",'
    ' "human_minutes": 30,'
    ' "image": "registry.example.net/assay/payments-core@sha256:' + DIGEST + '",'
    ' "base_commit": "3c1a",'
    ' "problem_statement": "Refunds are retried twice.",'
    ' "requirements_brief": "Retry at most once.",'
    ' "instruction_template_id": "strict-v1",'
    ' "test_cmd": ["python", "-m", "pytest", "tests"],'
    ' "fail_to_pass": ["tests/test_refund.py::test_retry_twice"],'
    ' "pass_to_pass": ["tests/test_refund.py::test_success"],'
    ' "test_patch_ref": "sha256:' + "0b31" * 16 + '",'
    ' "gold_patch_ref": "sha256:' + "41ab" * 16 + '",'
    ' "test_access": "read_only",'
    ' "network": "model_api_only",'
    ' "resources": {"cpu_guaranteed": 1.0, "mem_guaranteed_gb": 2.0,'
    '  "cpu_limit": 2.0, "mem_limit_gb": 4.0},'
    ' "budget": {"wall_seconds": 1800, "working_seconds": 1500},'
    ' "created_at": "2026-11-14T09:12:00Z",'
    ' "merged_at": "2026-11-16T15:40:00Z"}'
)


def task_doc(**changes: object) -> dict[str, object]:
    """A minimal valid TaskSpec document as json.loads would produce it."""
    doc: dict[str, object] = json.loads(TASK_JSON)
    doc.update(changes)
    return doc


# --- Round trips ---------------------------------------------------------------------


def test_task_spec_round_trips_through_json(task_spec: TaskSpec) -> None:
    wire = json.dumps(to_json_dict(task_spec))
    assert from_json_dict(TaskSpec, json.loads(wire)) == task_spec


def test_run_config_round_trips_through_json(run_config: RunConfig) -> None:
    wire = json.dumps(to_json_dict(run_config))
    assert from_json_dict(RunConfig, json.loads(wire)) == run_config


def test_run_result_round_trips_through_json(run_result: RunResult) -> None:
    wire = json.dumps(to_json_dict(run_result))
    assert from_json_dict(RunResult, json.loads(wire)) == run_result


def test_run_handle_round_trips_through_json(run_handle: RunHandle) -> None:
    wire = json.dumps(to_json_dict(run_handle))
    assert from_json_dict(RunHandle, json.loads(wire)) == run_handle


def test_task_spec_round_trip_restores_field_types(task_spec: TaskSpec) -> None:
    back = from_json_dict(TaskSpec, json.loads(json.dumps(to_json_dict(task_spec))))
    assert type(back.test_cmd) is tuple
    assert type(back.fail_to_pass) is tuple
    assert type(back.pass_to_pass) is tuple
    assert back.tier is Tier.MEDIUM
    assert back.created_at.utcoffset() == timedelta(0)
    assert back.resources.cpu_limit == 2.0
    assert back.budget == task_spec.budget


def test_run_config_round_trip_restores_field_types(run_config: RunConfig) -> None:
    back = from_json_dict(RunConfig, json.loads(json.dumps(to_json_dict(run_config))))
    assert type(back.run_id) is UUID
    assert back.run_id == UUID("0f2d9c1e-6b3a-4c5d-8e7f-9a0b1c2d3e4f")
    assert type(back.models["main"]) is ModelPin
    assert back.models["main"].release_date == date(2026, 11, 1)
    assert back.models["background"].release_date is None
    assert back.temperature is None


def test_event_data_round_trips_arbitrary_json() -> None:
    payload = {"n": 1, "s": "x", "flag": True, "none": None, "nested": {"k": [1, "two", False]}}
    event = Event(
        seq=0,
        ts=datetime(2026, 11, 16, tzinfo=UTC),
        kind=EventKind.TOOL_RESULT,
        span_id="s1",
        parent_span_id=None,
        data=payload,
    )
    back = from_json_dict(Event, json.loads(json.dumps(to_json_dict(event))))
    assert back == event
    assert back.data == payload


# --- Wire format ---------------------------------------------------------------------


def test_wire_format_uses_json_scalars(task_spec: TaskSpec, run_config: RunConfig) -> None:
    doc = to_json_dict(task_spec)
    assert doc["tier"] == "medium"
    assert doc["test_cmd"] == ["python", "-m", "pytest", "tests"]
    assert doc["fail_to_pass"] == ["tests/test_refund.py::test_retry_twice"]
    assert doc["created_at"] == "2026-11-14T09:12:00+00:00"
    run_doc = to_json_dict(run_config)
    assert run_doc["run_id"] == "0f2d9c1e-6b3a-4c5d-8e7f-9a0b1c2d3e4f"
    assert run_doc["models"]["main"]["release_date"] == "2026-11-01"
    assert run_doc["models"]["background"]["release_date"] is None
    assert run_doc["labels"] == {"arm": "control", "cohort": "mvp"}


def test_wire_datetime_keeps_the_offset() -> None:
    event = Event(
        seq=1,
        ts=datetime.fromisoformat("2026-11-16T16:40:00+01:00"),
        kind=EventKind.TOOL_CALL,
        span_id="s1",
        parent_span_id=None,
    )
    assert to_json_dict(event)["ts"] == "2026-11-16T16:40:00+01:00"


def test_parser_accepts_z_suffix_and_numeric_offsets() -> None:
    back = from_json_dict(
        TaskSpec, task_doc(created_at="2026-11-14T10:12:00+01:00", merged_at="2026-11-16T15:40:00Z")
    )
    assert back.created_at.utcoffset() == timedelta(hours=1)
    assert back.merged_at.utcoffset() == timedelta(0)


def test_parser_accepts_an_empty_pass_to_pass_list() -> None:
    back = from_json_dict(TaskSpec, task_doc(pass_to_pass=[]))
    assert back.pass_to_pass == ()


# --- Naive and malformed timestamps --------------------------------------------------


@pytest.mark.parametrize("key", ["created_at", "merged_at"])
def test_parser_rejects_naive_datetimes(key: str) -> None:
    with pytest.raises(ValueError, match=key):
        from_json_dict(TaskSpec, task_doc(**{key: "2026-11-14T09:12:00"}))


@pytest.mark.parametrize("key", ["created_at", "merged_at"])
@pytest.mark.parametrize(
    "bad", ["2026-11-14", "yesterday", 1763100000, None, "2026-13-45T00:00:00Z"]
)
def test_parser_rejects_non_timestamp_values(key: str, bad: object) -> None:
    with pytest.raises(ValueError, match=key):
        from_json_dict(TaskSpec, task_doc(**{key: bad}))


def test_parser_rejects_a_date_in_a_datetime_field() -> None:
    with pytest.raises(ValueError, match="merged_at"):
        from_json_dict(TaskSpec, task_doc(merged_at="2026-11-16"))


def test_parser_rejects_a_timestamp_in_a_date_field() -> None:
    pin = ModelPin("m", "m", date(2026, 11, 1), None)
    doc = to_json_dict(pin)
    doc["release_date"] = "2026-11-01T00:00:00Z"
    with pytest.raises(ValueError, match="release_date"):
        from_json_dict(ModelPin, doc)


# --- Unknown and missing keys --------------------------------------------------------


def test_unknown_key_is_rejected_with_its_name() -> None:
    with pytest.raises(ValueError, match="colour"):
        from_json_dict(TaskSpec, task_doc(colour="blue"))


def test_unknown_key_is_rejected_inside_a_nested_dataclass() -> None:
    doc = task_doc(budget={"wall_seconds": 1800, "working_seconds": 1500, "slack": 5})
    with pytest.raises(ValueError, match="slack") as excinfo:
        from_json_dict(TaskSpec, doc)
    assert "budget" in str(excinfo.value)


def test_unknown_key_is_rejected_inside_a_mapping_value() -> None:
    doc = {
        "run_id": "0f2d9c1e-6b3a-4c5d-8e7f-9a0b1c2d3e4f",
        "task_id": "t",
        "epoch": 0,
        "adapter_name": "a",
        "adapter_version": "1",
        "hut_version": "1",
        "models": {"main": {"requested_name": "m", "resolved_name": "m", "nickname": "sonny"}},
        "reasoning_effort": None,
        "thinking": None,
        "temperature": None,
        "permission_mode": "unattended",
        "seed": None,
        "proxy_endpoint": None,
        "system_prompt_ref": None,
        "limits": {"wall_seconds": 10, "working_seconds": 10},
        "labels": {},
    }
    with pytest.raises(ValueError, match="nickname") as excinfo:
        from_json_dict(RunConfig, doc)
    assert "main" in str(excinfo.value)


def test_missing_required_key_is_rejected_with_its_name() -> None:
    doc = task_doc()
    del doc["problem_statement"]
    with pytest.raises(ValueError, match="problem_statement"):
        from_json_dict(TaskSpec, doc)


def test_missing_nested_required_key_is_rejected_with_its_name() -> None:
    doc = task_doc(budget={"wall_seconds": 1800})
    with pytest.raises(ValueError, match="working_seconds"):
        from_json_dict(TaskSpec, doc)


def test_missing_key_with_a_default_is_filled_from_the_default() -> None:
    back = from_json_dict(TaskSpec, task_doc())
    assert back.variant_of is None
    assert back.impossible is False
    assert back.canary_id == ""


def test_null_is_not_a_substitute_for_a_missing_required_key() -> None:
    with pytest.raises(ValueError, match="image"):
        from_json_dict(TaskSpec, task_doc(image=None))


# --- Type mismatches -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "key"),
    [
        ({"human_minutes": "30"}, "human_minutes"),
        ({"human_minutes": True}, "human_minutes"),
        ({"human_minutes": 30.0}, "human_minutes"),
        ({"human_minutes": None}, "human_minutes"),
        ({"tier": "hardish"}, "tier"),
        ({"tier": "HARD"}, "tier"),
        ({"test_cmd": "pytest"}, "test_cmd"),
        ({"test_cmd": [1, 2]}, "test_cmd"),
        ({"resources": [1.0, 2.0, 2.0, 4.0]}, "resources"),
        ({"budget": {"wall_seconds": 1800.5, "working_seconds": 1500}}, "wall_seconds"),
        ({"impossible": "no"}, "impossible"),
        ({"problem_statement": ["not", "text"]}, "problem_statement"),
        ({"budget": None}, "budget"),
    ],
)
def test_parser_rejects_values_of_the_wrong_type(changes: dict[str, object], key: str) -> None:
    with pytest.raises(ValueError, match=key):
        from_json_dict(TaskSpec, task_doc(**changes))


def test_parser_rejects_a_bad_uuid(run_config: RunConfig) -> None:
    doc = to_json_dict(run_config)
    doc["run_id"] = "not-a-uuid"
    with pytest.raises(ValueError, match="run_id"):
        from_json_dict(RunConfig, doc)


def test_parser_rejects_a_mapping_key_that_is_not_a_string(run_config: RunConfig) -> None:
    doc = to_json_dict(run_config)
    doc["labels"] = {1: "cohort"}
    with pytest.raises(ValueError, match="labels"):
        from_json_dict(RunConfig, doc)


def test_parser_rejects_a_scalar_where_a_mapping_is_expected(run_config: RunConfig) -> None:
    doc = to_json_dict(run_config)
    doc["labels"] = ["arm", "control"]
    with pytest.raises(ValueError, match="labels"):
        from_json_dict(RunConfig, doc)


def test_parser_rejects_values_outside_a_literal_set() -> None:
    doc = {
        "can_pin_hut_version": True,
        "headless": True,
        "transcript_source": "stdout",
        "exposes_reasoning": "raw",
        "can_disable_web_search": True,
        "can_set_reasoning_effort": True,
        "can_enforce_read_only_tests": True,
        "unattended_mode": True,
        "uses_model_proxy": True,
        "tool_counts_verified": True,
        "integrations": [],
        "declared_confound": None,
    }
    from assay.types import AdapterCapabilities

    with pytest.raises(ValueError, match="transcript_source"):
        from_json_dict(AdapterCapabilities, doc)


# --- Constructor invariants still apply on the parse path ----------------------------


def test_parsed_records_are_validated(run_config: RunConfig) -> None:
    doc = to_json_dict(run_config)
    doc["limits"] = {"wall_seconds": 60, "working_seconds": 90}
    with pytest.raises(ValueError, match="working_seconds"):
        from_json_dict(RunConfig, doc)


def test_parsed_records_are_validated_inside_mappings(run_result: RunResult) -> None:
    doc = to_json_dict(run_result)
    doc["tokens"]["main"]["cache_read"] = -1
    with pytest.raises(ValueError, match="cache_read"):
        from_json_dict(RunResult, doc)


# --- Wrong input shapes --------------------------------------------------------------


def test_parser_rejects_a_non_object_document() -> None:
    with pytest.raises(ValueError):
        from_json_dict(TaskSpec, [TASK_JSON])  # type: ignore[arg-type]


def test_parser_rejects_a_non_dataclass_class() -> None:
    with pytest.raises(TypeError):
        from_json_dict(UUID, {"run_id": "x"})


def test_encoder_rejects_a_non_dataclass_value() -> None:
    with pytest.raises(TypeError):
        to_json_dict({"task_id": "t"})


def test_encoder_output_is_a_plain_dict_of_json_values(task_spec: TaskSpec) -> None:
    doc = to_json_dict(task_spec)
    assert type(doc) is dict
    assert type(doc["resources"]) is dict
    assert doc == json.loads(json.dumps(doc))
    assert replace(task_spec, tier=Tier.HARD) != task_spec


def test_every_missing_required_key_is_named() -> None:
    doc = task_doc()
    del doc["image"], doc["budget"], doc["tier"]
    with pytest.raises(ValueError) as excinfo:
        from_json_dict(TaskSpec, doc)
    for key in ("image", "budget", "tier"):
        assert repr(key) in str(excinfo.value)


# --- What a refusal and a failure to write say ----------------------------------------


@dataclass(frozen=True)
class _Shape:
    """A field of each kind whose refusal is a message of its own."""

    colour: Literal["red", "blue"] = "red"
    share: float = 0.0
    name: str = ""
    made_at: datetime = datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
    day: date = date(2026, 11, 14)
    labels: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _Note:
    nothing: None = None


@dataclass(frozen=True)
class _Tags:
    tags: set[str] = field(default_factory=set)


@pytest.mark.parametrize(
    ("where", "value", "message"),
    [
        ("colour", "green", "must be one of 'red', 'blue'"),
        ("share", "half", "must be a number"),
        ("name", 5, "must be a string"),
        ("made_at", 5, "must be an ISO-8601 datetime string"),
        ("day", 5, "must be an ISO-8601 date string"),
        ("labels", ["a"], "must be an object"),
    ],
)
def test_a_value_of_the_wrong_type_is_refused_by_its_field_and_what_it_had_to_be(
    where: str, value: object, message: str
) -> None:
    with pytest.raises(ValueError) as refused:
        from_json_dict(_Shape, {where: value})
    assert str(refused.value) == f"_Shape.{where} {message}, got {value!r}"


def test_a_document_that_is_no_object_is_refused_by_the_class_and_what_it_was() -> None:
    with pytest.raises(ValueError) as refused:
        from_json_dict(_Shape, 5)  # type: ignore[arg-type]
    assert str(refused.value) == "_Shape must be an object, got 5"


def test_a_mapping_key_that_is_not_a_string_is_refused_by_that_key() -> None:
    with pytest.raises(ValueError) as refused:
        from_json_dict(_Shape, {"labels": {1: 2}})
    assert str(refused.value) == "_Shape.labels[1] must have a string key, got 1"


def test_a_field_that_holds_only_null_takes_null_and_refuses_anything_else() -> None:
    assert from_json_dict(_Note, {"nothing": None}) == _Note()
    with pytest.raises(ValueError) as refused:
        from_json_dict(_Note, {"nothing": 5})
    assert str(refused.value) == "_Note.nothing must be null, got 5"


def test_a_value_that_cannot_be_written_as_json_is_named_by_its_field_and_its_type() -> None:
    with pytest.raises(TypeError) as refused:
        to_json_dict(_Tags(tags={"a"}))
    assert str(refused.value) == "_Tags.tags is not JSON-serializable: set"


def test_a_mapping_key_that_is_not_a_string_is_named_as_it_is_written() -> None:
    with pytest.raises(ValueError) as refused:
        to_json_dict(_Shape(labels={1: 2}))  # type: ignore[dict-item]
    assert str(refused.value) == "_Shape.labels[1] must have a string key, got 1"


def test_a_class_is_refused_as_no_instance() -> None:
    with pytest.raises(TypeError) as refused:
        to_json_dict(_Shape)
    assert str(refused.value) == "to_json_dict expects a dataclass instance, got type"
