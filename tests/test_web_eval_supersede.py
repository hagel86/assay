"""What the eval pages say of a run set aside: the badge and the line in the list of runs,
greyed, the line first on the run's own page, the picker that offers the arm only when the
query asks, and the timeline that leaves the point out unless it is asked for."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_plus

from test_catalog_store import FakeClock
from test_edit_statement import TASK_ID
from test_web_app import Site, shown
from test_web_eval_pages import ARM_A, CATALOG, DAY, HASH, RUN, make_run, site
from test_web_eval_picker_marks import _options

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

MARK_AT = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
WHY = "replaced by the rerun"
SAID = f"superseded by {RUN} on 2026-12-12 08:00 UTC: {WHY}"
SAID_NONE = f"superseded on 2026-12-12 08:00 UTC: {WHY}"
BADGE = '<span class="badge badge-superseded">superseded</span>'


def _supersede(tmp_path: Path, run_id: str, *, by: str | None = None) -> None:
    """Set ``run_id`` aside in the site's catalog, the mark made when ``MARK_AT`` stands."""
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(MARK_AT)) as catalog:
        EvalStore(catalog).supersede(run_id, reason=WHY, by=by)


def test_the_runs_list_gives_a_superseded_run_its_badge_and_line_greyed(
    site: Site, tmp_path: Path
) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    page = site.get("/eval/").text

    at = page.index(f'<a href="/eval/run/{DAY}')
    row = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert row.startswith('<tr class="not-drawn">')
    # The row holds what any row holds — the run, when it was made, how it stands, its arms,
    # its trials and how far they got — with the badge and the line beside them.
    assert f'<a href="/eval/run/{DAY}">{DAY}</a>' in row
    assert "2026-12-10 09:00" in row
    assert f"<td>finished {BADGE}<br>{SAID}</td>" in row
    assert ">arm-a (m1)</a>" in row
    assert '<td class="num">1</td>' in row
    assert '<progress value="1" max="1"></progress>1 trial: 1 passed</label>' in row
    # The run that stands is not greyed and says nothing of the mark.
    at = page.index(f'<a href="/eval/run/{RUN}')
    other = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert other.startswith("<tr>") and BADGE not in other


def test_the_row_of_a_run_whose_id_holds_a_slash_links_to_it_escaped(
    site: Site, tmp_path: Path
) -> None:
    # A run id is any text the store took, and the row's link is one path segment of the
    # run's page, whatever the id holds.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(MARK_AT)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "weird/run", (ARM_A,), status="finished")
        store.supersede("weird/run", reason=WHY)

    page = site.get("/eval/").text

    assert '<a href="/eval/run/weird%2Frun">weird/run</a>' in page


def test_the_runs_list_says_a_mark_without_a_replacement(site: Site, tmp_path: Path) -> None:
    _supersede(tmp_path, DAY)

    page = site.get("/eval/").text

    assert SAID_NONE in page


def test_the_run_page_says_it_first(site: Site, tmp_path: Path) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    page = site.get(f"/eval/run/{DAY}").text

    head = f"<h1>Run {DAY}</h1>\n"
    assert head in page
    after = page[page.index(head) + len(head) :]
    assert after.startswith(f'<p class="warning">{SAID}</p>\n'), after[:200]


def test_the_picker_offers_no_superseded_arm_until_the_query_asks(
    site: Site, tmp_path: Path
) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    default = _options(site.get("/eval/compare").text)
    asked = _options(site.get("/eval/compare?superseded=1").text)

    assert f"{DAY}:{ARM_A}" not in default
    assert f"{DAY}:{ARM_A}" in asked


def test_a_superseded_arm_chosen_without_the_query_is_refused_naming_the_replacement(
    site: Site,
    tmp_path: Path,
) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    reply = site.get(f"/eval/compare?arm={DAY}%3A{ARM_A}&arm={RUN}%3A{ARM_A}")

    assert reply.status == 404
    assert shown(f"superseded by run '{RUN}'") in reply.text


def test_the_compare_page_compares_a_superseded_arm_when_the_query_asks(
    site: Site,
    tmp_path: Path,
) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    page = site.get(f"/eval/compare?arm={DAY}%3A{ARM_A}&arm={RUN}%3A{ARM_A}&superseded=1")

    assert page.status == 200
    assert "verdict" in page.text


def test_the_timeline_leaves_a_superseded_run_out_until_the_query_asks(
    site: Site,
    tmp_path: Path,
) -> None:
    _supersede(tmp_path, DAY, by=RUN)
    cohort = f"{HASH}:{HASH}"

    default = site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    asked = site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake&superseded=1").text

    assert f"{DAY}: {ARM_A}" not in default
    assert f"{DAY}: {ARM_A}" in asked
    # The note says what is left out, and the way to ask for it.
    assert "1 superseded run of this cohort is left out" in default
    assert "superseded=1" in default
    assert "superseded run of this cohort is left out" not in asked


def test_a_superseded_run_makes_no_point_of_its_own_in_the_table(
    site: Site, tmp_path: Path
) -> None:
    _supersede(tmp_path, DAY)
    cohort = f"{HASH}:{HASH}"

    default = site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text

    assert f"{DAY}: {ARM_A}" not in default
    assert "1 superseded run of this cohort is left out" in default


def test_a_run_marked_after_the_fact_keeps_its_page_and_its_report(
    site: Site, tmp_path: Path
) -> None:
    _supersede(tmp_path, DAY, by=RUN)

    page = site.get(f"/eval/run/{DAY}").text

    # The page is the run's page as it was, with the mark said first — nothing else moved.
    assert "<dt>Status</dt><dd>finished</dd>" in page
    assert SAID in page


def test_two_superseded_runs_of_one_cohort_are_said_in_the_plural_and_the_link(
    site: Site, tmp_path: Path
) -> None:
    _supersede(tmp_path, DAY, by=RUN)
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(MARK_AT)) as catalog:
        store = EvalStore(catalog)
        store.create_run(
            run_id="other-2026-12-13",
            config_hash="sha256:" + "a" * 64,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(
            EvalArm("other-2026-12-13", "arm-a", "h", "fake", "1.0", None, None, "m1", "{}")
        )
        (trial,) = store.plan_trials("other-2026-12-13", [("arm-a", TASK_ID, 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("other-2026-12-13", "finished")
        store.supersede("other-2026-12-13", reason=WHY, at=MARK_AT)
        _ = config

    page = site.get(f"/eval/trends?cohort={HASH}:{HASH}&facet=model&fixed=fake").text

    assert "2 superseded runs of this cohort are left out of the timeline." in page
    assert "Draw superseded runs" in page
    assert "superseded=1" in page
    assert "facet=model" in page and "fixed=fake" in page
    cohort = quote_plus(f"{HASH}:{HASH}")
    assert (
        f'href="/eval/trends?cohort={cohort}&amp;facet=model&amp;fixed=fake'
        '&amp;superseded=1">Draw superseded runs</a>'
    ) in page


def _old_plural(site: Site, tmp_path: Path) -> None:
    _supersede(tmp_path, DAY, by=RUN)
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(MARK_AT)) as catalog:
        store = EvalStore(catalog)
        store.create_run(
            run_id="other-2026-12-13",
            config_hash="sha256:" + "a" * 64,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash="sha256:" + "e" * 64,
            prompt_hash="sha256:" + "e" * 64,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(
            EvalArm("other-2026-12-13", "arm-a", "h", "fake", "1.0", None, None, "m1", "{}")
        )
        store.set_run_status("other-2026-12-13", "finished")
        store.supersede("other-2026-12-13", reason=WHY, at=MARK_AT)
        cohort_runs = [run.run_id for run in store.list_runs()]

    page = site.get(f"/eval/trends?cohort={HASH}:{HASH}&facet=model&fixed=fake").text

    assert "2 superseded runs of this cohort are left out" in page or (
        # the second run is of another cohort; its leave-out is said in its own cohort view
        "1 superseded run of this cohort is left out" in page and "other-2026-12-13" in cohort_runs
    )
    assert "cohort=" in page
    _ = config


def _flattened(page: str) -> str:
    """The page as a browser reads the attribute values: the escaped characters unescaped."""
    import html

    return html.unescape(page)
