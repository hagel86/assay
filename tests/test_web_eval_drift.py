"""What the eval pages say of drift: a run with an alert carries the drift badge in the
list of runs and an Alerts panel on its page — the kind, the run it was read against and
what was said — and a run with no alert carries neither."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site
from test_web_eval_pages import ARM_A, CATALOG, make_run
from test_web_eval_pages import paired as paired
from test_web_eval_pages import site as site

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome


def _broken(paired_site: Site, tmp_path: Path) -> None:
    """One more finished run of the arm the site's run holds — of the same fingerprint,
    task set and setup — holding two broken trials of its ten: a fifth, over the tenth
    the config allows, which the drift reader alerts with or without a baseline."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    clock = FakeClock(NOW + timedelta(hours=1))
    clock.advance(timedelta(minutes=1))
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(store, cat, config, "broken", (ARM_A,), status="finished")
        planned = store.plan_trials("broken", [(ARM_A, TASK_ID, epoch) for epoch in range(10)])
        for number, trial in enumerate(planned):
            store.finish_trial(
                trial.trial_id, Outcome.INFRA_ERROR if number < 2 else Outcome.PASSED
            )


def test_a_run_with_an_alert_carries_the_badge_and_its_page_the_panel(
    paired: Site, tmp_path: Path
) -> None:
    _broken(paired, tmp_path)
    page = paired.get("/eval/").text
    # the list of run badges the run that holds an alert, and only it
    badge_at = page.index("badge-drift")
    row = page[page.rindex("<tr", 0, badge_at) : page.index("</tr>", badge_at)]
    assert "broken" in row

    run_page = paired.get("/eval/run/broken").text
    assert '<h2 id="alerts">Alerts</h2>' in run_page
    assert "infra_share_high" in run_page
    assert "20%" in run_page
    # the site's own runs hold no broken trial: no badge, no panel
    from test_web_eval_pages import PAIR

    assert "badge-drift" not in paired.get(f"/eval/run/{PAIR}").text
    assert "Alerts" not in paired.get(f"/eval/run/{PAIR}").text


def test_the_panel_is_read_by_the_walker(paired: Site, tmp_path: Path) -> None:
    _broken(paired, tmp_path)
    page = paired.get("/eval/run/broken").text
    # the panel's table sits in a scroll box with a caption, as every page's tables do
    assert (
        '<div class="table-wrap" tabindex="0" role="region"'
        ' aria-labelledby="alerts-caption">' in page
    )
    assert '<caption id="alerts-caption">Alerts</caption>' in page


def test_the_panel_escapes_a_hostile_baseline_and_encodes_its_link(
    site: Site, tmp_path: Path
) -> None:
    """A run read against a baseline whose id is markup: the id reaches the panel as
    text and its link's href as the percent-encoded id, and nothing of it is read as
    the page's own."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    other = "sha256:" + "b" * 64  # a task set of the pair's own, so no other run joins it
    names = [f"github:acme/quiet:{number}" for number in range(10)]
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, '<x>"y', (ARM_A,), status="finished", task_set=other, prompt=other
        )
        for name in names:
            planned = store.plan_trials('<x>"y', [(ARM_A, name, 0)])
            store.finish_trial(planned[0].trial_id, Outcome.PASSED)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(hours=1))) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "after", (ARM_A,), status="finished", task_set=other, prompt=other
        )
        for name in names:
            planned = store.plan_trials("after", [(ARM_A, name, 0)])
            store.finish_trial(planned[0].trial_id, Outcome.FAILED_TESTS)
    page = site.get("/eval/run/after").text
    assert '<a href="/eval/run/%3Cx%3E%22y">&lt;x&gt;&quot;y</a>' in page
    assert '<x>"y' not in page
