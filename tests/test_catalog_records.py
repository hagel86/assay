"""Validation and JSON round trip of the catalog task record (COLLECTOR section 8)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from typing import Any, Literal, cast

import pytest
from conftest import make_task_record

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    GoldBinary,
    TaskRecord,
    TrackerInfo,
    VerificationTier,
    Watermark,
)
from assay.serde import from_json_dict, to_json_dict

NAIVE = datetime(2026, 11, 16, 15, 40)
AWARE = datetime.fromisoformat("2026-11-16T15:40:00+00:00")
SHORT_DIGEST = "sha256:" + "b" * 40
SPEC_STATUSES = {
    "candidate": "being validated",
    "pending_review": "waits in the queue",
    "admitted": "in default evaluation sets",
    "rejected": "failed a gate or review",
    "retired": "kept but excluded",
    "orphaned": "an artifact can no longer be resolved",
}

Mutate = Callable[[TaskRecord], dict[str, Any]]


# --- the gold side's binary blobs (E5) ---------------------------------------------------

DIGEST = "sha256:" + "cafe" * 16


def gold_binary(**overrides: object) -> GoldBinary:
    fields: dict[str, object] = {
        "path": "assets/logo.png",
        "mode": "100644",
        "sha256": DIGEST,
        "size": 12,
        "status": "added",
    }
    fields.update(overrides)
    return GoldBinary(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("make", "field"),
    [
        (lambda: gold_binary(), ""),
        (lambda: gold_binary(status="modified"), ""),
        (lambda: gold_binary(mode="100755"), ""),
        (lambda: gold_binary(status="deleted", sha256=None, size=0, mode=""), ""),
        (lambda: gold_binary(path="../escape.png"), "path"),
        (lambda: gold_binary(path="/etc/escape.png"), "path"),
        (lambda: gold_binary(path="assets/../../escape.png"), "path"),
        (lambda: gold_binary(path=""), "path"),
        (lambda: gold_binary(status="renamed"), "status"),
        (lambda: gold_binary(status=""), "status"),
        (lambda: gold_binary(mode="120000"), "mode"),
        (lambda: gold_binary(mode=""), "mode"),
        (lambda: gold_binary(sha256="cafe" * 16), "sha256"),
        (lambda: gold_binary(sha256=None), "sha256"),
        (lambda: gold_binary(size=-1), "size"),
        (lambda: gold_binary(status="deleted", sha256=None, size=4, mode=""), "size"),
        (lambda: gold_binary(status="deleted", sha256=DIGEST, size=0, mode=""), "sha256"),
        (lambda: gold_binary(status="deleted", sha256=None, size=0, mode="100644"), "mode"),
    ],
    ids=[
        "added",
        "modified",
        "executable",
        "deleted entry",
        "parent escape",
        "absolute",
        "nested parent escape",
        "empty",
        "renamed",
        "blank status",
        "symlink mode",
        "blank mode",
        "bare digest",
        "missing digest",
        "negative size",
        "deleted with size",
        "deleted with digest",
        "deleted with mode",
    ],
)
def test_gold_binary_invariants(make: Callable[[], GoldBinary], field: str) -> None:
    if not field:
        assert make() is not None
        return
    with pytest.raises(ValueError, match=field):
        make()


def test_a_record_with_gold_binaries_round_trips_through_json(task_record: TaskRecord) -> None:
    carried = replace(
        task_record,
        gold_binaries=(
            gold_binary(),
            gold_binary(mode="100755", size=3),
            gold_binary(status="deleted", sha256=None, size=0, mode=""),
        ),
    )

    wire = json.loads(json.dumps(to_json_dict(carried)))

    assert from_json_dict(TaskRecord, wire) == carried
    assert wire["gold_binaries"][0] == {
        "path": "assets/logo.png",
        "mode": "100644",
        "sha256": DIGEST,
        "size": 12,
        "status": "added",
    }
    assert wire["gold_binaries"][2] == {
        "path": "assets/logo.png",
        "mode": "",
        "sha256": None,
        "size": 0,
        "status": "deleted",
    }


def test_a_record_stored_before_e5_still_loads(task_record: TaskRecord) -> None:
    doc = json.loads(json.dumps(to_json_dict(task_record)))
    assert doc["gold_binaries"] == []  # a fresh record writes the field, empty
    del doc["gold_binaries"]  # a catalog that predates E5 wrote no field at all

    assert from_json_dict(TaskRecord, doc) == task_record


def test_a_record_stored_before_the_split_ambiguous_flag_still_loads(
    task_record: TaskRecord,
) -> None:
    doc = json.loads(json.dumps(to_json_dict(task_record)))
    assert doc["inline_tests"] == []  # a fresh record writes the field, empty
    del doc["inline_tests"]  # a catalog that predates the flag wrote no field at all

    assert from_json_dict(TaskRecord, doc) == task_record


def test_a_record_s_inline_tests_are_sorted_without_repeats(task_record: TaskRecord) -> None:
    with pytest.raises(ValueError, match=r"TaskRecord.inline_tests.*sorted, without repeats"):
        replace(task_record, inline_tests=("src/b.py", "src/a.py"))


def test_a_record_s_inline_tests_name_each_path_once(task_record: TaskRecord) -> None:
    with pytest.raises(ValueError, match=r"TaskRecord.inline_tests.*sorted, without repeats"):
        replace(task_record, inline_tests=("src/a.py", "src/a.py"))


def test_a_record_s_inline_tests_hold_no_path_that_is_blank(task_record: TaskRecord) -> None:
    with pytest.raises(ValueError, match=r"TaskRecord.inline_tests.*hold no path that is blank"):
        replace(task_record, inline_tests=("  ", "src/a.py"))


def test_admission_status_values_match_the_spec() -> None:
    assert {status.value for status in AdmissionStatus} == set(SPEC_STATUSES)


def test_every_admission_status_is_accepted(task_record: TaskRecord) -> None:
    for status in AdmissionStatus:
        code = "g2_pre_fix_failure" if status is AdmissionStatus.REJECTED else None
        assert (
            replace(task_record, admission_status=status, rejection_code=code).admission_status
            is status
        )


@pytest.mark.parametrize("status", ["unknown_status", "admitted", "ADMITTED", ""])
def test_admission_status_must_be_a_spec_member(task_record: TaskRecord, status: str) -> None:
    with pytest.raises(ValueError, match="admission_status"):
        replace(task_record, admission_status=status)  # type: ignore[arg-type]


def test_task_record_is_frozen(task_record: TaskRecord) -> None:
    with pytest.raises(FrozenInstanceError):
        task_record.admission_status = AdmissionStatus.RETIRED  # type: ignore[misc]


def test_task_record_round_trips_through_json(task_record: TaskRecord) -> None:
    wire = json.dumps(to_json_dict(task_record))
    assert from_json_dict(TaskRecord, json.loads(wire)) == task_record


def test_task_record_json_uses_spec_field_names(task_record: TaskRecord) -> None:
    wire = json.loads(json.dumps(to_json_dict(task_record)))
    assert wire["admission_status"] == "admitted"
    assert wire["environment"]["image_digest"] == "sha256:" + "5c9d" * 16
    assert wire["gates"] == {
        "g1_oracle": True,
        "g2_pre_fix_failure": True,
        "g3_flake_runs": 3,
        "g4_exploit": "not_run",
        "leak_flags": [],
        "redactions": 1,
    }
    assert wire["watermark"] == {
        "last_merged_at": "2026-11-16T15:40:00+00:00",
        "last_pull_number": 4821,
    }
    assert wire["tracker"]["link_sources"] == ["dev_panel", "regex:title"]


# Each case returns the fields of a valid record to change.
RECORD_CASES: list[tuple[Mutate, bool, str]] = [
    (lambda r: {"admission_status": AdmissionStatus.REJECTED}, False, "rejection_code"),
    (lambda r: {"admission_status": AdmissionStatus.REJECTED, "rejection_code": "flaky"}, True, ""),
    (lambda r: {"admission_status": AdmissionStatus.RETIRED}, True, ""),
    (lambda r: {"admission_status": AdmissionStatus.PENDING_REVIEW}, True, ""),
    (lambda r: {"visibility": "held_out"}, True, ""),
    (lambda r: {"visibility": "public"}, True, ""),
    (lambda r: {"visibility": "internal"}, False, "visibility"),
    (lambda r: {"source_status": "removed"}, True, ""),
    (lambda r: {"source_status": "deleted"}, False, "source_status"),
    (lambda r: {"fail_to_pass": ()}, False, "fail_to_pass"),
    (
        lambda r: {"fail_to_pass": ("tests/test_refund.py::test_success",)},
        False,
        "fail_to_pass",
    ),
    (lambda r: {"pass_to_pass": ()}, True, ""),
    (lambda r: {"content_hash": SHORT_DIGEST}, False, "content_hash"),
    (lambda r: {"content_hash": "md5:" + "b" * 32}, False, "content_hash"),
    (lambda r: {"problem_statement_ref": "statements/4821.md"}, False, "problem_statement_ref"),
    (lambda r: {"hints_ref": "blob/7d10"}, False, "hints_ref"),
    (lambda r: {"test_patch_ref": "blob/0b31"}, False, "test_patch_ref"),
    (lambda r: {"gold_patch_ref": "blob/ee07"}, False, "gold_patch_ref"),
    (lambda r: {"config_hash": "aa02"}, False, "config_hash"),
    (lambda r: {"flake_runs": 0}, True, ""),
    (lambda r: {"flake_runs": -1}, False, "flake_runs"),
    (lambda r: {"collected_at": NAIVE}, False, "collected_at"),
    (lambda r: {"updated_at": NAIVE}, False, "updated_at"),
    (lambda r: {"updated_at": AWARE.replace(year=2025)}, False, "updated_at"),
    (lambda r: {"source": replace(r.source, first_commit_at=None)}, True, ""),
    (lambda r: {"source": replace(r.source, first_commit_at=NAIVE)}, False, "first_commit_at"),
    (lambda r: {"source": replace(r.source, merged_at=NAIVE)}, False, "merged_at"),
    (lambda r: {"source": replace(r.source, pull_id=0)}, False, "pull_id"),  # same rule as task_id
    (lambda r: {"source": replace(r.source, pull_id=-1)}, False, "pull_id"),
    (
        lambda r: {
            "gates": GateResults(True, True, 0, "pass", ("solution_leak",), 0),
        },
        True,
        "",
    ),
    (
        lambda r: {"gates": GateResults(True, True, 3, cast("Any", "not_executed"), (), 0)},
        False,
        "g4_exploit",
    ),
    (lambda r: {"gates": GateResults(True, True, -1, "not_run", (), 0)}, False, "g3_flake_runs"),
    (lambda r: {"gates": GateResults(True, True, 3, "not_run", (), -1)}, False, "redactions"),
    (
        lambda r: {
            "environment": EnvironmentRef(
                "payments-core@3c1a", "sha256:" + "c" * 64, None, ("pytest",), "pytest_json"
            ),
        },
        True,
        "",
    ),
    (
        lambda r: {
            "environment": EnvironmentRef(
                "payments-core@3c1a", "payments-core:latest", None, ("pytest",), "pytest_json"
            ),
        },
        False,
        "image_digest",
    ),
    (
        lambda r: {
            "environment": EnvironmentRef(
                "payments-core@3c1a", SHORT_DIGEST, None, ("pytest",), "pytest_json"
            ),
        },
        False,
        "image_digest",
    ),
    (
        lambda r: {
            "tracker": TrackerInfo(
                "jira", "https://acme.atlassian.net", None, None, "pull_request", ()
            ),
        },
        True,
        "",
    ),
    (
        lambda r: {
            "tracker": TrackerInfo(
                "jira", "https://acme.atlassian.net", None, None, cast("Any", "commit"), ()
            ),
        },
        False,
        "statement_source",
    ),
    (
        lambda r: {
            "tracker": TrackerInfo(
                "jira", "https://acme.atlassian.net", "PAY-1", NAIVE, "ticket", ()
            ),
        },
        False,
        "ticket_created_at",
    ),
    (lambda r: {"watermark": Watermark(None, 0)}, True, ""),
    (lambda r: {"watermark": Watermark(None, -1)}, False, "last_pull_number"),
    (lambda r: {"watermark": Watermark(NAIVE, 4821)}, False, "last_merged_at"),
    (lambda r: {"data_classification": ""}, True, ""),
    # flake pruning (E7): the dropped list exists exactly when the flag does, sorted
    (
        lambda r: {
            "flake_pruned": True,
            "flake_pruned_tests": ("tests/test_a.py::test_b", "tests/test_a.py::test_z"),
        },
        True,
        "",
    ),
    (lambda r: {"flake_pruned": True, "flake_pruned_tests": ()}, False, "flake_pruned_tests"),
    (
        lambda r: {
            "flake_pruned": True,
            "flake_pruned_tests": ("tests/test_a.py::test_z", "tests/test_a.py::test_b"),
        },
        False,
        "flake_pruned_tests",
    ),
    (
        lambda r: {"flake_pruned": False, "flake_pruned_tests": ("tests/test_a.py::test_b",)},
        False,
        "flake_pruned_tests",
    ),
    (lambda r: {"flake_pruned": False, "flake_pruned_tests": ()}, True, ""),
]


@pytest.mark.parametrize(
    ("mutate", "accepted", "offending"),
    RECORD_CASES,
    ids=[
        f"{i:02d}-{'ok' if ok else 'bad'}-{name or 'unchanged'}"
        for i, (_, ok, name) in enumerate(RECORD_CASES)
    ],
)
def test_task_record_invariants(
    task_record: TaskRecord, mutate: Mutate, accepted: bool, offending: str
) -> None:
    if accepted:
        replace(task_record, **mutate(task_record))
    else:
        with pytest.raises(ValueError, match=offending):
            replace(task_record, **mutate(task_record))


@pytest.mark.parametrize(
    "task_id",
    [
        "",
        "garbage",
        "not-a-task-id",
        "github:acme/payments-core",
        "github:acme/payments-core:x",
        "github:acme/payments-core:0",
        "github:payments-core:4821",
        None,
        4821,
    ],
)
def test_task_record_rejects_a_malformed_task_id(task_id: object) -> None:
    with pytest.raises(ValueError, match=r"^TaskRecord\.task_id "):
        make_task_record(task_id=task_id)


@pytest.mark.parametrize(
    "task_id",
    [
        "github:acme/payments-core:4821",
        "gitlab:platform/group/docs-site:12",
        "github:Acme/Payments-Core:12",  # case is preserved exactly
    ],
)
def test_task_record_accepts_a_well_formed_task_id(task_id: str) -> None:
    assert make_task_record(task_id=task_id).task_id == task_id


def test_difficulty_defaults_to_unlabelled() -> None:
    difficulty = Difficulty(size="m")
    assert difficulty.human_bucket is None
    assert difficulty.human_minutes is None
    assert difficulty.human_origin is None


@pytest.mark.parametrize("size", ["xs", "s", "m", "l", "xl"])
@pytest.mark.parametrize("origin", ["estimated", "measured"])
def test_difficulty_accepts_every_size_and_both_origins(
    size: Literal["xs", "s", "m", "l", "xl"], origin: Literal["estimated", "measured"]
) -> None:
    unlabelled = Difficulty(size=size)
    labelled = Difficulty(size=size, human_bucket="<15_min", human_minutes=10, human_origin=origin)
    assert unlabelled.human_origin is None
    assert labelled.human_minutes == 10


@pytest.mark.parametrize(
    ("values", "offending"),
    [
        ({"size": "xxl"}, "size"),
        ({"size": "S"}, "size"),
        ({"human_origin": "guessed"}, "human_origin"),
        ({"human_minutes": 30}, "human_origin"),  # a time value without its origin
        ({"human_origin": "measured"}, "human_minutes"),  # an origin without a time value
        ({"human_minutes": 0, "human_origin": "measured"}, "human_minutes"),
        ({"human_minutes": -1, "human_origin": "estimated"}, "human_minutes"),
    ],
)
def test_difficulty_rejects_inconsistent_labels(values: dict[str, object], offending: str) -> None:
    with pytest.raises(ValueError, match=offending):
        Difficulty(**{"size": "s", **values})  # type: ignore[arg-type]


# --- E8: verification tier and the reviewer-pruned list ------------------------------------------


def test_an_auto_tier_is_refused_on_a_waiting_or_refused_record() -> None:
    # `auto` means the machine admitted it: a record still waiting, or one a reviewer
    # refused, cannot carry it.
    with pytest.raises(ValueError, match="verification_tier"):
        make_task_record(
            admission_status=AdmissionStatus.PENDING_REVIEW,
            rejection_code=None,
            verification_tier=VerificationTier.AUTO,
        )
    with pytest.raises(ValueError, match="verification_tier"):
        make_task_record(
            admission_status=AdmissionStatus.REJECTED,
            rejection_code="review_rejected",
            verification_tier=VerificationTier.AUTO,
        )


def test_reviewed_pruned_tier_requires_a_prune_to_point_at() -> None:
    with pytest.raises(ValueError, match="verification_tier"):
        make_task_record(
            verification_tier=VerificationTier.REVIEWED_PRUNED,
            flake_pruned=False,
            review_pruned_tests=(),
        )


def test_reviewed_pruned_tier_accepts_either_prune_kind() -> None:
    flake = make_task_record(
        verification_tier=VerificationTier.REVIEWED_PRUNED,
        flake_pruned=True,
        flake_pruned_tests=("tests/test_n1.py::test_flaky",),
    )
    reviewer = make_task_record(
        verification_tier=VerificationTier.REVIEWED_PRUNED,
        fail_to_pass=("tests/test_refund.py::test_still_kept",),
        review_pruned_tests=("tests/test_refund.py::test_retry_twice",),
    )
    assert (flake.flake_pruned, reviewer.review_pruned_tests) == (
        True,
        ("tests/test_refund.py::test_retry_twice",),
    )


@pytest.mark.parametrize(
    "review_pruned",
    [
        ("tests/b.py::t", "tests/a.py::t"),  # not sorted
        ("tests/a.py::t", "tests/a.py::t"),  # a repeat
    ],
)
def test_the_reviewer_pruned_list_is_sorted_without_repeats(review_pruned: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="review_pruned_tests"):
        make_task_record(review_pruned_tests=review_pruned)


def test_the_reviewer_pruned_list_never_repeats_a_kept_f2p_test() -> None:
    with pytest.raises(ValueError, match="review_pruned_tests"):
        make_task_record(review_pruned_tests=("tests/test_refund.py::test_retry_twice",))
