"""The eval pages of the local review app (`assay web --eval-config FILE`).

The pages are read-only, over the catalog the eval config names, and the real server answers
them as it answers the review pages. The eval runs are built over the review catalog's own
items, so a trial's task is a record whose statement can be edited after the run; no agent
runs, no container starts, and nothing is written by a page.
"""

from __future__ import annotations

import contextlib
import html
import io
import json
import re
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import pytest
import yaml
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from test_catalog_store import FakeClock
from test_collect_cli import source_entry
from test_edit_statement import CLEAN, NOW, TASK_ID
from test_review import write_config
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, flat, item, served, shown

from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.eval.adapters.base import ReplayEvent
from assay.eval.config import load_eval_config
from assay.eval.replay import store_transcript
from assay.eval.run import run_compare, run_replay, run_report
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalTrial
from assay.eval.types import EvalConfig, ReplaySpec, canonical_json
from assay.review import queue
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
from assay.types import Outcome
from assay.web.app import POLICY, WebApp

CATALOG = "catalog"
HASH = "sha256:" + "a" * 64
RUN = "night-2026-12-09"  # two arms and five trials: finished ones of every kind, one pending
DAY = "day-2026-12-08"  # one arm, one passed trial, finished, nothing kept to read again
ARM_A, ARM_B = "arm-a", "arm-b"
NO_RECORD = "github:acme/gone:1"  # a task that is no record in the catalog
SCRIPT = "<script>alert(1)</script>"
PATCH = (
    "diff --git a/src/pay.py b/src/pay.py\n"
    "--- a/src/pay.py\n"
    "+++ b/src/pay.py\n"
    "@@ -1,3 +1,3 @@\n"
    " def retry():\n"
    "-    return 1\n"
    f"+    return 2 {SCRIPT}\n"
)
GRADE_LOG = f"collected 12 items\n10 passed, 2 failed {SCRIPT}\n"
GRADER_ERROR = f"no pytest-json report was found in the log {SCRIPT}\n"
AGENT_ERROR = f"the sandbox could not be started: {SCRIPT}\n"
STDOUT = f"cloned the tree {SCRIPT}\n"
EVAL_TOKEN_ENV = "ASSAY_EVAL_TOKEN_OF_THE_WEB_TEST"  # the eval credential's variable
EVAL_TOKEN = "sk-" + "0123456789abcdef" * 2
EVENTS = (
    ReplayEvent(seq=1, kind="tool", text="cat src/pay.py"),
    ReplayEvent(seq=2, kind="assistant", text=f"The retry needs a cap. {SCRIPT}"),
)


def write_eval_config(root: Path, *, credential: bool = False, catalog: Path | None = None) -> Path:
    """An assay-eval.yaml whose catalog is ``catalog``, the review catalog's by default; with
    ``credential``, one arm behind a credential whose value the environment holds."""
    document: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{catalog or root / CATALOG}",
        "workdir": str(root / "work"),
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [
            {"id": ARM_A, "harness": "fake", "model": "m1"},
            {"id": ARM_B, "harness": "fake", "model": "m2"},
        ],
    }
    if credential:
        # Token caps are mandatory for an arm behind a gateway, and the gateway runs in a
        # container: only the config says in which image.
        document["budget"].update(max_tokens=1_000_000, max_tokens_per_trial=100_000)
        document["credentials"] = {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.example.com"],
                "source_env": EVAL_TOKEN_ENV,
            }
        }
        document["gateway"] = {
            "upstreams": [
                {
                    "credential": "sub",
                    "base_url": "https://api.example.com",
                    "paths": ["/v1/messages"],
                }
            ]
        }
        document["sandbox"] = {"gateway_image": GATEWAY_IMAGE}
        document["arms"][0]["credential"] = "sub"
        document["harnesses"]["fake"]["env"] = {
            "ANTHROPIC_BASE_URL": "{base_url}",
            "CLAUDE_CODE_OAUTH_TOKEN": "{credential}",
        }
    path = root / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def make_run(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    run_id: str,
    arms: tuple[str, ...],
    *,
    status: str = "running",
    task_set: str = HASH,
    prompt: str = HASH,
    budget_json: str = "{}",
    backend: str = "docker",
) -> None:
    """A run with an arm for each of ``arms``, storing ``config`` as a run stores its own,
    over the tasks ``task_set`` hashed, with the prompt template ``prompt`` hashed, the
    budget block ``budget_json`` and on the sandbox backend ``backend``."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(canonical_json(config).encode("utf-8")),
        task_set_hash=task_set,
        prompt_hash=prompt,
        seed=11,
        sandbox_backend=backend,
        budget_json=budget_json,
        assay_version="0.1.0",
    )
    for number, arm_id in enumerate(arms, start=1):
        store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, f"m{number}", "{}"))
    if status != "running":
        store.set_run_status(run_id, status)


def make_trial(
    store: EvalStore,
    run_id: str,
    arm: str,
    task: str,
    outcome: Outcome | None,
    *,
    epoch: int = 0,
    **kept: Any,
) -> EvalTrial:
    """The trial of ``task`` at epoch ``epoch`` on ``arm``, finished as ``outcome`` says."""
    planned = store.plan_trials(run_id, [(arm, task, epoch)])[0]
    if outcome is not None:
        store.finish_trial(planned.trial_id, outcome, **kept)
    return planned


def eval_runs(root: Path, config: EvalConfig) -> None:
    """Two eval runs over the catalog's items, and an edit of TASK_ID's statement after
    both were planned."""
    clock = FakeClock(NOW)
    with FileCatalog(root, clock=clock) as catalog:
        store = EvalStore(catalog)

        def run(run_id: str, arms: tuple[str, ...], **given: Any) -> None:
            make_run(store, catalog, config, run_id, arms, **given)

        def trial(
            run_id: str, arm: str, task: str, outcome: Outcome | None, **kept: Any
        ) -> EvalTrial:
            return make_trial(store, run_id, arm, task, outcome, **kept)

        run(DAY, (ARM_A,), status="finished")
        trial(DAY, ARM_A, TASK_ID, Outcome.PASSED, agent_wall_seconds=3.0)
        clock.advance(timedelta(hours=12))

        run(RUN, (ARM_A, ARM_B))
        passed = trial(
            RUN,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=5.0,
            f2p_passed=2,
            f2p_total=2,
            p2p_passed=7,
            p2p_total=7,
            input_tokens=1200,
            output_tokens=300,
            patch_ref=catalog.put_blob(PATCH.encode("utf-8")),
            grade_log_ref=catalog.put_blob(GRADE_LOG.encode("utf-8")),
        )
        store_transcript(
            store,
            passed.trial_id,
            outcome=Outcome.PASSED,
            stdout=STDOUT,
            stderr="",
            replay=ReplaySpec(),
            events=EVENTS,
        )
        trial(
            RUN,
            ARM_A,
            OTHER,
            Outcome.INFRA_ERROR,
            error_code="sandbox_unavailable",
            agent_log_ref=catalog.put_blob(AGENT_ERROR.encode("utf-8")),
        )
        trial(
            RUN,
            ARM_B,
            TASK_ID,
            Outcome.GRADER_ERROR,
            error_code="no_report",
            grade_log_ref=catalog.put_blob(GRADER_ERROR.encode("utf-8")),
        )
        trial(
            RUN,
            ARM_B,
            OTHER,
            Outcome.FAILED_TESTS,
            agent_wall_seconds=7.0,
            patch_ref=catalog.put_blob(PATCH.encode("utf-8")),
        )
        trial(RUN, ARM_A, NO_RECORD, None)

        queue.edit_statement(
            catalog, TASK_ID, reviewer="hana", reason="it showed the fix", text=CLEAN
        )


HOSTILE = 'x"><script>alert(1)</script>&onload=</title>'  # markup no page may hold as markup
NAMES_OF_HOSTILE_RUN = (
    "run",
    "again",
    "arm",
    "other",
    "task",
    "model",
    "harness",
    "version",
    "ref",
)


def hostile_runs(root: Path, config: EvalConfig) -> dict[str, str]:
    """Two runs in the catalog at ``root`` whose every stored name carries ``HOSTILE``: each
    run's own, its arm's, the arm's model, harness and harness version, a task's, and — on one
    trial of the first, planned against a task that is a record — the ref of the statement it
    was planned against. The first run's arm passed a task and failed another; the second's,
    on another assay version, failed one; each trial holds an agent time and token counts, so
    that a page of theirs draws every chart. The names, by what each is. The sandbox backend is
    not among them: the store takes none but its own two values."""
    names = {one: f"{one}{HOSTILE}" for one in NAMES_OF_HOSTILE_RUN}
    with FileCatalog(root, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        for run_id, arm_id, version in (
            (names["run"], names["arm"], "0.1.0"),
            (names["again"], names["other"], "0.2.0"),
        ):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=catalog.put_blob(canonical_json(config).encode("utf-8")),
                task_set_hash=HASH,
                prompt_hash=HASH,
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version=version,
            )
            store.add_arm(
                EvalArm(
                    run_id,
                    arm_id,
                    HASH,
                    names["harness"],
                    names["version"],
                    None,
                    None,
                    names["model"],
                    "{}",
                )
            )
        measured: dict[str, Any] = {  # a time in seconds, counts in tokens
            "agent_wall_seconds": 1.5,
            "input_tokens": 1000,
            "output_tokens": 100,
        }
        planned = make_trial(store, names["run"], names["arm"], TASK_ID, Outcome.PASSED, **measured)
        make_trial(
            store, names["run"], names["arm"], names["task"], Outcome.FAILED_TESTS, **measured
        )
        make_trial(store, names["again"], names["other"], TASK_ID, Outcome.FAILED_TESTS, **measured)
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_trials SET statement_ref = ? WHERE trial_id = ?",
                (names["ref"], planned.trial_id),
            )
    return names


def review_app(root: Path, eval_config: EvalConfig | None) -> WebApp:
    """The app over the review config of ``test_web_app``, with an eval config or without."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    config = load_config(str(write_config(root, [entry])))
    try:
        return WebApp(config, eval_config=eval_config)
    except TypeError:
        pytest.fail("the app takes no eval config")


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog of ``test_web_app``, serving the eval runs stored in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / CATALOG, eval_config)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def trial_path(run: str = RUN, arm: str = ARM_A, task: str = TASK_ID, epoch: int = 0) -> str:
    """A trial's path: its run, arm and task each one path segment."""
    task_, arm_, run_ = quote(task, safe=""), quote(arm, safe=""), quote(run, safe="")
    return f"/eval/run/{run_}/trial/{arm_}/{task_}/{epoch}"


def reported(config_path: Path, *arguments: str) -> str:
    """What the eval commands print for ``--json``, as the page is to hold it."""
    out = io.StringIO()
    config = load_eval_config(config_path)
    if arguments[0] == "report":
        run_report(config, arguments[1], as_json=True, stream=out)
    else:
        run_compare(config, list(arguments[1:]), as_json=True, stream=out)
    return out.getvalue()


def digest(root: Path) -> bytes:
    return (root / CATALOG / "catalog.sqlite").read_bytes()


# --- what there is, and what is refused ----------------------------------------------------------


def test_without_an_eval_config_there_are_no_eval_pages(tmp_path: Path) -> None:
    with served(review_app(tmp_path, None)) as plain:
        queue_page = plain.get("/")
        reply = plain.get("/eval/")

    assert '<a href="/eval/">' not in queue_page.text
    assert reply.status == 404
    assert "No eval config was given: start the app with --eval-config FILE." in reply.text


def test_the_queue_links_to_the_eval_pages_and_they_list_the_runs(site: Site) -> None:
    assert '<a href="/eval/">Evals</a>' in flat(site.get("/").text)
    page = site.get("/eval/")

    assert page.status == 200
    body = page.text
    assert '<a href="/">Review</a>' in flat(body)
    assert '<a href="/eval/compare">Compare arms</a>' in flat(body)
    table = body[body.index("<tbody>") + len("<tbody>\n") :]
    rows = table[: table.index("</tbody>")].rstrip("\n")
    assert rows == (
        '<tr><td><a href="/eval/run/night-2026-12-09">night-2026-12-09</a></td>'
        "<td>2026-12-10 21:00</td><td>running</td>"
        '<td><a href="/eval/compare?arm=night-2026-12-09%3Aarm-a">arm-a (m1)</a>, '
        '<a href="/eval/compare?arm=night-2026-12-09%3Aarm-b">arm-b (m2)</a></td>'
        '<td class="num">5</td>'
        '<td><label class="progress"><progress value="4" max="5"></progress>'
        "5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; "
        "1 pending</label></td></tr>\n"
        '<tr><td><a href="/eval/run/day-2026-12-08">day-2026-12-08</a></td>'
        "<td>2026-12-10 09:00</td><td>finished</td>"
        '<td><a href="/eval/compare?arm=day-2026-12-08%3Aarm-a">arm-a (m1)</a></td>'
        '<td class="num">1</td>'
        '<td><label class="progress"><progress value="1" max="1"></progress>1 trial: 1 passed'
        "</label></td></tr>"
    )


def test_a_catalog_with_no_run_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build(tmp_path / CATALOG)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with served(review_app(tmp_path, eval_config)) as empty:
        reply = empty.get("/eval/")

    assert reply.status == 200
    assert '<p class="note">No runs yet.</p>' in reply.text


@pytest.mark.parametrize("path", ["/eval/", f"/eval/run/{RUN}", trial_path(), "/eval/compare"])
def test_every_eval_page_refuses_a_post_and_writes_nothing(
    site: Site, tmp_path: Path, path: str
) -> None:
    before = digest(tmp_path)

    for origin in ("same", ""):
        reply = site.post(path, {"reviewer": "hana"}, origin=origin)

        assert reply.status == 405, (path, origin)
        assert reply.headers.get("allow") == "GET"
        assert "These pages are read-only" in reply.text
        assert "night-2026-12-09" not in reply.text
    assert digest(tmp_path) == before


# --- a run ---------------------------------------------------------------------------------------

EDITED = "The task's statement was edited after this trial was planned."
NO_RECORD_YET = "none: the task was no record when the trial was planned"


def _text(markup: str) -> str:
    """What a browser reads in ``markup``: its tags taken off, its entities read."""
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def _after(body: str, mark: str) -> str:
    """``body`` from ``mark`` on; a page that has no ``mark`` fails the test."""
    if mark not in body:
        pytest.fail(f"the page has no {mark}")
    return body[body.index(mark) :]


def _block(body: str, name: str) -> str:
    """The text a page holds in the element of id ``name``, its entities read."""
    rest = _after(body, f'<pre id="{name}"')
    rest = rest[rest.index(">") + 1 :]
    return html.unescape(rest[: rest.index("</pre>")])


def _cells(body: str, after: str) -> list[list[str]]:
    """The rows of the first table after ``after`` in ``body``, each as the text of its cells."""
    table = _after(body, after)
    rows = _after(table, "<tbody>")
    rows = rows[: rows.index("</tbody>")]
    return [
        [_text(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row)]
        for row in re.findall(r"<tr>(.*?)</tr>", rows)
    ]


def _terms(body: str) -> list[list[str]]:
    """What the page's definition list says: each term and what it says of it."""
    listed = _after(body, "<dl>")
    listed = listed[: listed.index("</dl>")]
    pairs = re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", listed)
    return [[_text(term), _text(said)] for term, said in pairs]


def _made(run: EvalRun) -> str:
    """When a run was made, as the runs table writes it: the time it is stamped with, to the
    minute."""
    return datetime.fromisoformat(run.created_at).strftime("%Y-%m-%d %H:%M")


def _pct(value: float | None) -> str:
    return "none" if value is None else f"{100 * value:.1f}%"


def _interval(bounds: list[float] | None) -> str:
    return "none" if bounds is None else "[" + ", ".join(_pct(one) for one in bounds) + "]"


def _degenerate(bounds: list[float] | None) -> str:
    """What a run's page says of an interval that is one point wide."""
    return " (degenerate)" if bounds is not None and bounds[0] == bounds[1] else ""


def _not_measured(written: str) -> str:
    """What the table of arms writes where the writers above write "none"."""
    return "not measured" if written == "none" else written


def _seconds(value: float | None) -> str:
    return "none" if value is None else f"{value:.1f} s"


def _count(value: int | None) -> str:
    return "none" if value is None else str(value)


def _cost(arm: dict[str, Any]) -> str:
    """An arm's cost as its cell says it, from what the report prints of it."""
    if arm["cost"] == "unmeasured":
        return "not measured"
    passing = arm["mean_cost_usd_passing"]
    return (
        f"{arm['total_cost_usd']:.4f} USD total, {arm['mean_cost_usd']:.4f} per trial, "
        f"{'not measured' if passing is None else f'{passing:.4f}'} per passing trial; "
        f"{arm['measured_cost_trials']} of {arm['finished_trials']} trials had a cost"
    )


def test_a_run_page_holds_what_eval_report_prints_and_lays_its_numbers_out(
    site: Site, tmp_path: Path
) -> None:
    page = site.get(f"/eval/run/{RUN}")

    assert page.status == 200
    for link in (
        '<a href="/">Review</a>',
        '<a href="/eval/">Evals</a>',
        '<a href="/eval/compare">Compare</a>',
        '<a href="/eval/compare">Compare arms</a>',
    ):
        assert link in page.text
    printed = reported(tmp_path / "assay-eval.yaml", "report", RUN)
    assert _block(page.text, "report-json") == printed
    report = json.loads(printed)
    arms = {arm["arm_id"]: arm for arm in report["arms"]}
    rows = {cells[0]: cells for cells in _cells(page.text, "<h2>Arms</h2>")}
    assert list(rows) == list(arms)
    for arm_id, arm in arms.items():
        assert rows[arm_id] == [
            arm_id,
            f"{arm['harness']} {arm['harness_version']}",
            arm["model"],
            str(arm["n_tasks"]),
            str(arm["k_epochs"]),
            f"{arm['planned_trials']} / {arm['valid_trials']} / {arm['finished_trials']}"
            f" / {arm['excluded_trials']}",
            str(len(arm["dropped_tasks"])),
            _not_measured(_pct(arm["pass_at_1"])),
            _not_measured(_interval(arm["bootstrap_ci"])) + _degenerate(arm["bootstrap_ci"]),
            ", ".join(f"{name}={n}" for name, n in sorted(arm["outcome_counts"].items())),
            _not_measured(_seconds(arm["mean_wall_seconds"])),
            _not_measured(_count(arm["total_tokens"])),
            str(arm["egress_denied"]),
            _cost(arm),
        ]
    terms = _terms(page.text)
    assert terms == [
        ["Status", "running"],
        ["Trials", "5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; 1 pending"],
        ["Seed", "11"],
        ["Sandbox", "docker"],
        ["Task set", HASH],
        ["Prompt", HASH],
        ["Token cap per trial", "none"],  # the run set none; tests/test_eval_token_cap.py
        ["Max excluded share", _pct(report["max_excluded_share"])],
    ]
    assert ('<p class="flag">The run is incomplete.</p>' in page.text) is report["incomplete"]
    assert ('<p class="warning">The report is unreliable.</p>' in page.text) is report["unreliable"]


def test_a_run_s_trials_are_listed_with_the_statement_each_ran_against(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        refs = [trial.statement_ref for trial in EvalStore(catalog).trials(RUN)]
        task, ticket = catalog.get_record(TASK_ID), catalog.get_record(OTHER)
        assert task is not None and ticket is not None
        kept = [task.problem_statement_ref, ticket.problem_statement_ref]
    page = site.get(f"/eval/run/{RUN}").text

    rows = _cells(page, "<h2>Trials</h2>")
    assert [row[:5] for row in rows] == [
        [ARM_A, TASK_ID, "0", "done", "passed"],
        [ARM_A, OTHER, "0", "done", "infra_error (sandbox_unavailable)"],
        [ARM_B, TASK_ID, "0", "done", "grader_error (no_report)"],
        [ARM_B, OTHER, "0", "done", "failed_tests"],
        [ARM_A, NO_RECORD, "0", "pending", "pending"],
    ]
    assert [row[5] for row in rows] == [
        f"{refs[0]} {EDITED}",
        refs[1],
        f"{refs[2]} {EDITED}",
        refs[3],
        NO_RECORD_YET,
    ]
    assert refs[0] != kept[0] and refs[1] == kept[1]
    # a trial's task is a link to the trial's page; a statement, to its text in the review app
    assert f'<a href="{trial_path(RUN, ARM_A, TASK_ID)}">{TASK_ID}</a>' in page
    assert f'<a href="{item(OTHER)}/statement/{refs[1]}">' in page
    assert f'href="{item(NO_RECORD)}' not in page


def test_a_run_with_no_finished_trial_has_no_report_and_says_what_the_command_says(
    site: Site, tmp_path: Path
) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "planned-2026-12-10", (ARM_A,))
        make_trial(store, "planned-2026-12-10", ARM_A, TASK_ID, None)
    page = site.get("/eval/run/planned-2026-12-10")

    assert page.status == 200
    said = shown("run 'planned-2026-12-10' has no results (0 finished trials)")
    assert f"No report: {said}." in page.text
    assert 'id="report-json"' not in page.text
    assert [_cells(page.text, "<h2>Trials</h2>")[0][:5]] == [
        [ARM_A, TASK_ID, "0", "pending", "pending"]
    ]


@pytest.mark.parametrize(
    "path",
    ["/eval/run/no-such-run", "/eval/run/", "/eval/run", "/eval/nothing", "/eval/run/x/y/z"],
)
def test_an_eval_path_that_is_no_page_is_not_found(site: Site, path: str) -> None:
    reply = site.get(path)

    assert reply.status == 404
    assert "No eval run is stored for no-such-run." in reply.text or "No such page." in reply.text


def test_what_a_run_is_named_is_escaped_on_every_page_and_encoded_in_its_links(
    site: Site, tmp_path: Path
) -> None:
    odd = "run/<script>alert(1)</script>"
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        make_run(EvalStore(catalog), catalog, config, odd, (ARM_A,))
    listing = site.get("/eval/").text
    page = site.get(f"/eval/run/{quote(odd, safe='')}")

    assert page.status == 200
    for text in (listing, page.text):
        assert shown(odd) in text
        assert "<script>alert(1)" not in text
    assert f'href="/eval/run/{quote(odd, safe="")}"' in listing


# --- a trial -------------------------------------------------------------------------------------

NONE_PATCH = "<p>No patch is stored for this trial.</p>"
NONE_TRANSCRIPT = "<p>No transcript is stored for this trial.</p>"
NONE_GRADE = "<p>No grade log is stored for this trial.</p>"


def replayed(config_path: Path, run: str, task: str, arm: str, epoch: int = 0) -> str:
    """What `assay eval replay` prints for a trial."""
    out = io.StringIO()
    config = load_eval_config(config_path)
    assert run_replay(config, run, task, arm, epoch=epoch, stream=out) == 0
    return out.getvalue()


def test_a_passed_trial_s_page_shows_its_patch_its_grade_log_and_what_replay_prints(
    site: Site, tmp_path: Path
) -> None:
    page = site.get(trial_path(RUN, ARM_A, TASK_ID))

    assert page.status == 200
    assert _terms(page.text) == [
        ["Run", RUN],
        ["Arm", ARM_A],
        ["Task", TASK_ID],
        ["Epoch", "0"],
        ["Status", "done"],
        ["Outcome", "passed"],
        ["F2P", "2 / 2"],
        ["P2P", "7 / 7"],
        ["Wall", "5.0 s"],
        ["Tokens", "1500 (1200 in, 300 out)"],
        ["Egress denied", "0"],
        ["Tool calls", "0"],
    ]
    assert f'<a href="/eval/run/{RUN}">{RUN}</a>' in page.text
    assert f'<a href="{item(TASK_ID)}">{TASK_ID}</a>' in page.text
    assert _block(page.text, "patch") == PATCH
    assert _block(page.text, "grade-log") == GRADE_LOG
    transcript = replayed(tmp_path / "assay-eval.yaml", RUN, TASK_ID, ARM_A)
    assert _block(page.text, "transcript") == transcript
    assert _block(page.text, "stdout") == STDOUT
    for shown_text in (shown(PATCH), shown(GRADE_LOG), shown(STDOUT)):
        assert shown_text in page.text
    assert "<script>alert(1)" not in page.text


def test_the_error_a_trial_ended_in_is_shown_under_its_own_name(site: Site) -> None:
    infra = site.get(trial_path(RUN, ARM_A, OTHER)).text
    grader = site.get(trial_path(RUN, ARM_B, TASK_ID)).text

    assert "<h2>The error</h2>" in infra
    assert _block(infra, "agent-log") == AGENT_ERROR
    assert _terms(infra)[5:7] == [["Outcome", "infra_error"], ["Error", "sandbox_unavailable"]]
    assert "grade-log" not in infra
    assert "<h2>The grader's error</h2>" in grader
    assert _block(grader, "grade-log") == GRADER_ERROR
    assert _terms(grader)[5:7] == [["Outcome", "grader_error"], ["Error", "no_report"]]
    assert "agent-log" not in grader
    for text in (infra, grader):
        assert NONE_PATCH in text
        assert NONE_TRANSCRIPT in text


def test_what_a_trial_kept_none_of_is_said_to_be_stored_for_it(site: Site) -> None:
    failed = site.get(trial_path(RUN, ARM_B, OTHER)).text
    pending = site.get(trial_path(RUN, ARM_A, NO_RECORD)).text

    assert _block(failed, "patch") == PATCH
    assert NONE_GRADE in failed
    assert NONE_TRANSCRIPT in failed
    assert _terms(pending)[4:6] == [["Status", "pending"], ["Outcome", "pending"]]
    for said in (NONE_PATCH, NONE_GRADE, NONE_TRANSCRIPT):
        assert said in pending
    assert "none: the task was no record when the trial was planned" in pending
    assert f'href="{item(NO_RECORD)}' not in pending


def test_a_trial_s_page_names_the_statement_it_ran_against_and_links_to_its_text(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        (before,) = [one.statement_ref for one in EvalStore(catalog).trials(DAY)]
    page = site.get(trial_path(DAY, ARM_A, TASK_ID)).text

    assert f'<a href="{item(TASK_ID)}/statement/{before}"><code>{before}</code></a>' in page
    assert shown(EDITED) in page
    assert f'<a href="/eval/run/{DAY}">{DAY}</a>' in page


def test_a_stored_text_that_cannot_be_read_is_said_so_not_a_traceback(
    site: Site, tmp_path: Path
) -> None:
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    nowhere = "sha256:" + "0" * 64
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, "torn-2026-12-10", (ARM_A,))
        make_trial(
            store,
            "torn-2026-12-10",
            ARM_A,
            TASK_ID,
            Outcome.FAILED_TESTS,
            patch_ref=nowhere,
            grade_log_ref=nowhere,
        )
    page = site.get(trial_path("torn-2026-12-10", ARM_A, TASK_ID))

    assert page.status == 200
    assert "<p>The patch stored for this trial cannot be read.</p>" in page.text
    assert "<p>The grade log stored for this trial cannot be read.</p>" in page.text


@pytest.mark.parametrize(
    ("run", "arm", "task", "epoch"),
    [
        ("no-such-run", ARM_A, TASK_ID, 0),
        (RUN, "no-such-arm", TASK_ID, 0),
        (RUN, ARM_A, "github:acme/gone:9", 0),
        (RUN, ARM_A, TASK_ID, 3),
        (RUN, ARM_A, TASK_ID, "x"),
        (RUN, ARM_A, TASK_ID, -1),
    ],
)
def test_a_trial_that_is_not_stored_is_not_found(
    site: Site, run: str, arm: str, task: str, epoch: int
) -> None:
    reply = site.get(trial_path(run, arm, task, epoch))

    assert reply.status == 404
    assert "No such trial" in reply.text or "No such page." in reply.text


# --- comparing arms ------------------------------------------------------------------------------

PAIR = "pair-2026-12-07"  # two arms whose trials are valid on the same two tasks
THREE = [f"{RUN}:{ARM_A}", f"{DAY}:{ARM_A}", f"{PAIR}:{ARM_A}"]


@pytest.fixture
def paired(site: Site, tmp_path: Path) -> Site:
    """``site``, with a run older than the others whose two arms both passed or failed each of
    TASK_ID and OTHER: arm-a passes TASK_ID, and nothing else is passed."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW - timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, PAIR, (ARM_A, ARM_B), status="finished")
        make_trial(store, PAIR, ARM_A, TASK_ID, Outcome.PASSED, agent_wall_seconds=5.0)
        make_trial(store, PAIR, ARM_A, OTHER, Outcome.FAILED_TESTS, agent_wall_seconds=6.0)
        make_trial(store, PAIR, ARM_B, TASK_ID, Outcome.FAILED_TESTS, agent_wall_seconds=5.0)
        make_trial(store, PAIR, ARM_B, OTHER, Outcome.FAILED_TESTS, agent_wall_seconds=6.0)
    return site


def _compare_path(*arms: str) -> str:
    return "/eval/compare?" + "&".join(f"arm={quote(one, safe='')}" for one in arms)


def _pvalue(value: float | None) -> str:
    return "none" if value is None else f"{value:.3f}"


def test_the_compare_page_offers_every_arm_of_every_run(paired: Site) -> None:
    page = paired.get("/eval/compare")

    assert page.status == 200
    assert '<form method="get" action="/eval/compare">' in page.text
    assert '<select name="arm" multiple size="8">' in page.text
    assert re.findall(r"<option value=\"([^\"]*)\"", page.text) == [
        f"{RUN}:{ARM_A}",
        f"{RUN}:{ARM_B}",
        f"{DAY}:{ARM_A}",
        f"{PAIR}:{ARM_A}",
        f"{PAIR}:{ARM_B}",
    ]
    assert 'id="compare-json"' not in page.text
    assert "Compare needs two arms or more" in page.text


@pytest.mark.parametrize(
    "chosen",
    [[f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"], THREE],
    ids=["two arms", "three arms, adjusted"],
)
def test_the_arms_chosen_are_compared_as_eval_compare_compares_them(
    paired: Site, tmp_path: Path, chosen: list[str]
) -> None:
    page = paired.get(_compare_path(*chosen))

    assert page.status == 200
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    assert _block(page.text, "compare-json") == printed
    pairs = json.loads(printed)["comparisons"]
    assert _cells(page.text, "<h2>Pairs</h2>") == [
        [
            one["a"],
            one["b"],
            one["verdict"],
            one["better"] or "none",
            str(one["n_tasks"]),
            _pct(one["delta"]),
            _interval(one["ci"]),
            _pvalue(one["p_adjusted"]),
            _pct(one["mde"]),
            "incomplete" if one["incomplete"] else "complete",
            f"{len(one['dropped_a'])} / {len(one['dropped_b'])}",
        ]
        for one in pairs
    ]
    assert len(pairs) == (1 if len(chosen) == 2 else 3)
    # the arms compared are the ones the form holds selected
    assert re.findall(r'<option value="([^"]*)" selected', page.text) == chosen


def test_compare_with_one_arm_is_the_form_and_says_it_needs_two(paired: Site) -> None:
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}"))

    assert page.status == 200
    assert "Compare needs two arms or more." in page.text
    assert 'id="compare-json"' not in page.text
    assert re.findall(r'<option value="([^"]*)" selected', page.text) == [f"{PAIR}:{ARM_A}"]


def test_compare_with_no_arm_chosen_is_the_form_and_says_it_needs_two(paired: Site) -> None:
    """The bare page is the picker and the note, as the page with one arm chosen is: the note
    is the last thing on it."""
    page = paired.get("/eval/compare")

    assert page.status == 200
    assert page.text.endswith(
        "</form>\n"
        '<p class="note">Compare needs two arms or more.</p>\n\n</main>\n</body>\n</html>\n'
    ), page.text[-200:]
    assert 'id="compare-json"' not in page.text
    assert re.findall(r'<option value="([^"]*)" selected', page.text) == []


@pytest.mark.parametrize(
    ("arm", "said"),
    [
        (RUN, "expected an arm as RUN:ARM, got 'night-2026-12-09'"),
        ("no-such-run:arm-a", "unknown run: 'no-such-run'"),
        (f"{RUN}:no-such-arm", "run 'night-2026-12-09' has no arm 'no-such-arm'"),
    ],
)
def test_an_arm_that_is_no_arm_is_not_found_with_the_command_s_words(
    paired: Site, arm: str, said: str
) -> None:
    reply = paired.get(_compare_path(f"{PAIR}:{ARM_A}", arm))

    assert reply.status == 404
    assert shown(said) in reply.text


def test_arms_that_share_no_valid_task_are_compared_to_nothing_and_it_is_said(
    paired: Site, tmp_path: Path
) -> None:
    arms = [f"{RUN}:{ARM_A}", f"{RUN}:{ARM_B}"]
    page = paired.get(_compare_path(*arms))

    assert page.status == 200
    refused = _command_refuses(tmp_path / "assay-eval.yaml", "compare", *arms)
    said = shown(str(refused))
    assert said in page.text
    assert 'id="compare-json"' not in page.text


def _command_refuses(config_path: Path, *arguments: str) -> Exception:
    """What the eval command says on its stderr when it cannot do as asked."""
    config = load_eval_config(config_path)
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_compare(config, list(arguments[1:]), as_json=True)
    assert code == 1, "the command compared the arms"
    return Exception(err.getvalue().strip().removeprefix("assay: "))


# --- what an eval path may hold ------------------------------------------------------------------

# The request line of an eval page, as bytes can carry it: ASCII with no blank and nothing
# that starts a query or a fragment, so every percent-encoding, well formed or not, is here.
_SEGMENT = st.characters(min_codepoint=0x21, max_codepoint=0x7E, exclude_characters="?#")


def _joined(parts: list[str]) -> str:
    return "/eval/" + "/".join(parts)


@example(trial_path(RUN, ARM_A, TASK_ID).rstrip("0") + "1" * 5000, [])
@example("/eval/run/x/trial/a/t/%C3%28", [])
@example("/eval/run//trial/a/t/0", [])
@example("/eval/run/%2F/trial/a/t/0", [])
@example("/eval/compare", ["", "a", ":", "::", "x:y"])
@example("/eval/run/%00/trial/%00/%00/%00", [])
# One app serves every example: nothing on these pages writes, so none depends on another.
@settings(
    deadline=None,
    max_examples=120,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    path=st.lists(st.text(_SEGMENT, max_size=14), max_size=6).map(_joined),
    arms=st.lists(st.text(max_size=24), max_size=4),
)
def test_whatever_an_eval_path_and_its_arms_hold_the_app_answers_and_writes_nothing(
    site: Site, capfd: pytest.CaptureFixture[str], tmp_path: Path, path: str, arms: list[str]
) -> None:
    before = digest(tmp_path)

    reply = site.get(path + "?" + urlencode([("arm", one) for one in arms], doseq=True))

    assert reply.status in (200, 404), reply.text[:300]
    assert reply.headers.get("content-security-policy") == POLICY
    assert capfd.readouterr().err == "", "the server printed something"
    assert digest(tmp_path) == before


# --- the rest of what the pages say --------------------------------------------------------------

NO_REF_KEPT = "none: the trial was planned before the ref was kept"


def _config_of(tmp_path: Path) -> EvalConfig:
    return load_eval_config(tmp_path / "assay-eval.yaml")


def test_a_run_with_no_trial_is_listed_as_having_none(site: Site, tmp_path: Path) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, _config_of(tmp_path), "bare-2026-12-10", (ARM_A,))
        bare = next(run for run in store.list_runs() if run.run_id == "bare-2026-12-10")
    rows = {cells[0]: cells for cells in _cells(site.get("/eval/").text, "<h1>Runs</h1>")}

    assert rows["bare-2026-12-10"] == [
        "bare-2026-12-10",
        _made(bare),
        "running",
        "arm-a (m1)",
        "0",
        "0 trials",
    ]


def test_an_epoch_of_nine_digits_is_read_as_a_number_and_one_digit_more_is_no_page(
    site: Site,
) -> None:
    nine = site.get(trial_path(RUN, ARM_A, TASK_ID, 123456789))
    ten = site.get(trial_path(RUN, ARM_A, TASK_ID, 1234567890))

    assert (nine.status, ten.status) == (404, 404)
    assert "No such trial is stored for run" in nine.text
    assert "<p>No such page.</p>" in ten.text


def test_a_trial_planned_before_the_ref_was_kept_says_so_and_is_flagged_for_no_edit(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, _config_of(tmp_path), "old-2026-11-01", (ARM_A,))
        old = make_trial(store, "old-2026-11-01", ARM_A, TASK_ID, Outcome.PASSED)
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_trials SET statement_ref = NULL WHERE trial_id = ?", (old.trial_id,)
            )
    row = _cells(site.get("/eval/run/old-2026-11-01").text, "<h2>Trials</h2>")[0]
    page = site.get(trial_path("old-2026-11-01")).text

    assert row[5] == NO_REF_KEPT
    assert NO_REF_KEPT in page
    assert EDITED not in page


def test_what_a_trial_did_not_measure_is_left_out_of_its_page_and_of_its_arm(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, _config_of(tmp_path), "half-2026-12-10", (ARM_A, ARM_B))
        make_trial(store, "half-2026-12-10", ARM_A, TASK_ID, Outcome.PASSED, input_tokens=100)
        make_trial(store, "half-2026-12-10", ARM_B, TASK_ID, Outcome.FAILED_TESTS)
    page = site.get("/eval/run/half-2026-12-10").text

    names = [term for term, _ in _terms(site.get(trial_path("half-2026-12-10")).text)]
    assert names == [
        "Run",
        "Arm",
        "Task",
        "Epoch",
        "Status",
        "Outcome",
        "Egress denied",
        "Tool calls",
    ]
    arms = {cells[0]: cells for cells in _cells(page, "<h2>Arms</h2>")}
    assert arms[ARM_A][11:13] == ["not measured", "0"]
    assert arms[ARM_B][10] == "not measured"


def test_what_the_agent_printed_is_shown_whether_or_not_a_transcript_was_kept(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, _config_of(tmp_path), "quiet-2026-12-10", (ARM_A,))
        quiet = make_trial(store, "quiet-2026-12-10", ARM_A, TASK_ID, Outcome.PASSED)
        store_transcript(
            store,
            quiet.trial_id,
            outcome=Outcome.PASSED,
            stdout=STDOUT,
            stderr="a warning\n",
            replay=ReplaySpec(),
        )
    page = site.get(trial_path("quiet-2026-12-10")).text

    assert NONE_TRANSCRIPT in page
    assert _block(page, "stdout") == STDOUT
    assert _block(page, "stderr") == "a warning\n"


def test_a_transcript_or_a_stream_that_cannot_be_read_is_said_so(
    site: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, _config_of(tmp_path), "torn-2026-12-10b", (ARM_A,))
        torn = make_trial(store, "torn-2026-12-10b", ARM_A, TASK_ID, Outcome.PASSED)
        store.put_artifact(torn.trial_id, "transcript", b"this line is no event\n")
        store.put_artifact(torn.trial_id, "agent_stderr", b"kept once\n")
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_artifacts SET blob_ref = ? WHERE trial_id = ? AND kind = ?",
                ("sha256:" + "0" * 64, torn.trial_id, "agent_stderr"),
            )
    page = site.get(trial_path("torn-2026-12-10b")).text

    assert "<p>The transcript stored for this trial cannot be read.</p>" in page
    assert "<h3>Standard error</h3>" in page
    assert "<p>What was printed cannot be read.</p>" in page
    assert "kept once" not in page


def test_arms_of_runs_that_measured_another_task_set_are_unmatched_and_laid_out_as_such(
    paired: Site, tmp_path: Path
) -> None:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        config = _config_of(tmp_path)
        make_run(
            store, catalog, config, "elsewhere-2026-12-06", (ARM_A,), task_set="sha256:" + "b" * 64
        )
        make_trial(store, "elsewhere-2026-12-06", ARM_A, TASK_ID, Outcome.PASSED)
    chosen = [f"{PAIR}:{ARM_A}", "elsewhere-2026-12-06:arm-a"]

    page = paired.get(_compare_path(*chosen))

    assert page.status == 200
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    assert _block(page.text, "compare-json") == printed
    (pair,) = json.loads(printed)["comparisons"]
    assert pair["verdict"] == "unmatched"
    assert _cells(page.text, "<h2>Pairs</h2>") == [
        [
            pair["a"],
            pair["b"],
            # the verdict, with why the pair is not ranked: the command's own words
            f"unmatched ({pair['unmatched_reason']})",
            "none",
            "0",
            "none",
            "none",
            "none",
            "none",
            "incomplete" if pair["incomplete"] else "complete",
            f"{len(pair['dropped_a'])} / {len(pair['dropped_b'])}",
        ]
    ]


def test_an_eval_catalog_that_cannot_be_opened_is_one_page_saying_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    evaled = tmp_path / "evaled"
    evaled.mkdir()
    (evaled / "catalog.sqlite").write_bytes(b"not a database" * 100)
    eval_config = load_eval_config(write_eval_config(tmp_path, catalog=evaled))
    with served(review_app(tmp_path, eval_config)) as broken:
        reply = broken.get(f"/eval/run/{RUN}")

    assert reply.status == 500
    assert "The eval catalog could not be read: " in reply.text
    assert "file is not a database" in reply.text
    assert "Traceback" not in reply.text


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over an eval config that names a credential the environment holds the value of,
    and a log that holds it: no page may show it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.setenv(EVAL_TOKEN_ENV, EVAL_TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path, credential=True))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, RUN, (ARM_A,))
        leak = f"the key is {EVAL_TOKEN} <script>x</script>\n".encode()
        make_trial(
            store, RUN, ARM_A, TASK_ID, Outcome.FAILED_TESTS, grade_log_ref=catalog.put_blob(leak)
        )
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def test_the_value_of_the_eval_config_s_credential_is_shown_on_no_page(vault: Site) -> None:
    for path in ("/eval/", f"/eval/run/{RUN}", trial_path(), "/eval/compare"):
        page = vault.get(path)

        assert page.status == 200, path
        assert EVAL_TOKEN not in page.text, path
    assert "the key is *** " in vault.get(trial_path()).text
