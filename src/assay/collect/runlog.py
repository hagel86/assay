"""The test runs a rejection is left with (COLLECTOR 5.5).

:func:`assay.collect.validation.validate` makes the runs A, B and C of a candidate. When it
rejects, the rejection carries every run it made as a :class:`RunLog` — which run it was,
what the test command answered and what it printed — so that a reader can see why without
building the run again. The collector stores them with the candidate's decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from assay.catalog.records import DecisionRun
    from assay.catalog.store import FileCatalog

# The rejection of a state whose every run failed before any test could run: COLLECTOR 5.5.
SETUP_FAILED = "setup_failed"
# The most that is kept of one run's output: half from its head, half from its tail.
RUN_LOG_BYTES = 64 * 1024


@dataclass(frozen=True)
class RunLog:
    """One test run of a validation: the state it ran (A, B or C), its number among that
    state's runs, the exit code the test command answered (``None`` when the runner raised
    instead), what it printed, and — when the run is a rejection's own doing — why."""

    state: str
    run: int
    exit_code: int | None
    output: str = ""
    problem: str | None = None


def keep(
    catalog: FileCatalog, runs: Sequence[RunLog], secrets: Sequence[str] = ()
) -> tuple[DecisionRun, ...]:
    raise NotImplementedError
