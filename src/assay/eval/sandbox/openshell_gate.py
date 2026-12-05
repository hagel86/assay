"""The EV18 gate, read from the spike's findings (EV21).

A run on the OpenShell backend starts only when ``docs/OPENSHELL.md`` records the gate's
items as passed: the backend rests on them (the spec's EV18 decision rule), and findings that
say otherwise say the backend is not known to hold on that host.
"""

from __future__ import annotations

from pathlib import Path

# Where the findings are looked for, relative to where the run is started from, as the
# config's own paths are.
FINDINGS = Path("docs") / "OPENSHELL.md"
# The items a run waits on (EV18's decision rule).
GATE_ITEMS = (1, 2, 3, 4, 5, 9)


def gate_refusal(where: Path = FINDINGS) -> str | None:
    """Why the gate is shut, from the findings at ``where``, or None when it is open."""
    raise NotImplementedError
