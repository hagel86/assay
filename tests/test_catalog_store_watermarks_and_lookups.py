"""Watermark and stamp reads and writes, and the id and content-hash lookups of the store:
the refusals name the argument that was not usable, a half-written stamp reads as none, and
a shared hash is answered with the record collected first."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_catalog_store import WRITER, make_record, sha256, tid

from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, Stamp


def test_a_non_string_collector_version_is_refused_naming_it_and_writes_nothing(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)

        with pytest.raises(ValueError) as info:
            catalog.set_watermark(
                "payments-core",
                Watermark(None, 2),
                collector_version=123,  # type: ignore[arg-type]
                config_hash=WRITER["config_hash"],
            )

        assert str(info.value) == "collector_version must be a non-empty string, got 123"
        assert catalog.get_watermark("payments-core") == Watermark(None, 1)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_a_non_string_config_hash_is_refused_naming_it_and_writes_nothing(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)

        with pytest.raises(ValueError) as info:
            catalog.set_watermark(
                "payments-core",
                Watermark(None, 2),
                collector_version=WRITER["collector_version"],
                config_hash=None,  # type: ignore[arg-type]
            )

        assert str(info.value) == "config_hash must be a non-empty string, got None"
        assert catalog.get_watermark("payments-core") == Watermark(None, 1)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_a_config_hash_that_is_not_a_digest_is_refused_naming_it_and_writes_nothing(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.set_watermark("payments-core", Watermark(None, 1), **WRITER)

        with pytest.raises(ValueError) as info:
            catalog.set_watermark(
                "payments-core",
                Watermark(None, 2),
                collector_version=WRITER["collector_version"],
                config_hash="x",
            )

        assert str(info.value) == "config_hash must be a sha256:<64 hex digits> reference, got 'x'"
        assert catalog.get_watermark("payments-core") == Watermark(None, 1)
        assert catalog.get_watermark_stamp("payments-core") == Stamp(**WRITER)


def test_a_watermark_row_without_a_collector_version_reads_as_no_stamp(tmp_path: Path) -> None:
    # A watermark whose config hash was backfilled but whose collector version never was
    # (a row from between the first migration and the stamp one, repaired by hand) holds
    # half a stamp: neither half alone is the provenance a reader can rely on, so the
    # reader is told None, not a Stamp with a None half.
    with FileCatalog(tmp_path):
        pass
    raw = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None)
    raw.execute(
        "INSERT INTO watermarks (source_id, watermark_json, config_hash) VALUES (?, ?, ?)",
        (
            "payments-core",
            '{"last_merged_at": null, "last_pull_number": 5}',
            sha256(b"half config"),
        ),
    )
    raw.close()

    with FileCatalog(tmp_path) as catalog:
        assert catalog.get_watermark("payments-core") == Watermark(None, 5)
        assert catalog.get_watermark_stamp("payments-core") is None


def test_find_by_content_hash_orders_stored_times_as_instants_not_as_text(
    tmp_path: Path,
) -> None:
    # The stored stamps spell one order as text ('05:00+00:00' sorts before
    # '06:00+02:00') and the other as instants (04:00 UTC is earlier than 05:00 UTC):
    # the lookup answers with the record collected first, not the one whose stamp
    # sorts first.
    shared = sha256(b"one task text collected twice, two hours apart on paper")
    early = make_record(
        tid(5),
        "payments-core",
        shared,
        collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    later = make_record(
        tid(6), "payments-core", shared, collected_at=datetime(2026, 11, 17, 5, 0, tzinfo=UTC)
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(early)
        catalog.upsert_record(later)

        assert catalog.find_by_content_hash(shared) == early


def test_find_by_content_hash_breaks_an_instant_tie_by_task_id_not_by_the_record_text(
    tmp_path: Path,
) -> None:
    # Two records of one hash were collected at the same instant, spelled in two offsets,
    # so the tie goes to the task id that sorts first. The record JSON would sort the
    # other way here: the escaped quote in the first id sorts after the digit in the
    # second, so a lookup that compared the JSON would answer with the second record.
    shared = sha256(b"one task text, two spellings of the same instant")
    quoted = make_record(
        'github:acme/re"po:1',
        "payments-core",
        shared,
        collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
    )
    digit = make_record(
        "github:acme/re5po:1",
        "payments-core",
        shared,
        collected_at=datetime(2026, 11, 17, 8, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(quoted)
        catalog.upsert_record(digit)

        found = catalog.find_by_content_hash(shared)

        assert found is not None
        assert found.task_id == quoted.task_id, (found.task_id, quoted.task_id)
