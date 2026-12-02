"""The run journal (COLLECTOR 2, 10): one append-only JSON-lines file per run.

``assay collect`` writes the journal as the run progresses — run start, listing pages,
candidates, sources, run end — into the catalog's state directory, so a crash leaves a
readable prefix. ``assay collect status`` and ``assay collect resume`` read it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

STATE_DIR = "state"  # the catalog's run-state directory, beside catalog.sqlite and blobs/
JOURNAL_SUFFIX = ".jsonl"
JOURNAL_PAGE_SIZE = 100  # the listing chunk one journal page line covers (COLLECTOR 3)


class JournalError(Exception):
    """The journal a command was asked to read does not exist or cannot be used."""


def journal_path(root: Path, run_id: str) -> Path:
    """The journal file of ``run_id`` under the catalog root's state directory."""
    return Path(root) / STATE_DIR / f"{run_id}{JOURNAL_SUFFIX}"


class RunJournal:
    """The append-only writer of one run's journal.

    Every line is one JSON object, flushed as it is written. The run's resolved
    credential values are scrubbed from every line, and a write that fails is a warning
    on stderr, never a lost run.
    """

    def __init__(self, root: Path, run_id: str, *, secrets: Sequence[str] = ()) -> None:
        self.run_id = run_id
        self.path = journal_path(root, run_id)
        self._secrets = tuple(secrets)

    def append(self, event: dict[str, object]) -> None:
        """Write one event as one flushed JSON line."""

    def close(self) -> None:
        """Release the journal's file handle, if one is open."""

    def run_start(
        self, *, config_hash: str, sources: Sequence[str], credentials: Sequence[str]
    ) -> None:
        """The run's first line: id, config digest, source ids, credential variable NAMES."""

    def resumed(self, *, config_hash: str, sources: Sequence[str]) -> None:
        """A resume re-entering this run: appended to the same journal."""

    def page(
        self, source: str, number: int, pulls: int, cursor: tuple[datetime | None, int] | None
    ) -> None:
        """A finished listing page: its number, pull count and last-pull cursor."""

    def candidate_started(self, source: str, task_id: str, pull: int) -> None:
        """A candidate taken: processing has begun, nothing decided yet."""

    def candidate_finished(
        self, source: str, task_id: str, outcome: str, code: str | None, stage: str | None
    ) -> None:
        """A decided candidate: the outcome kind and the reason code that decided it."""

    def source_finished(self, source: str, stopped: str) -> None:
        """A source's run ended under its own control: done, max_pulls, lease states."""

    def source_aborted(self, source: str, error_class: str) -> None:
        """A source died mid-run: the error class, retried next run."""

    def run_end(self, *, state: str) -> None:
        """The run's last line: finished (exit 0 or 2) or aborted (exit 3)."""


def read_events(path: Path) -> list[dict[str, object]]:
    """Every event of the journal at ``path``, in order; a torn last line is dropped."""
    return []


def find_journal(root: Path, run_id: str | None) -> Path:
    """The journal of ``run_id``, or the latest run's when none is named."""
    return journal_path(root, run_id or "latest")


def page_cursor(events: Sequence[Mapping[str, object]], source_id: str) -> datetime | None:
    """The listing cursor of a source's last finished page: resume lists from there."""
    return None


def funnel(
    events: Sequence[Mapping[str, object]], *, run_id: str, live_holder: str | None
) -> dict[str, object]:
    """The run's state and funnel counts: per source and total."""
    return {}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
