"""Page pieces for a run that was set aside as superseded.

The pieces are imported from inside the functions of :mod:`assay.web.eval_pages` that
render them, so that no module-level line of that file moves and the mutation gate keeps
judging it function by function.
"""

from __future__ import annotations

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
