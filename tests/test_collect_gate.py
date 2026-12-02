"""The metadata gate: the criteria that need no diff, and the criteria that need the
changed files (COLLECTOR 5.1)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from assay.collect.gate import diff_code, metadata_code
from assay.config.schema import (
    ConfigError,
    EnvironmentConfig,
    IssueTrackerConfig,
    PathFilters,
    SourceConfig,
)
from assay.sources.base import PatchFile, PullRequest

BASE_SHA = "3c1a2b4d" * 5
HEAD_SHA = "9d8c7b6a" * 5
MERGE_SHA = "b77e1f2e" * 5
CREATED = datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
MERGED = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
WHERE = "sources[payments-core].issue_tracker.type"


def make_source(**overrides: object) -> SourceConfig:
    source = SourceConfig(
        id="payments-core",
        provider="github",
        repo="acme/payments-core",
        visibility="private",
        tenant="acme",
        default_branch="main",
        issue_tracker=IssueTrackerConfig(type="jira"),
        environment=EnvironmentConfig(),
    )
    return replace(source, **overrides)  # type: ignore[arg-type]


def make_pull(number: int = 7, **overrides: object) -> PullRequest:
    fields: dict[str, object] = {
        "number": number,
        "title": "Retry a timed-out refund",
        "body": "PAY-12",
        "head_ref": "fix/refund",
        "base_ref": "main",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "merge_commit_sha": MERGE_SHA,
        "created_at": CREATED,
        "updated_at": MERGED,
        "merged_at": MERGED + timedelta(minutes=number),
        "is_merged": True,
    }
    fields.update(overrides)
    return PullRequest(**fields)  # type: ignore[arg-type]


def make_file(path: str) -> PatchFile:
    return PatchFile(path, "modified", "41ab" * 5, "7d10" * 5, False, "@@ -1 +1 @@\n-a\n+b\n")


CODE = make_file("src/refunds.py")
TEST = make_file("tests/test_refunds.py")


def linked(pull: PullRequest) -> Sequence[str]:
    return ("PAY-12",)


def unlinked(pull: PullRequest) -> Sequence[str]:
    return ()


def raised(action: Callable[[], object]) -> BaseException | None:
    """What ``action`` raised, so a missing error shows as a failed assertion."""
    try:
        action()
    except Exception as error:
        return error
    return None


# --- metadata_code: the criteria that need no diff ---


def test_a_merged_pull_on_the_default_branch_with_a_ticket_passes() -> None:
    assert metadata_code(make_pull(), make_source(), linked) is None


def test_an_unmerged_pull_is_not_merged() -> None:
    pull = make_pull(merged_at=None, is_merged=False, merge_commit_sha=None)

    assert metadata_code(pull, make_source(), linked) == "not_merged"


def test_a_pull_into_another_branch_is_a_merge_target_reject() -> None:
    pull = make_pull(base_ref="release/1.x")

    assert metadata_code(pull, make_source(), linked) == "merge_target"


def test_a_branch_named_in_merge_targets_passes() -> None:
    pull = make_pull(base_ref="release/1.x")
    source = make_source(merge_targets=("release/1.x", "release/2.x"))

    assert metadata_code(pull, source, linked) is None
    assert metadata_code(make_pull(base_ref="release/3.x"), source, linked) == "merge_target"


def test_the_default_branch_still_passes_when_merge_targets_is_set() -> None:
    assert metadata_code(make_pull(), make_source(merge_targets=("release/1.x",)), linked) is None


def test_a_pull_with_no_linked_ticket_is_rejected() -> None:
    assert metadata_code(make_pull(), make_source(), unlinked) == "no_linked_ticket"


def test_a_tracked_source_with_no_linker_is_a_config_error_once_the_gate_reaches_tickets() -> None:
    outcome = raised(lambda: metadata_code(make_pull(), make_source()))

    assert type(outcome) is ConfigError, repr(outcome)
    assert outcome.problems == (f"{WHERE}: 'jira' needs a ticket linker, and none was given",)


@pytest.mark.parametrize(
    ("pull", "source", "code"),
    [
        (
            make_pull(merged_at=None, is_merged=False, merge_commit_sha=None),
            make_source(),
            "not_merged",
        ),
        (make_pull(base_ref="dev"), make_source(), "merge_target"),
        (make_pull(), make_source(cutoff_date=date(2026, 12, 1)), "before_cutoff"),
    ],
    ids=["not_merged", "merge_target", "before_cutoff"],
)
def test_an_earlier_criterion_rejects_before_a_missing_linker_is_noticed(
    pull: PullRequest, source: SourceConfig, code: str
) -> None:
    assert metadata_code(pull, source) == code


def test_not_merged_is_checked_before_every_other_criterion() -> None:
    pull = make_pull(base_ref="dev", merged_at=None, is_merged=False, merge_commit_sha=None)
    source = make_source(cutoff_date=date(2026, 12, 1))

    assert metadata_code(pull, source, unlinked) == "not_merged"


def test_the_linker_is_asked_about_the_pull() -> None:
    asked: list[int] = []

    def linker(pull: PullRequest) -> Sequence[str]:
        asked.append(pull.number)
        return ("PAY-1",)

    metadata_code(make_pull(31), make_source(), linker)

    assert asked == [31]


def test_the_none_tracker_needs_no_ticket() -> None:
    source = make_source(issue_tracker=IssueTrackerConfig(type="none"))

    assert metadata_code(make_pull(), source) is None
    assert metadata_code(make_pull(), source, unlinked) is None


def test_a_merge_before_the_cutoff_midnight_utc_is_rejected() -> None:
    source = make_source(cutoff_date=date(2026, 11, 16))
    day_before = make_pull(merged_at=datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC))

    assert metadata_code(day_before, source, linked) == "before_cutoff"


def test_a_merge_at_the_cutoff_midnight_utc_is_kept() -> None:
    source = make_source(cutoff_date=date(2026, 11, 16))
    midnight = make_pull(merged_at=datetime(2026, 11, 16, 0, 0, 0, tzinfo=UTC))

    assert metadata_code(midnight, source, linked) is None


def test_the_cutoff_is_compared_in_utc_whatever_the_zone_of_merged_at() -> None:
    source = make_source(cutoff_date=date(2026, 11, 16))
    west = timezone(timedelta(hours=-7))
    kept = make_pull(merged_at=datetime(2026, 11, 15, 17, 0, 0, tzinfo=west))  # 00:00 UTC
    rejected = make_pull(merged_at=datetime(2026, 11, 15, 16, 59, 59, tzinfo=west))

    assert metadata_code(kept, source, linked) is None
    assert metadata_code(rejected, source, linked) == "before_cutoff"


def test_no_cutoff_means_no_before_cutoff_reject() -> None:
    old = make_pull(merged_at=datetime(2001, 1, 1, tzinfo=UTC))

    assert metadata_code(old, make_source(cutoff_date=None), linked) is None


def test_a_merge_target_reject_beats_a_cutoff_reject() -> None:
    source = make_source(cutoff_date=date(2026, 12, 1))
    pull = make_pull(base_ref="release/1.x")

    assert metadata_code(pull, source, linked) == "merge_target"


def test_a_cutoff_reject_beats_a_missing_ticket() -> None:
    source = make_source(cutoff_date=date(2026, 12, 1))

    assert metadata_code(make_pull(), source, unlinked) == "before_cutoff"


def test_the_ticket_linker_is_not_asked_when_an_earlier_criterion_rejects() -> None:
    asked: list[int] = []

    def linker(pull: PullRequest) -> Sequence[str]:
        asked.append(pull.number)
        return ("PAY-1",)

    metadata_code(make_pull(base_ref="release/1.x"), make_source(), linker)
    metadata_code(make_pull(), make_source(cutoff_date=date(2026, 12, 1)), linker)

    assert asked == []


# --- diff_code: the criteria that need the changed files ---


def test_a_diff_with_a_test_file_and_no_filters_passes() -> None:
    assert diff_code([CODE, TEST], make_source()) is None


def test_a_diff_with_no_test_file_is_a_no_test_change() -> None:
    assert diff_code([CODE], make_source()) == "no_test_change"
    assert diff_code([], make_source()) == "no_test_change"


def test_a_contest_path_is_not_a_test_change() -> None:
    assert diff_code([make_file("contest/a.py")], make_source()) == "no_test_change"


def test_configured_test_paths_decide_what_a_test_change_is() -> None:
    source = make_source(test_paths=("spec/**",))

    assert diff_code([CODE, make_file("spec/a.rb")], source) is None
    assert diff_code([CODE, TEST], source) == "no_test_change"


def test_a_path_outside_include_is_path_filtered() -> None:
    source = make_source(paths=PathFilters(include=("src/**", "tests/**")))

    assert diff_code([CODE, TEST], source) is None
    assert diff_code([CODE, TEST, make_file("docs/a.md")], source) == "path_filtered"


def test_a_path_under_exclude_is_path_filtered() -> None:
    source = make_source(paths=PathFilters(exclude=("**/vendor/**",)))

    assert diff_code([CODE, TEST], source) is None
    assert diff_code([CODE, TEST, make_file("src/vendor/x.py")], source) == "path_filtered"


def test_include_filters_test_files_as_well_as_code_files() -> None:
    source = make_source(paths=PathFilters(include=("src/**",)))

    assert diff_code([CODE, TEST], source) == "path_filtered"


def test_exclude_filters_test_files_as_well_as_code_files() -> None:
    source = make_source(paths=PathFilters(exclude=("tests/**",)))

    assert diff_code([CODE, TEST], source) == "path_filtered"


def test_a_path_matching_any_one_exclude_pattern_is_path_filtered() -> None:
    source = make_source(paths=PathFilters(exclude=("docs/**", "**/vendor/**")))

    assert diff_code([CODE, TEST, make_file("a/vendor/x.py")], source) == "path_filtered"
    assert diff_code([CODE, TEST, make_file("docs/a.md")], source) == "path_filtered"


def test_a_path_under_any_one_include_pattern_is_kept() -> None:
    source = make_source(paths=PathFilters(include=("docs/**", "src/**", "tests/**")))

    assert diff_code([CODE, TEST], source) is None


def test_include_and_exclude_apply_together() -> None:
    source = make_source(paths=PathFilters(include=("src/**", "tests/**"), exclude=("src/gen/**",)))

    assert diff_code([CODE, TEST], source) is None
    assert diff_code([CODE, TEST, make_file("src/gen/a.py")], source) == "path_filtered"


def test_a_missing_test_change_is_reported_before_a_path_filter() -> None:
    source = make_source(paths=PathFilters(exclude=("src/**",)))

    assert diff_code([CODE], source) == "no_test_change"

