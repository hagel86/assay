"""The store's listing filter and retire's guards and stamps, at the store's API (E9).

The CLI tests drive `catalog list` and `catalog retire` the way a user does; these
pin the contract the commands stand on: `list_records` ANDing its two SQL-matched
fields, retire refusing a blank `retired_by`, a naive `retired_at` and a reason
that is no text with its exact messages, and a retire stamping the record with
the store's clock while the audit row keeps the caller's reason, name and instant.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import COLLECTED
from test_catalog_cli import REASON, RETIRED_AT, RETIRED_BY, STRIPPED, store, tid
from test_catalog_store import FakeClock, make_record

from assay.catalog.errors import RetireRefused
from assay.catalog.records import AdmissionStatus, RecordFilter, Retirement
from assay.catalog.store import FileCatalog

HOUR = timedelta(hours=1)


# --- list_records: the SQL filter -----------------------------------------------------------------


def test_list_records_ands_the_status_and_source_filters_in_sql(tmp_path: Path) -> None:
    """Both SQL-matched fields must hold at once: with the two records carrying the
    same status, only the source's line stays, and with the source's id only its
    admitted state lists."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        other = make_record("gitlab:acme/docs-site:77", "docs-site", collected_at=COLLECTED)
        catalog.upsert_record(other)

        matching = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.ADMITTED,), source_id="payments-core")
        )
        wrong_status = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.RETIRED,), source_id="payments-core")
        )
        other_source = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.ADMITTED,), source_id="docs-site")
        )

    assert [record.task_id for record in matching] == [tid(4821)]
    assert wrong_status == (), wrong_status
    assert [record.task_id for record in other_source] == [other.task_id]


# --- retire: the guards over the caller's arguments -----------------------------------------------


def test_a_blank_retired_by_is_refused_naming_the_argument_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """The store's own lock on `retired_by` speaks for itself, not for the flag: its
    ValueError names the argument and the empty value, and nothing is retired."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        with pytest.raises(ValueError) as excinfo:
            catalog.retire(task_id, reason=REASON, retired_by="", retired_at=RETIRED_AT)

        assert str(excinfo.value) == "retired_by must be a non-empty string, got ''", str(
            excinfo.value
        )
        record = catalog.get_record(task_id)
        assert record is not None
        assert record.admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_a_naive_retired_at_is_refused_naming_the_argument_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """A retired_at without an offset cannot be ordered, so the store refuses it,
    naming the argument and the value it got, and nothing is retired."""
    naive = datetime(2026, 12, 1, 9, 30)
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        with pytest.raises(ValueError) as excinfo:
            catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=naive)

        assert str(excinfo.value) == (
            f"retired_at must be timezone-aware (ISO-8601 with an offset), got {naive!r}"
        ), str(excinfo.value)
        record = catalog.get_record(task_id)
        assert record is not None
        assert record.admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_a_reason_that_is_no_text_is_a_refusal_not_a_malformed_call(tmp_path: Path) -> None:
    """A reason that survives no strip is refused as a retire, whatever came in: the
    refusal is the audit's `say why`, not a TypeError about the type, and the record
    stays admitted with no audit row."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        with pytest.raises(RetireRefused) as excinfo:
            catalog.retire(
                task_id,
                reason=None,  # type: ignore[arg-type]
                retired_by=RETIRED_BY,
                retired_at=RETIRED_AT,
            )

        assert str(excinfo.value) == (
            f"cannot retire {task_id}: say why, in a reason that survives a strip"
        ), str(excinfo.value)
        record = catalog.get_record(task_id)
        assert record is not None
        assert record.admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


# --- retire: the stamps ---------------------------------------------------------------------------


def test_a_retire_stamps_the_record_with_the_clock_and_the_audit_with_the_call(
    tmp_path: Path,
) -> None:
    """The retired record's `updated_at` is the store's clock at the retire, not the
    collected one it carried; the audit row keeps the caller's reason, name and instant."""
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        task_id = store(catalog, 4821)
        clock.advance(HOUR)

        moved = catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert moved.updated_at == clock.now, moved.updated_at
        assert moved.retire_reason == STRIPPED, moved.retire_reason
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.updated_at == clock.now, stored.updated_at
        assert catalog.retirements(task_id) == (
            Retirement(task_id, RETIRED_BY, STRIPPED, RETIRED_AT),
        )
