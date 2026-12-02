"""The listing window of one source (COLLECTOR 5.8)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from assay.catalog.records import Watermark
from assay.collect.window import window_since
from assay.config.schema import EnvironmentConfig, IssueTrackerConfig, SourceConfig

MERGED = datetime(2026, 11, 20, 15, 30, tzinfo=UTC)


def make_source(**overrides: object) -> SourceConfig:
    source = SourceConfig(
        id="payments-core",
        provider="github",
        repo="acme/payments-core",
        visibility="private",
        tenant="acme",
        default_branch="main",
        issue_tracker=IssueTrackerConfig(type="none"),
        environment=EnvironmentConfig(),
        cutoff_date=date(2026, 1, 2),
    )
    return replace(source, **overrides)  # type: ignore[arg-type]


def test_a_first_run_starts_at_the_cutoff_date_midnight_utc() -> None:
    assert window_since(None, make_source()) == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)


def test_a_first_run_without_a_cutoff_has_no_lower_bound() -> None:
    assert window_since(None, make_source(cutoff_date=None)) is None


def test_a_watermark_without_a_merge_time_is_a_first_run() -> None:
    assert window_since(Watermark(None, 0), make_source()) == datetime(2026, 1, 2, tzinfo=UTC)


def test_a_later_run_starts_one_overlap_before_the_watermark() -> None:
    since = window_since(Watermark(MERGED, 41), make_source())

    assert since == MERGED - timedelta(days=7)


def test_the_overlap_is_the_sources_own() -> None:
    since = window_since(Watermark(MERGED, 41), make_source(watermark_overlap=timedelta(hours=12)))

    assert since == MERGED - timedelta(hours=12)


def test_a_later_run_ignores_the_cutoff_date() -> None:
    source = make_source(cutoff_date=date(2026, 11, 19))

    assert window_since(Watermark(MERGED, 41), source) == MERGED - timedelta(days=7)
    assert window_since(Watermark(MERGED, 41), make_source(cutoff_date=None)) == MERGED - timedelta(
        days=7
    )
