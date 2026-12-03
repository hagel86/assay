"""The catalog CLI (E9): ``list`` filters, ``show`` metadata, ``retire`` keeps the blobs.

The store tests build records through ``test_catalog_store.make_record`` and query
``FileCatalog.list_records``/``retire`` directly; the CLI tests run ``assay.cli.main``
the way a user does, over a tmp catalog named by a collector YAML. Only one backend
exists at this base — the file catalog over SQLite — so the store tests are its.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import COLLECTED
from test_catalog_store import FakeClock, make_record

from assay.catalog.errors import CatalogError, RetireRefused, UnknownTask
from assay.catalog.records import (
    AdmissionStatus,
    GoldBinary,
    RecordFilter,
    Retirement,
    TaskRecord,
)
from assay.catalog.store import FileCatalog

RETIRED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
RETIRED_BY = "ops"
REASON = "  license change  "
STRIPPED = "license change"

STATEMENT = b"The refund retry loop double-charges cardholders."
TEST_PATCH = (
    b"diff --git a/tests/test_refund.py b/tests/test_refund.py\n+def test_retry_twice(): ...\n"
)
GOLD_PATCH = b"diff --git a/src/refund.py b/src/refund.py\n+while charged: retry()\n"
GOLD_BINARY = b"\x89PNG\r\n\x1a\nnot really a png, but bytes are bytes"
VALIDATION = b'{"fail_to_pass": ["tests/test_refund.py::test_retry_twice"]}'


def tid(number: int) -> str:
    return f"github:acme/payments-core:{number}"


def store(catalog: FileCatalog, number: int, **overrides: Any) -> str:
    """Store one admitted record under ``github:acme/payments-core:<number>``."""
    record = make_record(tid(number), "payments-core", collected_at=COLLECTED, **overrides)
    catalog.upsert_record(record)
    return record.task_id


def store_with_blobs(catalog: FileCatalog, number: int, **overrides: Any) -> TaskRecord:
    """One admitted record whose statement, patches, gold binary and validation are blobs."""
    record = make_record(
        tid(number),
        "payments-core",
        collected_at=COLLECTED,
        problem_statement_ref=catalog.put_blob(STATEMENT),
        test_patch_ref=catalog.put_blob(TEST_PATCH),
        gold_patch_ref=catalog.put_blob(GOLD_PATCH),
        validation_ref=catalog.put_blob(VALIDATION),
        gold_binaries=(
            GoldBinary(
                path="assets/logo.png",
                mode="100644",
                sha256=catalog.put_blob(GOLD_BINARY),
                size=len(GOLD_BINARY),
                status="added",
            ),
        ),
        **overrides,
    )
    catalog.upsert_record(record)
    return record


def blob_keys(record: TaskRecord) -> dict[str, str]:
    """Every blob key of the record, named: statement, patches, binaries, validation."""
    keys: dict[str, str] = {
        "statement": record.problem_statement_ref,
        "test_patch": record.test_patch_ref,
        "gold_patch": record.gold_patch_ref,
    }
    if record.validation_ref is not None:
        keys["validation"] = record.validation_ref
    for binary in record.gold_binaries:
        if binary.sha256 is not None:
            keys[f"gold_binary:{binary.path}"] = binary.sha256
    return keys


def stored(catalog: FileCatalog, number: int) -> TaskRecord:
    """The record stored under ``github:acme/payments-core:<number>``, never None."""
    record = catalog.get_record(tid(number))
    assert record is not None
    return record


# --- the store: list_records ----------------------------------------------------------------------


def test_list_records_lists_every_status_in_task_id_order(tmp_path: Path) -> None:
    """`list` with no filter lists every record, `retired` included: retire is not delete."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4823, status=AdmissionStatus.RETIRED, retire_reason="upstream_ref_missing")
        store(catalog, 4822, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)
        store(catalog, 4820, status=AdmissionStatus.REJECTED, rejection_code="gate_failed")
        store(catalog, 4819, status=AdmissionStatus.CANDIDATE, rejection_code=None)
        store(catalog, 4818, status=AdmissionStatus.ORPHANED, rejection_code=None)

        listed = catalog.list_records()

    assert [record.task_id for record in listed] == [
        tid(4818),
        tid(4819),
        tid(4820),
        tid(4821),
        tid(4822),
        tid(4823),
    ]


def test_list_records_filters_by_tenant(tmp_path: Path) -> None:
    """An exact-match tenant filter leaves every other tenant's records out."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4822, tenant="platform")
        store(catalog, 4823, tenant="platform")

        listed = catalog.list_records(RecordFilter(tenant="payments"))

    assert [record.task_id for record in listed] == [tid(4821)]
    assert all(record.tenant == "payments" for record in listed)


def test_list_records_takes_repeated_statuses_as_ors(tmp_path: Path) -> None:
    """`--status admitted --status retired` lists either: ORs live inside the field."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4822, status=AdmissionStatus.RETIRED, retire_reason="owner_request")
        store(catalog, 4823, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)

        both = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED))
        )
        one = catalog.list_records(RecordFilter(statuses=(AdmissionStatus.RETIRED,)))

    assert [record.task_id for record in both] == [tid(4821), tid(4822)]
    assert [record.task_id for record in one] == [tid(4822)]


def test_list_records_takes_repeated_visibilities_as_ors(tmp_path: Path) -> None:
    """`--visibility public --visibility held_out` lists either, and never `private`."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821, visibility="public")
        store(catalog, 4822, visibility="held_out")
        store(catalog, 4823, visibility="private")

        listed = catalog.list_records(RecordFilter(visibilities=("public", "held_out")))

    assert [record.task_id for record in listed] == [tid(4821), tid(4822)]


def test_list_records_filters_by_source(tmp_path: Path) -> None:
    """An exact-match source filter names one source's records only."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        other = make_record("gitlab:acme/docs-site:77", "docs-site", collected_at=COLLECTED)
        catalog.upsert_record(other)

        listed = catalog.list_records(RecordFilter(source_id="docs-site"))

    assert [record.task_id for record in listed] == ["gitlab:acme/docs-site:77"]


def test_list_records_ands_the_filter_fields(tmp_path: Path) -> None:
    """Every given field must match: a record meeting one field but not another stays out."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)  # admitted, payments, private: matches
        store(catalog, 4822, tenant="platform")  # wrong tenant
        store(catalog, 4823, status=AdmissionStatus.RETIRED, retire_reason="owner_request")
        store(catalog, 4824, visibility="public")  # wrong visibility
        store(catalog, 4825, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)

        matches = catalog.list_records(
            RecordFilter(
                tenant="payments",
                statuses=(AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED),
                visibilities=("private", "held_out"),
            )
        )

    assert [record.task_id for record in matches] == [tid(4821), tid(4823)]


# --- the store: retire ----------------------------------------------------------------------------


def test_retire_moves_an_admitted_record_audits_it_and_keeps_every_blob(
    tmp_path: Path,
) -> None:
    """Retire is not delete: the record moves with its reason and date, the audit row
    lands with it, and every blob still reads back and verifies against its ref."""
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        record = store_with_blobs(catalog, 4821)

        moved = catalog.retire(
            record.task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT
        )

        assert moved.admission_status is AdmissionStatus.RETIRED
        assert moved.retire_reason == STRIPPED  # the reason is stored stripped
        assert moved.retired_at == RETIRED_AT
        assert moved.collected_at == COLLECTED  # the first collection time is the record's
        assert [entry.task_id for entry in catalog.retirements(record.task_id)] == [record.task_id]
        audit = catalog.retirements(record.task_id)[0]
        assert audit == Retirement(record.task_id, RETIRED_BY, STRIPPED, RETIRED_AT)
        # Nothing left the blob store: every key reads back and hashes to its ref.
        for name, ref in blob_keys(moved).items():
            body = catalog.get_blob(ref)
            assert hashlib.sha256(body).hexdigest() == ref.removeprefix("sha256:"), name
        first_binary = moved.gold_binaries[0]
        assert first_binary.sha256 is not None
        assert catalog.get_blob(first_binary.sha256) == GOLD_BINARY


def test_retired_records_stay_listed_under_their_status(tmp_path: Path) -> None:
    """Retire is not delete: the record stays listed, under `--status retired` and unfiltered."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)
        catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        retired = catalog.list_records(RecordFilter(statuses=(AdmissionStatus.RETIRED,)))

    assert [record.task_id for record in retired] == [task_id]
    assert retired[0].retire_reason == STRIPPED
    assert retired[0].retired_at == RETIRED_AT


@pytest.mark.parametrize(
    ("status", "rejection"),
    [
        (AdmissionStatus.PENDING_REVIEW, None),
        (AdmissionStatus.REJECTED, "gate_failed"),
        (AdmissionStatus.CANDIDATE, None),
        (AdmissionStatus.ORPHANED, None),
    ],
)
def test_only_an_admitted_record_retires_and_a_refusal_writes_nothing(
    tmp_path: Path, status: AdmissionStatus, rejection: str | None
) -> None:
    """`pending_review`, `rejected`, `candidate` and `orphaned` refuse, naming their state."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821, status=status, rejection_code=rejection)

        with pytest.raises(RetireRefused) as excinfo:
            catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert str(excinfo.value) == f"cannot retire {task_id}: it is {status.value}, not admitted"
        unchanged = catalog.get_record(task_id)
        assert unchanged is not None
        assert unchanged.admission_status is status
        assert unchanged.retire_reason is None
        assert catalog.retirements(task_id) == ()


def test_retiring_twice_is_refused_not_a_no_op(tmp_path: Path) -> None:
    """An already-retired record refuses a second retire: the first audit row stands alone."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)
        catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        with pytest.raises(RetireRefused) as excinfo:
            catalog.retire(task_id, reason="again", retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert str(excinfo.value) == f"cannot retire {task_id}: it is retired, not admitted"
        assert len(catalog.retirements(task_id)) == 1


def test_a_blank_reason_refuses_the_retire(tmp_path: Path) -> None:
    """A reason that survives no strip retires nothing: the audit must say why."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        for blank in ("", "   ", "\n\t "):
            with pytest.raises(RetireRefused, match="say why"):
                catalog.retire(task_id, reason=blank, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_retiring_an_unknown_task_id_names_it(tmp_path: Path) -> None:
    """An id with no record is an unknown task, not a refusal: nothing to retire."""
    with FileCatalog(tmp_path) as catalog:
        with pytest.raises(CatalogError) as excinfo:
            catalog.retire(tid(9999), reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert isinstance(excinfo.value, UnknownTask)
        assert "no record is stored" in str(excinfo.value)
