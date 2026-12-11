"""The test runs a rejection is left with (COLLECTOR 5.5).

:func:`assay.collect.validation.validate` makes the runs A, B and C of a candidate. When it
rejects, the rejection carries every run it made as a :class:`RunLog` — which run it was,
what the test command answered and what it printed — so that a reader can see why without
building the run again. The collector stores them with the candidate's decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from assay.catalog.records import DecisionRun
from assay.config.redact import scrub

if TYPE_CHECKING:
    from collections.abc import Sequence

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
    """The runs as the catalog keeps them: what each printed, scrubbed of ``secrets`` and
    — over :data:`RUN_LOG_BYTES` — cut to its head and its tail with a line saying how
    many bytes were left out, stored as one blob a run."""
    return tuple(_kept_run(catalog, run, secrets) for run in runs)


def _kept_run(catalog: FileCatalog, run: RunLog, secrets: Sequence[str]) -> DecisionRun:
    data = scrub(run.output, secrets).encode("utf-8", "replace")
    cut = 0
    if len(data) > RUN_LOG_BYTES:
        head = _whole(data[: RUN_LOG_BYTES // 2])
        tail = _whole(data[-RUN_LOG_BYTES // 2 :])
        cut = len(data) - len(head) - len(tail)
        data = head + f"\n[... {cut} bytes cut ...]\n".encode() + tail
    return DecisionRun(
        run.state,
        run.run,
        run.exit_code,
        ref=catalog.put_blob(data),
        size=len(data),
        cut=cut,
    )


def _whole(data: bytes) -> bytes:
    """The bytes that make whole characters: a cut through the middle of one leaves its
    broken part out."""
    return data.decode("utf-8", "ignore").encode("utf-8")
