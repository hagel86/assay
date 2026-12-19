"""The run journal (COLLECTOR 2, 10): one append-only JSON-lines file per run.

``assay collect`` writes the journal as the run progresses — run start, listing pages,
candidates, sources, run end — into the catalog's state directory, one flushed JSON
line per event, so a crash leaves a readable prefix. Every written line is scrubbed of
the run's resolved credential values: names only, never tokens. ``assay collect status``
and ``assay collect resume`` read the journal back; a torn last line — a crash
mid-line — is dropped, and the prefix stands; the writer drops that tail on open too,
so an append never welds itself onto it.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from assay.config.redact import scrub, shown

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
    credential values are scrubbed from every line, and a write that fails is one
    warning on stderr — the journal is a side effect, never a lost run.
    """

    def __init__(self, root: Path, run_id: str, *, secrets: Sequence[str] = ()) -> None:
        self.run_id = run_id
        self.path = journal_path(root, run_id)
        self._secrets = tuple(secrets)
        self._escaped = tuple(
            form for secret in self._secrets if secret for form in (json.dumps(secret)[1:-1],)
        )
        self._stream: IO[str] | None = None
        self._warned = False

    def append(self, event: dict[str, object]) -> None:
        """Write one event as one flushed JSON line."""
        try:
            if self._stream is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._drop_torn_tail()
                self._stream = self.path.open("a", encoding="utf-8")
            # Scrub before encoding: json.dumps escapes quotes, backslashes, control
            # and non-ASCII characters, so a scrub applied to the encoded line would
            # miss a secret that only its escaped form could match. The escaped forms
            # are scrubbed off the line too, defensively, after the walk above them.
            line = json.dumps(_scrubbed(event, self._secrets), sort_keys=True)
            self._stream.write(scrub(line, self._escaped) + "\n")
            self._stream.flush()
        except OSError:
            self._warn()

    def _drop_torn_tail(self) -> None:
        """Truncate a torn tail away before the first line is appended: a crash
        mid-line left a partial JSON line with no trailing newline, and the next
        append would weld itself onto it into one unreadable line. The reader drops
        the same tail; the writer drops it on open, so the file stays readable."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return  # no journal yet, or an unreadable one: nothing to repair
        keep = -1  # just past the last newline; -1 truncates a newline-less file away
        window = 65536
        with self.path.open("rb") as source:
            end = size
            while end > 0 and keep < 0:
                start = max(end - window, 0)
                source.seek(start)
                found = source.read(end - start).rfind(b"\n")
                if found >= 0:
                    keep = start + found + 1
                else:
                    end = start
        if keep != size:
            with self.path.open("r+b") as target:
                target.truncate(max(keep, 0))

    def close(self) -> None:
        """Release the journal's file handle, if one is open."""
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None

    def _warn(self) -> None:
        if not self._warned:
            self._warned = True
            print(
                f"assay: the run journal at {self.path} cannot be written; continuing without it",
                file=sys.stderr,
            )

    def _emit(self, kind: str, **fields: object) -> None:
        event: dict[str, object] = {"kind": kind, "ts": datetime.now(UTC).isoformat()}
        event.update(fields)
        self.append(event)

    def run_start(
        self, *, config_hash: str, sources: Sequence[str], credentials: Sequence[str]
    ) -> None:
        """The run's first line: id, config digest, source ids, credential variable NAMES."""
        self._emit(
            "run_start",
            run_id=self.run_id,
            config_hash=config_hash,
            sources=list(sources),
            credentials=list(credentials),
        )

    def resumed(self, *, config_hash: str, sources: Sequence[str]) -> None:
        """A resume re-entering this run: appended to the same journal."""
        self._emit("resumed", run_id=self.run_id, config_hash=config_hash, sources=list(sources))

    def page(
        self, source: str, number: int, pulls: int, cursor: tuple[datetime | None, int] | None
    ) -> None:
        """A finished listing page: its number, pull count and last-pull cursor."""
        marked: list[object] | None = None
        if cursor is not None:
            merged_at, number_at = cursor
            marked = [None if merged_at is None else merged_at.isoformat(), number_at]
        self._emit("page", source=source, page=number, pulls=pulls, cursor=marked)

    def candidate_started(self, source: str, task_id: str, pull: int) -> None:
        """A candidate taken: processing has begun, nothing decided yet."""
        self._emit("candidate_started", source=source, task_id=task_id, pull=pull)

    def candidate_finished(
        self, source: str, task_id: str, outcome: str, code: str | None, stage: str | None
    ) -> None:
        """A decided candidate: the outcome kind and the reason code that decided it."""
        self._emit(
            "candidate_finished",
            source=source,
            task_id=task_id,
            outcome=outcome,
            code=code,
            stage=stage,
        )

    def source_finished(self, source: str, stopped: str) -> None:
        """A source's run ended under its own control: done, max_pulls, lease states."""
        self._emit("source_finished", source=source, stopped=stopped)

    def source_aborted(self, source: str, error_class: str) -> None:
        """A source died mid-run: the error class, retried next run."""
        self.append(
            {
                "kind": "source_aborted",
                "ts": datetime.now(UTC).isoformat(),
                "source": source,
                "class": error_class,
            }
        )

    def source_removed(self, source: str, policy: str) -> None:
        """A removal the catalog records for a source this run does not process (E10).

        The source is not in the config, so the run never contacts it; the event keeps
        the removal in the run's record. The funnel counts no numbers for it.
        """
        self._emit("source_removed", source=source, policy=policy)

    def run_end(self, *, state: str) -> None:
        """The run's last line: finished (exit 0 or 2) or aborted (exit 3)."""
        self._emit("run_end", state=state)

    def image_reused(self, source: str, digest: str) -> None:
        """A cached image served a source or a candidate: built or overlaid before."""
        self._emit("image_reused", source=source, digest=digest)

    def image_built(self, source: str, digest: str) -> None:
        """A recipe's image was built this run."""
        self._emit("image_built", source=source, digest=digest)

    def image_overlaid(self, source: str, digest: str, lock: str) -> None:
        """A candidate's dependencies were installed in a container and committed."""
        self._emit("image_overlaid", source=source, digest=digest, lock=lock)

    def image_rebuilt(self, source: str, digest: str) -> None:
        """A recipe's image was built again after a failed install overlay."""
        self._emit("image_rebuilt", source=source, digest=digest)


def _scrubbed(value: object, secrets: Sequence[str]) -> object:
    """The event with every string it holds, at any depth and under every key,
    scrubbed of the run's resolved credential values."""
    if isinstance(value, str):
        return scrub(value, secrets)
    if isinstance(value, dict):
        return {
            str(_scrubbed(key, secrets)): _scrubbed(item, secrets) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrubbed(item, secrets) for item in value]
    return value


def read_events(path: Path) -> list[dict[str, object]]:
    """Every event of the journal at ``path``, in order; a torn last line is dropped."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise JournalError(f"the journal at {path} cannot be read: {exc.strerror}") from exc
    lines = data.split(b"\n")
    if lines:
        lines.pop()  # the trailing empty piece, or the tail a crash cut short
    events: list[dict[str, object]] = []
    for number, line in enumerate(lines, start=1):
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise JournalError(f"the journal at {path} line {number} is not readable JSON") from exc
        if not isinstance(event, dict):
            raise JournalError(f"the journal at {path} line {number} is not an object")
        events.append(event)
    return events


def check_run_id(run_id: str) -> str:
    """A plain run id: one token naming a journal file, never a path. Anything a
    filesystem could read out of the state directory — either separator, ``..``, an
    empty string, a NUL — is refused before any path is built from it."""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id or "\0" in run_id:
        raise JournalError(
            f"run {shown(run_id)} is not a plain run id: no '/', '\\', '..' or empty"
        )
    return run_id


def find_journal(root: Path, run_id: str | None) -> Path:
    """The journal of ``run_id``, or the latest run's when none is named."""
    directory = Path(root) / STATE_DIR
    if run_id is not None:
        check_run_id(run_id)
        path = journal_path(root, run_id)
        if not path.is_file():
            raise JournalError(f"no journal for run {run_id!r} under {directory}")
        return path
    journals = sorted(directory.glob(f"*{JOURNAL_SUFFIX}")) if directory.is_dir() else []
    if not journals:
        raise JournalError(f"no run journal under {directory}: `assay collect` has not run")
    return max(journals, key=_started_at)


def _started_at(path: Path) -> datetime:
    """The run start the journal records; the file's mtime when it records none."""
    try:
        with path.open("rb") as source:
            event = json.loads(source.readline())
        started = datetime.fromisoformat(str(event["ts"]))
        if started.tzinfo is not None:
            return started
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def page_cursor(events: Sequence[Mapping[str, object]], source_id: str) -> datetime | None:
    """The listing cursor of a source's last finished page: resume lists from there."""
    for event in reversed(events):
        if event.get("kind") != "page" or event.get("source") != source_id:
            continue
        cursor = event.get("cursor")
        if isinstance(cursor, (list, tuple)) and cursor and isinstance(cursor[0], str):
            try:
                return datetime.fromisoformat(cursor[0])
            except ValueError:
                return None
        return None
    return None


def funnel(
    events: Sequence[Mapping[str, object]], *, run_id: str, live_holder: str | None
) -> dict[str, object]:
    """The run's state and funnel counts, per source and total.

    The state is the run_end line's when there is one — ``finished`` for a run that ran
    to the end of its sources (exit 0 or 2), ``aborted`` for one that stopped on purpose
    mid-way (exit 3). Without a run_end line the run never finished: ``running`` while
    the catalog still holds a live lease for it, ``interrupted`` once the lease is gone.
    """
    counts: dict[str, _Counts] = {}
    started: str | None = None
    ended: str | None = None
    state: str | None = None
    digest: str | None = None
    for event in events:
        kind = event.get("kind")
        if kind in ("run_start", "resumed"):
            if started is None:
                started = _text_of(event, "ts") or None
            if digest is None:
                digest = _text_of(event, "config_hash") or None
            for name in _names_of(event):
                _for(counts, name)
        elif kind == "page":
            _for(counts, _text_of(event, "source")).listed += _int_of(event.get("pulls"))
        elif kind == "candidate_started":
            _for(counts, _text_of(event, "source")).candidates += 1
        elif kind == "candidate_finished":
            entry = _for(counts, _text_of(event, "source"))
            outcome = _text_of(event, "outcome")
            if outcome == "skipped":
                reason = _text_of(event, "code")
                entry.skipped[reason] = entry.skipped.get(reason, 0) + 1
            elif outcome == "admitted":
                entry.admitted += 1
            elif outcome == "review":
                entry.review += 1
            elif outcome == "rejected":
                entry.rejected += 1
            elif outcome == "duplicate":
                entry.duplicate += 1
        elif kind == "source_aborted":
            _for(counts, _text_of(event, "source")).aborted += 1
        elif kind == "run_end":
            ended = _text_of(event, "ts") or None
            state = _text_of(event, "state") or None
    if state not in ("finished", "aborted"):
        state = "running" if live_holder == run_id else "interrupted"
    total = _Counts()
    for entry in counts.values():
        total.absorb(entry)
    return {
        "run_id": run_id,
        "state": state,
        "started_at": started,
        "ended_at": ended,
        "config_hash": digest,
        "sources": {name: counts[name].as_dict() for name in sorted(counts)},
        "total": total.as_dict(),
    }


@dataclass
class _Counts:
    """One source's — or the whole run's — funnel counters."""

    listed: int = 0
    candidates: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    admitted: int = 0
    review: int = 0
    rejected: int = 0
    duplicate: int = 0
    aborted: int = 0

    def absorb(self, other: _Counts) -> None:
        """Add another source's counters into this one."""
        self.listed += other.listed
        self.candidates += other.candidates
        for reason, count in other.skipped.items():
            self.skipped[reason] = self.skipped.get(reason, 0) + count
        self.admitted += other.admitted
        self.review += other.review
        self.rejected += other.rejected
        self.duplicate += other.duplicate
        self.aborted += other.aborted

    def as_dict(self) -> dict[str, object]:
        return {
            "listed": self.listed,
            "candidates": self.candidates,
            "skipped": dict(sorted(self.skipped.items())),
            "admitted": self.admitted,
            "review": self.review,
            "rejected": self.rejected,
            "duplicate": self.duplicate,
            "aborted": self.aborted,
        }


def counts_line(counts: object) -> str:
    """One funnel entry as a human line, its skip reasons named when there are any."""
    entry = counts if isinstance(counts, dict) else {}
    skipped = entry.get("skipped")
    reasons = (
        {str(reason): _int_of(count) for reason, count in skipped.items()}
        if isinstance(skipped, dict)
        else {}
    )
    line = (
        f"listed {_int_of(entry.get('listed'))}, candidates {_int_of(entry.get('candidates'))},"
        f" admitted {_int_of(entry.get('admitted'))}, review {_int_of(entry.get('review'))},"
        f" rejected {_int_of(entry.get('rejected'))},"
        f" duplicate {_int_of(entry.get('duplicate'))}, skipped {sum(reasons.values())}"
    )
    if reasons:
        line += " (" + ", ".join(f"{reason} {count}" for reason, count in sorted(reasons.items()))
        line += ")"
    line += f", aborted {_int_of(entry.get('aborted'))}"
    return line


def _text_of(event: Mapping[str, object], key: str) -> str:
    value = event.get(key)
    return value if isinstance(value, str) else ""


def _int_of(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _names_of(event: Mapping[str, object]) -> list[str]:
    value = event.get("sources")
    if isinstance(value, list):
        return [str(name) for name in value if isinstance(name, str)]
    return []


def _for(counts: dict[str, _Counts], name: str) -> _Counts:
    """The counter bucket of one source, created on the first mention."""
    entry = counts.get(name)
    if entry is None:
        entry = _Counts()
        counts[name] = entry
    return entry
