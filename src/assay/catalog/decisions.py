"""Saying a decision: why a pull earned no record, and the test runs made before it.

The one reading shared by ``assay catalog show-decision`` and ``assay review show``: a
view for ``--json``, the lines of a plain reading, and — asked for with ``--log`` — what
each run printed under a heading naming it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from assay.catalog.blobs import BlobStoreError
from assay.catalog.records import Decision, DecisionRun

if TYPE_CHECKING:
    from assay.catalog.store import FileCatalog

# What a run's JSON object carries, and nothing else.
_FIELDS = ("state", "run", "exit_code", "ref", "size", "cut")


def runs_shown(
    decision: Decision, state: str | None = None, run: int | None = None
) -> tuple[DecisionRun, ...]:
    """The decision's runs of state ``state``, its ``run``-th among them; a filter left
    out keeps them all."""
    return tuple(
        one
        for one in decision.runs
        if (state is None or one.state == state) and (run is None or one.run == run)
    )


def decision_view(
    catalog: FileCatalog,
    decision: Decision,
    *,
    state: str | None = None,
    run: int | None = None,
    log: bool = False,
) -> dict[str, object]:
    """The decision as one JSON object: what it decided, its detail, and each run asked
    for with the blob holding its log — and with ``log``, the log's text itself."""
    runs: list[dict[str, object]] = []
    for one in runs_shown(decision, state, run):
        shown = {name: getattr(one, name) for name in _FIELDS}
        if log:
            shown["log"] = None if one.ref is None else _text(catalog, one.ref)
        runs.append(shown)
    return {
        "task_id": decision.task_id,
        "source_id": decision.source_id,
        "outcome": decision.outcome,
        "code": decision.code,
        "stage": decision.stage,
        "duplicate_of": decision.duplicate_of,
        "collector_version": decision.collector_version,
        "config_hash": decision.config_hash,
        "decided_at": decision.decided_at.isoformat(),
        "detail": decision.detail,
        "runs": runs,
    }


def print_decision(view: dict[str, object], *, as_json: bool, log: bool) -> None:
    """Print a decision's view: one JSON object, or its lines and — with ``log`` — what each
    of its runs printed."""
    if as_json:
        print(json.dumps(view, sort_keys=True))
        return
    for line in decision_lines(view) + (log_lines(view) if log else []):
        print(line)


def decision_lines(view: dict[str, object]) -> list[str]:
    """The decision in plain lines: what it decided, its detail, and each run with what it
    answered and the size of its log."""
    lines = [f"{view['task_id']}: {view['outcome']}, {view['code']}, at {view['stage']}"]
    if view["detail"]:
        lines.append(f"detail: {view['detail']}")
    runs = _runs(view)
    if runs:
        lines.append("runs: " + "; ".join(_in_line(run) for run in runs))
    return lines


def log_lines(view: dict[str, object]) -> list[str]:
    """Each run's log under a heading that names it; a run keeping no log says so."""
    lines: list[str] = []
    for run in _runs(view):
        lines.append(f"--- {_heading(run)} ---")
        text = run.get("log")
        if text is None:
            lines[-1] = f"--- {_heading(run)}: no log is kept ---"
        else:
            lines.extend(str(text).splitlines())
    return lines


def _runs(view: dict[str, object]) -> list[dict[str, object]]:
    runs = view["runs"]
    assert isinstance(runs, list)  # built by decision_view, a list of dictionaries
    return runs


def _heading(run: dict[str, object]) -> str:
    """The run as a heading names it: ``state B run 2, exit 137``."""
    return f"state {_named(run)}, {_answered(run)}"


def _in_line(run: dict[str, object]) -> str:
    """The run as the ``runs:`` line names it, with its log's size: ``B run 2 exit 137
    (13 B)``; a dropped log says so."""
    raised = ", " if run["exit_code"] is None else " "
    kept = " (log dropped)" if run["ref"] is None else f" ({run['size']} B)"
    return f"{_named(run)}{raised}{_answered(run)}{kept}"


def _named(run: dict[str, object]) -> str:
    return f"{run['state']} run {run['run']}"


def _answered(run: dict[str, object]) -> str:
    return "the runner raised" if run["exit_code"] is None else f"exit {run['exit_code']}"


def _text(catalog: FileCatalog, ref: str) -> str | None:
    """The log a blob holds; a blob gone from the store reads as none."""
    try:
        return catalog.get_blob(ref).decode("utf-8", "replace")
    except BlobStoreError:
        return None
