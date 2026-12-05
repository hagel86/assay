"""The EV18 gate, read from the spike's findings (EV21).

A run on the OpenShell backend starts only when ``docs/OPENSHELL.md`` records the gate's
items as passed: the backend rests on them (the spec's EV18 decision rule), and findings that
say otherwise say the backend is not known to hold on that host.
"""

from __future__ import annotations

import re
from pathlib import Path

# Where the findings are looked for, relative to where the run is started from, as the
# config's own paths are.
FINDINGS = Path("docs") / "OPENSHELL.md"
# The items a run waits on (EV18's decision rule).
GATE_ITEMS = (1, 2, 3, 4, 5, 9)

# The section the results are recorded in (the spike's own instruction says so), and a row of
# its table: the item's number, what was assumed, and its result.
_RESULTS = re.compile(r"^## 4\b.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_ROW = re.compile(r"^\|\s*(?P<item>\d+)\s*\|[^|]*\|(?P<result>[^|]*)\|", re.MULTILINE)


def gate_refusal(where: Path = FINDINGS) -> str | None:
    """Why the gate is shut, from the findings at ``where``, or None when it is open.

    Open is each gate item having a row in the results table whose result says ``pass``. A row
    that says ``fail``, ``not supported`` or ``recorded`` is not a pass, and neither is a
    missing one.
    """
    try:
        text = where.read_text(encoding="utf-8")
    except OSError as exc:
        return f"the OpenShell findings cannot be read at {where}: {exc.strerror or exc}"
    section = _RESULTS.search(text)
    results = (
        {int(said["item"]): said["result"].strip() for said in _ROW.finditer(section.group())}
        if section is not None
        else {}
    )
    shut = [
        f"{item} ({results[item]})" if item in results else f"{item} (no row)"
        for item in GATE_ITEMS
        if results.get(item, "").split()[:1] != ["pass"]
    ]
    if not shut:
        return None
    return (
        f"the OpenShell findings at {where} do not record a pass for the gate's items: "
        + ", ".join(shut)
        + ". The backend waits on each of them (docs/OPENSHELL.md, section 1)."
    )
