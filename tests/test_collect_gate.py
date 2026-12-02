"""The metadata gate and the skip set (COLLECTOR 5.1, 5.8)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import make_task_record

from assay.catalog.records import AdmissionStatus, TaskRecord, Watermark
from assay.catalog.store import FileCatalog, Stamp
from assay.collect.gate import Selection, diff_code, metadata_code, select_candidates
from assay.config.schema import (
    ConfigError,
    EnvironmentConfig,
    IssueTrackerConfig,
    PathFilters,
    SourceConfig,
)
from assay.sources.base import MergeBase, PatchFile, PullRequest
from assay.testing import FakeSource

BASE_SHA = "3c1a2b4d" * 5
HEAD_SHA = "9d8c7b6a" * 5
MERGE_SHA = "b77e1f2e" * 5
CREATED = datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
MERGED = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
STAMP = Stamp("1.9.0+sha.7d3f2aa", "sha256:" + hashlib.sha256(b"config").hexdigest())
WHERE = "sources[payments-core].issue_tracker.type"
MERGE = MergeBase(BASE_SHA, (MERGE_SHA,), BASE_SHA, "merge")
UNKNOWN = MergeBase(None, (), BASE_SHA, "unknown")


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


# --- select_candidates ---


def seeded(*pulls: PullRequest, files: Sequence[PatchFile] = (CODE, TEST)) -> FakeSource:
    provider = FakeSource()
    for pull in pulls:
        provider.add_pull(pull, files=files, merge_base=MERGE)
    return provider


def fetched(provider: FakeSource, *names: str) -> list[tuple[str, ...]]:
    return [call for call in provider.calls if call[0] in names]


def select(
    provider: FakeSource,
    catalog: FileCatalog,
    source: SourceConfig | None = None,
) -> Selection:
    return select_candidates(
        source or make_source(), provider, catalog, stamp=STAMP, linked_tickets=linked
    )


def with_status(task_id: str, status: AdmissionStatus) -> TaskRecord:
    record = make_task_record()
    return replace(
        record,
        task_id=task_id,
        source=replace(record.source, source_id="payments-core"),
        admission_status=status,
        rejection_code="gate_failed" if status is AdmissionStatus.REJECTED else None,
    )


def test_passing_pulls_become_candidates_in_listing_order(tmp_path: Path) -> None:
    provider = seeded(make_pull(9), make_pull(7), make_pull(8))

    with FileCatalog(tmp_path) as catalog:
        selection = select(provider, catalog)

    assert [c.pull.number for c in selection.candidates] == [7, 8, 9]
    first = selection.candidates[0]
    assert first.files == (CODE, TEST)
    assert first.merge_base == MERGE
    assert selection.outcomes == ()
    assert selection.known == ()


def test_each_reject_is_returned_as_a_pull_number_and_its_code(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(1), files=[CODE, TEST], merge_base=MERGE)
    provider.add_pull(make_pull(2, base_ref="dev"), files=[CODE, TEST], merge_base=MERGE)
    provider.add_pull(make_pull(3), files=[CODE], merge_base=MERGE)
    provider.add_pull(make_pull(4), files=[CODE, TEST, make_file("docs/a.md")], merge_base=MERGE)
    source = make_source(paths=PathFilters(include=("src/**", "tests/**")))

    with FileCatalog(tmp_path) as catalog:
        selection = select(provider, catalog, source)

    assert [c.pull.number for c in selection.candidates] == [1]
    assert selection.outcomes == ((2, "merge_target"), (3, "no_test_change"), (4, "path_filtered"))


def test_a_pull_without_a_ticket_is_rejected_by_the_gate(tmp_path: Path) -> None:
    provider = seeded(make_pull(1))

    with FileCatalog(tmp_path) as catalog:
        selection = select_candidates(
            make_source(), provider, catalog, stamp=STAMP, linked_tickets=unlinked
        )

    assert selection.candidates == ()
    assert selection.outcomes == ((1, "no_linked_ticket"),)


def test_a_reject_that_needs_no_diff_makes_no_diff_or_merge_base_call(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(1, base_ref="dev"), files=[CODE, TEST], merge_base=MERGE)
    provider.add_pull(
        make_pull(2, merged_at=datetime(2020, 1, 1, tzinfo=UTC)),
        files=[CODE, TEST],
        merge_base=MERGE,
    )
    source = make_source(cutoff_date=date(2026, 1, 1))

    with FileCatalog(tmp_path) as catalog:
        # A later run: the window reaches back past the cutoff, so the gate has to refuse pull 2.
        catalog.set_watermark(
            "payments-core",
            Watermark(datetime(2020, 1, 2, tzinfo=UTC), 2),
            collector_version=STAMP.collector_version,
            config_hash=STAMP.config_hash,
        )
        selection = select(provider, catalog, source)

    assert selection.outcomes == ((2, "before_cutoff"), (1, "merge_target"))
    assert fetched(provider, "get_diff", "get_commits", "resolve_merge_base", "get_pull") == []


def test_a_diff_reject_makes_no_merge_base_call(tmp_path: Path) -> None:
    provider = seeded(make_pull(1), files=[CODE])

    with FileCatalog(tmp_path) as catalog:
        select(provider, catalog)

    assert fetched(provider, "get_diff") == [("get_diff", "1")]
    assert fetched(provider, "resolve_merge_base") == []


def test_a_first_run_lists_from_the_cutoff_midnight_utc(tmp_path: Path) -> None:
    provider = seeded()

    with FileCatalog(tmp_path) as catalog:
        select(provider, catalog, make_source(cutoff_date=date(2026, 1, 2)))

    assert fetched(provider, "list_merged_pulls") == [
        ("list_merged_pulls", str(datetime(2026, 1, 2, tzinfo=UTC)))
    ]


def test_a_later_run_lists_from_the_watermark_less_the_overlap(tmp_path: Path) -> None:
    provider = seeded()

    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark(
            "payments-core",
            Watermark(MERGED, 7),
            collector_version=STAMP.collector_version,
            config_hash=STAMP.config_hash,
        )
        select(provider, catalog, make_source(cutoff_date=date(2026, 1, 2)))

    assert fetched(provider, "list_merged_pulls") == [
        ("list_merged_pulls", str(MERGED - timedelta(days=7)))
    ]


@pytest.mark.parametrize("status", list(AdmissionStatus), ids=lambda status: status.value)
def test_a_pull_the_catalog_holds_a_record_for_is_skipped_before_any_fetch(
    tmp_path: Path, status: AdmissionStatus
) -> None:
    provider = seeded(make_pull(7), make_pull(8))

    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(with_status("github:acme/payments-core:7", status))
        selection = select(provider, catalog)

    assert selection.known == (7,)
    assert [c.pull.number for c in selection.candidates] == [8]
    assert fetched(provider, "get_diff", "resolve_merge_base") == [
        ("get_diff", "8"),
        ("resolve_merge_base", "8"),
    ]


@pytest.mark.parametrize(
    ("outcome", "code", "stage"),
    [("rejected", "empty_gold_patch", "split"), ("skipped", "merge_kind_unknown", "merge_base")],
)
def test_a_pull_the_catalog_holds_a_decision_for_is_skipped_before_any_fetch(
    tmp_path: Path, outcome: str, code: str, stage: str
) -> None:
    provider = seeded(make_pull(7), make_pull(8))

    with FileCatalog(tmp_path) as catalog:
        catalog.record_decision(
            "github:acme/payments-core:7",
            source_id="payments-core",
            outcome=outcome,
            code=code,
            stage=stage,
            collector_version=STAMP.collector_version,
            config_hash=STAMP.config_hash,
        )
        selection = select(provider, catalog)

    assert selection.known == (7,)
    assert [c.pull.number for c in selection.candidates] == [8]
    assert selection.outcomes == ()
    assert fetched(provider, "get_diff") == [("get_diff", "8")]


def test_a_known_pull_is_not_rejected_again_by_the_gate(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7, base_ref="dev"), files=[CODE], merge_base=MERGE)

    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(
            with_status("github:acme/payments-core:7", AdmissionStatus.PENDING_REVIEW)
        )
        selection = select(provider, catalog)

    assert selection.known == (7,)
    assert selection.outcomes == ()


def test_an_unknown_merge_kind_writes_a_skipped_decision_and_no_record(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7), files=[CODE, TEST], merge_base=UNKNOWN)
    provider.add_pull(make_pull(8), files=[CODE, TEST], merge_base=MERGE)
    now = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    with FileCatalog(tmp_path, clock=lambda: now) as catalog:
        selection = select(provider, catalog)

        decision = catalog.get_decision("github:acme/payments-core:7")
        assert decision is not None
        assert (decision.outcome, decision.code, decision.stage) == (
            "skipped",
            "merge_kind_unknown",
            "merge_base",
        )
        assert decision.source_id == "payments-core"
        assert (decision.collector_version, decision.config_hash) == (
            STAMP.collector_version,
            STAMP.config_hash,
        )
        assert decision.decided_at == now
        assert catalog.get_record("github:acme/payments-core:7") is None
        assert catalog.get_decision("github:acme/payments-core:8") is None

    assert selection.outcomes == ((7, "merge_kind_unknown"),)
    assert [c.pull.number for c in selection.candidates] == [8]


def test_an_unknown_merge_kind_is_not_fetched_again_on_the_next_run(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7), files=[CODE, TEST], merge_base=UNKNOWN)

    with FileCatalog(tmp_path) as catalog:
        select(provider, catalog)
        provider.calls.clear()
        again = select(provider, catalog)

    assert again.known == (7,)
    assert again.outcomes == ()
    assert again.candidates == ()
    assert fetched(provider, "get_diff", "get_commits", "get_pull", "resolve_merge_base") == []


def test_the_skip_set_survives_reopening_the_catalog(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7), files=[CODE, TEST], merge_base=UNKNOWN)
    with FileCatalog(tmp_path) as catalog:
        select(provider, catalog)
    provider.calls.clear()

    with FileCatalog(tmp_path) as catalog:
        again = select(provider, catalog)

    assert again.known == (7,)
    assert fetched(provider, "get_diff", "resolve_merge_base") == []


def test_the_task_id_is_built_from_provider_repo_and_number(tmp_path: Path) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(12), files=[CODE, TEST], merge_base=UNKNOWN)
    source = make_source(provider="github", repo="Acme/Payments-Core")

    with FileCatalog(tmp_path) as catalog:
        select(provider, catalog, source)

        assert catalog.get_decision("github:Acme/Payments-Core:12") is not None
        assert catalog.get_decision("github:acme/payments-core:12") is None


# --- a source that needs a ticket linker, with none injected ---


def raised(action: Callable[[], object]) -> BaseException | None:
    """What ``action`` raised, so a missing error shows as a failed assertion."""
    try:
        action()
    except Exception as error:
        return error
    return None


def decision_rows(catalog: FileCatalog) -> int:
    row = catalog._conn.execute("SELECT COUNT(*) FROM decisions").fetchone()
    return int(row[0])


def test_a_tracker_without_a_ticket_linker_fails_before_anything_is_fetched(
    tmp_path: Path,
) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7), files=[CODE, TEST], merge_base=UNKNOWN)
    provider.add_pull(make_pull(8), files=[CODE], merge_base=MERGE)
    source = make_source(issue_tracker=IssueTrackerConfig(type="linear"))

    with FileCatalog(tmp_path) as catalog:
        outcome = raised(lambda: select_candidates(source, provider, catalog, stamp=STAMP))

        assert type(outcome) is ConfigError, repr(outcome)
        assert outcome.problems == (f"{WHERE}: 'linear' needs a ticket linker, and none was given",)
        assert provider.calls == []
        assert decision_rows(catalog) == 0
        assert catalog.get_record("github:acme/payments-core:7") is None
        assert catalog.get_decision("github:acme/payments-core:7") is None
        assert catalog.get_decision("github:acme/payments-core:8") is None


def test_a_source_without_a_tracker_needs_no_ticket_linker(tmp_path: Path) -> None:
    provider = seeded(make_pull(7))
    source = make_source(issue_tracker=IssueTrackerConfig(type="none"))

    with FileCatalog(tmp_path) as catalog:
        selection = select_candidates(source, provider, catalog, stamp=STAMP)

    assert [c.pull.number for c in selection.candidates] == [7]


@pytest.mark.parametrize(
    "overrides",
    [
        {"paths": PathFilters(include=("src/",))},
        {"paths": PathFilters(exclude=("docs/",))},
        {"test_paths": ("spec/",)},
    ],
    ids=["include", "exclude", "test_paths"],
)
def test_a_glob_ending_in_a_slash_fails_before_anything_is_fetched(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    provider = FakeSource()
    provider.add_pull(make_pull(7), files=[CODE, TEST], merge_base=UNKNOWN)

    with FileCatalog(tmp_path) as catalog:
        outcome = raised(lambda: select(provider, catalog, make_source(**overrides)))

        assert type(outcome) is ConfigError, repr(outcome)
        assert provider.calls == []
        assert decision_rows(catalog) == 0
