"""The metadata gate and the skip set (COLLECTOR 5.1, 5.8). Stub: nothing is selected."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from assay.catalog.store import FileCatalog, Stamp
from assay.config.schema import SourceConfig
from assay.sources.base import MergeBase, PatchFile, PullRequest, SourceProvider

TicketLinker = Callable[[PullRequest], Sequence[str]]


@dataclass(frozen=True)
class Candidate:
    pull: PullRequest
    files: tuple[PatchFile, ...]
    merge_base: MergeBase


@dataclass(frozen=True)
class Selection:
    candidates: tuple[Candidate, ...]
    outcomes: tuple[tuple[int, str], ...]  # (pull number, reason code)
    known: tuple[int, ...]  # pulls the catalog already holds, skipped before any fetch


def metadata_code(
    pull: PullRequest, source: SourceConfig, linked_tickets: TicketLinker | None = None
) -> str | None:
    return None


def diff_code(files: Sequence[PatchFile], source: SourceConfig) -> str | None:
    return None


def select_candidates(
    source: SourceConfig,
    provider: SourceProvider,
    catalog: FileCatalog,
    *,
    stamp: Stamp,
    linked_tickets: TicketLinker | None = None,
) -> Selection:
    return Selection((), (), ())
