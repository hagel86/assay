"""The store's own statement-edit write, its audit row and its validator sentences.

Where tests/test_edit_statement.py drives the edit through `assay.review.queue` and
the CLI, these tests hold what `FileCatalog` itself promises (section 12): each
refusal of `record_statement_edit` names its field in the validator's own sentence,
an `apply` cannot move the record's first collection time nor dodge the catalog's
clock, a new statement lands with its audit row of who, why, when and the two refs,
and a verdict's guard names its act for an item that is no queue item.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import COLLECTED
from test_catalog_store import FakeClock, make_record
from test_edit_statement import (
    NOW,
    REASON,
    REVIEWER,
    TASK_ID,
    blob_files,
    open_catalog,
    stored,
)

from assay.catalog.records import StatementEdit, TaskRecord
from assay.catalog.store import FileCatalog
from assay.review.errors import NotPendingReview

HOUR = timedelta(hours=1)


def keep(record: TaskRecord) -> TaskRecord:
    """The apply that changes nothing: whatever the refusals below never reach."""
    return record


# --- what each validation refusal names -------------------------------------------------------


def test_a_blank_reviewer_is_refused_naming_the_field(tmp_path: Path) -> None:
    """The audit row must name who edited: an empty reviewer is refused with the
    validator's one sentence, naming `reviewer`, before anything is read."""
    with open_catalog(tmp_path) as catalog:
        before = stored(catalog)
        files = blob_files(catalog)

        with pytest.raises(ValueError) as excinfo:
            catalog.record_statement_edit(
                TASK_ID,
                reviewer="",
                reason=REASON,
                decided_at=NOW,
                statement=b"statement",
                apply=keep,
            )

        message = str(excinfo.value)
        assert message == "reviewer must be a non-empty string, got ''", message
        assert stored(catalog) == before
        assert catalog.statement_edits(TASK_ID) == ()
        assert blob_files(catalog) == files


def test_a_blank_reason_is_refused_naming_the_field(tmp_path: Path) -> None:
    """Every edit says why: an empty reason is refused with the validator's sentence
    naming `reason`, before the pending item is read and anything is written."""
    with open_catalog(tmp_path) as catalog:
        before = stored(catalog)

        with pytest.raises(ValueError) as excinfo:
            catalog.record_statement_edit(
                TASK_ID,
                reviewer=REVIEWER,
                reason="",
                decided_at=NOW,
                statement=b"statement",
                apply=keep,
            )

        message = str(excinfo.value)
        assert message == "reason must be a non-empty string, got ''", message
        assert stored(catalog) == before
        assert catalog.statement_edits(TASK_ID) == ()


def test_a_naive_decided_instant_is_refused_naming_the_field(tmp_path: Path) -> None:
    """Like every catalog write, the edit's instant must carry an offset: a naive
    `decided_at` is refused with the validator's sentence, and nothing is written."""
    with open_catalog(tmp_path) as catalog:
        before = stored(catalog)

        with pytest.raises(ValueError) as excinfo:
            catalog.record_statement_edit(
                TASK_ID,
                reviewer=REVIEWER,
                reason=REASON,
                decided_at=datetime(2026, 12, 10, 9, 0),
                statement=b"statement",
                apply=keep,
            )

        message = str(excinfo.value)
        assert message == (
            "decided_at must be timezone-aware (ISO-8601 with an offset),"
            " got datetime.datetime(2026, 12, 10, 9, 0)"
        ), message
        assert stored(catalog) == before
        assert catalog.statement_edits(TASK_ID) == ()


# --- what an apply may not move ---------------------------------------------------------------


def test_a_same_statement_edit_keeps_the_stored_collection_time_and_stamps_the_clock(
    tmp_path: Path,
) -> None:
    """The statement the record already holds being the statement again is no edit:
    no blob and no row are written, and the record is stored again only to carry the
    `apply`'s change — with its first collection time kept and the update time at the
    catalog's clock, whatever times the `apply` handed back."""
    with open_catalog(tmp_path) as catalog:
        before = stored(catalog)
        statement = catalog.get_blob(before.problem_statement_ref)
        files = blob_files(catalog)

        moved = catalog.record_statement_edit(
            TASK_ID,
            reviewer=REVIEWER,
            reason=REASON,
            decided_at=NOW,
            statement=statement,
            apply=lambda record: replace(
                record,
                collected_at=COLLECTED - HOUR,
                updated_at=NOW + HOUR,
                fix_identifiers=("total",),
            ),
        )

        assert moved.fix_identifiers == ("total",), moved.fix_identifiers
        assert moved.collected_at == COLLECTED, (moved.collected_at, COLLECTED)
        assert moved.updated_at == NOW, (moved.updated_at, NOW)
        assert stored(catalog) == moved
        assert moved.problem_statement_ref == before.problem_statement_ref
        assert catalog.statement_edits(TASK_ID) == ()
        assert blob_files(catalog) == files


def test_a_new_statement_keeps_the_stored_collection_time_and_lands_with_its_row(
    tmp_path: Path,
) -> None:
    """A new statement stores a new blob, moves the record's ref to it and writes one
    audit row of who, why, when and the two refs: the record's first collection time
    is kept and the update time is the catalog's clock, whatever the `apply` handed."""
    with open_catalog(tmp_path) as catalog:
        before = stored(catalog)
        old_ref = before.problem_statement_ref

        moved = catalog.record_statement_edit(
            TASK_ID,
            reviewer=REVIEWER,
            reason=REASON,
            decided_at=NOW,
            statement=b"The task asks for a limiter that refuses a burst over its limit.",
            apply=lambda record: replace(record, collected_at=COLLECTED - HOUR),
        )

        new_ref = moved.problem_statement_ref
        assert new_ref != old_ref
        assert moved.collected_at == COLLECTED, (moved.collected_at, COLLECTED)
        assert moved.updated_at == NOW, (moved.updated_at, NOW)
        assert stored(catalog) == moved
        assert catalog.statement_edits(TASK_ID) == (
            StatementEdit(TASK_ID, REVIEWER, REASON, old_ref, new_ref, NOW),
        )


# --- the verdict's guard names its act --------------------------------------------------------


def test_a_verdict_is_refused_for_an_item_that_is_not_pending_naming_the_act(
    tmp_path: Path,
) -> None:
    """A verdict lands only on a pending item: a missing id and an admitted record are
    refused naming the act — `record a verdict for <task id>` — as an edit of the same
    item is refused with `edit the statement of` it, and nothing is written."""
    with FileCatalog(tmp_path, clock=FakeClock(NOW)) as catalog:
        missing = "github:acme/payments-core:99"
        with pytest.raises(NotPendingReview) as no_item:
            catalog.record_review_verdict(
                missing, reviewer=REVIEWER, verdict="approve", decided_at=NOW
            )
        assert str(no_item.value) == f"cannot record a verdict for {missing}: no such item"

        catalog.upsert_record(make_record(TASK_ID, "payments-core", collected_at=COLLECTED))
        with pytest.raises(NotPendingReview) as not_pending:
            catalog.record_review_verdict(
                TASK_ID, reviewer=REVIEWER, verdict="approve", decided_at=NOW
            )
        assert str(not_pending.value) == (
            f"cannot record a verdict for {TASK_ID}: it is admitted, not pending_review"
        )
        assert catalog.review_verdicts(TASK_ID) == ()
