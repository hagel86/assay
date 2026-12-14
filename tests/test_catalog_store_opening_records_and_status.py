"""The catalog's opening, its blob refusals, and the stamps a status move carries."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import COLLECTED
from test_catalog_store import (
    PULL_7,
    PULL_8,
    WRITER,
    FakeClock,
    hold_write_lock,
    make_record,
    sha256,
)

from assay.catalog import store as store_module
from assay.catalog.records import AdmissionStatus
from assay.catalog.store import (
    CatalogBusy,
    CatalogError,
    CatalogUnwritable,
    DuplicateContent,
    FileCatalog,
    InvalidTransition,
)

OTHER_PULL = "github:acme/billing:77"
HOUR = timedelta(hours=1)


# --- the catalog's own opening: where its state lives, and how its connection talks ------------


def test_a_new_catalog_creates_a_blobs_directory_named_blobs(tmp_path: Path) -> None:
    # The blob tree's name is part of the catalog root's layout on disk.
    catalog = FileCatalog(tmp_path)
    catalog.close()

    assert "blobs" in os.listdir(tmp_path), sorted(os.listdir(tmp_path))


def test_the_catalogs_connection_leaves_transaction_control_explicit(tmp_path: Path) -> None:
    # BEGIN IMMEDIATE, commit and rollback inside the store's transactions are its only
    # transaction control: the connection is opened with transactions off, so nothing
    # opens one behind the store's back.
    with FileCatalog(tmp_path) as catalog:
        assert catalog._conn.isolation_level is None, catalog._conn.isolation_level


def test_an_interrupt_right_after_a_transaction_begins_leaves_the_catalog_usable(
    tmp_path: Path,
) -> None:
    # An interrupt can land the instant a transaction has begun, before the code that would
    # undo it is entered. The beginning is inside what undoes it: the transaction is rolled
    # back, and the next write goes through — as the release of the lease must, at the end of
    # a run that was interrupted.
    record = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path) as catalog:
        real = catalog._conn

        class Interrupted:
            """The catalog's connection, interrupted — as Ctrl-C interrupts — after BEGIN."""

            def __getattr__(self, name: str) -> object:
                return getattr(real, name)

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                answer = real.execute(sql, *args)
                if sql == "BEGIN IMMEDIATE":
                    raise KeyboardInterrupt
                return answer

        catalog._conn = cast(Any, Interrupted())
        try:
            with pytest.raises(KeyboardInterrupt):
                catalog.upsert_record(record)
        finally:
            catalog._conn = real

        assert real.in_transaction is False
        assert catalog.upsert_record(record) == record


def test_a_read_held_off_by_a_writer_gives_up_after_the_configured_busy_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The connect-time busy timeout is the module's constant, not sqlite's five-second
    # default: a read an exclusive writer holds off comes back busy without sitting out.
    monkeypatch.setattr(store_module, "_BUSY_TIMEOUT_SECONDS", 0.2)
    record = make_record(PULL_7, "payments-core")
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record)
        other = hold_write_lock(tmp_path, mode="EXCLUSIVE")
        try:
            began = time.monotonic()
            with pytest.raises(CatalogBusy):
                catalog.get_record(record.task_id)
            waited = time.monotonic() - began
        finally:
            other.rollback()
            other.close()

    assert waited < 2.0, waited


# --- put_blob reports an unwritable catalog ----------------------------------------------------


def test_a_refused_put_blob_names_the_catalog_root(tmp_path: Path) -> None:
    # A blob store that cannot be written to is reported as the catalog being unwritable,
    # saying which catalog root could not take the bytes.
    with FileCatalog(tmp_path) as catalog:
        (tmp_path / "blobs").chmod(0o555)
        try:
            with pytest.raises(CatalogUnwritable) as info:
                catalog.put_blob(b"a patch the store cannot hold")
        finally:
            (tmp_path / "blobs").chmod(0o755)

    message = str(info.value)
    assert message.startswith("cannot write the catalog at"), message
    assert str(catalog.root) in message, message


# --- the refusal of a forbidden upsert move names the record -----------------------------------


def test_an_upsert_refused_by_the_status_guard_names_the_task_and_both_statuses(
    tmp_path: Path,
) -> None:
    task_id = PULL_7
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=AdmissionStatus.RETIRED))

        with pytest.raises(InvalidTransition) as info:
            catalog.upsert_record(make_record(task_id, "payments-core"))

    assert str(info.value) == f"cannot move {task_id} from retired to admitted", str(info.value)


# --- a twin refusal names the oldest holder by instant, not by text -----------------------------


def test_a_twin_refusal_names_the_oldest_holder_by_instant_not_by_text(tmp_path: Path) -> None:
    # Two tasks hold one hash, collected two hours apart by the instant but ordered the
    # other way as written text (+02:00 sorts after +00:00 only in the wrong reading):
    # the refusal names the older instant.
    content_hash = sha256(b"the same task text collected twice, stamped apart")
    oldest = make_record(
        PULL_7,
        "payments-core",
        content_hash,
        collected_at=datetime(2026, 12, 1, 23, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    newer = make_record(
        OTHER_PULL, "billing", content_hash, collected_at=datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(oldest)
        catalog.upsert_record(newer)

        with pytest.raises(DuplicateContent) as info:
            catalog.upsert_unique_record(make_record(PULL_8, "payments-core", content_hash))

    assert info.value.duplicate_of == oldest.task_id, info.value.duplicate_of
    assert str(info.value) == (
        f"cannot upsert a record for {PULL_8}: {PULL_7} already holds this content"
    ), str(info.value)


# --- the stamp a set_status call is refused for -------------------------------------------------


def test_set_status_refusing_a_non_string_collector_version_names_the_argument(
    tmp_path: Path,
) -> None:
    task_id = PULL_7
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(
            make_record(task_id, "payments-core", status=AdmissionStatus.CANDIDATE)
        )

        with pytest.raises(ValueError) as info:
            catalog.set_status(
                task_id,
                AdmissionStatus.PENDING_REVIEW,
                collector_version=123,  # type: ignore[arg-type]
                config_hash=WRITER["config_hash"],
            )

    assert str(info.value) == "collector_version must be a non-empty string, got 123", str(
        info.value
    )


def test_set_status_refusing_a_non_string_config_hash_names_the_argument(tmp_path: Path) -> None:
    task_id = PULL_7
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(
            make_record(task_id, "payments-core", status=AdmissionStatus.CANDIDATE)
        )

        with pytest.raises(ValueError) as info:
            catalog.set_status(
                task_id,
                AdmissionStatus.PENDING_REVIEW,
                collector_version=WRITER["collector_version"],
                config_hash=123,  # type: ignore[arg-type]
            )

    assert str(info.value) == "config_hash must be a non-empty string, got 123", str(info.value)


def test_set_status_of_an_unknown_task_says_no_record_is_stored_for_it(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog, pytest.raises(CatalogError) as info:
        catalog.set_status(PULL_8, AdmissionStatus.ADMITTED, **WRITER)

    assert str(info.value) == f"no record is stored for {PULL_8}", str(info.value)


def test_a_set_status_refused_by_the_status_guard_names_the_task_and_both_statuses(
    tmp_path: Path,
) -> None:
    task_id = PULL_7
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(make_record(task_id, "payments-core", status=AdmissionStatus.RETIRED))

        with pytest.raises(InvalidTransition) as info:
            catalog.set_status(task_id, AdmissionStatus.ADMITTED, **WRITER)

    assert str(info.value) == f"cannot move {task_id} from retired to admitted", str(info.value)


# --- a status move stamps a fresh updated_at ----------------------------------------------------


def test_a_status_move_stamps_a_fresh_updated_at_from_the_clock(tmp_path: Path) -> None:
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        catalog.upsert_record(
            make_record(PULL_7, "payments-core", status=AdmissionStatus.CANDIDATE)
        )
        clock.advance(HOUR)

        moved = catalog.set_status(PULL_7, AdmissionStatus.PENDING_REVIEW, **WRITER)

        assert moved.updated_at == clock.now, moved.updated_at
        assert moved.collected_at == COLLECTED, moved.collected_at

    with FileCatalog(tmp_path) as catalog:
        stored = catalog.get_record(PULL_7)
        assert stored is not None
        assert stored.updated_at == COLLECTED + HOUR, stored.updated_at
        assert stored.admission_status is AdmissionStatus.PENDING_REVIEW
