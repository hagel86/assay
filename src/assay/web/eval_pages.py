"""The eval pages of the local review app: read-only pages over the eval catalog.

A page writes nothing, runs no agent and starts no container. The numbers are the eval
commands' own: a run page holds what ``assay eval report --json`` prints and a compare page
what ``assay eval compare --json`` prints.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import quote, unquote

from assay.catalog.store import FileCatalog
from assay.eval.report import ArmReport, EmptyReportError, build_report, render_json
from assay.eval.store import EvalRun, EvalStore, EvalTrial, RunStatus
from assay.eval.types import EvalConfig
from assay.web import pages
from assay.web.pages import Pen, Response

EDITED = "The task's statement was edited after this trial was planned."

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
_RUN = """{head}<dl>
<dt>Status</dt><dd>{status}</dd>
<dt>Seed</dt><dd>{seed}</dd>
<dt>Sandbox</dt><dd>{sandbox}</dd>
<dt>Task set</dt><dd><code>{task_set}</code></dd>
<dt>Prompt</dt><dd><code>{prompt}</code></dd>
<dt>Max excluded share</dt><dd>{share}</dd>
</dl>
{flags}<h2>Arms</h2>
<table>
<thead><tr><th>Arm</th><th>Harness</th><th>Model</th><th>Tasks</th><th>Epochs</th>
<th>Planned / valid / finished / excluded</th><th>pass@1</th><th>Bootstrap CI</th>
<th>Outcomes</th><th>Mean wall</th><th>Tokens</th><th>Egress denied</th></tr></thead>
<tbody>
{arms}
</tbody>
</table>
{trials}<h2>Report</h2>
<p>What <code>assay eval report --json</code> prints:</p>
<pre id="report-json">{json}</pre>
"""
_ARM_ROW = (
    "<tr><td>{arm}</td><td>{harness}</td><td>{model}</td><td>{tasks}</td><td>{epochs}</td>"
    "<td>{trials}</td><td>{passed}</td><td>{ci}</td><td>{outcomes}</td><td>{wall}</td>"
    "<td>{tokens}</td><td>{denied}</td></tr>\n"
)
_INCOMPLETE = '<p class="flag">The run is incomplete.</p>\n'
_UNRELIABLE = '<p class="warning">The report is unreliable.</p>\n'
_TRIALS = """<h2>Trials</h2>
<table>
<thead><tr><th>Arm</th><th>Task</th><th>Epoch</th><th>Status</th><th>Outcome</th>
<th>Statement</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
"""
_NO_TRIALS = "<h2>Trials</h2>\n<p>No trial is stored for this run.</p>\n"
_TRIAL_ROW = (
    '<tr><td>{arm}</td><td><a href="{href}">{task}</a></td><td>{epoch}</td>'
    "<td>{status}</td><td>{outcome}</td><td>{statement}</td></tr>\n"
)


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
    if len(parts) == 4 and parts[:3] == ["", "eval", "run"] and parts[3]:
        return _run_page(store, catalog, config, unquote(parts[3]), t)
    return pages.said(t, 404, "Not found", "No such page.")


def runs_page(store: EvalStore, t: Pen) -> Response:
    """Every run of the catalog with its arms and how far its trials got, the newest first."""
    rows = "".join(_run_row(t, store, run) for run in store.list_runs())
    shown = _RUNS_TABLE.format(rows=rows) if rows else _NO_RUNS
    return pages.page(t, 200, "Eval runs", _RUNS.format(runs=shown))


def _head(t: Pen, title: str, *crumbs: tuple[str, str]) -> str:
    """The top of an eval page: the way back to the review pages and the pages beside it, and
    the title."""
    links = '<a href="/">Review queue</a>\n<a href="/eval/">Eval runs</a>\n'
    links += "".join(f'<a href="{t(one)}">{t(name)}</a>\n' for name, one in crumbs)
    return f"{links}<h1>{t(title)}</h1>\n"


def _run_page(
    store: EvalStore, catalog: FileCatalog, config: EvalConfig, run_id: str, t: Pen
) -> Response:
    """One run: what ``assay eval report --json`` prints, the same numbers laid out, and its
    trials with the statement each ran against."""
    if store.get_run(run_id) is None:
        return pages.said(t, 404, "Not found", f"No eval run is stored for {run_id}.")
    head = _head(t, f"Run {run_id}", ("Compare arms", "/eval/compare"))
    trials = "".join(_trial_row(t, catalog, one) for one in store.trials(run_id))
    listed = _TRIALS.format(rows=trials) if trials else _NO_TRIALS
    try:
        report = build_report(store, run_id, catalog=catalog, config=config)
    except EmptyReportError as error:
        note = f'<p class="note">No report: {t(str(error))}.</p>\n'
        return pages.page(t, 200, f"Run {run_id}", head + note + listed)
    flags = ""
    if report.incomplete:
        flags += _INCOMPLETE
    if report.unreliable:
        flags += _UNRELIABLE
    return pages.page(
        t,
        200,
        f"Run {run_id}",
        _RUN.format(
            head=head,
            status=t(report.status),
            seed=t(report.seed),
            sandbox=t(report.sandbox_backend),
            task_set=t(report.task_set_hash),
            prompt=t(report.prompt_hash),
            share=t(_pct(report.max_excluded_share)),
            flags=flags,
            arms="".join(_arm_row(t, one) for one in report.arms),
            trials=listed,
            json=t(render_json(report) + "\n"),
        ),
    )


def _arm_row(t: Pen, arm: ArmReport) -> str:
    trials = (
        f"{arm.planned_trials} / {arm.valid_trials} / {arm.finished_trials} / {arm.excluded_trials}"
    )
    outcomes = ", ".join(f"{name}={count}" for name, count in sorted(arm.outcome_counts.items()))
    return _ARM_ROW.format(
        arm=t(arm.arm_id),
        harness=t(f"{arm.harness} {arm.harness_version}"),
        model=t(arm.model),
        tasks=t(arm.n_tasks),
        epochs=t(arm.k_epochs),
        trials=t(trials),
        passed=t(_pct(arm.pass_at_1)),
        ci=t(_interval(arm.bootstrap_ci)),
        outcomes=t(outcomes),
        wall=t(_seconds(arm.mean_wall_seconds)),
        tokens=t(_count(arm.total_tokens)),
        denied=t(arm.egress_denied),
    )


def _trial_row(t: Pen, catalog: FileCatalog, trial: EvalTrial) -> str:
    """One trial of the table: where it was, how it ended, and the statement it ran against."""
    ended = trial.outcome or trial.status
    if trial.error_code:
        ended = f"{ended} ({trial.error_code})"
    href = f"/eval/run/{quote(trial.run_id, safe='')}/trial/{quote(trial.arm_id, safe='')}"
    href += f"/{quote(trial.task_id, safe='')}/{trial.epoch}"
    return _TRIAL_ROW.format(
        arm=t(trial.arm_id),
        href=t(href),
        task=t(trial.task_id),
        epoch=t(trial.epoch),
        status=t(trial.status),
        outcome=t(ended),
        statement=_statement(t, catalog, trial),
    )


def _statement(t: Pen, catalog: FileCatalog, trial: EvalTrial) -> str:
    """The ref of the statement the task held when the trial was planned, as a link to its
    text when the task is a record, with a flag when the statement was edited after that."""
    if trial.statement_ref is None:
        if catalog.get_record(trial.task_id) is None:
            return t("none: the task was no record when the trial was planned")
        return t("none: the trial was planned before the ref was kept")
    href = f"/item/{quote(trial.task_id, safe='')}/statement/{trial.statement_ref}"
    said = f'<a href="{t(href)}"><code>{t(trial.statement_ref)}</code></a>'
    record = catalog.get_record(trial.task_id)
    if record is not None and record.problem_statement_ref != trial.statement_ref:
        said += f' <span class="flag">{t(EDITED)}</span>'
    return said


def _pct(value: float | None) -> str:
    return "none" if value is None else f"{100 * value:.1f}%"


def _interval(bounds: tuple[float, float] | None) -> str:
    return "none" if bounds is None else "[" + ", ".join(_pct(one) for one in bounds) + "]"


def _seconds(value: float | None) -> str:
    return "none" if value is None else f"{value:.1f} s"


def _count(value: int | None) -> str:
    return "none" if value is None else str(value)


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
