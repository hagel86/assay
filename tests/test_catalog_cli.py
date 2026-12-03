"""The catalog CLI (E9): ``list`` filters, ``show`` metadata, ``retire`` keeps the blobs.

The store tests build records through ``test_catalog_store.make_record`` and query
``FileCatalog.list_records``/``retire`` directly; the CLI tests run ``assay.cli.main``
the way a user does, over a tmp catalog named by a collector YAML. Only one backend
exists at this base — the file catalog over SQLite — so the store tests are its.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import COLLECTED
from test_catalog_store import make_record

from assay.catalog.records import AdmissionStatus, RecordFilter
from assay.catalog.store import FileCatalog


def tid(number: int) -> str:
    return f"github:acme/payments-core:{number}"


def store(catalog: FileCatalog, number: int, **overrides: Any) -> str:
    """Store one admitted record under ``github:acme/payments-core:<number>``."""
    record = make_record(tid(number), "payments-core", collected_at=COLLECTED, **overrides)
    catalog.upsert_record(record)
    return record.task_id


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
