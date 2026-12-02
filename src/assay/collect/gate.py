"""The metadata gate, the diff gate and the skip set (COLLECTOR 5.1, 5.8).

``select_candidates`` walks one source's listing window in order and, per pull, asks the
catalog first (a pull the catalog holds is skipped before any fetch), then the metadata
gate (the criteria that need no diff), then the diff gate, then the merge base. Each
rejection becomes an ``(pull number, reason code)`` outcome; a pull whose merge kind is
unknown is written to the catalog as a skipped decision so later runs never fetch it again.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time

from assay.catalog.store import FileCatalog, Stamp
from assay.collect.paths import check_globs, glob_match, is_test_path
from assay.collect.window import window_since
from assay.config.errors import ConfigError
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


def _require_linker(source: SourceConfig, linked_tickets: TicketLinker | None) -> None:
    """A source with a tracker needs a ticket linker. Without one the gate cannot tell a pull
    with no ticket from a pull it cannot check, and a wrong ``no_linked_ticket`` decision would
    hide the pull from every later run."""
    tracker = source.issue_tracker.type
    if tracker != "none" and linked_tickets is None:
        where = f"sources[{source.id}].issue_tracker.type"
        raise ConfigError([f"{where}: {tracker!r} needs a ticket linker, and none was given"])


def metadata_code(
    pull: PullRequest, source: SourceConfig, linked_tickets: TicketLinker | None = None
) -> str | None:
    """The first failing criterion that needs no diff, or None when they all pass.

    Order matters: not_merged, merge_target, before_cutoff, no_linked_ticket — the linker
    is not consulted when an earlier criterion already rejected.
    """
    if not pull.is_merged:
        return "not_merged"
    if pull.base_ref != source.default_branch and pull.base_ref not in source.merge_targets:
        return "merge_target"
    if source.cutoff_date is not None:
        cutoff = datetime.combine(source.cutoff_date, time.min, tzinfo=UTC)
        if pull.merged_at is not None and pull.merged_at < cutoff:
            return "before_cutoff"
    _require_linker(source, linked_tickets)
    if linked_tickets is not None and source.issue_tracker.type != "none":
        if not linked_tickets(pull):
            return "no_linked_ticket"
    return None


def diff_code(files: Sequence[PatchFile], source: SourceConfig) -> str | None:
    """The first failing criterion that needs the changed files, or None when they all pass."""
    if not any(is_test_path(file.path, source.test_paths) for file in files):
        return "no_test_change"
    for file in files:
        if source.paths.include and not any(
            glob_match(pattern, file.path) for pattern in source.paths.include
        ):
            return "path_filtered"
        if any(glob_match(pattern, file.path) for pattern in source.paths.exclude):
            return "path_filtered"
    return None


def select_candidates(
    source: SourceConfig,
    provider: SourceProvider,
    catalog: FileCatalog,
    *,
    stamp: Stamp,
    linked_tickets: TicketLinker | None = None,
) -> Selection:
    """Walk the listing window once, in order, fetching only what the gates leave standing.

    Raises ``ConfigError`` before any fetch or write when the source has a tracker and no
    ticket linker was given, or when one of its globs ends in ``/``."""
    _require_linker(source, linked_tickets)
    check_globs([*source.paths.include, *source.paths.exclude, *source.test_paths])
    since = window_since(catalog.get_watermark(source.id), source)
    candidates: list[Candidate] = []
    outcomes: list[tuple[int, str]] = []
    known: list[int] = []
    for pull in provider.list_merged_pulls(since):
        task_id = f"{source.provider}:{source.repo}:{pull.number}"
        if catalog.get_record(task_id) is not None or catalog.get_decision(task_id) is not None:
            known.append(pull.number)
            continue
        code = metadata_code(pull, source, linked_tickets)
        if code is not None:
            outcomes.append((pull.number, code))
            continue
        files = provider.get_diff(pull.number)
        code = diff_code(files, source)
        if code is not None:
            outcomes.append((pull.number, code))
            continue
        merge_base = provider.resolve_merge_base(pull)
        if merge_base.kind == "unknown":
            catalog.record_decision(
                task_id,
                source_id=source.id,
                outcome="skipped",
                code="merge_kind_unknown",
                stage="merge_base",
                collector_version=stamp.collector_version,
                config_hash=stamp.config_hash,
            )
            outcomes.append((pull.number, "merge_kind_unknown"))
            continue
        candidates.append(Candidate(pull, tuple(files), merge_base))
    return Selection(tuple(candidates), tuple(outcomes), tuple(known))
