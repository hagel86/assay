"""A human baseline: the results file read and validated, and the run, its arm and its
trials recorded through the store.

A baseline is a run of the store with one arm — the person's — so every report, comparison
and page reads it with the code that exists. SPEC 5: a human baseline runs as just another
harness against the same tasks and scorer.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalStore
from assay.eval.tasks import Selection
from assay.eval.types import EvalConfig, HarnessSpec

# The harness the human arm stands in: the one the arm's fingerprint is taken by, over the
# config at hand with this harness added.
HUMAN_HARNESS = HarnessSpec(name="human", adapter="human")


@dataclass(frozen=True)
class Entry:
    """One task a person attempted: whether the same grader passed it, and the person's
    active time on it."""

    task_id: str
    passed: bool
    active_seconds: float | None


def read_results(path: Path) -> tuple[Entry, ...]:
    """STUB: no file is read."""
    raise NotImplementedError


def record_baseline(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    selection: Selection,
    entries: tuple[Entry, ...],
    *,
    label: str,
    by: str | None = None,
) -> str:
    """STUB: no run is recorded."""
    raise NotImplementedError
