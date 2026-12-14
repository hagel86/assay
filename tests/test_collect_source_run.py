"""Behaviour of ``collect_source``, ``_newer``, ``_transient`` and ``_RenewingRunner``."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import GitRepo
from hypothesis import given
from hypothesis import strategies as st
from test_collect_pipeline import (
    HOUR,
    IMAGE,
    SOURCE_ID,
    T0,
    Clock,
    CountingCatalog,
    History,
    decision_of,
    good,
    make_effective,
    run_once,
    second_catalog,
    tracked,
)

from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.collect.journal import JOURNAL_PAGE_SIZE, RunJournal, read_events
from assay.collect.pipeline import (
    LEASE_TTL,
    _LeaseLost,
    _newer,
    _RenewingRunner,
    _transient,
    collect_source,
)
from assay.config.loader import config_hash
from assay.git import GitError
from assay.sources.base import PullRequest
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def catalog(tmp_path: Path, clock: Clock) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog", clock=clock) as opened:
        yield opened


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


@given(
    ts=st.datetimes(timezones=st.just(UTC)),
    n1=st.integers(min_value=1, max_value=10_000),
    n2=st.integers(min_value=1, max_value=10_000),
)
def test_a_watermark_without_a_merge_time_is_never_newer_than_a_timed_watermark(
    ts: datetime, n1: int, n2: int
) -> None:
    timed = Watermark(ts, n1)
    untimed = Watermark(None, n2)
    assert not _newer(untimed, timed), f"{untimed} must not advance past {timed}"
    assert not _newer(timed, timed), f"{timed} must not be strictly newer than itself"
    assert _newer(timed, None), f"{timed} must advance past no watermark"
    assert _newer(timed, untimed), f"{timed} must advance past an untimed watermark"


def test_a_git_error_with_only_cause_or_only_context_oserror_is_transient_and_aborts(
    history: History, catalog: FileCatalog, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Explicit __cause__ without __context__ (chained outside an except block).
    cause_only = GitError("git checkout failed", 1, "")
    cause_only.__cause__ = OSError(28, "No space left on device")
    assert cause_only.__context__ is None
    assert _transient(cause_only), "GitError with OSError __cause__ alone must be transient"

    # Implicit __context__ without __cause__ (raised without `from` inside except OSError).
    context_only: GitError
    try:
        try:
            raise OSError(28, "No space left on device")
        except OSError:
            raise GitError("git checkout failed", 1, "")  # noqa: B904  # implicit __context__ only
    except GitError as exc:
        context_only = exc
    assert context_only.__cause__ is None
    assert isinstance(context_only.__context__, OSError)
    assert _transient(context_only), "GitError with OSError __context__ alone must be transient"

    # End-to-end: raising the __cause__-only error from checkout aborts without deciding the pull.
    history.land(1)

    def fail_checkout(*_args: object, **_kwargs: object) -> None:
        raise cause_only

    monkeypatch.setattr("assay.git.checkout", fail_checkout)
    with pytest.raises(GitError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert catalog.get_decision("github:acme/payments-core:1") is None


def test_the_renewing_runner_forwards_its_timeout_and_names_its_holder_when_the_lease_is_lost(
    catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    inner = FakeTestRunner([(0, "ok")])
    runner = _RenewingRunner(inner, catalog, "worker-7", LEASE_TTL)  # type: ignore[arg-type]
    expected_timeout = timedelta(seconds=33)

    assert catalog.acquire_lease("worker-7", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED
    result = runner.run(IMAGE, tmp_path, ("pytest",), expected_timeout)

    assert result == (0, "ok")
    assert len(inner.calls) == 1
    assert inner.calls[0].timeout == expected_timeout, inner.calls[0].timeout

    catalog.release_lease("worker-7")
    with second_catalog(tmp_path, clock) as other:
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED
        with pytest.raises(_LeaseLost) as exc_info:
            runner.run(IMAGE, tmp_path, ("pytest",), expected_timeout)

    assert "worker-7" in str(exc_info.value), (
        f"expected holder name in _LeaseLost message, got {str(exc_info.value)!r}"
    )


def test_a_tracked_source_with_only_a_ticket_linker_runs_and_filters_by_the_linker(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    history.land(2)
    workdir = tmp_path / "work"
    workdir.mkdir()

    result = collect_source(
        tracked(),
        history.source,
        catalog,
        FakeTestRunner(good(1)),  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
        linked_tickets=lambda pull: ("12",) if pull.number == 1 else (),
        tracker=None,
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert result.decisions == (("github:acme/payments-core:2", "no_linked_ticket"),), (
        result.decisions
    )
    assert decision_of(catalog, 2).stage == "gate"


def test_journal_page_numbers_advance_across_more_than_two_pages(
    catalog: FileCatalog, tmp_path: Path
) -> None:
    effective = make_effective()
    stamp_hash = config_hash(effective)
    source = FakeSource()
    total_pulls = 2 * JOURNAL_PAGE_SIZE + 1
    for number in range(1, total_pulls + 1):
        when = T0 + timedelta(minutes=number)
        pull = PullRequest(
            number=number,
            title=f"Pull {number}",
            body="",
            head_ref=f"fix/{number}",
            base_ref="main",
            base_sha="0" * 40,
            head_sha="1" * 40,
            merge_commit_sha="1" * 40,
            created_at=when - timedelta(minutes=1),
            updated_at=when,
            merged_at=when,
            is_merged=True,
        )
        source.add_pull(pull)
        catalog.record_decision(
            f"github:acme/payments-core:{number}",
            source_id=SOURCE_ID,
            outcome="skipped",
            code="no_test_change",
            stage="gate",
            collector_version="0.1.0",
            config_hash=stamp_hash,
        )

    workdir = tmp_path / "work"
    workdir.mkdir()
    journal = RunJournal(tmp_path / "catalog", "run-pages")
    try:
        result = collect_source(
            effective,
            source,
            catalog,
            FakeTestRunner([]),  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=workdir,
            holder="run-1",
            journal=journal,
        )
    finally:
        journal.close()

    assert len(result.known) == total_pulls
    pages = [event for event in read_events(journal.path) if event["kind"] == "page"]
    assert [page["page"] for page in pages] == [0, 1, 2], pages
    assert [page["pulls"] for page in pages] == [JOURNAL_PAGE_SIZE, JOURNAL_PAGE_SIZE, 1], pages
    # Each page line ends where its last pull was merged: a resume lists on from there.
    size = JOURNAL_PAGE_SIZE
    last_of_page = [T0 + timedelta(minutes=number) for number in (size, 2 * size, total_pulls)]
    assert [page["cursor"] for page in pages] == [
        [at.isoformat(), number]
        for at, number in zip(last_of_page, (size, 2 * size, total_pulls), strict=True)
    ], pages


class _UnorderedSource(FakeSource):
    """Yields seeded pulls in reverse merge order so an older pull follows a newer one."""

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        pulls = list(super().list_merged_pulls(since))
        yield from reversed(pulls)


def test_an_older_pull_listed_after_a_newer_one_in_the_same_run_does_not_rewrite_the_watermark(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, {"src/a.py": "A = 1\n"}, merged_at=T0 + 1 * HOUR)
    history.land(2, {"src/b.py": "B = 2\n"}, merged_at=T0 + 2 * HOUR)
    unordered = _UnorderedSource(clone_url=str(history.repo.path))
    for number in (1, 2):
        landed = history.landed[number]
        unordered.add_pull(landed.pull, files=landed.files, merge_base=landed.merge_base)
    counting = CountingCatalog(catalog)
    workdir = tmp_path / "work"
    workdir.mkdir()

    result = collect_source(
        make_effective(),
        unordered,
        counting,
        FakeTestRunner([]),  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
    )

    expected = Watermark(T0 + 2 * HOUR, 2)
    assert counting.writes == 1, f"expected one watermark write, got {counting.writes}"
    assert result.watermark == expected, result.watermark
    assert catalog.get_watermark(SOURCE_ID) == expected


def test_collect_source_cleans_leftover_workdir_directories_and_ignores_unremovable_ones(
    catalog: FileCatalog, tmp_path: Path
) -> None:
    workdir = tmp_path / "work"
    cache = workdir / "cache"
    cache.mkdir(parents=True)
    (cache / "keep.txt").write_text("cached\n", encoding="utf-8")

    stale = workdir / "stale-candidate"
    stale.mkdir()
    (stale / "leftover.txt").write_text("stale\n", encoding="utf-8")

    locked = workdir / "locked-candidate"
    locked.mkdir()
    (locked / "child.txt").write_text("locked\n", encoding="utf-8")
    locked.chmod(0o555)
    try:
        result = collect_source(
            make_effective(),
            FakeSource(),
            catalog,
            FakeTestRunner([]),  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=workdir,
            holder="run-1",
        )
        assert result.stopped == "done", result
        assert not stale.exists(), f"stale directory {stale} was not cleaned up"
        assert locked.is_dir(), "locked directory should have triggered an ignored permission error"
        # A directory named as the run's clone cache is a leftover like the others: nothing
        # looks for a clone there until a candidate needs one, and the source's end empties
        # the work directory of everything in it.
        assert not cache.exists(), f"the stale cache clone {cache} survived the run"
    finally:
        locked.chmod(0o755)


def test_a_directory_that_is_no_clone_is_made_over_where_a_run_keeps_its_cache(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # Something that is not a clone stands where the run keeps its cache clone. The first
    # candidate that needs the clone finds it and makes a clone over it: both pulls are
    # built from a whole clone, and nothing of what stood there is left.
    history.land(1)
    history.land(2)
    workdir = tmp_path / "work"
    workdir.mkdir()
    stale_cache = workdir / "cache"
    stale_cache.mkdir()
    (stale_cache / "marker.txt").write_text("stale\n", encoding="utf-8")

    result = run_once(history, catalog, FakeTestRunner([*good(1), *good(2)]), tmp_path)

    assert result.stopped == "done", result
    assert result.records == (
        "github:acme/payments-core:1",
        "github:acme/payments-core:2",
    ), result.records
    assert not (stale_cache / "marker.txt").exists(), (
        "the run kept the stale cache clone left in the work directory"
    )
