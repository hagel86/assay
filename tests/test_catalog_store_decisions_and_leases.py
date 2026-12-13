"""Decisions and the lease of the file catalog: the exact SQL these rows travel through,
what a budgeted decision hands back, the fit of the logs to a budget, and the instant a
lease is free again."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import DECIDED, PULL_7, TTL, WRITER, FakeClock, tid

from assay.catalog.blobs import BlobMissing
from assay.catalog.records import DecisionRun
from assay.catalog.store import FileCatalog, LeaseStatus


@contextmanager
def traced(catalog: FileCatalog) -> Iterator[list[str]]:
    """Every SQL statement the catalog hands SQLite while the block runs, in order."""
    statements: list[str] = []
    catalog._conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        catalog._conn.set_trace_callback(None)


def _decide(
    catalog: FileCatalog,
    number: int,
    *,
    runs: Sequence[DecisionRun] = (),
    budget: int | None = None,
) -> str:
    """Record one rejection for ``tid(number)`` and return its id, as the collector does."""
    task_id = tid(number)
    catalog.record_decision(
        task_id,
        source_id="payments-core",
        outcome="rejected",
        code="empty_gold_patch",
        stage="split",
        collector_version=WRITER["collector_version"],
        config_hash=WRITER["config_hash"],
        detail=f"why {number}",
        runs=runs,
        log_budget=budget,
    )
    return task_id


# --- the statements the decisions and the lease travel through ------------------------------


def test_a_decision_is_written_and_read_through_the_statements_the_database_is_given(
    tmp_path: Path,
) -> None:
    """The guard before the write, the row's insert and the row's read are handed to
    SQLite in the spelling the catalog keeps them in: SQLite would answer another
    spelling alike, so a change to one is a change in what the catalog runs."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        with traced(catalog) as statements:
            _decide(catalog, 7)
            read = catalog.get_decision(PULL_7)

        guards = [s for s in statements if s.lower().startswith("select 1 from records")]
        assert guards == [f"SELECT 1 FROM records WHERE task_id = '{PULL_7}'"], guards

        inserts = [s for s in statements if "into decisions" in s.lower()]
        assert len(inserts) == 1, inserts
        assert inserts[0].startswith(
            "INSERT OR REPLACE INTO decisions"
            " (task_id, source_id, outcome, code, stage, duplicate_of, collector_version,"
            " config_hash, decided_at, detail, logs) VALUES ("
        ), inserts[0]

        reads = [s for s in statements if s.lower().startswith("select task_id, source_id")]
        assert reads == [
            "SELECT task_id, source_id, outcome, code, stage, duplicate_of, collector_version,"
            " config_hash, decided_at, detail, logs FROM decisions"
            f" WHERE task_id = '{PULL_7}'"
        ], reads

    assert read is not None


def test_the_fit_of_the_logs_reads_and_rewrites_through_the_statements_the_rows_ask_for(
    tmp_path: Path,
) -> None:
    """Fitting reads every decision that still names a log, oldest first, and rewrites
    the row whose logs it drops — through the statements the catalog spells."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        ref = catalog.put_blob(b"y" * 30)
        _decide(catalog, 1, runs=(DecisionRun("B", 1, 1, ref=ref, size=30),))
        with traced(catalog) as statements:
            _decide(catalog, 2, budget=10)

        reads = [s for s in statements if s.lower().startswith("select task_id, logs")]
        assert reads == [
            "SELECT task_id, logs FROM decisions WHERE logs <> '[]' ORDER BY decided_at, rowid"
        ], reads

        updates = [s for s in statements if s.lower().startswith("update decisions set logs")]
        assert len(updates) == 1, updates
        assert updates[0].startswith("UPDATE decisions SET logs = "), updates[0]
        assert updates[0].endswith(f"WHERE task_id = '{tid(1)}'"), updates[0]


def test_the_lease_is_taken_held_and_released_through_the_statements_the_row_ask_for(
    tmp_path: Path,
) -> None:
    """Taking, holding and releasing the lease is one row the catalog reads, writes and
    deletes — handed to SQLite in the spelling it keeps."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        with traced(catalog) as statements:
            assert catalog.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED
            holder = catalog.lease_holder()
            catalog.release_lease("run-1")

        takes = [s for s in statements if s.lower().startswith("select holder, expires_at")]
        assert takes == ["SELECT holder, expires_at FROM lease WHERE id = 1"] * 2, takes

        inserts = [s for s in statements if s.lower().startswith("insert or replace into lease")]
        assert len(inserts) == 1, inserts
        assert inserts[0].startswith(
            "INSERT OR REPLACE INTO lease (id, holder, expires_at) VALUES (1, 'run-1', "
        ), inserts[0]

        deletes = [s for s in statements if s.lower().startswith("delete from lease")]
        assert deletes == ["DELETE FROM lease WHERE id = 1 AND holder = 'run-1'"], deletes

    assert holder == "run-1"


# --- what a budget returns, and the fit of the logs ------------------------------------------


def test_with_a_budget_the_decision_comes_back_as_it_is_kept_after_the_fit(
    tmp_path: Path,
) -> None:
    """Under a budget that costs a run its log, ``record_decision`` hands back the
    decision as the catalog keeps it — the run named, its log dropped — not the runs as
    the caller handed them in."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        ref = catalog.put_blob(b"x" * 50)
        returned = catalog.record_decision(
            tid(7),
            source_id="payments-core",
            outcome="rejected",
            code="empty_gold_patch",
            stage="split",
            collector_version=WRITER["collector_version"],
            config_hash=WRITER["config_hash"],
            detail="why 7",
            runs=(DecisionRun("B", 1, 1, ref=ref, size=50),),
            log_budget=10,
        )
        with pytest.raises(BlobMissing):
            catalog.get_blob(ref)

    assert [(run.state, run.run, run.exit_code) for run in returned.runs] == [("B", 1, 1)]
    assert [(run.ref, run.size) for run in returned.runs] == [(None, 0)], returned.runs
    assert returned.detail == "why 7"


def test_a_fit_that_the_kept_bytes_meet_exactly_drops_nothing(tmp_path: Path) -> None:
    """The fit stops as soon as the blobs the decisions name hold no more than the
    budget: a budget the kept bytes meet exactly keeps them all."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        ref = catalog.put_blob(b"y" * 60)
        _decide(catalog, 1, runs=(DecisionRun("B", 1, 1, ref=ref, size=60),))
        _decide(catalog, 2, budget=60)

        kept = catalog.get_decision(tid(1))
        assert kept is not None
        assert [(run.ref, run.size) for run in kept.runs] == [(ref, 60)], kept.runs
        assert catalog.get_blob(ref) == b"y" * 60


def test_the_fit_walks_past_a_run_that_names_no_log_to_the_one_that_does(
    tmp_path: Path,
) -> None:
    """Dropping a decision's logs clears every run that names a blob, even when an
    earlier run of the same decision already named none."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        ref = catalog.put_blob(b"z" * 40)
        task_id = _decide(
            catalog,
            1,
            runs=(DecisionRun("A", 1, 0), DecisionRun("B", 2, 1, ref=ref, size=40)),
            budget=10,
        )

        kept = catalog.get_decision(task_id)
        assert kept is not None
        assert [(run.ref, run.size) for run in kept.runs] == [(None, 0), (None, 0)], kept.runs
        with pytest.raises(BlobMissing):
            catalog.get_blob(ref)


def test_after_a_drop_the_fit_counts_the_bytes_the_kept_decisions_still_name(
    tmp_path: Path,
) -> None:
    """Once the oldest decision's log is dropped, what is left is counted from the blobs
    the kept decisions still name — not from the blob just dropped: a drop that meets
    the budget leaves the next decision's log alone."""
    with FileCatalog(tmp_path, clock=FakeClock(DECIDED)) as catalog:
        big = catalog.put_blob(b"a" * 60)
        small = catalog.put_blob(b"b" * 10)
        _decide(catalog, 1, runs=(DecisionRun("B", 1, 1, ref=big, size=60),))
        task_id = _decide(catalog, 2, runs=(DecisionRun("B", 1, 1, ref=small, size=10),), budget=30)

        kept = catalog.get_decision(task_id)
        assert kept is not None
        assert [(run.ref, run.size) for run in kept.runs] == [(small, 10)], kept.runs
        assert catalog.get_blob(small) == b"b" * 10
        with pytest.raises(BlobMissing):
            catalog.get_blob(big)


# --- the lease and its busy timeout -----------------------------------------------------------


def test_a_lease_expired_to_the_very_instant_is_free_for_the_next_holder(
    tmp_path: Path,
) -> None:
    """The lease is held while its expiry is later than now: at the expiry instant it is
    over, so nobody holds it and the next holder takes it without a wait."""
    clock = FakeClock(DECIDED)
    with (
        FileCatalog(tmp_path, clock=clock) as first,
        FileCatalog(tmp_path, clock=clock) as second,
    ):
        assert first.acquire_lease("run-1", ttl=TTL) is LeaseStatus.ACQUIRED
        assert second.lease_holder() == "run-1"

        clock.advance(TTL)  # the lease runs out to this very instant
        assert second.lease_holder() is None
        assert second.acquire_lease("run-2", ttl=TTL) is LeaseStatus.ACQUIRED
        assert second.lease_holder() == "run-2"


def test_a_lease_wait_of_zero_sets_no_busy_timeout_and_restores_the_full_one_after(
    tmp_path: Path,
) -> None:
    """A held database is waited on no longer than the call itself may wait: with no wait
    named, the busy timeout is zero while the lease is tried, and the connection's own
    five seconds are put back before the call returns."""
    with FileCatalog(tmp_path) as catalog:
        with traced(catalog) as statements:
            assert (
                catalog.acquire_lease("run-1", ttl=TTL, wait=timedelta(0)) is LeaseStatus.ACQUIRED
            )

    assert "PRAGMA busy_timeout = 0" in statements, statements
    assert statements[-1] == "PRAGMA busy_timeout = 5000", statements


def test_the_busy_timeout_is_set_in_whole_milliseconds(tmp_path: Path) -> None:
    """The seconds a held database may be waited on reach SQLite as milliseconds."""
    with FileCatalog(tmp_path) as catalog:
        catalog._set_busy_timeout(1.0)
        timeout = catalog._conn.execute("PRAGMA busy_timeout").fetchone()[0]

    assert timeout == 1000, timeout
