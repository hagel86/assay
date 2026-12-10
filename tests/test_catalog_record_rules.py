"""The exact rules each catalog record type enforces, word for word.

Every check is driven with the input that trips it and its message is asserted in
full - the field it names, the rule it states and the value it blames - so a change
to any of the three fails here.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from conftest import CREATED, FIRST_COMMIT, MERGED, TICKET_CREATED, make_task_record
from test_catalog_records import DIGEST, gold_binary

from assay.catalog.records import (
    AdmissionStatus,
    Decision,
    Difficulty,
    EnvironmentRef,
    GateResults,
    Retirement,
    ReviewVerdict,
    SourceInfo,
    SourceRemoval,
    StatementEdit,
    StatementLeak,
    StatementRewriter,
    TaskRecord,
    TrackerInfo,
    VerificationTier,
    Watermark,
)
from assay.config.schema import RemovePolicy

NAIVE = datetime(2026, 11, 16, 15, 40)
DECIDED = datetime(2026, 11, 17, 6, 0, tzinfo=UTC)
EARLIER = datetime(2025, 11, 16, 15, 40, tzinfo=UTC)


def exact(message: str) -> re.Pattern[str]:
    """A match on the whole message, so no word of it can drift."""
    return re.compile("^" + re.escape(message) + "$")


def source_info(**overrides: object) -> SourceInfo:
    fields: dict[str, object] = {
        "source_id": "payments-core",
        "provider": "github",
        "host": "github.com",
        "owner": "acme",
        "repo": "payments-core",
        "pull_id": 4821,
        "base_commit": "3c1a2b4d5e6f708192a3b4c5d6e7f8091a2b3c4d",
        "merge_commit": "b77e1f2e3d4c5b6a7988070615243344a5b6c7d8",
        "created_at": CREATED,
        "merged_at": MERGED,
        "first_commit_at": FIRST_COMMIT,
    }
    fields.update(overrides)
    return SourceInfo(**fields)  # type: ignore[arg-type]


def tracker_info(**overrides: object) -> TrackerInfo:
    fields: dict[str, object] = {
        "kind": "jira",
        "host": "https://acme.atlassian.net",
        "ticket_id": "PAY-123",
        "ticket_created_at": TICKET_CREATED,
        "statement_source": "ticket",
        "link_sources": ("closing_reference",),
    }
    fields.update(overrides)
    return TrackerInfo(**fields)  # type: ignore[arg-type]


def environment_ref(**overrides: object) -> EnvironmentRef:
    fields: dict[str, object] = {
        "environment_id": "payments-core@3c1a",
        "image_digest": "sha256:" + "5c9d" * 16,
        "dockerfile_ref": None,
        "test_cmd": ("python", "-m", "pytest", "tests"),
        "log_parser": "pytest_json",
    }
    fields.update(overrides)
    return EnvironmentRef(**fields)  # type: ignore[arg-type]


def gates(**overrides: object) -> GateResults:
    fields: dict[str, object] = {
        "g1_oracle": True,
        "g2_pre_fix_failure": True,
        "g3_flake_runs": 3,
        "g4_exploit": "not_run",
        "leak_flags": (),
        "redactions": 0,
    }
    fields.update(overrides)
    return GateResults(**fields)  # type: ignore[arg-type]


def watermark(**overrides: object) -> Watermark:
    fields: dict[str, object] = {"last_merged_at": MERGED, "last_pull_number": 4821}
    fields.update(overrides)
    return Watermark(**fields)  # type: ignore[arg-type]


def decision(**overrides: object) -> Decision:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4822",
        "source_id": "payments-core",
        "outcome": "skipped",
        "code": "no_statement",
        "stage": "validate",
        "duplicate_of": None,
        "collector_version": "0.1.0",
        "config_hash": "sha256:" + "aa02" * 16,
        "decided_at": DECIDED,
    }
    fields.update(overrides)
    return Decision(**fields)  # type: ignore[arg-type]


def review_verdict(**overrides: object) -> ReviewVerdict:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4821",
        "reviewer": "maya",
        "verdict": "approve",
        "reasons": ("The flake was gone on a retry.",),
        "pruned_tests": ("tests/test_refund.py::test_flaky",),
        "decided_at": DECIDED,
    }
    fields.update(overrides)
    return ReviewVerdict(**fields)  # type: ignore[arg-type]


def retirement(**overrides: object) -> Retirement:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4821",
        "retired_by": "ops",
        "reason": "the source asked for its content back",
        "retired_at": DECIDED,
    }
    fields.update(overrides)
    return Retirement(**fields)  # type: ignore[arg-type]


def source_removal(**overrides: object) -> SourceRemoval:
    fields: dict[str, object] = {
        "source_id": "payments-core",
        "policy": RemovePolicy.RETIRE,
        "removed_by": "ops",
        "removed_at": DECIDED,
        "retired": ("github:acme/payments-core:4821",),
        "cancelled": ("github:acme/payments-core:4820",),
        "marked": 2,
    }
    fields.update(overrides)
    return SourceRemoval(**fields)  # type: ignore[arg-type]


LEAK = StatementLeak("gold_path", "src/limiter.py")
REWRITER = StatementRewriter("rewriter --model small", "rewriter 2.1.0")


def checked_record(**overrides: object) -> TaskRecord:
    """A record whose pull's own text stood in for the ticket statement."""
    fields: dict[str, object] = {
        "tracker": tracker_info(
            statement_source="pull_request",
            ticket_id=None,
            ticket_created_at=None,
            statement_checked=True,
        ),
    }
    fields.update(overrides)
    return make_task_record(**fields)


class _Shred:
    """A policy-shaped value no removal policy names."""

    value = "shred"


# --- SourceInfo ------------------------------------------------------------------------


def test_a_source_pull_id_must_be_positive() -> None:
    with pytest.raises(ValueError, match=exact("SourceInfo.pull_id must be > 0, got 0")):
        source_info(pull_id=0)


def test_a_source_pull_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"SourceInfo.created_at must be timezone-aware (ISO-8601 with an offset), got {NAIVE!r}"
        ),
    ):
        source_info(created_at=NAIVE)


def test_a_source_merge_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"SourceInfo.merged_at must be timezone-aware (ISO-8601 with an offset), got {NAIVE!r}"
        ),
    ):
        source_info(merged_at=NAIVE)


def test_a_source_first_commit_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "SourceInfo.first_commit_at must be timezone-aware (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        source_info(first_commit_at=NAIVE)


def test_a_source_without_a_first_commit_is_accepted() -> None:
    assert source_info(first_commit_at=None).first_commit_at is None


# --- TrackerInfo -----------------------------------------------------------------------


def test_a_tracker_statement_source_must_be_a_ticket_or_the_pull() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TrackerInfo.statement_source must be one of 'ticket', 'pull_request', got 'commit'"
        ),
    ):
        tracker_info(statement_source="commit")


def test_a_tracker_ticket_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TrackerInfo.ticket_created_at must be timezone-aware"
            " (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        tracker_info(ticket_created_at=NAIVE)


def test_a_checked_tracker_statement_is_only_the_pulls_own_text() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TrackerInfo.statement_checked must be set only on a statement"
            " the pull's own text stood for, got 'ticket'"
        ),
    ):
        tracker_info(statement_checked=True)


# --- StatementLeak ---------------------------------------------------------------------


def test_a_leak_kind_is_one_the_leak_detector_names() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "StatementLeak.kind must be one of 'code_block', 'diff_hunk', 'gold_line',"
            " 'new_identifier', 'gold_path', got 'diff'"
        ),
    ):
        StatementLeak("diff", "the hunk's header line")


def test_a_leak_detail_says_what_the_statement_shows() -> None:
    with pytest.raises(
        ValueError,
        match=exact("StatementLeak.detail must say what the statement shows, got '   '"),
    ):
        StatementLeak("code_block", "   ")


# --- StatementRewriter -----------------------------------------------------------------


def test_a_rewriter_names_its_command() -> None:
    with pytest.raises(
        ValueError,
        match=exact("StatementRewriter.command must be a non-empty string, got ''"),
    ):
        StatementRewriter("", "rewriter 2.1.0")


def test_a_rewriter_names_its_version() -> None:
    with pytest.raises(
        ValueError,
        match=exact("StatementRewriter.version must be a non-empty string, got ''"),
    ):
        StatementRewriter("rewriter --model small", "")


# --- EnvironmentRef --------------------------------------------------------------------


def test_an_environment_image_must_be_a_sha256_digest() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "EnvironmentRef.image_digest must be a sha256:<64 hex digits> reference,"
            " got 'payments-core:latest'"
        ),
    ):
        environment_ref(image_digest="payments-core:latest")


# --- GateResults -----------------------------------------------------------------------


def test_a_gate_exploit_result_must_be_one_of_the_named_outcomes() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "GateResults.g4_exploit must be one of 'pass', 'fail', 'not_run', got 'skipped'"
        ),
    ):
        gates(g4_exploit="skipped")


def test_a_gate_flake_run_count_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match=exact("GateResults.g3_flake_runs must be >= 0, got -1")):
        gates(g3_flake_runs=-1)


def test_a_gate_redaction_count_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match=exact("GateResults.redactions must be >= 0, got -1")):
        gates(redactions=-1)


# --- Difficulty ------------------------------------------------------------------------


def test_a_difficulty_size_must_be_one_of_the_named_sizes() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Difficulty.size must be one of 'xs', 's', 'm', 'l', 'xl', got 'xxl'"),
    ):
        Difficulty(size="xxl")  # type: ignore[arg-type]


def test_a_difficulty_origin_must_be_estimated_or_measured() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Difficulty.human_origin must be one of 'estimated', 'measured', got 'guessed'"
        ),
    ):
        Difficulty(
            size="s",
            human_bucket="15_min_1_h",
            human_minutes=30,
            human_origin="guessed",  # type: ignore[arg-type]
        )


def test_a_difficulty_minutes_value_names_its_origin() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Difficulty.human_origin must be set when human_minutes is set, got None"),
    ):
        Difficulty(size="s", human_minutes=30)


def test_a_difficulty_minutes_value_must_be_positive() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Difficulty.human_minutes must be > 0, got 0"),
    ):
        Difficulty(size="s", human_bucket="15_min_1_h", human_minutes=0, human_origin="measured")


def test_a_difficulty_minutes_value_of_one_is_accepted() -> None:
    labelled = Difficulty(
        size="s", human_bucket="<15_min", human_minutes=1, human_origin="measured"
    )
    assert labelled.human_minutes == 1


def test_a_difficulty_origin_names_a_minutes_value() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Difficulty.human_minutes must be set when human_origin is set, got None"),
    ):
        Difficulty(size="s", human_bucket="15_min_1_h", human_origin="measured")


# --- Watermark ------------------------------------------------------------------------


def test_a_watermark_pull_number_must_not_be_negative() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Watermark.last_pull_number must be >= 0, got -1"),
    ):
        watermark(last_pull_number=-1)


def test_a_watermark_merge_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Watermark.last_merged_at must be timezone-aware (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        watermark(last_merged_at=NAIVE)


# --- GoldBinary -----------------------------------------------------------------------


def test_a_gold_binary_path_cannot_leave_the_tree() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "GoldBinary.path must be a relative path with no '..' component, got '/etc/escape.png'"
        ),
    ):
        gold_binary(path="/etc/escape.png")


def test_a_deleted_gold_binary_keeps_no_digest() -> None:
    with pytest.raises(
        ValueError,
        match=exact(f"GoldBinary.sha256 must be None for a deleted entry, got {DIGEST!r}"),
    ):
        gold_binary(status="deleted", sha256=DIGEST, size=0, mode="")


def test_a_deleted_gold_binary_has_no_size() -> None:
    with pytest.raises(
        ValueError,
        match=exact("GoldBinary.size must be 0 for a deleted entry, got 4"),
    ):
        gold_binary(status="deleted", sha256=None, size=4, mode="")


def test_a_deleted_gold_binary_has_no_mode() -> None:
    with pytest.raises(
        ValueError,
        match=exact("GoldBinary.mode must be empty for a deleted entry, got '100644'"),
    ):
        gold_binary(status="deleted", sha256=None, size=0, mode="100644")


def test_a_kept_gold_binary_mode_is_a_regular_or_executable_blob() -> None:
    with pytest.raises(
        ValueError,
        match=exact("GoldBinary.mode must be 100644 or 100755, got '120000'"),
    ):
        gold_binary(mode="120000")


def test_a_kept_gold_binary_stores_its_digest() -> None:
    with pytest.raises(
        ValueError,
        match=exact("GoldBinary.sha256 must be set for a kept entry, got None"),
    ):
        gold_binary(sha256=None)


def test_a_kept_gold_binary_digest_is_a_sha256_reference() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"GoldBinary.sha256 must be a sha256:<64 hex digits> reference, got {'cafe' * 16!r}"
        ),
    ):
        gold_binary(sha256="cafe" * 16)


# --- TaskRecord -----------------------------------------------------------------------


def test_the_test_lists_must_carry_at_least_one_fail_to_pass_test() -> None:
    with pytest.raises(
        ValueError,
        match=exact("TaskRecord.fail_to_pass must contain at least one test id, got ()"),
    ):
        replace(make_task_record(), fail_to_pass=())


def test_an_admission_status_must_be_a_member_of_the_lifecycle() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.admission_status must be an AdmissionStatus member, got 'admitted'"
        ),
    ):
        replace(make_task_record(), admission_status="admitted")  # type: ignore[arg-type]


def test_a_rejected_record_names_its_rejection_code() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.rejection_code must be set when admission_status is rejected, got ''"
        ),
    ):
        replace(make_task_record(), admission_status=AdmissionStatus.REJECTED, rejection_code="")


def test_a_flake_pruned_record_names_the_dropped_tests() -> None:
    with pytest.raises(
        ValueError,
        match=exact("TaskRecord.flake_pruned_tests must be set when flake_pruned is set, got ()"),
    ):
        replace(make_task_record(), flake_pruned=True, flake_pruned_tests=())


def test_a_flake_pruned_list_is_sorted() -> None:
    dropped = ("tests/test_a.py::test_z", "tests/test_a.py::test_b")
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.flake_pruned_tests must be sorted when flake_pruned is set,"
            f" got {dropped!r}"
        ),
    ):
        replace(make_task_record(), flake_pruned=True, flake_pruned_tests=dropped)


def test_an_unpruned_record_carries_no_dropped_tests() -> None:
    dropped = ("tests/test_a.py::test_b",)
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.flake_pruned_tests must be empty when flake_pruned is not set,"
            f" got {dropped!r}"
        ),
    ):
        replace(make_task_record(), flake_pruned=False, flake_pruned_tests=dropped)


def test_statement_leaks_are_sorted_by_kind_and_detail() -> None:
    leaks = (LEAK, replace(LEAK, detail="src/agent.py"))
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.statement_leaks must be sorted by kind and detail,"
            f" without repeats, got {leaks!r}"
        ),
    ):
        checked_record(statement_leaks=leaks, gates=gates(leak_flags=("gold_path",)))


def test_statement_leaks_name_exactly_the_flagged_kinds() -> None:
    leaks = (LEAK,)
    flags = ("code_block",)
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.statement_leaks must name exactly the leak kinds the leak flags"
            f" name, got {(leaks, flags)!r}"
        ),
    ):
        checked_record(statement_leaks=leaks, gates=gates(leak_flags=flags))


def test_an_original_statement_ref_is_a_sha256_reference() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.original_statement_ref must be a sha256:<64 hex digits> reference,"
            " got 'the pull text'"
        ),
    ):
        checked_record(original_statement_ref="the pull text", statement_rewriter=REWRITER)


def test_a_rewriter_is_set_exactly_when_the_original_statement_is() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.statement_rewriter must be set exactly when original_statement_ref"
            f" is, got {REWRITER!r}"
        ),
    ):
        checked_record(statement_rewriter=REWRITER)


def test_an_original_statement_needs_its_rewriter() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.statement_rewriter must be set exactly when original_statement_ref"
            " is, got None"
        ),
    ):
        checked_record(original_statement_ref="sha256:" + "cc01" * 16)


def test_statement_leaks_needs_a_statement_the_collector_read() -> None:
    leaks = (LEAK,)
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.statement_leaks must be kept only on a record whose statement"
            f" was checked for the fix, got {leaks!r}"
        ),
    ):
        make_task_record(statement_leaks=leaks, gates=gates(leak_flags=("gold_path",)))


def test_gold_paths_are_sorted_without_repeats() -> None:
    paths = ("src/limiter.py", "src/agent.py")
    with pytest.raises(
        ValueError,
        match=exact(f"TaskRecord.gold_paths must be sorted, without repeats, got {paths!r}"),
    ):
        checked_record(gold_paths=paths)


def test_fix_identifiers_are_sorted_without_repeats() -> None:
    names = ("refund_amount", "drain_queue")
    with pytest.raises(
        ValueError,
        match=exact(f"TaskRecord.fix_identifiers must be sorted, without repeats, got {names!r}"),
    ):
        checked_record(fix_identifiers=names)


def test_a_gold_path_is_not_blank() -> None:
    with pytest.raises(
        ValueError,
        match=exact("TaskRecord.gold_paths must hold no path that is blank, got '   '"),
    ):
        checked_record(gold_paths=("   ",))


def test_a_gold_path_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(
        ValueError,
        match=exact("TaskRecord.gold_paths must hold no path that is blank, got 5"),
    ):
        checked_record(gold_paths=(5,))


def test_a_gold_path_of_four_x_characters_is_accepted() -> None:
    record = checked_record(gold_paths=("XXXX",))
    assert record.gold_paths == ("XXXX",)


def test_a_fix_identifier_is_an_identifier() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.fix_identifiers must hold identifiers: a letter or an underscore,"
            " then letters, digits and underscores, got '1st'"
        ),
    ):
        checked_record(fix_identifiers=("1st",))


def test_a_fix_identifier_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.fix_identifiers must hold identifiers: a letter or an underscore,"
            " then letters, digits and underscores, got 5"
        ),
    ):
        checked_record(fix_identifiers=(5,))


def test_a_reviewer_pruned_list_is_sorted_without_repeats() -> None:
    pruned = ("tests/b.py::t", "tests/a.py::t")
    with pytest.raises(
        ValueError,
        match=exact(
            f"TaskRecord.review_pruned_tests must be sorted, without repeats, got {pruned!r}"
        ),
    ):
        make_task_record(review_pruned_tests=pruned)


def test_a_reviewer_pruned_test_is_not_kept_on_the_fail_to_pass_list() -> None:
    pruned = ("tests/test_refund.py::test_retry_twice",)
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.review_pruned_tests must not repeat a fail-to-pass test"
            f" the list still keeps, got {pruned!r}"
        ),
    ):
        make_task_record(review_pruned_tests=pruned)


def test_the_reviewed_pruned_tier_names_a_prune_that_happened() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.verification_tier must be reviewed_pruned only when a prune"
            f" happened, got {VerificationTier.REVIEWED_PRUNED!r}"
        ),
    ):
        make_task_record(
            verification_tier=VerificationTier.REVIEWED_PRUNED,
            flake_pruned=False,
            review_pruned_tests=(),
        )


def test_the_auto_tier_is_only_for_a_record_the_machine_admitted() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "TaskRecord.verification_tier must be auto only on an admitted record,"
            f" not one waiting or refused, got {AdmissionStatus.PENDING_REVIEW!r}"
        ),
    ):
        make_task_record(
            admission_status=AdmissionStatus.PENDING_REVIEW,
            rejection_code=None,
            verification_tier=VerificationTier.AUTO,
        )


def test_a_record_retire_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"TaskRecord.retired_at must be timezone-aware (ISO-8601 with an offset), got {NAIVE!r}"
        ),
    ):
        replace(make_task_record(), retired_at=NAIVE)


def test_a_record_update_never_precedes_its_collection() -> None:
    with pytest.raises(
        ValueError,
        match=exact(f"TaskRecord.updated_at must be >= collected_at, got {EARLIER!r}"),
    ):
        replace(make_task_record(), updated_at=EARLIER)


# --- Decision -------------------------------------------------------------------------


def test_a_decision_task_id_is_a_task_id() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.task_id must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'garbage'"
        ),
    ):
        decision(task_id="garbage")


def test_a_decision_names_its_source() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Decision.source_id must be a non-empty string, got ''"),
    ):
        decision(source_id="")


def test_a_decision_config_hash_is_a_sha256_reference() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Decision.config_hash must be a sha256:<64 hex digits> reference, got 'aa02'"),
    ):
        decision(config_hash="aa02")


def test_a_decision_stage_is_one_the_pipeline_uses() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.stage must be one of 'gate', 'merge_base', 'split',"
            " 'statement', 'validate', 'dedup', got 'review'"
        ),
    ):
        decision(stage="review")


def test_a_decision_outcome_is_skip_reject_or_duplicate() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.outcome must be one of 'skipped', 'rejected', 'duplicate', got 'forwarded'"
        ),
    ):
        decision(outcome="forwarded")


def test_a_decision_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"Decision.decided_at must be timezone-aware (ISO-8601 with an offset), got {NAIVE!r}"
        ),
    ):
        decision(decided_at=NAIVE)


def test_a_duplicate_decision_names_what_it_repeats() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Decision.duplicate_of must be set when outcome is duplicate, got None"),
    ):
        decision(outcome="duplicate", code="duplicate", stage="dedup", duplicate_of=None)


def test_a_duplicate_decision_names_a_task_id() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.duplicate_of must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'garbage'"
        ),
    ):
        decision(outcome="duplicate", code="duplicate", stage="dedup", duplicate_of="garbage")


def test_a_duplicate_decision_names_another_task() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.duplicate_of must name another task, not the decision's own,"
            " got 'github:acme/payments-core:4822'"
        ),
    ):
        decision(
            outcome="duplicate",
            code="duplicate",
            stage="dedup",
            duplicate_of="github:acme/payments-core:4822",
        )


def test_a_decision_that_is_not_a_duplicate_names_no_other_task() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Decision.duplicate_of must be None unless outcome is duplicate,"
            " got 'github:acme/payments-core:4821'"
        ),
    ):
        decision(duplicate_of="github:acme/payments-core:4821")


def test_a_duplicate_decision_that_names_an_older_task_is_accepted() -> None:
    explained = decision(
        outcome="duplicate",
        code="duplicate",
        stage="dedup",
        duplicate_of="github:acme/payments-core:4821",
    )
    assert explained.duplicate_of == "github:acme/payments-core:4821"


# --- ReviewVerdict --------------------------------------------------------------------


def test_a_verdict_task_id_is_a_task_id() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "ReviewVerdict.task_id must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'nope'"
        ),
    ):
        review_verdict(task_id="nope")


def test_a_verdict_names_its_reviewer() -> None:
    with pytest.raises(
        ValueError,
        match=exact("ReviewVerdict.reviewer must be a non-empty string, got ''"),
    ):
        review_verdict(reviewer="")


def test_a_verdict_is_one_of_the_recorded_verdicts() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "ReviewVerdict.verdict must be one of 'approve', 'reject',"
            " 'request_changes', got 'defer'"
        ),
    ):
        review_verdict(verdict="defer")


def test_every_verdict_reason_is_a_non_empty_string() -> None:
    with pytest.raises(
        ValueError,
        match=exact("ReviewVerdict.reasons must be a non-empty string, got ''"),
    ):
        review_verdict(reasons=("A real note.", ""))


def test_a_verdict_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "ReviewVerdict.decided_at must be timezone-aware (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        review_verdict(decided_at=NAIVE)


@pytest.mark.parametrize("verdict", ["reject", "request_changes"])
def test_only_an_approval_prunes_tests(verdict: str) -> None:
    pruned = ("tests/test_refund.py::test_flaky",)
    with pytest.raises(
        ValueError,
        match=exact(
            "ReviewVerdict.pruned_tests must be empty unless the verdict is approve,"
            f" got {pruned!r}"
        ),
    ):
        review_verdict(verdict=verdict, reasons=("This one still flakes.",), pruned_tests=pruned)


def test_an_approval_may_prune_tests() -> None:
    signed = review_verdict()
    assert signed.pruned_tests == ("tests/test_refund.py::test_flaky",)


# --- Retirement -----------------------------------------------------------------------


def test_a_retirement_task_id_is_a_task_id() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "Retirement.task_id must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'gone'"
        ),
    ):
        retirement(task_id="gone")


def test_a_retirement_names_who_retired_it() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Retirement.retired_by must be a non-empty string, got ''"),
    ):
        retirement(retired_by="")


def test_a_retirement_says_why() -> None:
    with pytest.raises(
        ValueError,
        match=exact("Retirement.reason must be a non-empty string, got ''"),
    ):
        retirement(reason="")


def test_a_retirement_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            f"Retirement.retired_at must be timezone-aware (ISO-8601 with an offset), got {NAIVE!r}"
        ),
    ):
        retirement(retired_at=NAIVE)


# --- StatementEdit -------------------------------------------------------------------------


def statement_edit(**overrides: object) -> StatementEdit:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4821",
        "reviewer": "maya",
        "reason": "The statement showed the fix.",
        "old_ref": "sha256:" + "a1b2" * 16,
        "new_ref": "sha256:" + "c3d4" * 16,
        "decided_at": DECIDED,
    }
    fields.update(overrides)
    return StatementEdit(**fields)  # type: ignore[arg-type]


def test_an_edit_task_id_is_a_task_id() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "StatementEdit.task_id must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'gone'"
        ),
    ):
        statement_edit(task_id="gone")


def test_an_edit_names_who_made_it() -> None:
    with pytest.raises(
        ValueError,
        match=exact("StatementEdit.reviewer must be a non-empty string, got ''"),
    ):
        statement_edit(reviewer="")


def test_an_edit_says_why() -> None:
    with pytest.raises(
        ValueError,
        match=exact("StatementEdit.reason must be a non-empty string, got ''"),
    ):
        statement_edit(reason="")


@pytest.mark.parametrize("field", ["old_ref", "new_ref"])
def test_an_edit_names_the_blob_before_it_and_the_blob_after_it(field: str) -> None:
    with pytest.raises(
        ValueError,
        match=exact(f"StatementEdit.{field} must be a sha256:<64 hex digits> reference, got 'x'"),
    ):
        statement_edit(**{field: "x"})


def test_an_edit_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "StatementEdit.decided_at must be timezone-aware (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        statement_edit(decided_at=NAIVE)


# --- SourceRemoval --------------------------------------------------------------------


def test_a_removal_policy_is_one_the_catalog_names() -> None:
    with pytest.raises(
        ValueError,
        match=exact("SourceRemoval must be one of 'keep', 'retire', 'purge', got 'shred'"),
    ):
        source_removal(policy=_Shred())


def test_a_removal_names_its_source() -> None:
    with pytest.raises(
        ValueError,
        match=exact("SourceRemoval.source_id must be a non-empty string, got ''"),
    ):
        source_removal(source_id="")


def test_a_removal_names_who_removed_it() -> None:
    with pytest.raises(
        ValueError,
        match=exact("SourceRemoval.removed_by must be a non-empty string, got ''"),
    ):
        source_removal(removed_by="")


def test_a_removal_time_must_be_timezone_aware() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "SourceRemoval.removed_at must be timezone-aware (ISO-8601 with an offset),"
            f" got {NAIVE!r}"
        ),
    ):
        source_removal(removed_at=NAIVE)


def test_a_removal_task_list_holds_task_ids() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "SourceRemoval.retired must be a '{provider}:{owner}/{repo}:{pull_number}'"
            " task id, got 'gone'"
        ),
    ):
        source_removal(retired=("github:acme/payments-core:4821", "gone"))


def test_a_removal_marked_count_must_not_be_negative() -> None:
    with pytest.raises(
        ValueError,
        match=exact("SourceRemoval.marked must be >= 0, got -1"),
    ):
        source_removal(marked=-1)


def test_a_removal_row_keeps_what_the_removal_did() -> None:
    row = source_removal()
    assert (row.policy, row.retired, row.cancelled, row.marked) == (
        RemovePolicy.RETIRE,
        ("github:acme/payments-core:4821",),
        ("github:acme/payments-core:4820",),
        2,
    )
