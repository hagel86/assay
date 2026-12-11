"""SQLite-backed catalog store (PLAN T04)."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, cast

import pytest
from conftest import COLLECTED, MERGED, make_task_record

import assay
from assay.catalog import migrations, records
from assay.catalog import store as store_module
from assay.catalog.blobs import BlobCorrupt
from assay.catalog.records import (
    DECISION_STAGES,
    SOURCE_REMOVED,
    AdmissionStatus,
    Decision,
    Retirement,
    ReviewVerdict,
    SourceRemoval,
    TaskRecord,
    Watermark,
)
from assay.catalog.store import (
    CatalogBusy,
    CatalogCorrupt,
    CatalogError,
    CatalogSchemaGap,
    CatalogSchemaTooNew,
    CatalogUnwritable,
    DuplicateContent,
    FileCatalog,
    InvalidTransition,
    LeaseStatus,
    Stamp,
)
from assay.config.schema import RemovePolicy
from assay.serde import from_json_dict, to_json_dict

PATCH = b"diff --git a/tests/test_refund.py b/tests/test_refund.py\n+def test_retry_twice(): ...\n"
WRITER = {
    "collector_version": "1.9.0+sha.7d3f2aa",
    "config_hash": "sha256:" + hashlib.sha256(b"writer config").hexdigest(),
}
HOUR = timedelta(hours=1)
LATEST_SCHEMA = migrations._migrations()[-1][0]  # the version a current catalog is at
TTL = timedelta(minutes=5)

# The child of the cross-process lease test: acquire, announce, hold, release.
LEASE_HOLDER_SCRIPT = """
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

from assay.catalog.store import FileCatalog, LeaseStatus

root, holder, seconds = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
with FileCatalog(root) as catalog:
    if catalog.acquire_lease(holder, ttl=timedelta(minutes=5)) is not LeaseStatus.ACQUIRED:
        print("unavailable", flush=True)
        sys.exit(3)
    print("acquired", flush=True)
    time.sleep(seconds)
    catalog.release_lease(holder)
"""


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def make_record(
    task_id: str,
    source_id: str,
    content_hash: str | None = None,
    *,
    status: AdmissionStatus = AdmissionStatus.ADMITTED,
    collected_at: datetime = COLLECTED,
    **overrides: object,
) -> TaskRecord:
    """A valid record named by ``task_id`` and ``source_id``, with a distinct content hash."""
    fields: dict[str, object] = {
        "task_id": task_id,
        "source": replace(make_task_record().source, source_id=source_id),
        "content_hash": content_hash or sha256(task_id.encode()),
        "collected_at": collected_at,
        "updated_at": collected_at,
        "admission_status": status,
        "rejection_code": "gate_failed" if status is AdmissionStatus.REJECTED else None,
    }
    fields.update(overrides)
    return replace(make_task_record(), **fields)  # type: ignore[arg-type]


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def test_blob_round_trips_and_survives_reopening(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        ref = catalog.put_blob(PATCH)

    assert ref == sha256(PATCH)
    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_blob(ref) == PATCH


def test_corrupted_blob_is_reported_as_corrupt(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        ref = catalog.put_blob(PATCH)

    assert ref == sha256(PATCH)
    stored = next(tmp_path.rglob(ref.removeprefix("sha256:")))
    stored.write_bytes(PATCH[:-5])
    with FileCatalog(tmp_path) as catalog, pytest.raises(BlobCorrupt):
        catalog.get_blob(ref)


def test_record_persists_into_a_new_catalog_and_unknown_id_reads_none(tmp_path: Path) -> None:
    record = make_record("github:acme/payments-core:4821", "payments-core")
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        stored = catalog.upsert_record(record)

    assert stored == record
    with FileCatalog(tmp_path, clock=clock) as catalog:
        assert catalog.get_record(record.task_id) == record
        assert catalog.get_record("github:acme/payments-core:9999") is None


def test_upsert_updates_a_changed_record_and_leaves_an_identical_one_alone(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    first = make_record("github:acme/payments-core:4821", "payments-core")
    changed = replace(first, flake_runs=5)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(first)

        clock.advance(HOUR)
        catalog.upsert_record(changed)

        after_change = catalog.get_record(first.task_id)
        assert after_change == replace(changed, updated_at=clock.now)
        assert after_change.flake_runs == 5

        # Same content, but the caller stamped a newer `updated_at`: nothing may move.
        clock.advance(HOUR)
        catalog.upsert_record(replace(changed, updated_at=clock.now))

        assert catalog.get_record(first.task_id) == after_change


def test_a_second_source_cannot_take_over_an_existing_task_id(tmp_path: Path) -> None:
    task_id = "github:acme/payments-core:4821"
    earlier = make_record(task_id, "payments-core")
    later = make_record(task_id, "payments-core-mirror")
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(earlier)

        with pytest.raises(CatalogError) as info:
            catalog.upsert_record(later)

        assert type(info.value) is CatalogError
        assert str(info.value) == (
            "cannot upsert a record for github:acme/payments-core:4821:"
            " its source is payments-core, not payments-core-mirror"
        )
        assert catalog.get_record(task_id) == earlier
        assert catalog.task_ids_for_source("payments-core") == (task_id,)
        assert catalog.task_ids_for_source("payments-core-mirror") == ()


@pytest.mark.parametrize(
    ("start", "target", "rejection_code"),
    [
        (AdmissionStatus.CANDIDATE, AdmissionStatus.PENDING_REVIEW, None),
        (AdmissionStatus.PENDING_REVIEW, AdmissionStatus.ADMITTED, None),
        (AdmissionStatus.PENDING_REVIEW, AdmissionStatus.REJECTED, "g2_pre_fix_failure"),
        (AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED, None),
        (AdmissionStatus.ADMITTED, AdmissionStatus.ORPHANED, None),
    ],
)
def test_allowed_status_transition_is_stored_and_persists(
    tmp_path: Path, start: AdmissionStatus, target: AdmissionStatus, rejection_code: str | None
) -> None:
    task_id = "github:acme/payments-core:4821"
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=start))

        moved = catalog.set_status(task_id, target, rejection_code=rejection_code, **WRITER)

        assert moved is not None
        assert moved.admission_status is target
        assert moved.rejection_code == rejection_code
    with FileCatalog(tmp_path) as catalog:
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is target
        assert stored.rejection_code == rejection_code


@pytest.mark.parametrize(
    ("current", "requested"),
    [
        (AdmissionStatus.REJECTED, AdmissionStatus.ADMITTED),
        (AdmissionStatus.RETIRED, AdmissionStatus.CANDIDATE),
    ],
)
def test_forbidden_status_transition_names_both_statuses_and_changes_nothing(
    tmp_path: Path, current: AdmissionStatus, requested: AdmissionStatus
) -> None:
    task_id = "github:acme/payments-core:4821"
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=current))

        with pytest.raises(InvalidTransition) as info:
            catalog.set_status(task_id, requested, **WRITER)

        assert current.value in str(info.value)
        assert requested.value in str(info.value)
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is current

        later = make_record("github:acme/payments-core:7", "payments-core")
        assert catalog.upsert_record(later) == later
        assert catalog.get_record(later.task_id) == later


def test_upsert_cannot_bypass_the_status_guard(tmp_path: Path) -> None:
    task_id = "github:acme/payments-core:4821"
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=AdmissionStatus.RETIRED))

        with pytest.raises(InvalidTransition):
            catalog.upsert_record(make_record(task_id, "payments-core"))

        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is AdmissionStatus.RETIRED


def test_set_status_of_an_unknown_task_is_a_catalog_error(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog, pytest.raises(CatalogError) as info:
        catalog.set_status("github:acme/payments-core:9999", AdmissionStatus.ADMITTED, **WRITER)

    assert not isinstance(info.value, InvalidTransition)


def test_watermarks_are_kept_per_source_and_persist(tmp_path: Path) -> None:
    payments = Watermark(last_merged_at=COLLECTED, last_pull_number=4821)
    billing = Watermark(last_merged_at=None, last_pull_number=0)
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", payments, **WRITER)
        catalog.set_watermark("billing", billing, **WRITER)

        assert catalog.get_watermark("payments-core") == payments
        assert catalog.get_watermark("billing") == billing
        assert catalog.get_watermark("checkout") is None
    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_watermark("payments-core") == payments
        assert catalog.get_watermark("billing") == billing
        assert catalog.get_watermark("checkout") is None


def test_set_status_stamps_the_record_with_the_writers_build_and_config(tmp_path: Path) -> None:
    task_id = "github:acme/payments-core:4821"
    first = make_record(task_id, "payments-core", status=AdmissionStatus.CANDIDATE)
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(first)

        moved = catalog.set_status(task_id, AdmissionStatus.PENDING_REVIEW, **WRITER)

        assert moved.collector_version == WRITER["collector_version"]
        assert moved.config_hash == WRITER["config_hash"]
    with FileCatalog(tmp_path) as catalog:
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert (stored.collector_version, stored.config_hash) == tuple(WRITER.values())
        assert stored.collector_version != first.collector_version
        assert stored.config_hash != first.config_hash


def test_set_status_refuses_a_malformed_config_hash_and_changes_nothing(tmp_path: Path) -> None:
    task_id = "github:acme/payments-core:4821"
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(
            make_record(task_id, "payments-core", status=AdmissionStatus.CANDIDATE)
        )

        with pytest.raises(ValueError, match="config_hash"):
            catalog.set_status(
                task_id,
                AdmissionStatus.PENDING_REVIEW,
                collector_version="1.9.0",
                config_hash="not-a-hash",
            )

        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is AdmissionStatus.CANDIDATE


def test_set_status_refuses_a_non_string_stamp_and_changes_nothing(tmp_path: Path) -> None:
    task_id = "github:acme/payments-core:4821"
    with FileCatalog(tmp_path) as catalog:
        original = catalog.upsert_record(
            make_record(task_id, "payments-core", status=AdmissionStatus.CANDIDATE)
        )
        for collector_version, config_hash in (
            (123, WRITER["config_hash"]),
            (None, WRITER["config_hash"]),
            ("", WRITER["config_hash"]),
            (WRITER["collector_version"], 123),
            (WRITER["collector_version"], None),
            (WRITER["collector_version"], ""),
        ):
            with pytest.raises(ValueError, match="collector_version|config_hash"):
                catalog.set_status(
                    task_id,
                    AdmissionStatus.PENDING_REVIEW,
                    collector_version=collector_version,  # type: ignore[arg-type]
                    config_hash=config_hash,  # type: ignore[arg-type]
                )
        assert catalog.get_record(task_id) == original


def test_set_watermark_refuses_a_non_string_stamp_and_changes_nothing(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)
        for collector_version, config_hash in (
            (123, WRITER["config_hash"]),
            (None, WRITER["config_hash"]),
            ("", WRITER["config_hash"]),
            (WRITER["collector_version"], 123),
            (WRITER["collector_version"], None),
        ):
            with pytest.raises(ValueError, match="collector_version|config_hash"):
                catalog.set_watermark(
                    "payments-core",
                    Watermark(None, 2),
                    collector_version=collector_version,  # type: ignore[arg-type]
                    config_hash=config_hash,  # type: ignore[arg-type]
                )
        assert catalog.get_watermark("payments-core") == Watermark(None, 1)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_set_watermark_records_the_writers_build_and_config_per_source(tmp_path: Path) -> None:
    other = {"collector_version": "2.0.0+sha.0a1b2c3", "config_hash": sha256(b"other config")}
    mark = Watermark(last_merged_at=COLLECTED, last_pull_number=7)
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", mark, **WRITER)
        catalog.set_watermark("billing", mark, **other)

        assert catalog.get_watermark_stamp("checkout") is None
    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)
        assert catalog.get_watermark_stamp("billing") == Stamp(**other)
        assert catalog.get_watermark("payments-core") == mark


def test_a_later_watermark_write_replaces_the_stamp(tmp_path: Path) -> None:
    newer = {"collector_version": "1.9.1+sha.9e8d7c6", "config_hash": sha256(b"newer config")}
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)
        catalog.set_watermark("payments-core", Watermark(None, 2), **newer)

        assert catalog.get_watermark_stamp("payments-core") == Stamp(**newer)
        assert catalog.get_watermark("payments-core") == Watermark(None, 2)


def test_set_watermark_ignores_a_mark_older_than_or_equal_to_the_stored_one(
    tmp_path: Path,
) -> None:
    # A pull merged before the stored mark, and the stored mark itself, are both stale:
    # neither write lands, so the watermark and its stamp stay the stored ones.
    older = {"collector_version": "1.8.0+sha.0a1b2c3", "config_hash": sha256(b"older config")}
    stored = Watermark(last_merged_at=COLLECTED + HOUR, last_pull_number=2)
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", stored, **WRITER)

        catalog.set_watermark("payments-core", Watermark(COLLECTED, 1), **older)
        assert catalog.get_watermark("payments-core") == stored
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)

        catalog.set_watermark("payments-core", stored, **older)
        assert catalog.get_watermark("payments-core") == stored
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_set_watermark_ignores_a_mark_without_a_merge_time_over_a_dated_one(
    tmp_path: Path,
) -> None:
    # A mark that carries no merge time cannot be ordered against the stored one, so it
    # is never after it: a dated watermark survives the write, stamp included.
    stored = Watermark(last_merged_at=COLLECTED + HOUR, last_pull_number=2)
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", stored, **WRITER)

        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)

        assert catalog.get_watermark("payments-core") == stored
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_set_watermark_refuses_a_malformed_config_hash_and_changes_nothing(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)

        with pytest.raises(ValueError, match="config_hash"):
            catalog.set_watermark(
                "payments-core", Watermark(None, 2), collector_version="1.9.0", config_hash="x"
            )

        assert catalog.get_watermark("payments-core") == Watermark(None, 1)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_a_catalog_written_before_stamps_opens_with_its_watermarks_and_no_stamp(
    tmp_path: Path,
) -> None:
    (tmp_path / "blobs").mkdir()
    old = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None)
    first_migration = migrations._migrations()[0][1]
    for statement in first_migration.split(";"):
        if statement.strip():
            old.execute(statement)
    old.execute("PRAGMA user_version = 1")
    old.execute(
        "INSERT INTO watermarks (source_id, watermark_json) VALUES (?, ?)",
        ("payments-core", '{"last_merged_at": null, "last_pull_number": 5}'),
    )
    old.close()

    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_watermark("payments-core") == Watermark(None, 5)
        assert catalog.get_watermark_stamp("payments-core") is None
        catalog.set_watermark("payments-core", Watermark(None, 6), **WRITER)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)
    check = sqlite3.connect(tmp_path / "catalog.sqlite")
    assert check.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA
    check.close()


def test_a_catalog_newer_than_the_shipped_schema_is_a_clear_error(tmp_path: Path) -> None:
    with FileCatalog(tmp_path):
        pass
    conn = sqlite3.connect(tmp_path / "catalog.sqlite")
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    with pytest.raises(Exception, match="newer") as info:
        FileCatalog(tmp_path)

    assert isinstance(info.value, CatalogError)
    assert cast("CatalogSchemaTooNew", info.value).code == "catalog_schema_too_new"
    assert str(info.value) == (
        f"catalog schema version 99 is newer than this code supports (up to {LATEST_SCHEMA})"
    )
    # The file must be left at 99, not rewritten down to what this code ships.
    check = sqlite3.connect(tmp_path / "catalog.sqlite")
    assert check.execute("PRAGMA user_version").fetchone()[0] == 99
    check.close()


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_newer_schema_is_rejected_without_waiting_on_a_held_database(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path):
        pass
    conn = sqlite3.connect(tmp_path / "catalog.sqlite")
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    other = hold_write_lock(tmp_path)
    try:
        with pytest.raises(Exception, match="newer") as info:
            FileCatalog(tmp_path)
        assert isinstance(info.value, CatalogError)
        assert cast("CatalogSchemaTooNew", info.value).code == "catalog_schema_too_new"
    finally:
        other.rollback()
        other.close()


def test_a_gap_in_the_shipped_migrations_is_a_catalog_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A packaging mistake: the shipped list jumps from version 1 to a fake version 3.
    first = migrations._migrations()[0]
    monkeypatch.setattr(
        migrations, "_migrations", lambda: [first, (3, "CREATE TABLE ahead (id INTEGER);")]
    )

    with pytest.raises(Exception) as info:
        FileCatalog(tmp_path)

    assert isinstance(info.value, CatalogSchemaGap)
    assert info.value.code == "catalog_schema_gap"
    assert "1" in str(info.value)
    assert "3" in str(info.value)


def test_opening_a_current_catalog_does_not_rewrite_user_version(tmp_path: Path) -> None:
    with FileCatalog(tmp_path):
        pass
    path = tmp_path / "catalog.sqlite"
    before = int.from_bytes(path.read_bytes()[24:28], "big")

    with FileCatalog(tmp_path) as catalog:
        assert catalog._conn.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA

    assert int.from_bytes(path.read_bytes()[24:28], "big") == before


def test_task_ids_for_source_lists_admitted_rejected_and_retired_ids_sorted(
    tmp_path: Path,
) -> None:
    own = {
        status: make_record(f"github:acme/payments-core:{number}", "payments-core", status=status)
        for status, number in [
            (AdmissionStatus.ADMITTED, 9),
            (AdmissionStatus.REJECTED, 4),
            (AdmissionStatus.RETIRED, 7),
            (AdmissionStatus.CANDIDATE, 1),
            (AdmissionStatus.PENDING_REVIEW, 2),
            (AdmissionStatus.ORPHANED, 3),
        ]
    }
    listed = tuple(
        sorted(
            own[status].task_id
            for status in (
                AdmissionStatus.ADMITTED,
                AdmissionStatus.REJECTED,
                AdmissionStatus.RETIRED,
            )
        )
    )
    other = make_record("github:acme/billing:9", "billing")
    with FileCatalog(tmp_path) as catalog:
        for record in [*own.values(), other]:
            catalog.upsert_record(record)

        assert catalog.task_ids_for_source("payments-core") == listed
        assert catalog.task_ids_for_source("billing") == (other.task_id,)


def test_upsert_unique_refuses_a_hash_another_task_holds_and_stores_nothing(
    tmp_path: Path,
) -> None:
    older = make_record(PULL_7, "payments-core")
    twin = make_record(PULL_8, "payments-core", content_hash=older.content_hash)
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(older)

        with pytest.raises(DuplicateContent) as info:
            catalog.upsert_unique_record(twin)

        assert info.value.duplicate_of == PULL_7
        assert str(info.value) == (
            "cannot upsert a record for github:acme/payments-core:8:"
            " github:acme/payments-core:7 already holds this content"
        )
        assert catalog.get_record(PULL_8) is None
        assert catalog.get_record(PULL_7) == older

        # The holder itself is not its own twin: its re-upsert is an ordinary one.
        clock.advance(HOUR)
        moved = catalog.upsert_unique_record(replace(older, flake_runs=9))
        assert moved.flake_runs == 9
        assert catalog.get_record(PULL_7) == replace(older, flake_runs=9, updated_at=clock.now)


def test_upsert_unique_names_the_oldest_of_two_holders(tmp_path: Path) -> None:
    # Two tasks hold one hash, collected an hour apart: the refusal names the oldest
    # of the two by (collected_at, task_id), not the newest.
    content_hash = sha256(b"the same task text collected twice")
    oldest = make_record("github:acme/payments-core:4821", "payments-core", content_hash)
    newer = make_record(
        "github:acme/billing:77", "billing", content_hash, collected_at=COLLECTED + HOUR
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(oldest)
        catalog.upsert_record(newer)

        with pytest.raises(DuplicateContent) as info:
            catalog.upsert_unique_record(make_record(PULL_8, "payments-core", content_hash))

        assert info.value.duplicate_of == oldest.task_id
        assert catalog.get_record(PULL_8) is None


@pytest.mark.parametrize("upserted_first", ["older", "newer"])
def test_find_by_content_hash_returns_the_older_record_whatever_the_upsert_order(
    tmp_path: Path, upserted_first: str
) -> None:
    content_hash = sha256(b"same task text")
    older = make_record("github:acme/payments-core:4821", "payments-core", content_hash)
    newer = make_record(
        "github:acme/billing:77", "billing", content_hash, collected_at=COLLECTED + HOUR
    )
    order = {"older": (older, newer), "newer": (newer, older)}[upserted_first]
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        for record in order:
            clock.now = record.updated_at
            catalog.upsert_record(record)

        assert catalog.find_by_content_hash(content_hash) == older
        assert catalog.find_by_content_hash(sha256(b"never stored")) is None


def test_collector_version_and_config_hash_are_returned_unchanged(tmp_path: Path) -> None:
    stamped = [
        make_record(
            f"github:acme/payments-core:{number}",
            "payments-core",
            collector_version=f"1.{number}.0+sha.4be1c90",
            config_hash=sha256(f"config {number}".encode()),
        )
        for number in (1, 2)
    ]
    with FileCatalog(tmp_path) as catalog:
        for record in stamped:
            catalog.upsert_record(record)
    with FileCatalog(tmp_path) as catalog:
        for record in stamped:
            stored = catalog.get_record(record.task_id)
            assert stored is not None
            assert stored.collector_version == record.collector_version
            assert stored.config_hash == record.config_hash


def test_lease_is_exclusive_until_release_or_expiry(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    with (
        FileCatalog(tmp_path, clock=clock) as first,
        FileCatalog(tmp_path, clock=clock) as second,
    ):
        assert first.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED

        started = time.monotonic()
        assert second.acquire_lease("run-2", ttl=TTL, wait=timedelta(0)) is LeaseStatus.UNAVAILABLE
        assert time.monotonic() - started < 2

        first.release_lease("run-1")
        assert second.acquire_lease("run-2", ttl=TTL) is LeaseStatus.ACQUIRED

        clock.advance(TTL - timedelta(seconds=1))
        assert first.acquire_lease("run-3", ttl=TTL) is LeaseStatus.UNAVAILABLE

        clock.advance(timedelta(seconds=2))
        assert first.acquire_lease("run-3", ttl=TTL) is LeaseStatus.ACQUIRED


def test_the_holder_can_renew_the_lease_and_extend_its_expiry(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        assert catalog.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED
        clock.advance(timedelta(minutes=1))
        assert catalog.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED

        clock.advance(TTL - timedelta(seconds=1))
        with FileCatalog(tmp_path, clock=clock) as other:
            assert other.acquire_lease("run-2", ttl=TTL) is LeaseStatus.UNAVAILABLE

        clock.advance(timedelta(seconds=2))
        with FileCatalog(tmp_path, clock=clock) as other:
            assert other.acquire_lease("run-2", ttl=TTL) is LeaseStatus.ACQUIRED


def test_only_the_holder_can_release_the_lease(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    with (
        FileCatalog(tmp_path, clock=clock) as first,
        FileCatalog(tmp_path, clock=clock) as second,
    ):
        assert first.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED

        second.release_lease("run-2")  # not the holder: nothing is released
        first.release_lease("never-held")
        assert second.acquire_lease("run-2", ttl=TTL) is LeaseStatus.UNAVAILABLE

        first.release_lease("run-1")  # the holder: now it is free
        assert second.acquire_lease("run-2", ttl=TTL) is LeaseStatus.ACQUIRED


def test_lease_waits_for_another_process_to_release_it(tmp_path: Path) -> None:
    source_root = Path(assay.__file__).resolve().parent.parent
    env = dict(
        os.environ, PYTHONPATH=os.pathsep.join([str(source_root), os.environ.get("PYTHONPATH", "")])
    )
    child = subprocess.Popen(
        [sys.executable, "-c", LEASE_HOLDER_SCRIPT, str(tmp_path), "child-run", "1.0"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    # A daemon thread relays the child's stdout and signals its end with an empty line,
    # so a child that prints nothing cannot block the parent on the read.
    lines: queue.Queue[bytes] = queue.Queue()

    def relay(stream: IO[bytes], sink: queue.Queue[bytes]) -> None:
        for line in stream:
            sink.put(line)
        sink.put(b"")

    threading.Thread(target=relay, args=(child.stdout, lines), daemon=True).start()
    try:
        assert lines.get(timeout=20) == b"acquired\n"

        started = time.monotonic()
        with FileCatalog(tmp_path) as catalog:
            status = catalog.acquire_lease("parent-run", ttl=TTL, wait=timedelta(seconds=10))
        waited = time.monotonic() - started

        _, stderr = child.communicate(timeout=20)
        assert child.returncode == 0, stderr.decode()
        assert status is LeaseStatus.ACQUIRED
        assert waited > 0.3
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()


# --- another connection holds the database ------------------------------------------------


@pytest.fixture
def short_busy_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a held database give up after a fraction of a second instead of five."""
    monkeypatch.setattr(store_module, "_BUSY_TIMEOUT_SECONDS", 0.2)


def hold_read_lock(root: Path) -> sqlite3.Connection:
    """A second connection inside a read transaction: writers cannot commit until it ends."""
    other = sqlite3.connect(root / "catalog.sqlite", isolation_level=None)
    other.execute("BEGIN")
    other.execute("SELECT count(*) FROM records").fetchall()
    return other


def attempt(action: Callable[[], object]) -> object:
    """What ``action`` returned, or the exception it raised, so a test can assert on either."""
    try:
        return action()
    except Exception as exc:
        return exc


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_commit_that_fails_leaves_no_trace_and_the_catalog_usable(tmp_path: Path) -> None:
    kept = make_record("github:acme/payments-core:1", "payments-core")
    lost = make_record("github:acme/payments-core:2", "payments-core")
    later = make_record("github:acme/payments-core:3", "payments-core")
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(kept)
        reader = hold_read_lock(tmp_path)
        try:
            failure = attempt(lambda: catalog.upsert_record(lost))
        finally:
            reader.close()

        assert isinstance(failure, CatalogError)
        assert catalog.get_record(lost.task_id) is None  # the failed write is not visible
        assert catalog.upsert_record(later) == later  # and the next write goes through
    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_record(kept.task_id) == kept
        assert catalog.get_record(lost.task_id) is None
        assert catalog.get_record(later.task_id) == later


def test_a_migration_commit_that_fails_does_not_leave_its_transaction_open(
    tmp_path: Path,
) -> None:
    # A version-1 catalog still has a migration to apply, so apply() takes a write lock
    # and COMMITs; a held reader makes that COMMIT fail.
    conn = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None, timeout=0.2)
    for statement in migrations._migrations()[0][1].split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 1")
    conn.close()

    conn = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None, timeout=0.2)
    reader = hold_read_lock(tmp_path)
    try:
        failure = attempt(lambda: migrations.apply(conn))
    finally:
        reader.close()

    assert isinstance(failure, sqlite3.OperationalError)
    assert conn.in_transaction is False
    assert migrations.apply(conn) == LATEST_SCHEMA
    conn.close()


def hold_write_lock(root: Path, *, mode: str = "IMMEDIATE") -> sqlite3.Connection:
    """A second connection that took the write lock (``EXCLUSIVE`` also blocks readers)."""
    other = sqlite3.connect(root / "catalog.sqlite", isolation_level=None, check_same_thread=False)
    other.execute(f"BEGIN {mode}")
    return other


def release_later(other: sqlite3.Connection, seconds: float) -> threading.Timer:
    """End the other connection's transaction after ``seconds``, from another thread."""
    # check_same_thread is off for this connection, so the timer thread may close it.
    timer = threading.Timer(
        seconds,
        lambda: (other.rollback(), other.close()),  # type: ignore[func-returns-value]
    )
    timer.start()
    return timer


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_held_database_is_reported_as_busy_not_as_unwritable(tmp_path: Path) -> None:
    record = make_record("github:acme/payments-core:1", "payments-core")
    with FileCatalog(tmp_path) as catalog:
        other = hold_write_lock(tmp_path)
        try:
            written = attempt(lambda: catalog.upsert_record(record))
            marked = attempt(
                lambda: catalog.set_watermark("payments-core", record.watermark, **WRITER)
            )
            opened = attempt(lambda: FileCatalog(tmp_path).close())
        finally:
            other.rollback()
            other.close()

    for failure in (written, marked):
        assert type(failure) is CatalogBusy, failure
        assert failure.code == "catalog_busy"
        assert not isinstance(failure, CatalogUnwritable)
    # Opening a current catalog is no longer a write, so a held lock does not block it.
    assert opened is None


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_read_blocked_by_an_exclusive_lock_is_reported_as_busy(tmp_path: Path) -> None:
    record = make_record("github:acme/payments-core:1", "payments-core")
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record)
        other = hold_write_lock(tmp_path, mode="EXCLUSIVE")
        try:
            failures = [
                attempt(lambda: catalog.get_record(record.task_id)),
                attempt(lambda: catalog.get_watermark("payments-core")),
                attempt(lambda: catalog.get_watermark_stamp("payments-core")),
                attempt(lambda: catalog.task_ids_for_source("payments-core")),
                attempt(lambda: catalog.find_by_content_hash(record.content_hash)),
            ]
        finally:
            other.rollback()
            other.close()

    assert [type(failure) for failure in failures] == [CatalogBusy] * 5


class FailingConnection:
    """Stands in for the catalog's connection and fails every statement with one SQLite code."""

    def __init__(self, code: int) -> None:
        self.code = code

    def execute(self, *_args: object) -> sqlite3.Cursor:
        error = sqlite3.OperationalError("simulated")
        error.sqlite_errorcode = self.code
        raise error


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (sqlite3.SQLITE_BUSY, CatalogBusy),
        (sqlite3.SQLITE_LOCKED, CatalogBusy),
        (sqlite3.SQLITE_BUSY | (1 << 8), CatalogBusy),  # BUSY_RECOVERY
        (sqlite3.SQLITE_BUSY | (2 << 8), CatalogBusy),  # BUSY_SNAPSHOT
        (sqlite3.SQLITE_LOCKED | (1 << 8), CatalogBusy),  # LOCKED_SHAREDCACHE
        (sqlite3.SQLITE_CORRUPT, CatalogCorrupt),
        (sqlite3.SQLITE_CORRUPT | (1 << 8), CatalogCorrupt),  # CORRUPT_VTAB
        (sqlite3.SQLITE_NOTADB, CatalogCorrupt),
        (sqlite3.SQLITE_READONLY, CatalogUnwritable),
        (sqlite3.SQLITE_IOERR, CatalogUnwritable),
    ],
)
def test_sqlite_error_codes_map_to_their_catalog_errors(
    tmp_path: Path, code: int, expected: type[CatalogError]
) -> None:
    with FileCatalog(tmp_path) as catalog:
        real = catalog._conn
        catalog._conn = FailingConnection(code)  # type: ignore[assignment]
        try:
            failure = attempt(lambda: catalog.get_watermark("payments-core"))
        finally:
            catalog._conn = real

    assert type(failure) is expected


def test_a_corrupt_database_file_is_a_catalog_error(tmp_path: Path) -> None:
    (tmp_path / "catalog.sqlite").write_bytes(b"not a database, only junk bytes " * 50)

    failure = attempt(lambda: FileCatalog(tmp_path).close())

    assert type(failure) is CatalogCorrupt, failure
    assert failure.code == "catalog_corrupt"
    assert str(tmp_path) in str(failure)
    assert not isinstance(failure, sqlite3.Error)


@pytest.mark.usefixtures("short_busy_timeout")
def test_acquire_lease_waits_while_the_database_is_held(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        timer = release_later(hold_write_lock(tmp_path), 1.0)
        started = time.monotonic()
        status = attempt(
            lambda: catalog.acquire_lease("run-1", ttl=TTL, wait=timedelta(seconds=10))
        )
        waited = time.monotonic() - started
        timer.join()

    assert status is LeaseStatus.ACQUIRED
    assert 0.5 < waited < 5


@pytest.mark.usefixtures("short_busy_timeout")
def test_acquire_lease_gives_up_at_its_deadline_with_unavailable(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        other = hold_write_lock(tmp_path)
        try:
            started = time.monotonic()
            status = attempt(
                lambda: catalog.acquire_lease("run-1", ttl=TTL, wait=timedelta(seconds=1))
            )
            waited = time.monotonic() - started
        finally:
            other.rollback()
            other.close()

    assert status is LeaseStatus.UNAVAILABLE
    assert 0.8 < waited < 4


def test_acquire_lease_without_a_wait_does_not_sit_out_the_busy_timeout(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        other = hold_write_lock(tmp_path)
        try:
            started = time.monotonic()
            status = attempt(lambda: catalog.acquire_lease("run-1", ttl=TTL, wait=timedelta(0)))
            waited = time.monotonic() - started
        finally:
            other.rollback()
            other.close()

    assert status is LeaseStatus.UNAVAILABLE
    assert waited < 2  # the busy timeout is five seconds


def test_a_short_lease_wait_does_not_sleep_past_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "_LEASE_POLL_SECONDS", 5.0)
    with FileCatalog(tmp_path) as catalog:
        assert catalog.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED
        started = time.monotonic()
        status = catalog.acquire_lease("run-2", ttl=TTL, wait=timedelta(milliseconds=50))
        waited = time.monotonic() - started

    assert status is LeaseStatus.UNAVAILABLE
    assert waited < 2  # one poll interval is five seconds


def test_acquire_lease_leaves_the_connections_busy_timeout_as_it_found_it(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as catalog:
        assert catalog.acquire_lease("run-1", ttl=TTL, wait=timedelta(0)) is LeaseStatus.ACQUIRED
        timer = release_later(hold_write_lock(tmp_path), 0.5)
        failure = attempt(lambda: catalog.release_lease("run-1"))  # waits out the held database
        timer.join()

    assert failure is None


def test_read_only_catalog_root_fails_with_a_distinct_error(tmp_path: Path) -> None:
    if os.geteuid() == 0:  # root writes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    root = tmp_path / "catalog"
    root.mkdir()
    root.chmod(0o555)
    try:
        with pytest.raises(CatalogUnwritable) as info:
            with FileCatalog(root):
                pass
    finally:
        root.chmod(0o755)

    assert isinstance(info.value, CatalogError)
    assert info.value.code == "catalog_unwritable"


# --- decisions (C4.5) ---

PULL_7 = "github:acme/payments-core:7"
PULL_8 = "github:acme/payments-core:8"


def tid(number: int) -> str:
    return f"github:acme/payments-core:{number}"


DECIDED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def decide(catalog: FileCatalog, task_id: str = PULL_7, **overrides: object) -> Decision:
    fields: dict[str, object] = {
        "source_id": "payments-core",
        "outcome": "rejected",
        "code": "empty_gold_patch",
        "stage": "split",
        **WRITER,
    }
    fields.update(overrides)
    return catalog.record_decision(task_id, **fields)  # type: ignore[arg-type]


def test_a_rejection_decision_round_trips_and_persists(tmp_path: Path) -> None:
    clock = FakeClock(DECIDED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        stored = decide(catalog)

    expected = Decision(
        PULL_7, "payments-core", "rejected", "empty_gold_patch", "split", None,
        WRITER["collector_version"], WRITER["config_hash"], DECIDED,
    )  # fmt: skip
    assert stored == expected
    with FileCatalog(tmp_path, clock=clock) as catalog:
        assert catalog.get_decision(PULL_7) == expected
        assert catalog.get_decision(PULL_8) is None


def test_a_skipped_decision_with_merge_kind_unknown_round_trips(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        decide(catalog, outcome="skipped", code="merge_kind_unknown", stage="merge_base")

        got = catalog.get_decision(PULL_7)

    assert got is not None
    assert (got.outcome, got.code, got.stage, got.duplicate_of) == (
        "skipped",
        "merge_kind_unknown",
        "merge_base",
        None,
    )


def test_a_duplicate_decision_names_the_older_task(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        decide(
            catalog, outcome="duplicate", code="content_hash", stage="dedup", duplicate_of=PULL_8
        )

        got = catalog.get_decision(PULL_7)

    assert got is not None
    assert (got.outcome, got.duplicate_of) == ("duplicate", PULL_8)


def test_a_second_decision_for_the_same_id_replaces_the_first(tmp_path: Path) -> None:
    clock = FakeClock(DECIDED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        decide(catalog, outcome="skipped", code="merge_kind_unknown", stage="merge_base")
        clock.advance(HOUR)
        second = decide(catalog)

        assert catalog.get_decision(PULL_7) == second
        assert second.decided_at == DECIDED + HOUR
        rows = catalog._conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    assert rows == 1


@pytest.mark.parametrize("status", list(AdmissionStatus), ids=lambda status: status.value)
def test_a_decision_for_an_id_that_has_a_record_is_refused(
    tmp_path: Path, status: AdmissionStatus
) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        catalog.upsert_record(make_record(PULL_7, "payments-core", status=status))

        with pytest.raises(CatalogError) as info:
            decide(catalog)

        assert PULL_7 in str(info.value)
        assert catalog.get_decision(PULL_7) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"outcome": "skip"},
        {"outcome": "admitted"},
        {"code": ""},
        {"stage": ""},
        {"source_id": ""},
        {"collector_version": ""},
        {"config_hash": ""},
        {"outcome": "duplicate"},
        {"outcome": "rejected", "duplicate_of": PULL_8},
        {"outcome": "duplicate", "duplicate_of": "not a task id"},
        {"config_hash": "abc"},
        {"config_hash": "sha256:" + "x" * 64},
        {"outcome": "duplicate", "duplicate_of": PULL_7},
    ],
    ids=[
        "old-spelling-skip", "unknown-outcome", "empty-code", "empty-stage", "empty-source",
        "empty-version", "empty-config-hash", "duplicate-without-target",
        "target-without-duplicate", "bad-target", "config-hash-not-a-digest",
        "config-hash-not-hex", "duplicate-of-itself",
    ],
)  # fmt: skip
def test_a_malformed_decision_is_refused_and_stores_nothing(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        with pytest.raises(ValueError):
            decide(catalog, **overrides)

        assert catalog.get_decision(PULL_7) is None


def test_a_malformed_task_id_is_refused(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog, pytest.raises(ValueError):
        decide(catalog, "7")


def test_a_version_2_catalog_migrates_to_3_and_keeps_its_records_and_watermarks(
    tmp_path: Path,
) -> None:
    (tmp_path / "blobs").mkdir()
    old = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None)
    for _, script in migrations._migrations()[:2]:
        for statement in script.split(";"):
            if statement.strip():
                old.execute(statement)
    old.execute("PRAGMA user_version = 2")
    record = make_record(PULL_7, "payments-core")
    old.execute(
        "INSERT INTO records (task_id, source_id, content_hash, admission_status, collected_at,"
        " record_json) VALUES (?, ?, ?, ?, ?, ?)",
        (
            record.task_id,
            "payments-core",
            record.content_hash,
            record.admission_status.value,
            record.collected_at.isoformat(),
            json.dumps(to_json_dict(record)),
        ),
    )
    old.execute(
        "INSERT INTO watermarks (source_id, watermark_json, collector_version, config_hash)"
        " VALUES (?, ?, ?, ?)",
        ("payments-core", '{"last_merged_at": null, "last_pull_number": 5}', "1.9.0", "x"),
    )
    old.close()

    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        assert catalog.get_record(PULL_7) == record
        assert catalog.get_watermark("payments-core") == Watermark(None, 5)
        assert catalog.get_decision(PULL_8) is None
        decide(catalog, PULL_8)
        assert catalog.get_decision(PULL_8) is not None
    check = sqlite3.connect(tmp_path / "catalog.sqlite")
    assert check.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA
    check.close()


def test_a_naive_decision_time_is_refused_and_stores_nothing(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED.replace(tzinfo=None))) as catalog:
        with pytest.raises(ValueError, match="decided_at"):
            decide(catalog)

        assert catalog.get_decision(PULL_7) is None


def test_a_decision_is_public_API_of_the_records_module() -> None:
    assert "Decision" in records.__all__


# --- decision stages (C5) ---

STAGES = ("gate", "merge_base", "split", "statement", "validate", "dedup")


def test_the_decision_stages_are_the_six_settled_names() -> None:
    assert DECISION_STAGES == STAGES


@pytest.mark.parametrize("stage", STAGES)
def test_each_settled_decision_stage_is_accepted_and_round_trips(
    tmp_path: Path, stage: str
) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        stored = decide(catalog, stage=stage)

        assert stored.stage == stage
        assert catalog.get_decision(PULL_7) == stored


@pytest.mark.parametrize(
    "stage", ["Gate", "merge-base", "pre_gate", "skip", "split ", "validation", "stage"]
)
def test_any_other_decision_stage_is_refused_and_stores_nothing(tmp_path: Path, stage: str) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        with pytest.raises(ValueError, match="stage"):
            decide(catalog, stage=stage)

        assert catalog.get_decision(PULL_7) is None


def test_collector_documents_the_decision_stage_names() -> None:
    text = (Path(__file__).parent.parent / "docs" / "COLLECTOR.md").read_text()
    (line,) = [line for line in text.splitlines() if line.startswith("**Decision stages.**")]

    assert re.findall(r"`([a-z_]+)`", line) == list(STAGES)


# --- catalog meta: the canary id ---------------------------------------------------------


def migrate_to_version_3(root: Path) -> sqlite3.Connection:
    """A catalog database as the third migration leaves it: tables only, no canary yet."""
    (root / "blobs").mkdir()
    old = sqlite3.connect(root / "catalog.sqlite", isolation_level=None)
    for _, script in migrations._migrations()[:3]:
        for statement in script.split(";"):
            if statement.strip():
                old.execute(statement)
    old.execute("PRAGMA user_version = 3")
    return old


def is_guid(value: str) -> bool:
    """True for a canonical lower-case version 4 UUID string."""
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 4


def test_a_new_catalog_has_a_canary_id_that_is_a_guid(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        canary = catalog.canary_id

    assert is_guid(canary), canary


def test_the_canary_id_is_stable_across_reopens(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        first = catalog.canary_id
        assert is_guid(first), first
        assert catalog.canary_id == first
    with FileCatalog(tmp_path) as catalog:
        assert catalog.canary_id == first
    with FileCatalog(tmp_path) as catalog:
        assert catalog.canary_id == first


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM catalog_meta",
        "UPDATE catalog_meta SET canary_id = ''",
        "UPDATE catalog_meta SET canary_id = 'not-a-guid'",
        "UPDATE catalog_meta SET canary_id = upper(canary_id)",
        "UPDATE catalog_meta SET canary_id = '123e4567-e89b-12d3-a456-426614174000'",
    ],
)
def test_a_missing_or_malformed_canary_id_is_a_catalog_error_not_an_empty_string(
    tmp_path: Path, damage: str
) -> None:
    with FileCatalog(tmp_path):
        pass
    raw = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None)
    raw.execute(damage)
    raw.close()

    with FileCatalog(tmp_path) as catalog:
        with pytest.raises(CatalogCorrupt) as caught:
            _ = catalog.canary_id

    assert str(caught.value).startswith(
        f"the catalog at {tmp_path} is missing its canary id or it is not a valid GUID: "
    )


def test_two_catalogs_have_different_canary_ids(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "one") as one, FileCatalog(tmp_path / "two") as two:
        assert is_guid(one.canary_id), one.canary_id
        assert is_guid(two.canary_id), two.canary_id
        assert one.canary_id != two.canary_id


def test_a_version_3_catalog_migrates_to_the_latest_keeping_everything_and_gets_one_canary(
    tmp_path: Path,
) -> None:
    old = migrate_to_version_3(tmp_path)
    record = make_record(PULL_7, "payments-core")
    old.execute(
        "INSERT INTO records (task_id, source_id, content_hash, admission_status, collected_at,"
        " record_json) VALUES (?, ?, ?, ?, ?, ?)",
        (
            record.task_id,
            "payments-core",
            record.content_hash,
            record.admission_status.value,
            record.collected_at.isoformat(),
            json.dumps(to_json_dict(record)),
        ),
    )
    old.execute(
        "INSERT INTO decisions (task_id, source_id, outcome, code, stage, duplicate_of,"
        " collector_version, config_hash, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (PULL_8, "payments-core", "rejected", "empty_gold_patch", "split", None,
         WRITER["collector_version"], WRITER["config_hash"], DECIDED.isoformat()),
    )  # fmt: skip
    old.execute(
        "INSERT INTO watermarks (source_id, watermark_json, collector_version, config_hash)"
        " VALUES (?, ?, ?, ?)",
        ("payments-core", '{"last_merged_at": null, "last_pull_number": 5}', "1.9.0", "x"),
    )
    old.close()

    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        canary = catalog.canary_id
        assert catalog.get_record(PULL_7) == record
        decision = catalog.get_decision(PULL_8)
        assert decision is not None
        assert decision.code == "empty_gold_patch"
        assert catalog.get_watermark("payments-core") == Watermark(None, 5)
    assert is_guid(canary), canary
    with FileCatalog(tmp_path) as catalog:
        assert catalog.canary_id == canary
    check = sqlite3.connect(tmp_path / "catalog.sqlite")
    assert check.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA
    assert check.execute("SELECT COUNT(*) FROM catalog_meta").fetchone()[0] == 1
    check.close()


# --- known_task_ids -----------------------------------------------------------------------


def test_known_task_ids_hold_every_record_status_and_every_decision_of_the_source(
    tmp_path: Path,
) -> None:
    record_ids = {}
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        for number, status in enumerate(AdmissionStatus, start=10):
            task_id = f"github:acme/payments-core:{number}"
            record_ids[status] = task_id
            catalog.upsert_record(make_record(task_id, "payments-core", status=status))
        decide(catalog, PULL_7)
        decide(catalog, PULL_8, outcome="skipped", code="merge_kind_unknown", stage="gate")

        known = catalog.known_task_ids("payments-core")

    assert known == tuple(sorted([*record_ids.values(), PULL_7, PULL_8]))


def test_known_task_ids_leave_out_another_sources_records_and_decisions(tmp_path: Path) -> None:
    other_record = "github:acme/billing:5"
    other_decision = "github:acme/billing:6"
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        catalog.upsert_record(make_record(PULL_7, "payments-core"))
        catalog.upsert_record(make_record(other_record, "billing"))
        decide(catalog, PULL_8)
        decide(catalog, other_decision, source_id="billing")

        assert catalog.known_task_ids("payments-core") == (PULL_7, PULL_8)
        assert catalog.known_task_ids("billing") == (other_record, other_decision)
        assert catalog.known_task_ids("nobody") == ()


def test_known_task_ids_are_a_sorted_tuple_without_repeats(tmp_path: Path) -> None:
    ids = [f"github:acme/payments-core:{n}" for n in (30, 4, 21, 100, 9)]
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        for task_id in ids[:3]:
            catalog.upsert_record(make_record(task_id, "payments-core"))
        for task_id in ids[3:]:
            decide(catalog, task_id)
        decide(catalog, ids[3])  # a second decision replaces the first

        known = catalog.known_task_ids("payments-core")

    assert isinstance(known, tuple)
    assert known == tuple(sorted(ids))


def test_a_refused_second_source_leaves_the_id_with_the_first_source_only(
    tmp_path: Path,
) -> None:
    task_id = "github:acme/payments-core:4821"
    earlier = make_record(task_id, "payments-core")
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(earlier)

        with pytest.raises(CatalogError, match="payments-core-mirror"):
            catalog.upsert_record(make_record(task_id, "payments-core-mirror"))

        assert catalog.get_record(task_id) == earlier
        assert catalog.known_task_ids("payments-core") == (task_id,)
        assert catalog.known_task_ids("payments-core-mirror") == ()


# --- a task id is a record or a decision, never both --------------------------------------


def test_upsert_refuses_an_id_that_already_has_a_decision_and_stores_nothing(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        decision = decide(catalog, PULL_7)
        record = make_record(PULL_7, "payments-core")

        with pytest.raises(CatalogError, match="decision") as info:
            catalog.upsert_record(record)

        assert type(info.value) is CatalogError
        assert str(info.value) == (
            "cannot upsert a record for github:acme/payments-core:7: it already has a decision"
        )
        assert catalog.get_record(PULL_7) is None
        assert catalog.get_decision(PULL_7) == decision


def test_a_refused_upsert_leaves_other_ids_writable(tmp_path: Path) -> None:
    other = make_record(PULL_8, "payments-core")
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        decide(catalog, PULL_7)
        with pytest.raises(CatalogError):
            catalog.upsert_record(make_record(PULL_7, "payments-core"))

        assert catalog.upsert_record(other) == other
        assert catalog.get_record(PULL_8) == other


def test_upsert_refuses_a_decision_made_by_another_source(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        decide(catalog, PULL_7, source_id="payments-core-mirror")

        with pytest.raises(CatalogError, match="decision"):
            catalog.upsert_record(make_record(PULL_7, "payments-core"))

        assert catalog.get_record(PULL_7) is None


def test_an_existing_record_is_still_upserted_when_the_id_has_no_decision(tmp_path: Path) -> None:
    first = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        catalog.upsert_record(first)
        decide(catalog, PULL_8)

        assert catalog.upsert_record(first) == first
        assert catalog.upsert_record(replace(first, flake_runs=9)).flake_runs == 9


# --- upsert equality ignores collected_at and updated_at -----------------------------------


def test_reupserting_a_record_that_differs_only_in_collected_at_changes_nothing(
    tmp_path: Path,
) -> None:
    clock = FakeClock(COLLECTED)
    first = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(first)

        clock.advance(3 * HOUR)
        again = replace(first, collected_at=COLLECTED + 2 * HOUR, updated_at=COLLECTED + 2 * HOUR)
        returned = catalog.upsert_record(again)

        assert returned == first
        assert returned.updated_at == first.updated_at
        assert returned.collected_at == COLLECTED
        assert catalog.get_record(PULL_7) == first


def test_a_later_collected_at_and_updated_at_together_change_nothing(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    first = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(first)

        clock.advance(HOUR)
        later = replace(first, collected_at=clock.now, updated_at=clock.now)

        assert catalog.upsert_record(later) == first
        assert catalog.get_record(PULL_7) == first


def test_reupserting_with_an_earlier_collected_at_changes_nothing_either(tmp_path: Path) -> None:
    first = make_record(PULL_7, "payments-core", collected_at=COLLECTED + HOUR)
    with FileCatalog(tmp_path, clock=FakeClock(COLLECTED + 3 * HOUR)) as catalog:
        catalog.upsert_record(first)

        assert catalog.upsert_record(replace(first, collected_at=COLLECTED)) == first
        assert catalog.get_record(PULL_7) == first


def test_a_record_that_differs_in_another_field_as_well_is_still_stored(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    first = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(first)

        clock.advance(3 * HOUR)
        later = COLLECTED + 2 * HOUR
        stored = catalog.upsert_record(
            replace(first, collected_at=later, updated_at=later, flake_runs=9)
        )

        assert stored.flake_runs == 9
        assert stored.updated_at == clock.now
        assert catalog.get_record(PULL_7) == stored


# --- the status matrix ----------------------------------------------------------------------

S = AdmissionStatus
# Written out, not read from the store: every pair a record may move through, nothing implied.
ALLOWED_MOVES = {
    (S.CANDIDATE, S.PENDING_REVIEW),
    (S.CANDIDATE, S.REJECTED),
    (S.CANDIDATE, S.ADMITTED),
    (S.PENDING_REVIEW, S.ADMITTED),
    (S.PENDING_REVIEW, S.REJECTED),
    (S.ADMITTED, S.RETIRED),
    (S.ADMITTED, S.ORPHANED),
    (S.ORPHANED, S.ADMITTED),
}
ALL_MOVES = [(start, target) for start in S for target in S if start is not target]


def attempt_move(root: Path, start: AdmissionStatus, target: AdmissionStatus, how: str) -> bool:
    """True when the catalog stores the move, False when it refuses it as a bad transition."""
    task_id = "github:acme/payments-core:4821"
    code = "g2_pre_fix_failure" if target is S.REJECTED else None
    with FileCatalog(root, clock=FakeClock(COLLECTED + HOUR)) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=start))
        try:
            if how == "set_status":
                catalog.set_status(task_id, target, rejection_code=code, **WRITER)
            else:
                catalog.upsert_record(
                    make_record(task_id, "payments-core", status=target, rejection_code=code)
                )
        except InvalidTransition:
            stored = catalog.get_record(task_id)
            assert stored is not None
            assert stored.admission_status is start
            return False
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is target
        return True


@pytest.mark.parametrize("how", ["set_status", "upsert_record"])
@pytest.mark.parametrize(("start", "target"), ALL_MOVES, ids=lambda s: s.value)
def test_a_status_move_is_stored_exactly_when_the_matrix_allows_it(
    tmp_path: Path, start: AdmissionStatus, target: AdmissionStatus, how: str
) -> None:
    assert attempt_move(tmp_path, start, target, how) is ((start, target) in ALLOWED_MOVES)


def test_candidate_to_admitted_is_allowed_for_auto_admit(tmp_path: Path) -> None:
    assert attempt_move(tmp_path, S.CANDIDATE, S.ADMITTED, "set_status") is True


# --- an update keeps the stored collected_at (Code Boss, G5) -----------------------------------

SIX_AM = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def stored_collected_at(root: Path, task_id: str) -> str:
    raw = sqlite3.connect(root / "catalog.sqlite")
    try:
        row = raw.execute(
            "SELECT collected_at FROM records WHERE task_id = ?", (task_id,)
        ).fetchone()
    finally:
        raw.close()
    return str(row[0])


@pytest.mark.parametrize("change", [{"flake_runs": 9}, {"admission_status": S.ADMITTED}])
def test_a_record_collected_at_six_is_still_collected_at_six_after_an_update(
    tmp_path: Path, change: dict[str, object]
) -> None:
    clock = FakeClock(SIX_AM)
    first = make_record(PULL_7, "payments-core", status=S.PENDING_REVIEW, collected_at=SIX_AM)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(first)

        clock.advance(3 * HOUR)
        later = clock.now
        stored = catalog.upsert_record(
            replace(first, collected_at=later, updated_at=later, **change)  # type: ignore[arg-type]
        )

        assert stored != first
        assert stored.collected_at == SIX_AM
        assert stored.updated_at == later
        assert catalog.get_record(PULL_7) == stored
    assert stored_collected_at(tmp_path, PULL_7) == SIX_AM.isoformat()


# --- validation_ref (Gauntlet-29) -----------------------------------------------------------


def test_a_record_without_a_validation_ref_key_loads_with_none() -> None:
    record = make_record(PULL_7, "payments-core")
    assert record.validation_ref is None
    wire = to_json_dict(record)
    del wire["validation_ref"]  # as a record stored before the field existed reads back

    loaded = from_json_dict(TaskRecord, wire)

    assert loaded == record
    assert loaded.validation_ref is None


def test_a_set_validation_ref_round_trips_through_the_store_and_json(tmp_path: Path) -> None:
    ref = sha256(b"a validation blob")
    record = replace(make_record(PULL_7, "payments-core"), validation_ref=ref)
    with FileCatalog(tmp_path, clock=FakeClock(COLLECTED)) as catalog:
        catalog.upsert_record(record)
    assert from_json_dict(TaskRecord, to_json_dict(record)) == record
    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_record(PULL_7) == record


def test_a_malformed_validation_ref_is_refused() -> None:
    with pytest.raises(ValueError, match="validation_ref"):
        replace(make_record(PULL_7, "payments-core"), validation_ref="sha256:nothex")


# --- remove_source (E10) ----------------------------------------------------------------------


REMOVED_AT = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


def store_source(catalog: FileCatalog, source_id: str, *numbers: int, **overrides: Any) -> None:
    """Store one settled record per named pull, all under ``source_id``."""
    for number in numbers:
        catalog.upsert_record(
            make_record(tid(number), source_id, collected_at=COLLECTED, **overrides)
        )


def test_remove_source_records_the_policy_and_marks_the_records_removed(tmp_path: Path) -> None:
    """`keep` records the removal row, marks the source's records `removed`, cancels the
    source's pending items, drops the watermark — and stays admitted otherwise."""
    with FileCatalog(tmp_path, clock=FakeClock(REMOVED_AT)) as catalog:
        store_source(catalog, "payments-core", 4821)
        catalog.upsert_record(
            make_record(
                tid(4822),
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=COLLECTED,
            )
        )
        store_source(catalog, "other-source", 4823)
        catalog.set_watermark(
            "payments-core",
            Watermark(MERGED, 4822),
            collector_version=WRITER["collector_version"],
            config_hash=WRITER["config_hash"],
        )

        summary = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )

        assert summary == SourceRemoval(
            "payments-core", RemovePolicy.KEEP, "ops", REMOVED_AT, (), (tid(4822),), 2
        )
        kept = catalog.get_record(tid(4821))
        assert kept is not None
        # `keep` is not retire: the record stays admitted, only its source_status moves,
        # and nothing it was collected under — content hash, collection time — changes.
        assert kept.admission_status is AdmissionStatus.ADMITTED
        assert kept.source_status == "removed"
        assert kept.content_hash == sha256(tid(4821).encode())
        assert kept.collected_at == COLLECTED
        assert kept.updated_at == REMOVED_AT
        cancelled = catalog.get_record(tid(4822))
        assert cancelled is not None
        # An in-flight sign-off item cannot wait on a source that is gone: the cancel is
        # a reject with the removal reason and one audit row naming who cancelled it.
        assert cancelled.admission_status is AdmissionStatus.REJECTED
        assert cancelled.rejection_code == SOURCE_REMOVED
        assert cancelled.source_status == "removed"
        assert catalog.review_verdicts(tid(4822)) == (
            ReviewVerdict(tid(4822), "ops", "reject", (SOURCE_REMOVED,), (), REMOVED_AT),
        )
        other = catalog.get_record(tid(4823))
        assert other is not None
        assert other.admission_status is AdmissionStatus.ADMITTED
        assert other.source_status == "active"
        assert catalog.get_watermark("payments-core") is None
        assert catalog.get_watermark("other-source") is None
        assert catalog.source_removals() == (summary,)


def test_remove_source_marks_every_status_and_leaves_a_decision_alone(tmp_path: Path) -> None:
    """Every stored status is marked `removed` and keeps its own state; a decided pull
    that produced no record is not a record, so the removal does not touch it."""
    with FileCatalog(tmp_path, clock=FakeClock(REMOVED_AT)) as catalog:
        store_source(catalog, "payments-core", 4820, status=AdmissionStatus.CANDIDATE)
        store_source(catalog, "payments-core", 4821, status=AdmissionStatus.REJECTED)
        store_source(
            catalog,
            "payments-core",
            4822,
            status=AdmissionStatus.RETIRED,
            retire_reason="license change",
        )
        store_source(catalog, "payments-core", 4823, status=AdmissionStatus.ORPHANED)
        catalog.record_decision(
            tid(4824),
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version=WRITER["collector_version"],
            config_hash=WRITER["config_hash"],
        )

        summary = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )

        assert summary.retired == () and summary.cancelled == () and summary.marked == 4
        for number, status in (
            (4820, AdmissionStatus.CANDIDATE),
            (4821, AdmissionStatus.REJECTED),
            (4822, AdmissionStatus.RETIRED),
            (4823, AdmissionStatus.ORPHANED),
        ):
            record = catalog.get_record(tid(number))
            assert record is not None
            assert record.admission_status is status
            assert record.source_status == "removed"
        retired = catalog.get_record(tid(4822))
        assert retired is not None
        assert retired.retire_reason == "license change"
        decision = catalog.get_decision(tid(4824))
        assert decision is not None
        assert decision.source_id == "payments-core"


def test_a_second_remove_of_the_same_source_changes_nothing_more(tmp_path: Path) -> None:
    """Removing twice — a retry after a failed config rewrite — is idempotent: the
    removal row stays one, no verdict row is added, no record is written again."""
    with FileCatalog(tmp_path, clock=FakeClock(REMOVED_AT)) as catalog:
        store_source(catalog, "payments-core", 4821)
        catalog.upsert_record(
            make_record(
                tid(4822),
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=COLLECTED,
            )
        )

        first = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )
        second = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )

        assert second == SourceRemoval(
            "payments-core", RemovePolicy.KEEP, "ops", REMOVED_AT, (), (), 0
        )
        assert catalog.source_removals() == (first,)
        assert len(catalog.review_verdicts(tid(4822))) == 1
        cancelled = catalog.get_record(tid(4822))
        assert cancelled is not None
        assert cancelled.updated_at == REMOVED_AT


def test_remove_source_refuses_a_blank_remover_and_writes_nothing(tmp_path: Path) -> None:
    """The removal row must name who removed the source; a blank id is refused whole."""
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "payments-core", 4821)

        with pytest.raises(ValueError, match="removed_by"):
            catalog.remove_source(
                "payments-core", policy=RemovePolicy.KEEP, removed_by=" ", removed_at=REMOVED_AT
            )

        record = catalog.get_record(tid(4821))
        assert record is not None
        assert record.source_status == "active"
        assert catalog.source_removals() == ()


def test_a_naive_removal_time_is_refused_and_stores_nothing(tmp_path: Path) -> None:
    """Like every catalog write, the removal instant must carry an offset."""
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "payments-core", 4821)

        with pytest.raises(ValueError, match="removed_at"):
            catalog.remove_source(
                "payments-core",
                policy=RemovePolicy.KEEP,
                removed_by="ops",
                removed_at=datetime(2026, 12, 2, 8, 0),
            )

        assert catalog.source_removals() == ()


# --- remove_source with policy retire (E10) ---------------------------------------------------


STATEMENT = b"The refund retry loop double-charges cardholders."


def test_retire_policy_retires_only_the_admitted_records_with_the_removal_reason(
    tmp_path: Path,
) -> None:
    """`retire` moves the source's admitted records through the E9 retire path —
    reason `source_removed`, one audit row each — and marks everything `removed`.
    A record in any other state keeps its own state: already-retired keeps its
    earlier reason and gets no second audit row, a rejected one stays rejected.
    The audit instant is the removal's own, not the write's: the clock here runs an
    hour past it."""
    wrote_at = REMOVED_AT + HOUR
    with FileCatalog(tmp_path, clock=FakeClock(wrote_at)) as catalog:
        ref = catalog.put_blob(STATEMENT)
        catalog.upsert_record(
            make_record(
                tid(4821), "payments-core", problem_statement_ref=ref, collected_at=COLLECTED
            )
        )
        catalog.upsert_record(
            make_record(
                tid(4822),
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=COLLECTED,
            )
        )
        catalog.upsert_record(
            make_record(
                tid(4823), "payments-core", status=AdmissionStatus.REJECTED, collected_at=COLLECTED
            )
        )
        catalog.upsert_record(
            make_record(
                tid(4824),
                "payments-core",
                status=AdmissionStatus.RETIRED,
                retire_reason="license change",
                retired_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
                collected_at=COLLECTED,
            )
        )

        summary = catalog.remove_source(
            "payments-core", policy=RemovePolicy.RETIRE, removed_by="ops", removed_at=REMOVED_AT
        )

        assert summary == SourceRemoval(
            "payments-core", RemovePolicy.RETIRE, "ops", REMOVED_AT, (tid(4821),), (tid(4822),), 4
        )
        assert catalog.source_removals() == (summary,)
        retired = catalog.get_record(tid(4821))
        assert retired is not None
        assert retired.admission_status is AdmissionStatus.RETIRED
        assert retired.retire_reason == SOURCE_REMOVED
        assert retired.retired_at == REMOVED_AT
        assert retired.updated_at == wrote_at
        assert retired.source_status == "removed"
        assert catalog.retirements(tid(4821)) == (
            Retirement(tid(4821), "ops", SOURCE_REMOVED, REMOVED_AT),
        )
        earlier = catalog.get_record(tid(4824))
        assert earlier is not None
        assert earlier.retire_reason == "license change"
        assert earlier.retired_at == datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
        assert earlier.source_status == "removed"
        assert catalog.retirements(tid(4824)) == ()
        rejected = catalog.get_record(tid(4823))
        assert rejected is not None
        assert rejected.admission_status is AdmissionStatus.REJECTED
        assert rejected.rejection_code == "gate_failed"
        cancelled = catalog.get_record(tid(4822))
        assert cancelled is not None
        assert cancelled.rejection_code == SOURCE_REMOVED
        # Retire is not delete: the blob the record points at is still there, byte for byte.
        assert catalog.get_blob(ref) == STATEMENT


def test_removals_are_listed_oldest_first(tmp_path: Path) -> None:
    """`source_removals` reads the rows oldest first: by instant, then source id."""
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "a-source", 4821)
        store_source(catalog, "b-source", 4822)
        first = catalog.remove_source(
            "a-source", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )
        second = catalog.remove_source(
            "b-source",
            policy=RemovePolicy.KEEP,
            removed_by="ops",
            removed_at=datetime(2026, 12, 3, 8, 0, tzinfo=UTC),
        )

        assert catalog.source_removals() == (first, second)


def test_a_no_op_removal_with_a_different_policy_keeps_the_row_that_did_something(
    tmp_path: Path,
) -> None:
    """A keep removal after a completed retire moves nothing — the row must stay the
    retire's: its policy, its retired ids, its remover and instant. A row a no-op pass
    overwrote with 0/0/0 would tell every later reader of a retire that never happened."""
    wrote_at = REMOVED_AT + HOUR
    with FileCatalog(tmp_path, clock=FakeClock(wrote_at)) as catalog:
        store_source(catalog, "payments-core", 4821)
        catalog.upsert_record(
            make_record(
                tid(4822),
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=COLLECTED,
            )
        )
        first = catalog.remove_source(
            "payments-core", policy=RemovePolicy.RETIRE, removed_by="ops", removed_at=REMOVED_AT
        )
        assert first.retired == (tid(4821),) and first.cancelled == (tid(4822),)

        again = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="auditor", removed_at=wrote_at
        )

        assert again.retired == () and again.cancelled == () and again.marked == 0
        assert catalog.source_removals() == (
            SourceRemoval(
                "payments-core",
                RemovePolicy.RETIRE,
                "ops",
                REMOVED_AT,
                (tid(4821),),
                (tid(4822),),
                2,
            ),
        )
