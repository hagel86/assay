"""The eval pages of the local review app: read-only pages over the eval catalog.

A page writes nothing, runs no agent and starts no container. The numbers are the eval
commands' own: a run page holds what ``assay eval report --json`` prints and a compare page
what ``assay eval compare --json`` prints.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import quote, unquote

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalRun, EvalStore, RunStatus
from assay.eval.types import EvalConfig
from assay.web import pages
from assay.web.pages import Pen, Response

_RUNS = """<p><a href="/">Review queue</a></p>
<h1>Eval runs</h1>
<p>Read-only: these pages read the catalog the eval config names and write nothing.</p>
<p><a href="/eval/compare">Compare arms</a></p>
{runs}
"""
_RUNS_TABLE = """<table>
<thead><tr><th>Run</th><th>Status</th><th>Arms</th><th>Trials</th></tr></thead>
<tbody>
{rows}</tbody>
</table>
"""
_RUN_ROW = (
    '<tr><td><a href="/eval/run/{href}">{run}</a></td><td>{status}</td><td>{arms}</td>'
    "<td>{trials}</td></tr>\n"
)
_NO_RUNS = "<p>No eval run is stored in the catalog.</p>"


def answer(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    asked: tuple[str, Mapping[str, tuple[str, ...]]],
    t: Pen,
) -> Response:
    """The eval page asked for by its path and its query's values, or the app's page for no
    such page."""
    path, _ = asked
    parts = path.split("/")
    if path in ("/eval", "/eval/"):
        return runs_page(store, t)
    if len(parts) == 4 and parts[:3] == ["", "eval", "run"]:
        return _run_page(store, catalog, config, unquote(parts[3]), t)
    return pages.said(t, 404, "Not found", "No such page.")


def runs_page(store: EvalStore, t: Pen) -> Response:
    """Every run of the catalog with its arms and how far its trials got, the newest first."""
    rows = "".join(_run_row(t, store, run) for run in store.list_runs())
    shown = _RUNS_TABLE.format(rows=rows) if rows else _NO_RUNS
    return pages.page(t, 200, "Eval runs", _RUNS.format(runs=shown))


def _run_page(
    store: EvalStore, catalog: FileCatalog, config: EvalConfig, run_id: str, t: Pen
) -> Response:
    return pages.said(t, 404, "Not found", f"No eval run is stored for {run_id}.")


def _run_row(t: Pen, store: EvalStore, run: EvalRun) -> str:
    arms = ", ".join(f"{arm.arm_id} ({arm.model})" for arm in store.arms(run.run_id))
    return _RUN_ROW.format(
        href=t(quote(run.run_id, safe="")),
        run=t(run.run_id),
        status=t(run.status),
        arms=t(arms),
        trials=t(_how_far(store.run_status(run.run_id))),
    )


def _how_far(status: RunStatus) -> str:
    """A run's trials by what they ended in: each outcome with its count, then each status
    still waiting with its."""
    ended = sorted(status.by_outcome.items())
    waiting = sorted((name, n) for name, n in status.by_status.items() if name != "done")
    total = sum(status.by_status.values())
    trials = "trial" if total == 1 else "trials"
    parts = [", ".join(f"{n} {name}" for name, n in counts) for counts in (ended, waiting)]
    counts = "; ".join(part for part in parts if part)
    return f"{total} {trials}: {counts}" if counts else f"{total} {trials}"
