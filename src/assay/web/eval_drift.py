"""Page pieces for drift alerts: the badge a run with an alert carries in the list of
runs, and the Alerts panel of its page.

The pieces are imported from inside the functions of :mod:`assay.web.eval_pages` that
render them, so that no module-level line of that file moves and the mutation gate keeps
judging it function by function.
"""

from __future__ import annotations

from urllib.parse import quote

from assay.catalog.store import FileCatalog
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig
from assay.web.pages import Pen

BADGE = '<span class="badge badge-drift">drift</span>'


def drift_ids(
    store: EvalStore, config: EvalConfig | None, *, catalog: FileCatalog | None = None
) -> set[str]:
    """The runs that carry an alert of their group."""
    from assay.eval.drift import drift_alerts

    return {one.run_id for one in drift_alerts(store, config, catalog=catalog).alerts}


def alerts_panel(
    t: Pen,
    store: EvalStore,
    config: EvalConfig | None,
    run_id: str,
    *,
    catalog: FileCatalog | None = None,
) -> str:
    """The Alerts panel of a run's page: one row per alert — the kind, the baseline run
    as a link, the numbers the alert carries — or nothing where the run holds none."""
    from assay.eval.drift import drift_alerts

    held = drift_alerts(store, config, [run_id], catalog=catalog)
    mine = [one for one in held.alerts if one.run_id == run_id]
    if not mine:
        return ""
    rows = ""
    for one in mine:
        numbers = one.said.split(": ", 1)[-1]
        if one.baseline_id:
            href = quote(one.baseline_id, safe="")
            against = f'<a href="/eval/run/{href}">{t(one.baseline_id)}</a>'
        else:
            # the bound alerts with or without a baseline: nothing to link
            against = "—"
        rows += (
            f'<tr><th scope="row">{t(one.kind)}</th><td>{against}</td><td>{t(numbers)}</td></tr>\n'
        )
    return (
        '<h2 id="alerts">Alerts</h2>\n'
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="alerts-caption">\n'
        '<table class="alerts">\n<caption id="alerts-caption">Alerts</caption>\n'
        '<thead><tr><th scope="col">Kind</th><th scope="col">Against</th>'
        '<th scope="col">What was said</th></tr></thead>\n<tbody>\n' + rows + "</tbody>\n"
        "</table>\n</div>\n"
    )
