"""The ``collect_source`` pipeline for one source (COLLECTOR 5.8)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal

from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog
from assay.collect.gate import TicketLinker
from assay.collect.validation import TestRunner
from assay.config.loader import EffectiveSourceConfig
from assay.sources.base import PatchFile, SourceProvider

LEASE_TTL = timedelta(minutes=10)

Stopped = Literal["done", "max_pulls", "lease_unavailable", "lease_lost"]


@dataclass(frozen=True)
class CollectResult:
    """What one run did: why it stopped, the task ids stored as records, the
    ``(task id, code)`` of every decision it wrote, the pull numbers the catalog already
    held, and the source's watermark when it ended."""

    stopped: Stopped
    records: tuple[str, ...]
    decisions: tuple[tuple[str, str], ...]
    known: tuple[int, ...]
    watermark: Watermark | None


def split_rejection_code(files: Sequence[PatchFile], code: str) -> str:
    """The decision code for a split rejection ``code`` over ``files``."""
    return code


def collect_source(
    effective: EffectiveSourceConfig,
    provider: SourceProvider,
    catalog: FileCatalog,
    runner: TestRunner,
    *,
    image_digest: str,
    workdir: Path,
    holder: str,
    linked_tickets: TicketLinker | None = None,
) -> CollectResult:
    """Mine one source once; see the module docs for the order of the stages."""
    return CollectResult("done", (), (), (), None)
