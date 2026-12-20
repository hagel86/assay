"""What the eval pages say of drift: a run with an alert carries the drift badge in the
list of runs and an Alerts panel on its page — the kind, the run it was read against and
what was said — and a run with no alert carries neither."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site
from test_web_eval_pages import ARM_A, CATALOG, HASH, make_run, make_trial, review_app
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
    # the site's own runs hold no broken trial: no badge, no panel, and nothing
    # standing between the run's title and the facts of the run
    from test_web_eval_pages import PAIR

    quiet = paired.get(f"/eval/run/{PAIR}").text
    assert "badge-drift" not in quiet
    assert "Alerts" not in quiet
    assert "</h1>\n<dl>" in quiet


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


def test_the_trends_point_of_an_alerting_run_carries_the_mark(site: Site, tmp_path: Path) -> None:
    """On the trends page, the point of a run with an alert carries the mark the row
    holds beside the unreliable and cut-off words; the run before it, with no alert,
    carries none."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    trend = "sha256:" + "c" * 64  # a cohort of the pair's own
    names = [f"github:acme/tide:{number}" for number in range(10)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "tide-1", (ARM_A,), status="finished", task_set=trend, prompt=trend
        )
        for name in names:
            (planned,) = store.plan_trials("tide-1", [(ARM_A, name, 0)])
            store.finish_trial(planned.trial_id, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "tide-2", (ARM_A,), status="finished", task_set=trend, prompt=trend
        )
        for name in names:
            (planned,) = store.plan_trials("tide-2", [(ARM_A, name, 0)])
            store.finish_trial(planned.trial_id, Outcome.FAILED_TESTS)
    page = site.get(f"/eval/trends?cohort={trend}:{trend}&facet=model&fixed=fake").text
    from test_web_eval_trends import _points

    rows = {row[4]: row[-1] for row in _points(page)}
    assert rows["tide-2: arm-a"] == "drift alert"
    assert "drift alert" not in rows["tide-1: arm-a"]


def test_the_badge_and_the_panel_read_the_stored_stats(site: Site, tmp_path: Path) -> None:
    """A run whose own config drew the exact test once: the badge the list of runs
    carries and the panel its page holds read the run the same way, and agree."""
    from dataclasses import replace as dc_replace

    config = load_eval_config(tmp_path / "assay-eval.yaml")
    once = dc_replace(config, stats=dc_replace(config.stats, permutations=1))
    names = [f"github:acme/draw:{number}" for number in range(17)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(store, cat, once, "draw-1", (ARM_A,), status="finished")
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("draw-1", [(ARM_A, name, epoch)])
                store.finish_trial(planned.trial_id, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(store, cat, once, "draw-2", (ARM_A,), status="finished")
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("draw-2", [(ARM_A, name, epoch)])
                store.finish_trial(
                    planned.trial_id, Outcome.PASSED if epoch == 0 else Outcome.FAILED_TESTS
                )
    page = site.get("/eval/").text
    run_page = site.get("/eval/run/draw-2").text
    assert ("badge-drift" in page) == ('<h2 id="alerts">Alerts</h2>' in run_page)


def test_the_panel_of_a_run_with_two_alerts_is_said_whole(site: Site, tmp_path: Path) -> None:
    """A run that holds two alerts — its broken share over the bound, and the rise the
    Fisher test caught — has a panel of two rows, the bound first with nothing to link,
    the rise with the baseline run as a link, inside the scroll box and its caption."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    torn = "sha256:" + "d" * 64  # a task set of the pair's own
    names = [f"github:acme/torn:{number}" for number in range(10)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "torn-1", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for name in names:
            make_trial(store, "torn-1", ARM_A, name, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "torn-2", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for name, outcome in zip(
            names, [Outcome.INFRA_ERROR] * 5 + [Outcome.PASSED] * 5, strict=True
        ):
            make_trial(store, "torn-2", ARM_A, name, outcome)
    page = site.get("/eval/run/torn-2").text
    said_whole = (
        '<h2 id="alerts">Alerts</h2>\n'
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="alerts-caption">\n'
        '<table class="alerts">\n<caption id="alerts-caption">Alerts</caption>\n'
        '<thead><tr><th scope="col">Kind</th><th scope="col">Against</th>'
        '<th scope="col">What was said</th></tr></thead>\n<tbody>\n'
        '<tr><th scope="row">infra_share_high</th><td>—</td>'
        "<td>torn-2:arm-a holds 50% of its trials broken,"
        " over the 10% the config allows</td></tr>\n"
        '<tr><th scope="row">infra_failure_drift</th><td><a href="/eval/run/torn-1">torn-1</a></td>'
        "<td>torn-2:arm-a holds 50% of its trials broken against torn-1&#x27;s 0%,"
        " adjusted p 0.0325</td></tr>\n"
        "</tbody>\n</table>\n</div>\n"
    )
    assert said_whole in page


def test_the_badge_reads_the_runs_own_group_as_the_panel_does(site: Site, tmp_path: Path) -> None:
    """A store of two candidates of the same shape: each run's rise of six broken
    tasks of its ten is an alert in the family its own group holds — a family of one,
    its adjusted p 0.0274, the one its panel reads — and so the run carries the badge,
    where the whole store's family Holm reads both at 0.0548 and would have the list of
    runs say of neither. The broken trials are one epoch of each broken task, a tenth
    of the sixty: at the bound's edge, so the badge says nothing of the bound and the
    disagreement is the families' alone. Kills the defect the badge carried: it read
    the whole store's family, and disagreed with the panel beside it."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    torn = "sha256:" + "f" * 64  # the group whose rise is an alert of its own family
    step = "sha256:" + "9" * 64  # the group whose rise joins the whole store's family
    names = [f"github:acme/family:{number}" for number in range(10)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "hush-1", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for name in names:
            for epoch in range(6):
                make_trial(store, "hush-1", ARM_A, name, Outcome.PASSED, epoch=epoch)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "hush-2", (ARM_A,), status="finished", task_set=torn, prompt=torn
        )
        for number, name in enumerate(names):
            for epoch in range(6):
                make_trial(
                    store,
                    "hush-2",
                    ARM_A,
                    name,
                    Outcome.INFRA_ERROR if (number < 6 and epoch == 0) else Outcome.PASSED,
                    epoch=epoch,
                )
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "step-1", (ARM_A,), status="finished", task_set=step, prompt=step
        )
        for name in names:
            for epoch in range(6):
                make_trial(store, "step-1", ARM_A, name, Outcome.PASSED, epoch=epoch)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, config, "step-2", (ARM_A,), status="finished", task_set=step, prompt=step
        )
        for number, name in enumerate(names):
            for epoch in range(6):
                make_trial(
                    store,
                    "step-2",
                    ARM_A,
                    name,
                    Outcome.INFRA_ERROR if (number < 6 and epoch == 0) else Outcome.PASSED,
                    epoch=epoch,
                )
    page = site.get("/eval/").text
    hush_at = page.index('href="/eval/run/hush-2">hush-2</a>')
    hush_row = page[page.rindex("<tr", 0, hush_at) : page.index("</tr>", hush_at)]
    assert "badge-drift" in hush_row
    run_page = site.get("/eval/run/hush-2").text
    assert '<h2 id="alerts">Alerts</h2>' in run_page
    assert "adjusted p 0.0274" in run_page
    # the mark on the trends point reads the run's own group the same way
    from test_web_eval_trends import _points

    trends = site.get(f"/eval/trends?cohort={torn}:{torn}&facet=model&fixed=fake").text
    rows = {row[4]: row[-1] for row in _points(trends)}
    assert rows["hush-2: arm-a"] == "drift alert"


def test_the_trends_mark_reads_the_stored_draw_of_the_run(site: Site, tmp_path: Path) -> None:
    """A cohort whose runs drew the exact test once: the movement is no drift by the
    draw the run stored, and the trends table says nothing of one."""
    from dataclasses import replace as dc_replace

    config = load_eval_config(tmp_path / "assay-eval.yaml")
    once = dc_replace(config, stats=dc_replace(config.stats, permutations=1))
    trend = "sha256:" + "e" * 64  # a cohort of the pair's own
    names = [f"github:acme/once:{number}" for number in range(17)]
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, once, "once-1", (ARM_A,), status="finished", task_set=trend, prompt=trend
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("once-1", [(ARM_A, name, epoch)])
                store.finish_trial(planned.trial_id, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store, cat, once, "once-2", (ARM_A,), status="finished", task_set=trend, prompt=trend
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("once-2", [(ARM_A, name, epoch)])
                store.finish_trial(
                    planned.trial_id, Outcome.PASSED if epoch == 0 else Outcome.FAILED_TESTS
                )
    page = site.get(f"/eval/trends?cohort={trend}:{trend}&facet=model&fixed=fake").text
    assert "drift alert" not in page


def test_the_panel_says_the_whole_of_what_was_said(site: Site, tmp_path: Path) -> None:
    """A baseline whose id holds a colon and a space: the panel's numbers keep the
    whole of what was said, not whatever stands after the id's own colon."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    colon = "sha256:" + "3" * 64  # a task set of the pair's own
    names = [f"github:acme/colon:{number}" for number in range(10)]
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "a: b", (ARM_A,), status="finished", task_set=colon, prompt=colon
        )
        for name in names:
            (planned,) = store.plan_trials("a: b", [(ARM_A, name, 0)])
            store.finish_trial(planned.trial_id, Outcome.PASSED)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(hours=1))) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "after", (ARM_A,), status="finished", task_set=colon, prompt=colon
        )
        for name in names:
            (planned,) = store.plan_trials("after", [(ARM_A, name, 0)])
            store.finish_trial(planned.trial_id, Outcome.FAILED_TESTS)
    page = site.get("/eval/run/after").text
    assert "against a: b by -100.0 points" in page


def test_the_badge_reads_the_config_at_hand_for_a_run_that_stored_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that stored no config is read by the config at hand: its own draw of one
    says the movement is no drift, and the list of runs holds no badge — where the
    draw at hand's default would have said otherwise."""
    import yaml
    from test_web_app import TOKEN, TOKEN_ENV, build, served

    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    root = tmp_path / "hand"
    root.mkdir()
    build(root / CATALOG)
    document: dict[str, object] = {
        "schema_version": 1,
        "catalog": f"file://{root / CATALOG}",
        "workdir": str(root / "work"),
        "epochs": 1,
        "stats": {"bootstrap": 50, "permutations": 1},
        "budget": {"max_trials": 200, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": ARM_A, "harness": "fake", "model": "m1"}],
    }
    (root / "assay-eval.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    config = load_eval_config(root / "assay-eval.yaml")
    names = [f"github:acme/hand:{number}" for number in range(17)]
    cohort = "sha256:" + "4" * 64
    clock = FakeClock(NOW)
    with FileCatalog(root / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store,
            cat,
            config,
            "hand-1",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("hand-1", [(ARM_A, name, epoch)])
                store.finish_trial(planned.trial_id, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store,
            cat,
            config,
            "hand-2",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("hand-2", [(ARM_A, name, epoch)])
                store.finish_trial(
                    planned.trial_id, Outcome.PASSED if epoch == 0 else Outcome.FAILED_TESTS
                )
        with cat.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = '' WHERE run_id LIKE 'hand-%'")
    with served(review_app(root, config)) as running:
        page = running.get("/eval/").text
    assert "badge-drift" not in page


def test_the_list_survives_a_run_whose_stored_share_is_hostile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose stored config holds a four-hundred-digit exclusion share — a number
    no float can hold: the list of runs still answers and badges the pair by the
    config at hand, where the stored share's float conversion raised."""
    import json as json_module

    import yaml
    from test_web_app import TOKEN, TOKEN_ENV, build, served
    from test_web_eval_pages import review_app

    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    root = tmp_path / "hostile"
    root.mkdir()
    build(root / CATALOG)
    document: dict[str, object] = {
        "schema_version": 1,
        "catalog": f"file://{root / CATALOG}",
        "workdir": str(root / "work"),
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 200, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": ARM_A, "harness": "fake", "model": "m1"}],
    }
    (root / "assay-eval.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    config = load_eval_config(root / "assay-eval.yaml")
    names = [f"github:acme/hand:{number}" for number in range(17)]
    cohort = "sha256:" + "8" * 64
    clock = FakeClock(NOW)
    with FileCatalog(root / CATALOG, clock=clock) as cat:
        store = EvalStore(cat)
        make_run(
            store,
            cat,
            config,
            "hand-1",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("hand-1", [(ARM_A, name, epoch)])
                store.finish_trial(planned.trial_id, Outcome.PASSED)
        clock.advance(timedelta(hours=1))
        make_run(
            store,
            cat,
            config,
            "hand-2",
            (ARM_A,),
            status="finished",
            task_set=cohort,
            prompt=cohort,
        )
        for name in names:
            for epoch in range(2):
                (planned,) = store.plan_trials("hand-2", [(ARM_A, name, epoch)])
                store.finish_trial(
                    planned.trial_id, Outcome.PASSED if epoch == 0 else Outcome.FAILED_TESTS
                )
        blob = json_module.dumps({"stats": {"max_excluded_share": int("9" * 400)}}).encode("utf-8")
        ref = cat.put_blob(blob)
        with cat.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = ? WHERE run_id = 'hand-2'", (ref,))
    with served(review_app(root, config)) as running:
        reply = running.get("/eval/")
    assert reply.status == 200
    assert "badge-drift" in reply.text


def test_the_badge_reads_the_store_once_whatever_it_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list of runs of twenty, and one of forty: the listings of the store it takes to
    badge them do not grow with the store — one listing a reading takes, not one a run.
    Kills the per-run readings the badge and the mark carried, which listed the store
    once more for every run it held, and walked it whole each time."""
    import yaml
    from test_web_app import TOKEN, TOKEN_ENV, build, served
    from test_web_eval_pages import review_app

    from assay.eval.store import EvalStore

    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    calls = 0
    original = EvalStore.list_runs

    def counted(store: EvalStore) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        return original(store)

    monkeypatch.setattr(EvalStore, "list_runs", counted)

    def store_of(root: Path, runs: int) -> Path:
        root.mkdir()
        build(root / CATALOG)
        document: dict[str, object] = {
            "schema_version": 1,
            "catalog": f"file://{root / CATALOG}",
            "workdir": str(root / "work"),
            "epochs": 1,
            "stats": {"bootstrap": 50, "permutations": 1},
            "budget": {"max_trials": 200, "max_wall_hours": 1},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [{"id": ARM_A, "harness": "fake", "model": "m1"}],
        }
        (root / "assay-eval.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
        config = load_eval_config(root / "assay-eval.yaml")
        names = [f"github:acme/rush:{number}" for number in range(2)]
        clock = FakeClock(NOW)
        with FileCatalog(root / CATALOG, clock=clock) as cat:
            store = EvalStore(cat)
            for number in range(runs):
                make_run(
                    store,
                    cat,
                    config,
                    f"rush-{number}",
                    (ARM_A,),
                    status="finished",
                    task_set=HASH,
                    prompt=HASH,
                )
                for name in names:
                    make_trial(
                        store,
                        f"rush-{number}",
                        ARM_A,
                        name,
                        Outcome.PASSED if number == 0 else Outcome.FAILED_TESTS,
                    )
                clock.advance(timedelta(minutes=1))
        return root / "assay-eval.yaml"

    counts = []
    for runs in (20, 40):
        root = tmp_path / f"store-{runs}"
        config_path = store_of(root, runs)
        config = load_eval_config(config_path)
        calls = 0
        with served(review_app(root, config)) as running:
            running.get("/eval/")
        counts.append(calls)
    assert counts[0] == counts[1]
