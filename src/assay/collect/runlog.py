"""The test runs a rejection is left with (COLLECTOR 5.5)."""

from __future__ import annotations

from dataclasses import dataclass

# The rejection of a state whose every run failed before any test could run.
SETUP_FAILED = "setup_failed"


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
