"""Page pieces for a run that was set aside as superseded.

The pieces are imported from inside the functions of :mod:`assay.web.eval_pages` that
render them, so that no module-level line of that file moves and the mutation gate keeps
judging it function by function.
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import quote

from assay.eval.store import EvalRun
from assay.web.pages import Pen

BADGE = '<span class="badge badge-superseded">superseded</span>'

# the row of a superseded run in the table of runs: greyed as a point the timeline leaves
# out is, the badge beside its status and the line that says the mark under it
_RUN_ROW = (
    '<tr class="not-drawn"><td><a href="/eval/run/{href}">{run}</a></td><td>{created}</td>'
    "<td>{status} {badge}<br>{said}</td><td>{arms}</td>"
    '<td class="num">{trials}</td><td>{progress}</td></tr>\n'
)
_NOTE = '<p class="warning">{said}</p>\n'


def runs_row(t: Pen, run: EvalRun, *, created: str, arms: str, trials: str, progress: str) -> str:
    """A set-aside run's row of the runs table: greyed, its badge beside its status and the
    line that says by which run it was set aside, when and why under it."""
    return _RUN_ROW.format(
        href=t(quote(run.run_id, safe="")),
        run=t(run.run_id),
        created=t(created),
        status=t(run.status),
        badge=BADGE,
        said=t(run.supersede_line),
        arms=arms,
        trials=trials,
        progress=progress,
    )


def run_note(t: Pen, run: EvalRun) -> str:
    """What a set-aside run's own page says of the mark, first of all: the same line the
    list of runs says, over a warning's colour."""
    return _NOTE.format(said=t(run.supersede_line))


# a baseline run's badge in the list of runs, and the facts its own page says first
BADGE_HUMAN = '<span class="badge badge-human-baseline">human baseline</span>'
_BASELINE_NOTE = """<dl>
<dt>Label</dt><dd>{label}</dd>
<dt>Recorded by</dt><dd>{by}</dd>
<dt>Recorded at</dt><dd>{at}</dd>
<dt>Tasks</dt><dd>{tasks}</dd>
<dt>Passed</dt><dd>{passed}</dd>
</dl>
{tiers}"""
_TIER_ROW = '<tr><th scope="row">{tier}</th><td class="num">{rate}</td></tr>\n'


def baseline_note(t: Pen, run: EvalRun, tiers: Sequence[tuple[str, float]]) -> str:
    """What a baseline's own page says first: its label, who recorded it, when, how many
    tasks it holds and how many passed, and the per-tier rates. A blob the commands
    would refuse renders as a refusal card naming the run."""
    from assay.eval.baseline import BaselineError, read_record

    try:
        baseline = read_record(run.run_id, run.baseline_json)
    except BaselineError:
        return (
            '<p class="warning">This run is a human baseline.</p>\n'
            f'<p class="note">The record of run {t(run.run_id)!r} cannot be read'
            " as a baseline.</p>\n"
        )
    said = '<p class="warning">This run is a human baseline.</p>\n' + _BASELINE_NOTE.format(
        label=t(baseline.get("label", "")),
        by=t(baseline.get("by") or "nobody recorded"),
        at=t(baseline.get("at", "")),
        tasks=t(str(baseline.get("tasks", 0))),
        passed=t(str(baseline.get("passed", 0))),
        tiers=tiers_block(t, tiers),
    )
    return said


def tiers_block(t: Pen, tiers: Sequence[tuple[str, float]]) -> str:
    """The per-tier rates as a small table, or nothing where no tier is labelled."""
    if not tiers:
        return ""
    rows = "".join(
        _TIER_ROW.format(tier=t(name), rate=t(f"{rate * 100:.1f}%")) for name, rate in tiers
    )
    return (
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="tiers-caption">\n'
        '<table class="tiers">\n<caption id="tiers-caption">Per-tier pass rates</caption>\n'
        '<thead><tr><th scope="col">Tier</th>'
        '<th scope="col">Pass@1</th></tr></thead>\n' + rows + "</table>\n</div>\n"
    )


# the scorecard of a run, as the report's own section holds it
_SCORECARD = (
    '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="scorecard-caption">\n'
    '<table class="scorecard">\n<caption id="scorecard-caption">Scorecard</caption>\n'
    '<thead><tr><th scope="col">Suite</th><th scope="col">Arm</th><th scope="col">Pass</th>\n'
    '<th scope="col">CI</th><th scope="col">Crash-adjusted</th><th scope="col">Regressions</th>\n'
    '<th scope="col">Working</th><th scope="col">Tokens</th><th scope="col">Cost</th>\n'
    '<th scope="col">Tool calls</th></tr></thead>\n'
    "<tbody>\n"
    "{rows}</tbody>\n"
    "</table>\n"
    "</div>\n"
    '<div class="table-wrap" tabindex="0" role="region"'
    ' aria-labelledby="scorecard-paired-caption">\n'
    '<table class="scorecard-paired">\n'
    '<caption id="scorecard-paired-caption">Paired differences against the human</caption>\n'
    '<thead><tr><th scope="col">Suite</th><th scope="col">Pair</th><th scope="col">Delta</th>\n'
    '<th scope="col">CI</th><th scope="col">Call</th><th scope="col">Time ratio</th>'
    "</tr></thead>\n"
    "<tbody>\n"
    "{paired}</tbody>\n"
    "</table>\n"
    "</div>\n"
)


def scorecard_section(t: Pen, scorecard: object) -> str:
    """The scorecard of a report as a table of cells and, under it, of the paired
    differences against the human arm. Nothing where there is none."""
    if scorecard is None:
        return ""
    rows = ""
    paired_rows = ""
    for suite in scorecard.suites:  # type: ignore[attr-defined]
        for cell in suite.cells:
            said = (
                f'<tr><th scope="row">{t(suite.suite)}</th><td>{t(cell.arm_id)}</td>'
                f'<td class="num">{t(cell.pass_rate_text())}</td>'
                f'<td class="num">{t(interval_of(cell.ci))}</td>'
                f'<td class="num">{t(rate_of(cell.crash_adjusted))}</td>'
                f'<td class="num">{t(str(cell.regressions))}</td>'
                f'<td class="num">{t(seconds_of(cell.median_working))}</td>'
                f'<td class="num">{t(count_of(cell.tokens))}</td>'
                f'<td class="num">{t(cost_of(cell.cost))}</td>'
                f'<td class="num">{t(count_of(cell.tool_calls))}</td></tr>\n'
            )
            rows += said
        for one in suite.paired:
            delta = "NA" if one.delta is None else f"{one.delta * 100:+.1f} points"
            said = (
                f'<tr><th scope="row">{t(suite.suite)}</th>'
                f"<td>{t(one.arm_id)} vs human</td>"
                f'<td class="num">{t(delta)}</td>'
                f'<td class="num">{t(interval_of(one.ci))}</td>'
                f'<td class="num">{t(one.call)}</td>'
                f'<td class="num">{t("time ratio " + one.ratio)}</td></tr>\n'
            )
            paired_rows += said
    return '<h2 id="scorecard">Scorecard</h2>\n' + _SCORECARD.format(rows=rows, paired=paired_rows)


def rate_of(value: float | None) -> str:
    return "NA" if value is None else f"{value * 100:.1f}%"


def interval_of(bounds: tuple[float, float] | None) -> str:
    return "NA" if bounds is None else f"[{bounds[0] * 100:.1f}%, {bounds[1] * 100:.1f}%]"


def seconds_of(value: float | None) -> str:
    return "NA" if value is None else f"{value:.2f}s"


def count_of(value: int | None) -> str:
    return "NA" if value is None else str(value)


def cost_of(value: float | None) -> str:
    return "NA" if value is None else f"{value:.4f}"
