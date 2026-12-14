"""The metadata gate, the diff gate and the ticket-linker rule (COLLECTOR 5.1, 5.8).

Every pull the collector takes passes ``metadata_code`` — the criteria that need no
diff, in the order not_merged, merge_target, before_cutoff, no_linked_ticket — then
``diff_code``, the criteria that need the changed files. Each rejection becomes a
reason code the calling stage writes as a decision, so later runs never fetch the pull
again; ``collect_source`` (assay.collect.pipeline) walks the listing window and asks
these gates per pull, holding the skip set in the catalog. ``require_linker`` refuses,
before anything is fetched, a source whose tracker is not ``none`` and has no ticket
linker.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time
from typing import TypeVar, cast

from assay.collect.paths import glob_match, is_test_path
from assay.config.errors import ConfigError
from assay.config.schema import SourceConfig
from assay.sources.base import PatchFile, PullRequest

TicketLinker = Callable[[PullRequest], Sequence[str]]


def require_linker(
    source: SourceConfig, linked_tickets: TicketLinker | None, tracker: object | None = None
) -> None:
    """A source with a tracker needs a ticket linker. Without one the gate cannot tell a pull
    with no ticket from a pull it cannot check, and a wrong ``no_linked_ticket`` decision would
    hide the pull from every later run. A tracker object serves as its own linker."""
    tracker_type = source.issue_tracker.type
    if tracker_type != "none" and linked_tickets is None and tracker is None:
        where = f"sources[{source.id}].issue_tracker.type"
        raise ConfigError([f"{where}: {tracker_type!r} needs a ticket linker, and none was given"])


_R = TypeVar("_R")


def with_caches(runner: _R, source: SourceConfig) -> _R:
    """``runner`` with a volume mounted at each path the source's containers keep between
    runs (``environment.cache_volumes``): a volume of the source's own at each, so that two
    sources keep nothing of each other's. As it was, where the source names none. A source
    that names a path needs a runner that can mount one: under any other the setting would
    stand for nothing and no run would say so, so it is a config error, raised before the
    lease is taken."""
    paths = source.environment.cache_volumes
    if not paths:
        return runner
    mounter = getattr(runner, "mounting", None)
    if mounter is None:
        raise ConfigError(
            [
                f"sources[{source.id}].environment.cache_volumes: "
                "the test runner cannot mount a volume"
            ]
        )
    from assay.docker import cache_volume  # here: the runner's module imports the validation

    return cast(_R, mounter({path: cache_volume(source.id, path) for path in paths}))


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
    require_linker(source, linked_tickets)
    if linked_tickets is not None and source.issue_tracker.type != "none":
        if not linked_tickets(pull) and not source.issue_tracker.allow_pull_statement:
            # ``allow_pull_statement`` lets a pull with no ticket through: its own text
            # becomes the statement at assembly. Without it a tracker pull needs a key.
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
