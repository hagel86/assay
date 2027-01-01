"""What the eval pages say of a human baseline: the badge in the list of runs, the
scorecard on the run's page with its `Human` column, the picker that offers the newest
matching baseline's arm, the trends that leave the baselines out and say so, and the
baseline's own page."""

from __future__ import annotations

import http.client
import json
import re
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site, served
from test_web_eval_compare_page import (
    UNPLOTTED,
    arm_head,
    arm_rows,
    caption_of,
    chart_labels,
    summary_of,
    with_pair,
)
from test_web_eval_pages import _after, _compare_path, _terms

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.baseline import Entry, record_baseline
from assay.eval.config import load_eval_config
from assay.eval.store import EvalArm, EvalRun, EvalStore
from assay.eval.tasks import Selection
from assay.types import Outcome

CATALOG = "catalog"
HASH = "sha256:" + "a" * 64


def _hash(text: str) -> str:
    """A content hash the record validator accepts."""
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


AGENT = "agent-2026-12-19"
LABEL = "a person, under_15_min"
BY = "hana"
BADGE = '<span class="badge badge-human-baseline">human baseline</span>'
TASK_SET = "sha256:" + "c" * 64


def _write_eval_config(root: Path, catalog: Path) -> Path:
    document: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{catalog}",
        "workdir": str(root / "work"),
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [
            {"id": "arm-a", "harness": "fake", "model": "m1"},
            {"id": "arm-b", "harness": "fake", "model": "m2"},
        ],
    }
    path = root / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _seed_task(catalog: FileCatalog, task_id: str, bucket: str) -> None:
    now = NOW
    ref = catalog.put_blob(b"payload")
    catalog.upsert_unique_record(
        TaskRecord(
            task_id=task_id,
            content_hash=_hash(task_id),
            source=SourceInfo(
                source_id="src1",
                provider="github",
                host="github.com",
                owner="acme",
                repo="payments-core",
                pull_id=1,
                base_commit="1" * 40,
                merge_commit="2" * 40,
                created_at=now,
                merged_at=now,
                first_commit_at=now,
            ),
            tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
            environment=EnvironmentRef("e1", HASH, None, ("pytest",), "pytest_json"),
            problem_statement_ref=ref,
            hints_ref=None,
            test_patch_ref=ref,
            gold_patch_ref=ref,
            fail_to_pass=("tests/test_a.py::test_one",),
            pass_to_pass=("tests/test_a.py::test_two",),
            difficulty=Difficulty("s", bucket, 15, "estimated"),
            gates=GateResults(True, True, 3, "not_run", (), 0),
            admission_status=AdmissionStatus.ADMITTED,
            rejection_code=None,
            tenant="default",
            visibility="public",
            source_status="active",
            collector_version="0.1.0",
            config_hash=HASH,
            canary_id=catalog.canary_id,
            watermark=Watermark(now, 1),
            flake_runs=3,
            collected_at=now,
            updated_at=now,
        )
    )


def _selection(config_path: Path) -> Selection:
    from assay.eval.tasks import select_tasks

    with FileCatalog(config_path.parent / CATALOG) as catalog:
        return select_tasks(catalog, load_eval_config(config_path))


@pytest.fixture
def baseline_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Site]:
    """The app over a catalog holding one admitted task, an agent run of one arm over it,
    and a baseline of the same task recorded from the config."""
    config_path = _write_eval_config(tmp_path, tmp_path / CATALOG)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        _seed_task(catalog, TASK_ID, "under_15_min")
        config = load_eval_config(config_path)
        store = EvalStore(catalog)
        from assay.eval.tasks import task_set_hash
        from assay.eval.types import prompt_hash

        store.create_run(
            run_id=AGENT,
            config_hash=HASH,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=task_set_hash(_selection(config_path).tasks),
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm(AGENT, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials(AGENT, [("arm-a", TASK_ID, 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED, agent_wall_seconds=30.0)
        store.set_run_status(AGENT, "finished")
        record_baseline(
            store,
            catalog,
            config,
            _selection(config_path),
            (Entry(task_id=TASK_ID, passed=True, active_seconds=60.0),),
            label=LABEL,
            by=BY,
        )
    from test_web_eval_pages import review_app

    with served(review_app(tmp_path, load_eval_config(config_path))) as running:
        yield running


def _baseline_id(tmp_path: Path) -> str:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        (run,) = [one for one in EvalStore(catalog).list_runs() if one.baseline_json]
        return run.run_id


def _read_results(entries: list[dict[str, object]]) -> tuple[Entry, ...]:
    from assay.eval.baseline import read_results

    with tempfile.TemporaryDirectory() as held:
        path = Path(held) / "results.json"
        path.write_text(json.dumps({"results": entries}), encoding="utf-8")
        return read_results(path)


def _serve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    record: bool = True,
    by: str | None = BY,
    tasks: int = 1,
    measured: bool = False,
    setup_hash: str | None = None,
    prompt_edited: bool = False,
    attempted: int | None = None,
) -> Generator[Site]:
    """An app over a catalog that holds the admitted tasks, an agent run over them, and,
    where ``record`` asks, a baseline of the same tasks. ``measured`` finishes the agent's
    first trial with tokens, an agent log that reports a cost, and a transcript that holds
    three calls of a tool. ``setup_hash`` is what the agent run recorded of the setup command
    its trials ran; where ``prompt_edited`` asks, the config's prompt template is edited
    after the run, so the baseline is recorded under another prompt hash; ``attempted`` is
    how many of the tasks the person attempted, all of them where it is None."""
    from assay.eval.tasks import task_set_hash
    from assay.eval.types import prompt_hash

    config_path = _write_eval_config(tmp_path, tmp_path / CATALOG)
    buckets = ("under_15_min", "15_min_1_h", "1_h_4_h")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        for number in range(tasks):
            _seed_task(catalog, f"github:acme/payments-core:{number + 1}", buckets[number])
        config = load_eval_config(config_path)
        store = EvalStore(catalog)
        selection = _selection(config_path)
        store.create_run(
            run_id=AGENT,
            config_hash=HASH,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=task_set_hash(selection.tasks),
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            setup_hash=setup_hash,
        )
        store.add_arm(EvalArm(AGENT, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            AGENT,
            [("arm-a", f"github:acme/payments-core:{number + 1}", 0) for number in range(tasks)],
        )
        measured_first: dict[str, object] = (
            {
                "input_tokens": 1200,
                "output_tokens": 900,
                "agent_log_ref": catalog.put_blob(
                    b'{"total_cost_usd": 0.5}\n{"total_cost_usd": 0.5}'
                ),
            }
            if measured
            else {}
        )
        store.finish_trial(
            planned[0].trial_id,
            Outcome.PASSED,
            agent_wall_seconds=30.0,
            **measured_first,  # type: ignore[arg-type]
        )
        if tasks > 1:
            measured_second: dict[str, object] = (
                {
                    "input_tokens": 800,
                    "output_tokens": 600,
                    "agent_log_ref": catalog.put_blob(b'{"total_cost_usd": 0.25}'),
                }
                if measured
                else {}
            )
            store.finish_trial(
                planned[1].trial_id,
                Outcome.FAILED_TESTS,
                agent_wall_seconds=45.0,
                **measured_second,  # type: ignore[arg-type]
            )
        if measured:
            events = "\n".join(
                json.dumps({"seq": seq, "kind": kind, "text": f"step {seq}"})
                for seq, kind in enumerate(
                    ("tool_call", "tool_call", "tool_call", "stdout"), start=1
                )
            )
            store.put_artifact(planned[0].trial_id, "transcript", events.encode("utf-8"))
        store.set_run_status(AGENT, "finished")
        if prompt_edited:
            document: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            document["prompt"] = {"template": EDITED_PROMPT}
            config_path.write_text(yaml.safe_dump(document), encoding="utf-8")
            config = load_eval_config(config_path)
        if record:
            record_baseline(
                store,
                catalog,
                config,
                selection,
                tuple(
                    Entry(
                        task_id=f"github:acme/payments-core:{number + 1}",
                        passed=True,
                        active_seconds=60.0 + 15.0 * number,
                    )
                    for number in range(tasks if attempted is None else attempted)
                ),
                label=LABEL,
                by=by,
            )
    from test_web_eval_pages import review_app

    with served(review_app(tmp_path, load_eval_config(config_path))) as running:
        yield running


@pytest.fixture
def rich_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Site]:
    """The app over three tasks of three tiers: the agent passed the first (its tokens, its
    cost and its tool calls measured), failed the second, and never finished the third; the
    person passed all three."""
    yield from _serve(tmp_path, monkeypatch, tasks=3, measured=True)


def test_the_runs_list_gives_a_baseline_its_badge(baseline_site: Site, tmp_path: Path) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get("/eval/").text

    at = page.index(f'<a href="/eval/run/{baseline}')
    row = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert BADGE in row
    at = page.index(f'<a href="/eval/run/{AGENT}')
    other = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert BADGE not in other


def test_the_run_page_shows_the_scorecard_with_the_human_column(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{AGENT}").text

    assert "Scorecard" in page
    assert ">human<" in page
    page = baseline_site.get(f"/eval/run/{baseline}").text
    assert LABEL in page and BY in page
    assert "under_15_min" in page


def test_the_picker_offers_the_newest_matching_baseline(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    options = baseline_site.get("/eval/compare").text

    assert f"{baseline}:human" in options


def test_a_baseline_of_another_setup_is_offered_as_the_law_pairs_it(
    baseline_site: Site, tmp_path: Path
) -> None:
    from test_web_eval_pages import _compare_path

    baseline = _baseline_id(tmp_path)
    with FileCatalog(tmp_path / CATALOG) as catalog:
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET setup_hash = ? WHERE run_id = ?",
                ("sha256:" + "e" * 64, baseline),
            )

    page = baseline_site.get(_compare_path(f"{AGENT}:arm-a")).text

    # The human is matched on the task set alone, so another setup holds it not.
    found = re.search(rf'<option value="{baseline}:human"([^>]*)>', page)
    assert found is not None, page
    assert "disabled" not in found[1]


def test_the_trends_leave_baselines_out_and_say_so(baseline_site: Site, tmp_path: Path) -> None:
    from assay.eval.tasks import task_set_hash
    from assay.eval.types import prompt_hash

    baseline = _baseline_id(tmp_path)
    cohort = (
        f"{task_set_hash(_selection(tmp_path / 'assay-eval.yaml').tasks)}:"
        f"{prompt_hash(load_eval_config(tmp_path / 'assay-eval.yaml').prompt)}"
    )

    default = baseline_site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    asked = baseline_site.get(
        f"/eval/trends?cohort={cohort}&facet=model&fixed=fake&baselines=1"
    ).text

    assert f"{baseline}: human" not in default
    assert f"{baseline}: human" in asked
    assert "1 baseline of this cohort is left out" in default


def test_the_baseline_page_says_who_recorded_it_and_what_it_holds(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{baseline}").text
    # The note is part of the head, not the whole of it: the page still says where the
    # arms are compared.
    assert 'href="/eval/compare"' in page
    assert LABEL in page
    assert BY in page
    assert "under_15_min" in page


# The agent run's page, line by line, over the fixture's one task passed by both sides: the
# arm worked 30.0s and the person 60.0s, so each cell is a hand-checked value — one of one,
# the bootstrap's degenerate interval, the ratio 30/60 — and every word of the table stands
# where it stands.
_SCORECARD_LINES = (
    '<h2 id="scorecard">Scorecard</h2>',
    '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="scorecard-caption">',
    '<table class="scorecard">',
    '<caption id="scorecard-caption">Scorecard</caption>',
    '<thead><tr><th scope="col">Suite</th><th scope="col">Arm</th><th scope="col">Pass</th>',
    '<th scope="col">CI</th><th scope="col">Crash-adjusted</th><th scope="col">Regressions</th>',
    '<th scope="col">Working</th><th scope="col">Tokens</th><th scope="col">Cost</th>',
    '<th scope="col">Tool calls</th></tr></thead>',
    "<tbody>",
    '<tr><th scope="row">all</th><td>arm-a</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">30.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">all</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">60.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>arm-a</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">30.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">60.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    "</tbody>",
    "</table>",
    "</div>",
    '<div class="table-wrap" tabindex="0" role="region"'
    ' aria-labelledby="scorecard-paired-caption">',
    '<table class="scorecard-paired">',
    '<caption id="scorecard-paired-caption">Paired differences against the human</caption>',
    '<thead><tr><th scope="col">Suite</th><th scope="col">Pair</th><th scope="col">Delta</th>',
    '<th scope="col">CI</th><th scope="col">Call</th><th scope="col">Time ratio</th></tr></thead>',
    "<tbody>",
    '<tr><th scope="row">all</th><td>arm-a vs human</td><td class="num">+0.0 points</td>'
    '<td class="num">[0.0%, 0.0%]</td><td class="num">tie</td>'
    '<td class="num">time ratio 0.5000</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>arm-a vs human</td>'
    '<td class="num">+0.0 points</td><td class="num">[0.0%, 0.0%]</td><td class="num">tie</td>'
    '<td class="num">time ratio 0.5000</td></tr>',
    "</tbody>",
    "</table>",
    "</div>",
    "",
)

# The baseline's own page: the line that says it is one, the facts of the record, and the
# per-tier rate — the same words the piece spells.
_BASELINE_BLOCK = (
    '<p class="warning">This run is a human baseline.</p>',
    "<dl>",
    "<dt>Label</dt><dd>a person, under_15_min</dd>",
    "<dt>Recorded by</dt><dd>hana</dd>",
    "<dt>Recorded at</dt><dd>2026-12-10T09:00:00+00:00</dd>",
    "<dt>Tasks</dt><dd>1</dd>",
    "<dt>Passed</dt><dd>1</dd>",
    "</dl>",
    '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="tiers-caption">',
    '<table class="tiers">',
    '<caption id="tiers-caption">Per-tier pass rates</caption>',
    '<thead><tr><th scope="col">Tier</th><th scope="col">Pass@1</th></tr></thead>',
    '<tr><th scope="row">under_15_min</th><td class="num">100.0%</td></tr>',
    "</table>",
    "</div>",
)


def test_the_run_page_holds_the_scorecard_line_by_line(baseline_site: Site) -> None:
    page = baseline_site.get("/eval/run/" + AGENT).text
    at = page.index('<h2 id="scorecard">')
    said = page[at : page.index("</main>", at)]
    assert said.splitlines() == list(_SCORECARD_LINES), said


def test_the_baseline_page_refuses_a_blob_it_cannot_read(
    baseline_site: Site, tmp_path: Path
) -> None:
    from assay.catalog.store import FileCatalog

    baseline = _baseline_id(tmp_path)
    with FileCatalog(tmp_path / CATALOG) as catalog:
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET baseline_json = 'not json' WHERE run_id = ?", (baseline,)
            )
    page = baseline_site.get(f"/eval/run/{baseline}").text
    assert "cannot be read" in page or "no baseline record" in page


def test_the_baseline_page_holds_the_record_line_by_line(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{baseline}").text

    at = page.index('<p class="warning">This run is a human baseline.</p>')
    said = page[at : page.index("</div>", page.index("</table>", at)) + len("</div>")]
    assert said.splitlines() == list(_BASELINE_BLOCK), said


def test_the_scorecard_reads_measured_cells_and_the_unmatched_suite(
    rich_site: Site, tmp_path: Path
) -> None:
    """The arm's row carries what its trials measured — tokens counted, a cost the harness
    reported, tool calls of its transcript — and the suite it never finished says NA and is
    unmatched against the human, for neither side holds a done task there in common. The
    person passed every task, the agent half of the two it finished: 3500 tokens, a cost of
    0.75, three calls of a tool, 30 and 45 seconds of work, the person's 60, 75 and 90, so
    the difference is +50.0 points on all and the ratio 75/135."""
    page = rich_site.get(f"/eval/run/{AGENT}").text
    at = page.index('<h2 id="scorecard">')
    said = page[at : page.index("</main>", at)]
    assert said.splitlines() == [
        '<h2 id="scorecard">Scorecard</h2>',
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="scorecard-caption">',
        '<table class="scorecard">',
        '<caption id="scorecard-caption">Scorecard</caption>',
        '<thead><tr><th scope="col">Suite</th><th scope="col">Arm</th><th scope="col">Pass</th>',
        '<th scope="col">CI</th><th scope="col">Crash-adjusted</th>'
        '<th scope="col">Regressions</th>',
        '<th scope="col">Working</th><th scope="col">Tokens</th><th scope="col">Cost</th>',
        '<th scope="col">Tool calls</th></tr></thead>',
        "<tbody>",
        '<tr><th scope="row">all</th><td>arm-a</td><td class="num">1 of 2 = 50.0%</td>'
        '<td class="num">[0.0%, 100.0%]</td><td class="num">50.0%</td><td class="num">0</td>'
        '<td class="num">37.50s</td><td class="num">3500</td><td class="num">0.7500</td>'
        '<td class="num">3</td></tr>',
        '<tr><th scope="row">all</th><td>human</td><td class="num">3 of 3 = 100.0%</td>'
        '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
        '<td class="num">75.00s</td><td class="num">NA</td><td class="num">NA</td>'
        '<td class="num">NA</td></tr>',
        '<tr><th scope="row">15_min_1_h</th><td>arm-a</td><td class="num">0 of 1 = 0.0%</td>'
        '<td class="num">[0.0%, 0.0%]</td><td class="num">0.0%</td><td class="num">0</td>'
        '<td class="num">45.00s</td><td class="num">1400</td><td class="num">0.2500</td>'
        '<td class="num">NA</td></tr>',
        '<tr><th scope="row">15_min_1_h</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
        '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
        '<td class="num">75.00s</td><td class="num">NA</td><td class="num">NA</td>'
        '<td class="num">NA</td></tr>',
        '<tr><th scope="row">1_h_4_h</th><td>arm-a</td><td class="num">0 of 0 = NA</td>'
        '<td class="num">NA</td><td class="num">NA</td><td class="num">0</td>'
        '<td class="num">NA</td><td class="num">NA</td><td class="num">NA</td>'
        '<td class="num">NA</td></tr>',
        '<tr><th scope="row">1_h_4_h</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
        '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
        '<td class="num">90.00s</td><td class="num">NA</td><td class="num">NA</td>'
        '<td class="num">NA</td></tr>',
        '<tr><th scope="row">under_15_min</th><td>arm-a</td><td class="num">1 of 1 = 100.0%</td>'
        '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
        '<td class="num">30.00s</td><td class="num">2100</td><td class="num">0.5000</td>'
        '<td class="num">3</td></tr>',
        '<tr><th scope="row">under_15_min</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
        '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
        '<td class="num">60.00s</td><td class="num">NA</td><td class="num">NA</td>'
        '<td class="num">NA</td></tr>',
        "</tbody>",
        "</table>",
        "</div>",
        '<div class="table-wrap" tabindex="0" role="region"'
        ' aria-labelledby="scorecard-paired-caption">',
        '<table class="scorecard-paired">',
        '<caption id="scorecard-paired-caption">Paired differences against the human</caption>',
        '<thead><tr><th scope="col">Suite</th><th scope="col">Pair</th><th scope="col">Delta</th>',
        '<th scope="col">CI</th><th scope="col">Call</th>'
        '<th scope="col">Time ratio</th></tr></thead>',
        "<tbody>",
        '<tr><th scope="row">all</th><td>arm-a vs human</td><td class="num">+50.0 points</td>'
        '<td class="num">[0.0%, 100.0%]</td><td class="num">tie</td>'
        '<td class="num">time ratio 0.5556</td></tr>',
        '<tr><th scope="row">15_min_1_h</th><td>arm-a vs human</td>'
        '<td class="num">+100.0 points</td><td class="num">[100.0%, 100.0%]</td>'
        '<td class="num">tie</td><td class="num">time ratio 0.6000</td></tr>',
        '<tr><th scope="row">1_h_4_h</th><td>arm-a vs human</td><td class="num">NA</td>'
        '<td class="num">NA</td><td class="num">unmatched</td>'
        '<td class="num">time ratio NA</td></tr>',
        '<tr><th scope="row">under_15_min</th><td>arm-a vs human</td>'
        '<td class="num">+0.0 points</td><td class="num">[0.0%, 0.0%]</td>'
        '<td class="num">tie</td><td class="num">time ratio 0.5000</td></tr>',
        "</tbody>",
        "</table>",
        "</div>",
        "",
    ]
    baseline = _baseline_id(tmp_path)
    theirs = rich_site.get(f"/eval/run/{baseline}").text
    at = theirs.index('<div class="table-wrap" tabindex="0" role="region"')
    said = theirs[at : theirs.index("</div>", at) + len("</div>")]
    assert said == (
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="tiers-caption">\n'
        '<table class="tiers">\n'
        '<caption id="tiers-caption">Per-tier pass rates</caption>\n'
        '<thead><tr><th scope="col">Tier</th><th scope="col">Pass@1</th></tr></thead>\n'
        '<tr><th scope="row">15_min_1_h</th><td class="num">100.0%</td></tr>\n'
        '<tr><th scope="row">1_h_4_h</th><td class="num">100.0%</td></tr>\n'
        '<tr><th scope="row">under_15_min</th><td class="num">100.0%</td></tr>\n'
        "</table>\n"
        "</div>"
    )


def test_a_run_without_a_baseline_names_no_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where no baseline matches, the scorecard holds the arm's own cells and no Human
    column and nothing paired against the human."""
    for site_result in _serve(tmp_path, monkeypatch, record=False):
        page = site_result.get(f"/eval/run/{AGENT}").text
        at = page.index('<h2 id="scorecard">')
        said = page[at : page.index("</main>", at)]
        assert ">human<" not in said
        assert "vs human" not in said
        assert "unmatched" not in said


def test_a_baseline_recorded_by_nobody_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A baseline whose recorder is not named says so on its own page."""
    for site_result in _serve(tmp_path, monkeypatch, by=None):
        baseline = _baseline_id(tmp_path)
        page = site_result.get(f"/eval/run/{baseline}").text
        assert "<dt>Recorded by</dt><dd>nobody recorded</dd>" in page


def test_a_baseline_run_the_store_hold_no_arm_of_is_said_not_a_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that carries a baseline record and a done trial but no arm row is said by
    its page at 200: the note's per-tier rates are the arm's, and a run of no arm has
    none. A host can write such a row by hand — the store writes the arm before the
    first trial is planned."""
    config_path = _write_eval_config(tmp_path, tmp_path / CATALOG)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        _seed_task(catalog, TASK_ID, "under_15_min")
        config = load_eval_config(config_path)
        store = EvalStore(catalog)
        from assay.eval.tasks import task_set_hash
        from assay.eval.types import prompt_hash

        store.create_run(
            run_id="armless",
            config_hash=HASH,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=task_set_hash(_selection(config_path).tasks),
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json.dumps(
                {"label": LABEL, "by": None, "at": NOW.isoformat(), "tasks": 1, "passed": 1}
            ),
        )
        with catalog.transaction() as conn:
            conn.execute(
                "INSERT INTO eval_trials (trial_id, run_id, arm_id, task_id, epoch, status, "
                "outcome) VALUES ('t1', 'armless', 'human', ?, 0, 'done', 'passed')",
                (TASK_ID,),
            )
    from test_web_eval_pages import review_app

    with served(review_app(tmp_path, load_eval_config(config_path))) as running:
        said = running.get("/eval/run/armless")
        assert said.status == 200, said.text
        assert "This run is a human baseline." in said.text


# --- the compare page of an arm against the human -----------------------------------------------

SETUP = "sha256:" + "e" * 64  # what a run records whose trials ran one setup command
# the config's prompt template after it was edited: the baseline is recorded under it
EDITED_PROMPT = "Solve the task in {workdir} using {problem_statement}, then stop."
# the agent's run made again: the same tasks, prompt and outcomes, under a setup command
TWIN = "twin-2026-12-20"


def _apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apart: str) -> Generator[Site]:
    """The app over three tasks — the agent passed the first, failed the second and never
    finished the third — and a baseline of the first alone, its run of another cohort than
    the agent's: for ``setup`` the agent run recorded ``SETUP``; for ``prompt`` the config's
    template was edited after the run, and the baseline is recorded under the edited one."""
    if apart == "setup":
        yield from _serve(tmp_path, monkeypatch, tasks=3, attempted=1, setup_hash=SETUP)
    else:
        yield from _serve(tmp_path, monkeypatch, tasks=3, attempted=1, prompt_edited=True)


def _runs(tmp_path: Path) -> dict[str, EvalRun]:
    """The store's runs by id."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        return {one.run_id: one for one in EvalStore(catalog).list_runs()}


def _twin_of_the_agent(tmp_path: Path) -> None:
    """One more finished run of one arm over the agent's tasks, under the agent run's own
    task-set and prompt hashes and with the outcomes of its first two trials, recording
    ``SETUP`` as its setup: of another cohort than the agent's."""
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        agent = store.get_run(AGENT)
        assert agent is not None
        store.create_run(
            run_id=TWIN,
            config_hash=HASH,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=agent.task_set_hash,
            prompt_hash=agent.prompt_hash,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            setup_hash=SETUP,
        )
        store.add_arm(EvalArm(TWIN, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            TWIN, [("arm-a", f"github:acme/payments-core:{number}", 0) for number in (1, 2, 3)]
        )
        store.finish_trial(planned[0].trial_id, Outcome.PASSED, agent_wall_seconds=30.0)
        store.finish_trial(planned[1].trial_id, Outcome.FAILED_TESTS, agent_wall_seconds=45.0)
        store.set_run_status(TWIN, "finished")


def _the_page(site: Site, path: str) -> tuple[int | None, str]:
    """What the page at ``path`` answered: its status — None where the handler raised and the
    connection closed with no response — and its text, nothing for no response."""
    try:
        reply = site.get(path)
    except http.client.RemoteDisconnected:
        return None, ""
    return reply.status, reply.text


# What the compare page says of the ``pair`` as the query orders it, an agent's arm and the
# human's over one task set, where the two are charted together.
def _said_of_the_pair(page: str, pair: tuple[str, str]) -> None:
    human_first = pair[0].endswith(":human")
    assert chart_labels(page) == (["human", "arm-a"] if human_first else ["arm-a", "human"])
    # The agent's dots are over its two valid tasks and the human's over the one task the
    # person attempted; the delta between them is over the one task valid in both.
    own, theirs = (1, 2) if human_first else (2, 1)
    assert summary_of(page).endswith(
        f"dots are pass@1 on each arm's own valid tasks (a: {own}, b: {theirs}); "
        "the pairwise delta is on the 1 tasks valid in both"
    ), summary_of(page)
    assert arm_head(page)[8] == f"Pass@1 on the 1 tasks valid in both {pair[0]} and {pair[1]}"
    assert caption_of(page) == f"Task diff: {pair[0]} against {pair[1]}"


# An arm's row in the table of arms: its own pass@1, then its pass@1 over the tasks valid in
# both. The agent passed the one task both made valid and failed the other of its two; the
# person passed the one task attempted.
_RATES = {"arm-a": ("50.0%", "100.0%"), "human": ("100.0%", "100.0%")}


@pytest.mark.parametrize("apart", ["setup", "prompt"])
@pytest.mark.parametrize("human_first", [False, True], ids=["arm first", "human first"])
def test_the_compare_page_charts_an_arm_with_the_human_of_another_cohort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apart: str, human_first: bool
) -> None:
    """The human pairs with an arm on the task set alone, so a baseline stands with an arm
    whose run is of another cohort — as it is wherever the config names a setup command, or
    the prompt template was edited after the run. The person attempted one of the agent's
    three tasks, so the pair dropped a task: the compare page of the two answers 200 in
    either order and charts them together, the human's row laid out like the arm's and not
    said to be of another cohort. The cohort charted is the agent's: its header names the
    agent run's prompt template and setup, and not the baseline's prompt where the two
    differ."""
    for site in _apart(tmp_path, monkeypatch, apart):
        runs = _runs(tmp_path)
        baseline = _baseline_id(tmp_path)
        human, arm = f"{baseline}:human", f"{AGENT}:arm-a"
        chosen = (human, arm) if human_first else (arm, human)
        agent, person = runs[AGENT], runs[baseline]
        # the premise: two runs of two cohorts over the one task set
        assert agent.task_set_hash == person.task_set_hash
        assert (agent.prompt_hash != person.prompt_hash) is (apart == "prompt")
        assert agent.setup_hash == (SETUP if apart == "setup" else None)
        assert person.setup_hash is None

        status, page = _the_page(site, _compare_path(*chosen))

        assert status == 200, "the page of the pair answered no 200"
        _said_of_the_pair(page, chosen)
        rows = arm_rows(page)
        assert [one[0] for one in rows] == list(chosen), rows
        assert not any(UNPLOTTED in one for one in rows), rows
        assert [(one[3], one[8]) for one in rows] == [
            _RATES[one.rpartition(":")[2]] for one in chosen
        ]
        # The cohort charted is the agent's: its header names the agent run's prompt template,
        # and its setup where it recorded one.
        terms = _terms(_after(page, "<h2>Cohort</h2>"))
        assert [said for term, said in terms if term == "Prompt"] == [agent.prompt_hash[7:15]]
        assert (["Setup", SETUP[7:15]] in terms) is (apart == "setup")


@pytest.mark.parametrize("second", [AGENT, TWIN], ids=["the plain arm", "the arm under a setup"])
def test_of_a_human_of_two_cohorts_the_pair_names_the_one_charted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """The human chosen with arms of two cohorts — two agent runs over the same tasks and
    prompt, one that recorded a setup command and one that did not — is of neither by its
    own hashes, and pairs with each on the task set alone. The cohort charted is the pair's:
    the query names the human and one agent arm, and that arm's cohort is charted with the
    human, the human chosen first though it is; the other agent arm is said not charted, and
    the header names the setup of the arm of the pair alone."""
    for site in _apart(tmp_path, monkeypatch, "prompt"):
        _twin_of_the_agent(tmp_path)
        runs = _runs(tmp_path)
        human = f"{_baseline_id(tmp_path)}:human"
        chosen = (human, f"{AGENT}:arm-a", f"{TWIN}:arm-a")
        pair = (human, f"{second}:arm-a")
        (other,) = [one for one in (AGENT, TWIN) if one != second]
        # the premise: two agent runs of two cohorts, and a baseline of neither's
        assert (runs[AGENT].setup_hash, runs[TWIN].setup_hash) == (None, SETUP)
        assert (
            runs[AGENT].prompt_hash
            == runs[TWIN].prompt_hash
            != runs[human.partition(":")[0]].prompt_hash
        )

        status, page = _the_page(site, with_pair(*chosen, a=pair[0], b=pair[1]))

        assert status == 200, "the page of the three arms answered no 200"
        _said_of_the_pair(page, pair)
        rows = arm_rows(page)
        assert [one[0] for one in rows] == list(chosen), rows
        assert [UNPLOTTED in one for one in rows] == [False, AGENT == other, TWIN == other]
        terms = _terms(_after(page, "<h2>Cohort</h2>"))
        assert (["Setup", SETUP[7:15]] in terms) is (runs[second].setup_hash is not None)


def _record_cut_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, before: int) -> str:
    """Record a baseline of the agent's three tasks with the process dying before its
    ``before``-th trial is written; the id of the run it leaves, still going."""
    config_path = tmp_path / "assay-eval.yaml"
    config = load_eval_config(config_path)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        finish = store.finish_trial
        written: list[str] = []

        def dying(trial_id: str, *args: Any, **kept: Any) -> Any:
            written.append(trial_id)
            if len(written) == before:
                raise KeyboardInterrupt("the process dies mid-record")
            return finish(trial_id, *args, **kept)

        monkeypatch.setattr(store, "finish_trial", dying)
        with pytest.raises(KeyboardInterrupt):
            record_baseline(
                store,
                catalog,
                config,
                _selection(config_path),
                tuple(
                    Entry(
                        task_id=f"github:acme/payments-core:{number}",
                        passed=True,
                        active_seconds=60.0,
                    )
                    for number in (1, 2, 3)
                ),
                label=LABEL,
                by=BY,
            )
        (left,) = [one for one in store.list_runs() if one.baseline_json is not None]
    assert left.status == "running" and len(written) == before
    return left.run_id


def test_a_baseline_still_recording_stands_in_no_scorecard_on_the_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording the process leaves is a run still going. The pages read it as no
    baseline: the agent run's page prints its scorecard without the human column, as where
    no baseline was recorded, and the baseline's own page and a comparison naming its arm
    are laid out — a read-only page answers no 500 on the run."""
    for site in _serve(tmp_path, monkeypatch, tasks=3, record=False):
        cut = _record_cut_short(tmp_path, monkeypatch, before=2)
        human = f"{cut}:human"

        agent = site.get(f"/eval/run/{AGENT}")
        theirs = site.get(f"/eval/run/{cut}")
        named = _the_page(site, _compare_path(f"{AGENT}:arm-a", human))

        assert agent.status == theirs.status == 200
        at = agent.text.index('<h2 id="scorecard">')
        said = agent.text[at : agent.text.index("</main>", at)]
        assert ">human<" not in said and "vs human" not in said
        assert "This run is a human baseline." in theirs.text and LABEL in theirs.text
        assert named[0] == 200, "the compare page naming the arm answered no 200"
        assert "<td>incomplete</td>" in named[1]
