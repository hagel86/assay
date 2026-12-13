"""Several configs in one ``assay collect``: their globs, their turns at one catalog, the summary.

Each config is collected as ``assay collect --config`` collects it alone, by the callable the
command hands in, and every line it prints stands under the name of its directory. Configs
naming one catalog take turns, a catalog's lease admitting one holder; the others run side
by side, at most ``jobs`` at once. A config that fails fails alone. The end prints each
config's counts, and the exit code is the largest of theirs.
"""

from __future__ import annotations

import glob
import os
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

from assay.collect.journal import JOURNAL_SUFFIX, STATE_DIR, _started_at, funnel, read_events
from assay.collect.run import _catalog_root
from assay.config import ConfigError, load_config


class NoConfigMatch(Exception):
    """A pattern that names no config file."""


def expand_configs(patterns: Sequence[str]) -> list[Path]:
    """Every config file the patterns name, each once, in the order given.

    A pattern naming an existing file is that file, whatever characters its name holds,
    and so is one with no glob character in it, there or not: the run refuses a missing
    one as it always has. Any other is a glob, expanded to the files it matches in
    sorted order; one that matches nothing is refused.
    """
    paths: list[Path] = []
    seen: set[Path] = set()
    for pattern in patterns:
        found = (
            [Path(pattern)]
            if Path(pattern).is_file() or not glob.has_magic(pattern)
            else [
                Path(match)
                for match in sorted(glob.glob(pattern, recursive=True))
                if Path(match).is_file()
            ]
        )
        if not found:
            raise NoConfigMatch(f"no config file matches '{pattern}'")
        for path in found:
            identity = path.resolve()
            if identity not in seen:
                seen.add(identity)
                paths.append(path)
    return paths


def collect_configs(
    paths: Sequence[Path], *, run: Callable[[Path], int], jobs: int | None = None
) -> int:
    """Collect every config and return the command's exit code (COLLECTOR 10).

    ``run`` collects one config file and returns its exit code, printing what it prints.
    ``jobs`` is how many catalogs are collected at once; by default every config has a
    thread of its own, at most one a processor.

    An interrupt starts no further config — one waiting for a catalog or for a free thread
    is never run — and the configs already running end their runs; it then goes on to the
    command, which answers 3.
    """
    names = _names(paths)
    catalogs = {path: _catalog_of(path) for path in paths}
    groups: dict[Path, list[Path]] = {}
    for path in paths:
        # A file that is no config runs alone: refused when it runs, as the command refuses it.
        groups.setdefault(catalogs[path] or path.resolve(), []).append(path)
    done: dict[Path, _Done] = {}
    stop = threading.Event()
    out, err = _Lines(sys.stdout), _Lines(sys.stderr)
    at_once = min(len(groups), os.cpu_count() or 1) if jobs is None else jobs
    sys.stdout, sys.stderr = cast(TextIO, out), cast(TextIO, err)
    try:
        with ThreadPoolExecutor(max_workers=at_once) as pool:
            futures = [
                pool.submit(_take_turns, group, names, catalogs, run, stop, done, out, err)
                for group in groups.values()
            ]
            try:
                for future in futures:
                    future.result()
            except BaseException:
                # Before the pool is left: leaving it waits for the configs that run.
                stop.set()
                raise
    finally:
        sys.stdout, sys.stderr = out.stream, err.stream
        _summary([done.get(path) or _Done(names[path], None) for path in paths])
    codes = [entry.code for entry in done.values()]
    return max((code for code in codes if code), default=0)


def _catalog_of(path: Path) -> Path | None:
    """The directory of the catalog the config names; None for a file that is no config the
    collector can read."""
    try:
        return _catalog_root(load_config(path)).resolve()
    except ConfigError:
        return None


def _names(paths: Sequence[Path]) -> dict[Path, str]:
    """Each config's name: its directory's. Where two would share one, the directory's path
    from the directory every config has in common; where two are in one directory, the
    file's path from there."""
    absolute = [path.absolute() for path in paths]
    common = Path(os.path.commonpath([path.parent for path in absolute]))
    shapes: tuple[Callable[[Path], str], ...] = (
        lambda path: path.parent.name,
        lambda path: str(path.parent.relative_to(common)),
    )
    for shape in shapes:
        names = [shape(path) for path in absolute]
        if len(set(names)) == len(names):
            return dict(zip(paths, names, strict=True))
    files = [str(path.relative_to(common)) for path in absolute]
    return dict(zip(paths, files, strict=True))


class _Lines:
    """A stream for the time the configs run. The thread collecting a config writes each of
    its lines whole, under the config's name, so no line of one config is mixed into
    another's; any other thread writes through unchanged."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self._lock = threading.Lock()
        self._thread = threading.local()

    @contextmanager
    def named(self, name: str) -> Iterator[None]:
        """The time the calling thread writes under ``name``."""
        self._thread.prefix = f"{name}: "
        self._thread.held = ""
        try:
            yield
        finally:
            self._write_held()
            self._thread.prefix = None

    def write(self, text: str) -> int:
        prefix: str | None = getattr(self._thread, "prefix", None)
        if prefix is None:
            return self.stream.write(text)
        with self._lock:
            lines = (self._thread.held + text).split("\n")
            *complete, self._thread.held = lines
            for line in complete:
                self.stream.write(f"{prefix}{line}\n")
        return len(text)

    def flush(self) -> None:
        self.stream.flush()

    def _write_held(self) -> None:
        """The line the config's run left unfinished, under its name; a run that ended on
        a newline has none."""
        with self._lock:
            if held := self._thread.held:
                self.stream.write(f"{self._thread.prefix}{held}\n")


@dataclass(frozen=True)
class _Done:
    """One config's end: its exit code, None when it was never run, and its run's counts."""

    name: str
    code: int | None
    admitted: int = 0
    review: int = 0
    rejected: int = 0
    errored: int = 0


def _take_turns(
    group: Sequence[Path],
    names: dict[Path, str],
    catalogs: dict[Path, Path | None],
    run: Callable[[Path], int],
    stop: threading.Event,
    done: dict[Path, _Done],
    out: _Lines,
    err: _Lines,
) -> None:
    """Collect a catalog's configs one after the other, none once the command was interrupted."""
    for path in group:
        if stop.is_set():
            return
        before = _journals(catalogs[path])
        with out.named(names[path]), err.named(names[path]):
            try:
                code = run(path)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                code = 1
        counts = _counts(catalogs[path], before, code)
        done[path] = _Done(names[path], code, *counts)


def _journals(catalog: Path | None) -> set[Path]:
    """The run journals the catalog holds."""
    directory = catalog / STATE_DIR if catalog is not None else None
    return (
        set(directory.glob(f"*{JOURNAL_SUFFIX}"))
        if directory is not None and directory.is_dir()
        else set()
    )


def _counts(catalog: Path | None, before: set[Path], code: int) -> tuple[int, int, int, int]:
    """What the run wrote to the journal it added: admitted, review, rejected, errored. A run
    that ended badly and left no journal is one error; one that left none and ended well
    (a dry run) did nothing."""
    added = _journals(catalog) - before
    if not added:
        return (0, 0, 0, int(code != 0))
    report = funnel(read_events(max(added, key=_started_at)), run_id="", live_holder=None)
    total = cast(dict[str, object], report["total"])
    return (
        cast(int, total["admitted"]),
        cast(int, total["review"]),
        cast(int, total["rejected"]),
        cast(int, total["aborted"]),
    )


def _summary(done: Sequence[_Done]) -> None:
    """Print each config's counts, then name on stderr the configs that failed."""
    for one in done:
        if one.code is None:
            print(f"{one.name}: not run")
        else:
            print(
                f"{one.name}: admitted {one.admitted}, review {one.review},"
                f" rejected {one.rejected}, errored {one.errored}"
            )
    failed = [f"{one.name} (exit code {one.code})" for one in done if one.code]
    if failed:
        print(
            f"assay: {len(failed)} of {len(done)} configs failed: " + ", ".join(failed),
            file=sys.stderr,
        )
