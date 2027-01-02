"""Catalog task record and its status, difficulty and provenance fields (COLLECTOR section 8).

These are the record shapes only. Storing, querying and loading records into a
:class:`~assay.types.TaskSpec` live elsewhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, get_type_hints

from assay._validation import (
    fail,
    require,
    require_aware,
    require_literal,
    require_non_negative,
    require_one_of,
    require_positive,
    require_relative_path,
    require_sha256,
    require_str,
    require_task_id,
    require_test_lists,
)
from assay.config.schema import RemovePolicy


class AdmissionStatus(StrEnum):
    """Lifecycle of a task in the catalog. A removed source does not change it."""

    CANDIDATE = "candidate"  # being validated
    PENDING_REVIEW = "pending_review"  # waits in the queue
    ADMITTED = "admitted"  # in default evaluation sets
    REJECTED = "rejected"  # failed a gate or review, with a rejection_code
    RETIRED = "retired"  # kept but excluded
    ORPHANED = "orphaned"  # a required artifact can no longer be resolved


class VerificationTier(StrEnum):
    """How a record came to be admitted (COLLECTOR section 12, G16).

    ``auto`` is the machine path: admitted without a human verdict. The two reviewed
    tiers say a human signed the record off, and whether that sign-off kept the
    validation's fail-to-pass list intact. Records that predate the field and records
    still waiting in the queue carry None.
    """

    AUTO = "auto"  # auto-admitted, no human verdict
    REVIEWED = "reviewed"  # a human approved it, no pruning
    REVIEWED_PRUNED = "reviewed_pruned"  # a human approved after flake or F2P pruning


# The verdicts of the sign-off queue (COLLECTOR section 12). ``request_changes`` is the
# CLI's ``request-changes``; it records a note and keeps the item pending.
REVIEW_VERDICTS = ("approve", "reject", "request_changes")

# The reason a source's removal writes into the retirement rows and the cancelled review
# verdicts of that source's records (COLLECTOR section 11, E10).
SOURCE_REMOVED = "source_removed"

# The kinds of place a statement can show the fix (COLLECTOR section 7). A record's
# ``leak_flags`` names each kind it has, once; ``statement_leaks`` has one entry each.
LEAK_KINDS: tuple[str, ...] = (
    "code_block",  # a fenced code block
    "diff_hunk",  # a diff hunk's header line
    "gold_line",  # a line the gold patch adds
    "new_identifier",  # an identifier the gold patch adds and nothing else names
    "gold_path",  # a file path only the gold patch changes
)

# An identifier, as the leak detector reads one (section 7): a letter or an underscore, then
# letters, digits and underscores. A record's ``fix_identifiers`` holds nothing else.
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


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

    def __post_init__(self) -> None:
        require_positive(self.pull_id, "SourceInfo.pull_id")
        require_aware(self.created_at, "SourceInfo.created_at")
        require_aware(self.merged_at, "SourceInfo.merged_at")
        if self.first_commit_at is not None:
            require_aware(self.first_commit_at, "SourceInfo.first_commit_at")


@dataclass(frozen=True)
class TrackerInfo:
    kind: str
    host: str
    ticket_id: str | None
    ticket_created_at: datetime | None
    statement_source: Literal["ticket", "pull_request"]
    link_sources: tuple[str, ...]
    statement_checked: bool = False  # the pull's text stood in for a ticket: read for the fix

    def __post_init__(self) -> None:
        require_literal(
            self.statement_source,
            get_type_hints(self.__class__)["statement_source"],
            "TrackerInfo.statement_source",
        )
        if self.statement_checked:
            require(
                self.statement_source == "pull_request",
                "TrackerInfo.statement_checked",
                "be set only on a statement the pull's own text stood for",
                self.statement_source,
            )
        if self.ticket_created_at is not None:
            require_aware(self.ticket_created_at, "TrackerInfo.ticket_created_at")


@dataclass(frozen=True)
class EnvironmentRef:
    environment_id: str
    image_digest: str
    dockerfile_ref: str | None
    test_cmd: tuple[str, ...]
    log_parser: str
    report_path: str | None = None
    setup: tuple[str, ...] = ()  # the install overlay as configured; () with none
    lock_digest: str = ""  # the lock digest an overlaid image was made for; "" with none
    mirror_prefix: str = ""  # the mirror the build and the overlay were given; "" with none
    frozen_lock_ref: str | None = None  # the frozen lockfile's blob; None with none kept

    def __post_init__(self) -> None:
        require_sha256(self.image_digest, "EnvironmentRef.image_digest")


@dataclass(frozen=True)
class GateResults:
    g1_oracle: bool
    g2_pre_fix_failure: bool
    g3_flake_runs: int
    g4_exploit: Literal["pass", "fail", "not_run"]
    leak_flags: tuple[str, ...]
    redactions: int

    def __post_init__(self) -> None:
        require_literal(
            self.g4_exploit, get_type_hints(self.__class__)["g4_exploit"], "GateResults.g4_exploit"
        )
        require_non_negative(self.g3_flake_runs, "GateResults.g3_flake_runs")
        require_non_negative(self.redactions, "GateResults.redactions")


@dataclass(frozen=True)
class Difficulty:
    """Size is automatic; the human fields stay None until a reviewer labels the task."""

    size: Literal["xs", "s", "m", "l", "xl"]
    human_bucket: str | None = None
    human_minutes: int | None = None
    human_origin: Literal["estimated", "measured"] | None = None

    def __post_init__(self) -> None:
        hints = get_type_hints(self.__class__)
        require_literal(self.size, hints["size"], "Difficulty.size")
        if self.human_origin is not None:
            require_literal(self.human_origin, hints["human_origin"], "Difficulty.human_origin")
        # Every time value records where it came from, and an origin names a value.
        if self.human_minutes is not None:
            require(
                self.human_origin is not None,
                "Difficulty.human_origin",
                "be set when human_minutes is set",
                self.human_origin,
            )
            require(
                self.human_minutes > 0, "Difficulty.human_minutes", "be > 0", self.human_minutes
            )
        elif self.human_origin is not None:
            fail("Difficulty.human_minutes", "be set when human_origin is set", self.human_minutes)


@dataclass(frozen=True)
class Watermark:
    """Per-source resume point for the candidate miner (COLLECTOR 5.8)."""

    last_merged_at: datetime | None  # consider merges strictly after this instant
    last_pull_number: int  # tie-breaker within one second

    def __post_init__(self) -> None:
        require_non_negative(self.last_pull_number, "Watermark.last_pull_number")
        if self.last_merged_at is not None:
            require_aware(self.last_merged_at, "Watermark.last_merged_at")


@dataclass(frozen=True)
class GoldBinary:
    """One binary file of a record's gold side, stored as a blob beside the diff (E5).

    ``sha256`` names the blob holding the file's bytes at the pull's head commit; it is
    None exactly when ``status`` is ``deleted`` — the head tree has no content to keep, and
    ``size`` is 0 and ``mode`` empty with it. Text diff plus these blobs rebuild the gold.
    """

    path: str
    mode: str
    sha256: str | None
    size: int
    status: Literal["added", "modified", "deleted"]

    def __post_init__(self) -> None:
        where = "GoldBinary"
        require_relative_path(self.path, f"{where}.path")
        require_one_of(self.status, ("added", "modified", "deleted"), f"{where}.status")
        require_non_negative(self.size, f"{where}.size")
        if self.status == "deleted":
            require(
                self.sha256 is None, f"{where}.sha256", "be None for a deleted entry", self.sha256
            )
            require(self.size == 0, f"{where}.size", "be 0 for a deleted entry", self.size)
            require(self.mode == "", f"{where}.mode", "be empty for a deleted entry", self.mode)
            return
        require(
            self.mode in ("100644", "100755"), f"{where}.mode", "be 100644 or 100755", self.mode
        )
        if self.sha256 is None:  # a kept entry stores its bytes, under their digest
            fail(f"{where}.sha256", "be set for a kept entry", self.sha256)
        require_sha256(self.sha256, f"{where}.sha256")


@dataclass(frozen=True)
class ExcusedTest:
    """One test a validation excused from B (COLLECTOR 5.5): its id, and the package
    whose build failed in every B run, as the marker named it.
    """

    test_id: str
    package: str

    def __post_init__(self) -> None:
        require(bool(self.package.strip()), "ExcusedTest.package", "name a package", self.package)


@dataclass(frozen=True, order=True)
class StatementLeak:
    """One place a statement shows the fix (COLLECTOR section 7): the kind of leak, and
    what the statement shows — the first line of a code block, the hunk's header, the gold
    patch's line, the identifier, or the path.
    """

    kind: str
    detail: str

    def __post_init__(self) -> None:
        require_one_of(self.kind, LEAK_KINDS, "StatementLeak.kind")
        require(
            bool(self.detail.strip()),
            "StatementLeak.detail",
            "say what the statement shows",
            self.detail,
        )


@dataclass(frozen=True)
class StatementRewriter:
    """The command that rewrote a pull-sourced statement, as the config wrote it, and the
    version it answers ``--version`` with ("unknown" when it answers nothing).
    """

    command: str
    version: str

    def __post_init__(self) -> None:
        require_str(self.command, "StatementRewriter.command")
        require_str(self.version, "StatementRewriter.version")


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
    validation_ref: str | None = None  # the stored validation blob; absent on older records
    gold_binaries: tuple[GoldBinary, ...] = ()  # the gold side's binary blobs; E5
    flake_pruned: bool = False  # a varying test was dropped from F2P and P2P; E7
    flake_pruned_tests: tuple[str, ...] = ()  # the dropped ids, sorted; empty unless pruned
    excused_tests: tuple[ExcusedTest, ...] = ()  # tests excused from B by a build failure; sorted
    statement_leaks: tuple[StatementLeak, ...] = ()  # where the statement shows the fix; sorted
    original_statement_ref: str | None = None  # the pull's own text, when a rewriter rewrote it
    statement_rewriter: StatementRewriter | None = (
        None  # the rewriter that rewrote it, and its version
    )
    gold_paths: tuple[str, ...] = ()  # the paths only the gold patch changes; section 7
    fix_identifiers: tuple[str, ...] = ()  # the names the fix adds that nothing else holds
    verification_tier: VerificationTier | None = None  # how it came to be admitted; E8
    requirements_brief: str | None = None  # the reviewer's brief; None until a reviewer writes one
    review_pruned_tests: tuple[str, ...] = ()  # F2P ids a reviewer removed; E8, sorted
    retire_reason: str | None = None  # why it was retired (G16); None until it is; E9
    retired_at: datetime | None = None  # the aware instant of the retire; E9
    inline_tests: tuple[str, ...] = ()  # gold paths whose added lines hold a test; sorted; 5.3

    def __post_init__(self) -> None:
        hints = get_type_hints(self.__class__)
        where = "TaskRecord"
        require_task_id(self.task_id, f"{where}.task_id")
        require_test_lists(self.fail_to_pass, self.pass_to_pass, where)
        require_literal(self.visibility, hints["visibility"], f"{where}.visibility")
        require_literal(self.source_status, hints["source_status"], f"{where}.source_status")
        for ref_field in (
            "content_hash",
            "problem_statement_ref",
            "test_patch_ref",
            "gold_patch_ref",
            "config_hash",
        ):
            require_sha256(getattr(self, ref_field), f"{where}.{ref_field}")
        if self.hints_ref is not None:
            require_sha256(self.hints_ref, f"{where}.hints_ref")
        if self.validation_ref is not None:
            require_sha256(self.validation_ref, f"{where}.validation_ref")
        if not isinstance(self.admission_status, AdmissionStatus):
            fail(f"{where}.admission_status", "be an AdmissionStatus member", self.admission_status)
        if self.admission_status is AdmissionStatus.REJECTED:
            require(
                bool(self.rejection_code),
                f"{where}.rejection_code",
                "be set when admission_status is rejected",
                self.rejection_code,
            )
        require_non_negative(self.flake_runs, f"{where}.flake_runs")
        if self.flake_pruned:
            require(
                bool(self.flake_pruned_tests),
                f"{where}.flake_pruned_tests",
                "be set when flake_pruned is set",
                self.flake_pruned_tests,
            )
            require(
                list(self.flake_pruned_tests) == sorted(self.flake_pruned_tests),
                f"{where}.flake_pruned_tests",
                "be sorted when flake_pruned is set",
                self.flake_pruned_tests,
            )
        else:
            require(
                not self.flake_pruned_tests,
                f"{where}.flake_pruned_tests",
                "be empty when flake_pruned is not set",
                self.flake_pruned_tests,
            )
        if self.excused_tests:
            # An excused test is one of the record's own: it was classified like any
            # other, from A and C, and sits in one of the two lists.
            require(
                [one.test_id for one in self.excused_tests]
                == sorted({one.test_id for one in self.excused_tests}),
                f"{where}.excused_tests",
                "be sorted by test id, without repeats",
                self.excused_tests,
            )
            kept = [*self.fail_to_pass, *self.pass_to_pass]
            for one in self.excused_tests:
                require(
                    one.test_id in kept,
                    f"{where}.excused_tests",
                    "name a test of the fail-to-pass or pass-to-pass list",
                    one,
                )
        # What the statement shows of the fix (section 7) is kept sorted and named once, and
        # each kind of it is flagged exactly when a leak of it is kept.
        if self.statement_leaks:
            require(
                self.statement_leaks == tuple(sorted(set(self.statement_leaks))),
                f"{where}.statement_leaks",
                "be sorted by kind and detail, without repeats",
                self.statement_leaks,
            )
        kinds = {one.kind for one in self.statement_leaks}
        require(
            kinds == set(self.gates.leak_flags) & set(LEAK_KINDS),
            f"{where}.statement_leaks",
            "name exactly the leak kinds the leak flags name",
            (self.statement_leaks, self.gates.leak_flags),
        )
        if self.original_statement_ref is not None:
            require_sha256(self.original_statement_ref, f"{where}.original_statement_ref")
        require(
            (self.statement_rewriter is None) == (self.original_statement_ref is None),
            f"{where}.statement_rewriter",
            "be set exactly when original_statement_ref is",
            self.statement_rewriter,
        )
        # A leak is found, a rewrite is made, and the fix's paths and names are found, only by a
        # collector that read the statement.
        require(
            self.tracker.statement_checked
            or not (
                self.statement_leaks
                or self.statement_rewriter is not None
                or self.gold_paths
                or self.fix_identifiers
            ),
            f"{where}.statement_leaks",
            "be kept only on a record whose statement was checked for the fix",
            self.statement_leaks,
        )
        # What the collector lists — what an edited statement is read against (section 7)
        # and the gold files that hold a test (section 5.3) — is kept sorted and named
        # once; a path is one that is not blank, and a name is an identifier.
        for listed in ("gold_paths", "fix_identifiers", "inline_tests"):
            require(
                list(getattr(self, listed)) == sorted(set(getattr(self, listed))),
                f"{where}.{listed}",
                "be sorted, without repeats",
                getattr(self, listed),
            )
        for listed in ("gold_paths", "inline_tests"):
            for path in getattr(self, listed):
                require(
                    isinstance(path, str) and path.strip() != "",
                    f"{where}.{listed}",
                    "hold no path that is blank",
                    path,
                )
        for name in self.fix_identifiers:
            require(
                isinstance(name, str) and IDENTIFIER.fullmatch(name) is not None,
                f"{where}.fix_identifiers",
                "hold identifiers: a letter or an underscore, then letters, digits and underscores",
                name,
            )
        if self.review_pruned_tests:
            # A reviewer-pruned F2P id is no longer an F2P id: the kept list and the
            # pruned list cannot overlap, and the pruned list stays sorted.
            require(
                list(self.review_pruned_tests) == sorted(set(self.review_pruned_tests)),
                f"{where}.review_pruned_tests",
                "be sorted, without repeats",
                self.review_pruned_tests,
            )
            require(
                not set(self.review_pruned_tests) & set(self.fail_to_pass),
                f"{where}.review_pruned_tests",
                "not repeat a fail-to-pass test the list still keeps",
                self.review_pruned_tests,
            )
        if self.verification_tier is VerificationTier.REVIEWED_PRUNED:
            require(
                self.flake_pruned or bool(self.review_pruned_tests),
                f"{where}.verification_tier",
                "be reviewed_pruned only when a prune happened",
                self.verification_tier,
            )
        if self.verification_tier is VerificationTier.AUTO:
            require(
                self.admission_status is not AdmissionStatus.PENDING_REVIEW
                and self.admission_status is not AdmissionStatus.REJECTED,
                f"{where}.verification_tier",
                "be auto only on an admitted record, not one waiting or refused",
                self.admission_status,
            )
        require_aware(self.collected_at, f"{where}.collected_at")
        require_aware(self.updated_at, f"{where}.updated_at")
        if self.retired_at is not None:
            require_aware(self.retired_at, f"{where}.retired_at")
        require(
            self.updated_at >= self.collected_at,
            f"{where}.updated_at",
            "be >= collected_at",
            self.updated_at,
        )


__all__ = [
    "AdmissionStatus",
    "DECISION_STAGES",
    "REVIEW_VERDICTS",
    "SOURCE_REMOVED",
    "Decision",
    "DecisionRun",
    "Difficulty",
    "EnvironmentRef",
    "GateResults",
    "GoldBinary",
    "IDENTIFIER",
    "LEAK_KINDS",
    "RecordFilter",
    "ReviewVerdict",
    "Retirement",
    "SourceInfo",
    "SourceRemoval",
    "StatementEdit",
    "StatementLeak",
    "StatementRewriter",
    "TaskRecord",
    "TrackerInfo",
    "VerificationTier",
    "Watermark",
]


# Where in the pipeline a decision was made. Later stages add their name here.
# "statement": a pull's own statement was rewritten or read for the fix, between the
# trees' rebuild and the validation.
DECISION_STAGES = ("gate", "merge_base", "split", "statement", "validate", "dedup")


@dataclass(frozen=True)
class RecordFilter:
    """Which records :meth:`~assay.catalog.store.FileCatalog.list_records` returns (E9).

    Every field is an exact match. ``statuses`` and ``visibilities`` are ORs within
    their field; the fields are ANDs across. An empty filter lists every record, in
    every status — ``retired`` included: retire is not delete.
    """

    tenant: str | None = None
    statuses: tuple[AdmissionStatus, ...] = ()
    visibilities: tuple[str, ...] = ()
    source_id: str | None = None


@dataclass(frozen=True)
class DecisionRun:
    """One test run a decision kept: its state (A, B or C), its number among that state's
    runs, the exit code the test command answered (``None`` when the runner raised), and
    the blob holding what it printed — ``None`` once the log was dropped for room."""

    state: str
    run: int
    exit_code: int | None
    ref: str | None = None
    size: int = 0
    cut: int = 0

    def __post_init__(self) -> None:
        where = "DecisionRun"
        require_one_of(self.state, ("A", "B", "C"), f"{where}.state")
        require_positive(self.run, f"{where}.run")
        require(
            self.exit_code is None or self.exit_code >= 0,
            f"{where}.exit_code",
            "be None (the runner raised) or an exit code, 0 or more",
            self.exit_code,
        )
        require_non_negative(self.size, f"{where}.size")
        require_non_negative(self.cut, f"{where}.cut")
        if self.ref is None:
            require(self.size == 0, f"{where}.size", "be 0 when no blob is named", self.size)
        else:
            require_sha256(self.ref, f"{where}.ref")


@dataclass(frozen=True)
class Decision:
    """Why a pull produced no task record (COLLECTOR section 8).

    A task id is a ``TaskRecord`` or a ``Decision``, never both: a pull that yields a
    task is stored as a record, and a pull that yields none is explained by a decision.
    The outcome is ``skipped`` (nothing wrong, nothing to mine), ``rejected`` (a gate
    refused it, named by ``code``) or ``duplicate`` (it repeats ``duplicate_of``).
    A candidate the validation refused also carries ``detail``, the refusal in one line
    with the state and run it is about, and ``runs``, every test run made before it.
    """

    task_id: str
    source_id: str
    outcome: str
    code: str
    stage: str
    duplicate_of: str | None
    collector_version: str
    config_hash: str
    decided_at: datetime
    detail: str = ""
    runs: tuple[DecisionRun, ...] = ()

    def __post_init__(self) -> None:
        where = "Decision"
        require_task_id(self.task_id, f"{where}.task_id")
        for field in ("source_id", "code", "stage", "collector_version"):
            require_str(getattr(self, field), f"{where}.{field}")
        require_sha256(self.config_hash, f"{where}.config_hash")
        require_one_of(self.stage, DECISION_STAGES, f"{where}.stage")
        require_one_of(self.outcome, ("skipped", "rejected", "duplicate"), f"{where}.outcome")
        require_aware(self.decided_at, f"{where}.decided_at")
        duplicate_of = self.duplicate_of
        if self.outcome == "duplicate":
            require(
                duplicate_of is not None,
                f"{where}.duplicate_of",
                "be set when outcome is duplicate",
                duplicate_of,
            )
            if duplicate_of is not None:
                require_task_id(duplicate_of, f"{where}.duplicate_of")
                require(
                    duplicate_of != self.task_id,
                    f"{where}.duplicate_of",
                    "name another task, not the decision's own",
                    duplicate_of,
                )
        elif duplicate_of is not None:
            fail(f"{where}.duplicate_of", "be None unless outcome is duplicate", duplicate_of)


@dataclass(frozen=True)
class ReviewVerdict:
    """The audit row of one sign-off verdict (COLLECTOR section 12).

    Every recorded verdict - ``approve``, ``reject``, ``request_changes`` - keeps one row:
    who signed, what they decided, the reasons they gave (a rejection's reason, a
    request-changes note, the reason a reviewer pruned F2P tests) and the aware instant
    they decided at. No statement text or blob content is stored here. Only an
    ``approve`` may prune.
    """

    task_id: str
    reviewer: str
    verdict: str
    reasons: tuple[str, ...]
    pruned_tests: tuple[str, ...]
    decided_at: datetime

    def __post_init__(self) -> None:
        where = "ReviewVerdict"
        require_task_id(self.task_id, f"{where}.task_id")
        require_str(self.reviewer, f"{where}.reviewer")
        require_one_of(self.verdict, REVIEW_VERDICTS, f"{where}.verdict")
        for reason in self.reasons:
            require_str(reason, f"{where}.reasons")
        require_aware(self.decided_at, f"{where}.decided_at")
        if self.verdict != "approve":
            require(
                not self.pruned_tests,
                f"{where}.pruned_tests",
                "be empty unless the verdict is approve",
                self.pruned_tests,
            )


@dataclass(frozen=True)
class Retirement:
    """The audit row of one retirement (COLLECTOR section 11, E9).

    Retire is not delete: the record and its blobs stay, and this row keeps who
    retired the task, why, and the aware instant they did it at — even after the
    record itself has moved on. No statement text or blob content is stored here.
    """

    task_id: str
    retired_by: str
    reason: str
    retired_at: datetime

    def __post_init__(self) -> None:
        where = "Retirement"
        require_task_id(self.task_id, f"{where}.task_id")
        require_str(self.retired_by, f"{where}.retired_by")
        require_str(self.reason, f"{where}.reason")
        require_aware(self.retired_at, f"{where}.retired_at")


@dataclass(frozen=True)
class StatementEdit:
    """The audit row of one edit of a statement (COLLECTOR section 12).

    The text is a blob each time: this row keeps who rewrote the statement, why, the aware
    instant they did it at, and the refs of the text before and after. No statement text is
    stored here.
    """

    task_id: str
    reviewer: str
    reason: str
    old_ref: str
    new_ref: str
    decided_at: datetime

    def __post_init__(self) -> None:
        where = "StatementEdit"
        require_task_id(self.task_id, f"{where}.task_id")
        require_str(self.reviewer, f"{where}.reviewer")
        require_str(self.reason, f"{where}.reason")
        require_sha256(self.old_ref, f"{where}.old_ref")
        require_sha256(self.new_ref, f"{where}.new_ref")
        require_aware(self.decided_at, f"{where}.decided_at")


@dataclass(frozen=True)
class SourceRemoval:
    """What removing one source did to the catalog (COLLECTOR section 11, E10).

    One row per removal, keyed by source id: the policy the operator chose (or the
    entry's ``retention.on_remove``), who removed it, the aware instant, and what the
    removal did — the task ids retired (``policy: retire``), the sign-off items
    cancelled, and how many records now carry ``source_status: removed``. No task text
    or blob content is stored here.
    """

    source_id: str
    policy: RemovePolicy
    removed_by: str
    removed_at: datetime
    retired: tuple[str, ...]
    cancelled: tuple[str, ...]
    marked: int

    def __post_init__(self) -> None:
        where = "SourceRemoval"
        require_str(self.source_id, f"{where}.source_id")
        require_one_of(self.policy.value, tuple(policy.value for policy in RemovePolicy), where)
        require_str(self.removed_by, f"{where}.removed_by")
        require_aware(self.removed_at, f"{where}.removed_at")
        for task_id in (*self.retired, *self.cancelled):
            require_task_id(task_id, f"{where}.retired")
        require_non_negative(self.marked, f"{where}.marked")
