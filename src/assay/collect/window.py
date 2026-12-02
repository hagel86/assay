"""The listing window of one source (COLLECTOR 5.8)."""

from __future__ import annotations

from datetime import UTC, datetime, time

from assay.catalog.records import Watermark
from assay.config.schema import SourceConfig


def window_since(watermark: Watermark | None, source: SourceConfig) -> datetime | None:
    """The lower bound for listing merged pulls: resume before the watermark, or start at the
    cutoff. A first run without a cutoff has no lower bound at all."""
    if watermark is not None and watermark.last_merged_at is not None:
        return watermark.last_merged_at - source.watermark_overlap
    if source.cutoff_date is None:
        return None
    return datetime.combine(source.cutoff_date, time.min, tzinfo=UTC)
