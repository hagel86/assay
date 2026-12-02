"""The listing window of one source (COLLECTOR 5.8). Stub: no lower bound."""

from __future__ import annotations

from datetime import datetime

from assay.catalog.records import Watermark
from assay.config.schema import SourceConfig


def window_since(watermark: Watermark | None, source: SourceConfig) -> datetime | None:
    return None
