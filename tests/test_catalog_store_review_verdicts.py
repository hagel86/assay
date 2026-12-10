"""The store's queue read, verdict write and ledger read, by exact values (E8).

Where tests/test_review.py drives the queue through `assay.review.queue` and the
CLI, these tests hold what the store itself promises: the one SELECT that lists
the pending items, the field each validation refusal names, the store's own
one-non-blank-reason guard, what an `apply` may move and may not, and the SQL
the three methods hand to SQLite, as a trace of the connection shows it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import COLLECTED
from test_catalog_store import FakeClock, make_record
from test_review import DECIDED, NOTE, REASON, REVIEWER, STAMP, pending_id, store_pending

from assay.catalog.records import AdmissionStatus, ReviewVerdict
from assay.catalog.store import FileCatalog, InvalidTransition
from assay.review.errors import ReviewError

HOUR = timedelta(hours=1)


# --- the queue: pending_review_items --------------------------------------------------------------


def test_the_queue_lists_pending_records_in_task_id_order_and_only_those(
    tmp_path: Path,
) -> None:
    """`pending_review_items` returns every pending_review record as a record, in
    task-id order: an admitted record and a decision row are nobody's queue item."""
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 2)
        store_pending(catalog, 1)
        catalog.upsert_record(make_record(pending_id(3), "payments-core", collected_at=COLLECTED))
        catalog.record_decision(
            pending_id(4),
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version=STAMP[0],
            config_hash=STAMP[1],
        )

        items = catalog.pending_review_items()

    assert tuple(item.task_id for item in items) == (pending_id(1), pending_id(2))
    assert all(item.admission_status is AdmissionStatus.PENDING_REVIEW for item in items)


def test_the_queue_read_is_one_select_of_pending_rows_ordered_by_task_id(
    tmp_path: Path,
) -> None:
    """The queue is read with exactly one statement: the record JSON of every
    pending_review row, ordered by task id — as the connection's trace shows it."""
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        seen: list[str] = []
        catalog._conn.set_trace_callback(seen.append)
        try:
            catalog.pending_review_items()
        finally:
            catalog._conn.set_trace_callback(None)

    assert seen == [
        "SELECT record_json FROM records WHERE admission_status = 'pending_review' ORDER BY task_id"
    ], seen


# --- the ledger: review_verdicts ------------------------------------------------------------------


def test_the_ledger_reads_one_items_verdicts_oldest_first_in_one_select(
    tmp_path: Path,
) -> None:
    """`review_verdicts` returns the rows in insertion order — not by decided_at,
    which a later note may precede — read with exactly one statement over the
    ledger, filtered to the one item, as the trace shows."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)
        catalog.record_review_verdict(
            task_id,
            reviewer="first-reviewer",
            verdict="request_changes",
            reasons=(NOTE,),
            decided_at=DECIDED,
        )
        catalog.record_review_verdict(
            task_id,
            reviewer="second-reviewer",
            verdict="request_changes",
            reasons=("and the tests assert an unstated retry count",),
            decided_at=DECIDED - HOUR,
        )
        seen: list[str] = []
        catalog._conn.set_trace_callback(seen.append)
        try:
            verdicts = catalog.review_verdicts(task_id)
        finally:
            catalog._conn.set_trace_callback(None)

    assert [verdict.reviewer for verdict in verdicts] == ["first-reviewer", "second-reviewer"]
    assert [verdict.decided_at for verdict in verdicts] == [DECIDED, DECIDED - HOUR]
    assert verdicts[0] == ReviewVerdict(
        task_id, "first-reviewer", "request_changes", (NOTE,), (), DECIDED
    )
    assert seen == [
        "SELECT reviewer, verdict, reasons_json, pruned_json, decided_at"
        f" FROM review_verdicts WHERE task_id = '{task_id}' ORDER BY id"
    ], seen


# --- the write: record_review_verdict's statements ------------------------------------------------


def test_the_verdict_write_is_one_guard_read_and_one_ledger_insert(
    tmp_path: Path,
) -> None:
    """Recording a verdict consults the decisions table once (the decided-id guard)
    and writes the audit row with one INSERT of the six ledger columns: the exact
    statements the trace shows."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)
        seen: list[str] = []
        catalog._conn.set_trace_callback(seen.append)
        try:
            catalog.record_review_verdict(
                task_id, reviewer=REVIEWER, verdict="approve", decided_at=DECIDED
            )
        finally:
            catalog._conn.set_trace_callback(None)

    assert f"SELECT 1 FROM decisions WHERE task_id = '{task_id}'" in seen, seen
    assert any(
        statement.startswith(
            "INSERT INTO review_verdicts"
            " (task_id, reviewer, verdict, reasons_json, pruned_json, decided_at)"
            " VALUES ("
        )
        for statement in seen
    ), seen


# --- the write: what each validation refusal names ------------------------------------------------


def test_a_blank_reviewer_is_refused_naming_the_field(tmp_path: Path) -> None:
    """The audit row must name who signed: an empty reviewer is refused with the
    validator's one sentence, naming `reviewer`, and nothing is written."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ValueError) as excinfo:
            catalog.record_review_verdict(
                task_id, reviewer="", verdict="approve", decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == "reviewer must be a non-empty string, got ''", message
        assert catalog.review_verdicts(task_id) == ()


def test_an_unknown_verdict_is_refused_naming_the_field(tmp_path: Path) -> None:
    """`verdict` is a closed set: anything outside it is refused with the validator's
    sentence listing the three verdicts, and nothing is written."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ValueError) as excinfo:
            catalog.record_review_verdict(
                task_id, reviewer=REVIEWER, verdict="sign_off", decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == (
            "verdict must be one of 'approve', 'reject', 'request_changes', got 'sign_off'"
        ), message
        assert catalog.review_verdicts(task_id) == ()


def test_a_naive_decision_instant_is_refused_naming_the_field(tmp_path: Path) -> None:
    """Like every catalog write, the verdict's instant must carry an offset: a naive
    `decided_at` is refused with the validator's sentence, and nothing is written."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ValueError) as excinfo:
            catalog.record_review_verdict(
                task_id,
                reviewer=REVIEWER,
                verdict="approve",
                decided_at=datetime(2026, 12, 2, 15, 0),
            )
        message = str(excinfo.value)
        assert message == (
            "decided_at must be timezone-aware (ISO-8601 with an offset),"
            " got datetime.datetime(2026, 12, 2, 15, 0)"
        ), message
        assert catalog.review_verdicts(task_id) == ()


def test_an_empty_reason_is_refused_naming_the_field(tmp_path: Path) -> None:
    """Every reason is a non-empty string: an empty one is refused with the
    validator's sentence naming `reasons`, before anything is read or written."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ValueError) as excinfo:
            catalog.record_review_verdict(
                task_id,
                reviewer=REVIEWER,
                verdict="approve",
                reasons=("",),
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == "reasons must be a non-empty string, got ''", message
        assert catalog.review_verdicts(task_id) == ()


# --- the write: the store's own one-non-blank-reason guard ----------------------------------------


def test_a_reject_without_any_reason_is_refused_whole(tmp_path: Path) -> None:
    """The store's own guard, under the queue's: a reject carrying no reason at all
    is refused with the exact sentence — naming the verdict and the item — and
    nothing, status move or audit row, lands."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ReviewError) as excinfo:
            catalog.record_review_verdict(
                task_id, reviewer=REVIEWER, verdict="reject", reasons=(), decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot record a reject for {task_id}: say why, in one non-blank reason"
        ), message
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_a_request_changes_without_a_note_is_refused_whole(tmp_path: Path) -> None:
    """The same guard holds the note: a request_changes with no reason at all is
    refused with its own sentence, and the item stays pending with no verdict row."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ReviewError) as excinfo:
            catalog.record_review_verdict(
                task_id,
                reviewer=REVIEWER,
                verdict="request_changes",
                reasons=(),
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot record a request_changes for {task_id}: say why, in one non-blank reason"
        ), message
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_the_one_reason_rule_refuses_a_blank_reason_and_two_reasons(
    tmp_path: Path,
) -> None:
    """Exactly one non-blank reason: a whitespace-only reason is refused, and a
    reject that carries two reasons is refused too — the guard counts the reasons,
    it does not only strip the first."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        for reasons in (("   ",), ("first reason", "second reason")):
            with pytest.raises(ReviewError) as excinfo:
                catalog.record_review_verdict(
                    task_id,
                    reviewer=REVIEWER,
                    verdict="reject",
                    reasons=reasons,
                    decided_at=DECIDED,
                )
            message = str(excinfo.value)
            assert message == (
                f"cannot record a reject for {task_id}: say why, in one non-blank reason"
            ), message
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_a_reject_with_one_non_blank_reason_is_recorded_whole(tmp_path: Path) -> None:
    """One non-blank reason is the guard's happy path: the audit row lands whole —
    who, what, why, when — while the record itself moves only if `apply` moves it."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        returned = catalog.record_review_verdict(
            task_id, reviewer=REVIEWER, verdict="reject", reasons=(REASON,), decided_at=DECIDED
        )

        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert returned == item
        assert catalog.review_verdicts(task_id) == (
            ReviewVerdict(task_id, REVIEWER, "reject", (REASON,), (), DECIDED),
        )


# --- the write: what an apply may move ------------------------------------------------------------


def test_an_apply_may_not_carry_a_move_the_status_matrix_refuses(
    tmp_path: Path,
) -> None:
    """`apply` builds the moved record inside the transaction, but a move the matrix
    refuses is refused whole: pending_review -> retired raises InvalidTransition
    naming the task, and the transaction leaves the item pending, no verdict row."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(InvalidTransition) as excinfo:
            catalog.record_review_verdict(
                task_id,
                reviewer=REVIEWER,
                verdict="approve",
                decided_at=DECIDED,
                apply=lambda record: replace(
                    record,
                    admission_status=AdmissionStatus.RETIRED,
                    retire_reason="not wanted",
                    retired_at=DECIDED,
                ),
            )
        message = str(excinfo.value)
        assert message == f"cannot move {task_id} from pending_review to retired", message
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_a_verdict_write_keeps_the_stored_collection_time(tmp_path: Path) -> None:
    """The first collection time is the record's: an `apply` that stamps a different
    `collected_at` still stores the record collected when it was, with only
    `updated_at` moved to the catalog's clock."""
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        task_id = store_pending(catalog, 1)

        clock.advance(HOUR)
        moved = catalog.record_review_verdict(
            task_id,
            reviewer=REVIEWER,
            verdict="approve",
            decided_at=DECIDED,
            apply=lambda record: replace(
                record,
                admission_status=AdmissionStatus.ADMITTED,
                collected_at=COLLECTED - HOUR,
            ),
        )

        assert moved.admission_status is AdmissionStatus.ADMITTED
        assert moved.collected_at == COLLECTED
        assert moved.updated_at == clock.now
        item = catalog.get_record(task_id)
        assert item is not None and item == moved
