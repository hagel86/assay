"""The eval pages of the local review app: read-only pages over the eval catalog.

A page writes nothing, runs no agent and starts no container. The numbers are the eval
commands' own: a run page holds what ``assay eval report --json`` prints and a compare page
what ``assay eval compare --json`` prints.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from operator import attrgetter
from typing import Any
from urllib.parse import quote, unquote, urlencode

from assay.catalog.blobs import BlobStoreError
from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.eval.compare import ArmRef, Comparison, EmptyComparisonError, compare
from assay.eval.compare import render_json as render_compare_json
from assay.eval.cost import trial_costs
from assay.eval.flags import MEANINGS
from assay.eval.metrics import (
    BY_HARNESS,
    BY_MODEL,
    UNKNOWN,
    UNKNOWN_VERSION,
    Called,
    Cohort,
    Counted,
    Member,
    Moment,
    ScoredTask,
    Side,
    Timed,
    called,
    cohorts,
    cut_off,
    cut_off_mark,
    split_tasks,
    task_flips,
    timed,
    tokens,
    tool_calls,
    trends,
    unmeasured_by,
)
from assay.eval.paired import mde, power
from assay.eval.replay import (
    STDERR,
    STDOUT,
    TRANSCRIPT,
    BadTranscript,
    decode_events,
    load_transcript,
    render_timeline,
)
from assay.eval.report import (
    ArmReport,
    EmptyReportError,
    Report,
    build_report,
    load_blob_config,
    per_trial_cap,
    render_json,
)
from assay.eval.run import plan
from assay.eval.stats import dropped_tasks
from assay.eval.store import (
    EvalArm,
    EvalArtifact,
    EvalRun,
    EvalStore,
    EvalStoreError,
    EvalTrial,
    RunStatus,
)
from assay.eval.tasks import select_tasks
from assay.eval.types import EvalConfig
from assay.types import Outcome
from assay.web import charts, pages
from assay.web.pages import Pen, Response

EDITED = "The task's statement was edited after this trial was planned."
NOT_MEASURED = "not measured"
DEGENERATE = " (degenerate)"  # said of an interval that is one point wide

_RUNS = """<h1>Runs</h1>
<p>Read-only: these pages read the catalog the eval config names and write nothing.</p>
<p><a href="/eval/plan">Plan a run</a></p>
<p><a href="/eval/compare">Compare arms</a></p>
<p><a href="/eval/trends">Trends</a></p>
{runs}
"""
_RUNS_TABLE = """{table}<thead>
<tr><th scope="col">Run</th><th scope="col">Created</th><th scope="col">Status</th>
<th scope="col">Arms</th><th scope="col">Trials</th><th scope="col">Progress</th></tr>
</thead>
<tbody>
{rows}</tbody>
</table>
</div>
"""
_RUN_ROW = (
    '<tr><td><a href="/eval/run/{href}">{run}</a></td><td>{created}</td><td>{status}</td>'
    '<td>{arms}</td><td class="num">{trials}</td><td>{progress}</td></tr>\n'
)
_NO_RUNS = '<p class="note">No runs yet.</p>'
# a run's progress beside the words that say how far it got; the words are the bar's label
_PROGRESS = (
    '<label class="progress"><progress value="{done}" max="{planned}"></progress>{words}</label>'
)
_RUN = """{head}<dl>
<dt>Status</dt><dd>{status}</dd>
<dt>Trials</dt><dd>{progress}</dd>
<dt>Seed</dt><dd>{seed}</dd>
<dt>Sandbox</dt><dd>{sandbox}</dd>
<dt>Task set</dt><dd><code>{task_set}</code></dd>
<dt>Prompt</dt><dd><code>{prompt}</code></dd>
<dt>Token cap per trial</dt><dd>{cap}</dd>
<dt>Max excluded share</dt><dd>{share}</dd>
</dl>
{flags}<h2>Arms</h2>
{arms_table}<thead><tr><th scope="col">Arm</th><th scope="col">Harness</th>
<th scope="col">Model</th><th scope="col">Tasks</th><th scope="col">Epochs</th>
<th scope="col">Planned / valid / finished / excluded</th><th scope="col">Dropped tasks</th>
<th scope="col">pass@1</th><th scope="col">Bootstrap CI</th>
<th scope="col">Outcomes</th><th scope="col">Mean wall</th><th scope="col">Tokens</th>
<th scope="col">Egress denied</th><th scope="col">Cost</th></tr></thead>
<tbody>
{arms}
</tbody>
</table>
</div>
<p class="note">{cost_note}</p>
{pass_rate}{trials}<h2>Report</h2>
<details><summary>What <code>assay eval report --json</code> prints</summary>
<pre id="report-json">{json}</pre></details>
"""
# a run's pass rate per arm: the chart over the arms that have one, the table of them all
_PASS_RATE = """<h2>Pass rate</h2>
<h3>Pass rate per arm</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">Tasks</th>
<th scope="col">Pass</th><th scope="col">CI</th>
<th scope="col">Valid / finished / planned</th><th scope="col">Dropped tasks</th>
<th scope="col">Mark</th></tr></thead>
<tbody>
{rows}</tbody>
</table>
</div>
"""
_RATE_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{tasks}</td><td class="num">{passed}</td>'
    '<td>{ci}</td><td>{trials}</td><td class="num">{dropped}</td><td>{mark}</td></tr>\n'
)
_ARM_ROW = (
    "<tr><td>{arm}</td><td>{harness}</td><td>{model}</td><td>{tasks}</td><td>{epochs}</td>"
    '<td>{trials}</td><td class="num">{dropped}</td><td>{passed}</td><td>{ci}</td>'
    "<td>{outcomes}</td><td>{wall}</td><td>{tokens}</td><td>{denied}</td><td>{cost}</td></tr>\n"
)
# the figure is the harness's, and the page says so wherever it stands
_COST_NOTE = (
    "Cost is what the harness reported for each trial at the model's list price: "
    "the harness's own estimate, and not a bill."
)
_INCOMPLETE = '<p class="flag">The run is incomplete.</p>\n'
_UNRELIABLE = '<p class="warning">The report is unreliable.</p>\n'
_TRIALS = """<h2>Trials</h2>
{note}{table}<thead><tr><th>Arm</th><th>Task</th><th>Epoch</th><th>Status</th><th>Outcome</th>
<th>Statement</th><th>Cost</th><th>Flags</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_NO_TRIALS = "<h2>Trials</h2>\n<p>No trial is stored for this run.</p>\n"
TRIAL_CAP = 200  # the trials a run's page lists before it offers the rest
# the line over a table of trials that is not all of a run's: what it lists cut down to,
# and, past the cap, how many it shows and the way to the rest
_OF_ARM = " of arm {arm}"
_WITH_OUTCOME = " with outcome {outcome}"
_LISTING = '<p class="note">{said}{all}</p>\n'
_COUNT = "{count} {trials}{of}{with}."
_SHOWING = "Showing {shown} of {total} trials{of}{with}."
_SHOW_ALL = ' <a href="{href}">Show all</a>'
_NONE_OF = "<h2>Trials</h2>\n<p>No trial{of}{with} is stored for this run.</p>\n"
_TRIAL_ROW = (
    '<tr><td>{arm}</td><td><a href="{href}">{task}</a></td><td>{epoch}</td>'
    "<td>{status}</td><td>{outcome}</td><td>{statement}</td><td>{cost}</td><td>{flags}</td></tr>\n"
)
_TRIAL = """{head}<dl>
<dt>Run</dt><dd><a href="/eval/run/{run_href}">{run}</a></dd>
<dt>Arm</dt><dd>{arm}</dd>
<dt>Task</dt><dd>{task}</dd>
<dt>Epoch</dt><dd>{epoch}</dd>
<dt>Status</dt><dd>{status}</dd>
<dt>Outcome</dt><dd>{outcome}</dd>
{facts}</dl>
{flags}<h2>Statement</h2>
<p>This trial was planned against {statement}.</p>
{kept}"""
_COMPARE = """{head}<form method="get" action="/eval/compare">
<p><label>Arms <select name="arm" multiple size="8">
{options}
</select></label> <button type="submit">Compare</button></p>
<p class="hint">Adding arms changes adjusted p-values.</p>
</form>
{note}{result}"""
# An arm's option: its run, its id and its model; when the run was made, in UTC to the minute as
# the runs page says it; how the run stands; how many of the arm's own trials ended in an infra
# or a grader error, where any did; and, with one arm chosen, how it pairs with that one.
_OPTION = (
    '<option value="{arm}"{selected}{disabled}>{run}: {arm_id} ({model}) · {made} · {status}'
    "{errors}{hint}</option>\n"
)
_ERRORS = ((Outcome.INFRA_ERROR, "infra error"), (Outcome.GRADER_ERROR, "grader error"))
_GROUP = '<optgroup label="{label}">\n{options}</optgroup>\n'
_PAIRS = """<h2>Pairs</h2>
{table}<thead><tr><th>A</th><th>B</th><th>Verdict</th><th>Better</th><th>Tasks</th><th>Delta</th>
<th>CI</th><th>{p}</th><th>MDE</th><th>Status</th><th>Dropped a/b</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_COMPARISON = """<h2>Comparison</h2>
<details><summary>What <code>assay eval compare --json</code> prints</summary>
<pre id="compare-json">{json}</pre></details>
"""
_TASK_DIFF = (
    """<h2>Task diff</h2>
{table}<thead><tr><th scope="col">Task</th>"""
    """<th scope="col">{a}</th><th scope="col">{b}</th></tr></thead>
{groups}</table>
</div>
"""
)
_RATES = """<h2>Pass rate</h2>
<h3>Pass rate per arm</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">Model</th>"""
_RATES += """<th scope="col">Harness</th>
<th scope="col">Pass@1 on its own valid tasks</th><th scope="col">Bootstrap CI</th>"""
_RATES += """<th scope="col">Wilson CI</th>
<th scope="col">Valid / finished / planned</th><th scope="col">Dropped tasks</th>"""
_RATES += """<th scope="col">{paired}</th><th scope="col">Mark</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
{note}"""
_CHART_ROW = (
    '<tr><th scope="row">{arm}</th><td>{model}</td><td>{harness}</td>'
    '<td class="num">{own}</td><td class="num">{ci}</td><td class="num">{wilson}</td>'
    '<td class="num">{trials}</td><td class="num">{dropped}</td><td class="num">{paired}</td>'
    "<td>{mark}</td></tr>\n"
)
_OTHER_ROW = '<tr><th scope="row">{arm}</th><td colspan="9">{said}</td></tr>\n'
_TIME = """<h2>Time</h2>
<p class="hint">{rule}</p>
{few}<h3>{title}</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">All mean (s)</th>"""
_TIME += """<th scope="col">n of N</th><th scope="col">Passing mean (s)</th>"""
_TIME += """<th scope="col">p of P</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_TIME_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{all_mean}</td><td class="num">{n}</td>'
    '<td class="num">{passing}</td><td class="num">{p}</td></tr>\n'
)
_TOKENS = """<h2>Tokens</h2>
{few}<h3>{title}</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">Mean input</th>"""
_TOKENS += (
    """<th scope="col">Mean output</th><th scope="col">Measured</th><th scope="col">State</th>"""
)
_TOKENS += """</tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_TOKEN_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{mean_in}</td><td class="num">{mean_out}</td>'
    '<td class="num">{n}</td><td>{state}</td></tr>\n'
)
TIME_TITLE = "Agent time per trial"
TIME_RULE = "agent time; finished trials incl. excluded outcomes"
NO_PASSING = "no passing trials with a value"
FEW_TRIALS = "Small sample: fewer than 10 trials measured."
_FEW = 10  # the trials a mean of an arm's times stands on, under which the section says so
_TEN_TASKS = 10  # the tasks an arm's rate stands on, under which the arm is a small sample
_NO_TIME = "No arm measured its agent time."
TOKENS_TITLE = "Tokens per trial"
_NO_TOKENS = "No arm measured its tokens."
_UNMEASURED = "unmeasured"
_HATCHED = re.compile(r'class="bar bar-hatch"')
_COST = """<h2>Cost</h2>
<p class="hint">{rule}</p>
{few}<h3>{title}</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">All mean (USD)</th>"""
_COST += """<th scope="col">n of N</th><th scope="col">Passing mean (USD)</th>"""
_COST += """<th scope="col">p of P</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_COST_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{all_mean}</td><td class="num">{n}</td>'
    '<td class="num">{passing}</td><td class="num">{p}</td></tr>\n'
)
_COST_RATE = """<h2>Cost against pass rate</h2>
{few}<h3>{title}</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th>"""
_COST_RATE += """<th scope="col">Mean cost USD</th><th scope="col">Pass</th>"""
_COST_RATE += """<th scope="col">CI</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_COST_RATE_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{cost}</td><td class="num">{rate}</td>'
    '<td class="num">{ci}</td></tr>\n'
)
COST_TITLE = "Cost per trial"
COST_RULE = "USD, harness-reported; finished trials incl. excluded outcomes"
COST_RATE_TITLE = "Cost against pass rate"
_NO_COST = "No arm's harness reported a cost."
_CALLS = """<h2>Tool calls</h2>
<p class="hint">{rule}</p>
{few}<h3>{title}</h3>
{chart}{table}<thead><tr><th scope="col">Arm</th><th scope="col">Mean</th>"""
_CALLS += """<th scope="col">Median</th><th scope="col">Counted n of N</th>"""
_CALLS += """<th scope="col">No transcript</th><th scope="col">Lower bound</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_CALL_ROW = (
    '<tr><th scope="row">{arm}</th><td class="num">{mean}</td><td class="num">{median}</td>'
    '<td class="num">{n}</td><td class="num">{missing}</td><td>{bound}</td></tr>\n'
)
CALLS_TITLE = "Tool calls per trial"
CALLS_RULE = "tool-call events; finished trials incl. excluded outcomes"
_NO_CALLS = "No arm's tool calls were counted."
_YES = "yes"
_NO = "no"
_NOT_READ = "—"
_NOT_DEFINED = "not defined"
_NOT_CHARTED = (
    '<p class="flag">These arms use different tasks or prompts, so they are not charted'
    " together.</p>\n"
)
_NOT_OF_PAIR = "not of the pair"
_NO_FINISHED = "no finished trials"
# under the table of arms, where an arm charted has no Wilson interval: the rule it goes by and
# why, for each arm that has none
_WILSON_RULE = "Wilson CI counts passes out of tasks that are each one yes or one no"
_WILSON_NOTE = '<p class="note">{said}</p>\n'
_LOWER_BOUNDS = "; totals are lower bounds"  # said with how many of an arm's trials the cap cut off
_LINE = " <br>"  # the end of a line inside a cell whose figures stand one to a line
_OTHER_COHORT = "not charted: other cohort"
# --- trends --------------------------------------------------------------------------------------

_TRENDS = """{head}<form method="get" action="/eval/trends">
<p><label>Cohort <select name="cohort">
{cohorts}
</select></label></p>
<p><label>Facet <select name="facet">
{facets}
</select></label> <label>Fixed <select name="fixed">
{fixed}
</select></label> <button type="submit">Show</button></p>
</form>
{result}"""
_CHOICE = '<option value="{value}"{chosen}>{words}</option>\n'
_TREND_TABLE = """{table}
<thead><tr><th scope="col">Created (UTC)</th><th scope="col">Model</th><th scope="col">Harness</th>
<th scope="col">Harness version</th><th scope="col">Run and arm</th><th scope="col">Tasks n</th>
<th scope="col">Pass@1</th><th scope="col">CI</th><th scope="col">Marks</th></tr></thead>
{groups}
</table>
</div>
"""
_TREND_GROUP = (
    '<tbody>\n<tr><th scope="rowgroup" colspan="9">{name} ({count})</th></tr>\n{rows}</tbody>\n'
)
_TREND_ROW = (
    "{row}<td>{created}</td><td>{model}</td><td>{harness}</td><td>{version}</td>"
    '<th scope="row"><a href="/eval/run/{href}">{run}: {arm}</a></th><td class="num">{tasks}</td>'
    '<td class="num">{rate}</td><td class="num">{ci}</td><td>{marks}</td></tr>\n'
)
_FACETS = ((BY_MODEL, "by model"), (BY_HARNESS, "by harness"))  # each by its name and its words
_DRAWN = 8  # the series a timeline draws, one shape and colour each
_COHORT_FIRST = "a cohort first"  # what the fixed select offers before a cohort is chosen
_STAMP = "%Y-%m-%d %H:%M"  # when a run was made, as its row shows it
_NO_POINTS = '<p class="note">No points to plot.</p>\n'
_TOO_MANY = (
    '<p class="note">{count} series are too many to draw; the table holds every point.</p>\n'
)
_TIMELINE = "<h2>Timeline</h2>\n"  # the section a cohort's timeline stands in, after the form
_UNRELIABLE_QUERY = "unreliable"  # the trends page's query: 1 asks for unreliable points
_NOT_DRAWN = "not drawn"  # said in the marks of a point the timeline leaves out
_NOT_DRAWN_ROW = '<tr class="not-drawn">'  # the row of such a point, greyed by the style sheet
_LEFT_OUT = (
    '<p class="note">{count} unreliable {point} {be} not drawn. '
    '<a href="{href}">Draw unreliable points</a>.</p>\n'
)
_DRAWN_HOLLOW = (
    '<p class="note">{count} unreliable {point} {be} drawn hollow. '
    '<a href="{href}">Leave unreliable points out</a>.</p>\n'
)
_KEPT_IN = (  # asked for where no chart stands, there being more series than a timeline draws
    '<p class="note">{count} unreliable {point} {be} not left out. '
    '<a href="{href}">Leave unreliable points out</a>.</p>\n'
)
_NONE_DRAWN = (  # of the series read: a cohort read with a value fixed holds one side's arms
    '<p class="summary">No point is drawn: every point the table holds is unreliable.</p>\n'
)

_COHORT = """<h2>Cohort</h2>
<dl>
<dt>Task set</dt><dd><code>{task_set}</code></dd>
<dt>Prompt</dt><dd><code>{prompt}</code></dd>
<dt>Tasks</dt><dd>{tasks}</dd>
<dt>Budget per arm</dt><dd>{budget}</dd>
</dl>
{warnings}"""
_WARNINGS = '<ul class="warnings">\n{items}</ul>\n'
_WARNING = "<li>{said}</li>\n"
_BUDGET_DIFFERS = "differs among these arms"
# How the per-trial token cap counts, by the name of the rule a run recorded when it was
# planned. A name stands for one rule for good: a new rule takes a new name, and the old one
# keeps wording the runs that recorded it.
_CAP_RULES = {"cache_read_tenth": "a token read from the provider's cache counts as a tenth of one"}
_RULE_NOT_RECORDED = "rule not recorded (made before PR #271)"
_CAP_RULE_DIFFERS = "The token-cap rule differs"
# Of a run that recorded no rule the note says that and no more: the run was planned before
# rules were recorded, under whichever rule stood then, and nothing stored says which.
_CAP_RULE_UNRECORDED = "The token-cap rule is not recorded"
_CAP_NOTE = '<p class="flag">{said}</p>\n'
_ROWGROUP = '<tr><th scope="rowgroup" colspan="3">{name} ({count})</th></tr>\n'
_TASK_GROUP = "<tbody>\n" + _ROWGROUP + "{rows}</tbody>\n"
_TASK_ROW = (
    '<tr><th scope="row"><a href="{href}">{task}</a></th>'
    '<td class="num">{a}</td><td class="num">{b}</td></tr>\n'
)
_PAIR_ROW = (
    "<tr><td>{a}</td><td>{b}</td><td>{verdict}</td><td>{better}</td><td>{tasks}</td>"
    "<td>{delta}</td><td>{ci}</td><td>{p}</td><td>{mde}</td><td>{status}</td>"
    "<td>{dropped}</td></tr>\n"
)
_FACT = "<dt>{name}</dt><dd>{value}</dd>\n"
_NO_FLAGS = "<h2>Flags</h2>\n<p>No flag is set on this trial.</p>\n"
_FLAGS = '<h2>Flags</h2>\n<p>{badges}</p>\n<ul class="meanings">\n{notes}</ul>\n'
_FLAG_NOTE = "<li><code>{name}</code> {meaning}</li>\n"
_NO_MEANING = "is not a flag this app knows the meaning of."
_KEPT = '<h2>{title}</h2>\n<pre id="{name}">{text}</pre>\n'
_KEPT_NONE = "<h2>{title}</h2>\n<p>No {what} is stored for this trial.</p>\n"
_KEPT_UNREADABLE = "<h2>{title}</h2>\n<p>The {what} stored for this trial cannot be read.</p>\n"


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
        return runs_page(store, catalog, config, t)
    if path == "/eval/plan":
        return plan_page(catalog, config, t)
    if len(parts) == 4 and parts[:3] == ["", "eval", "run"] and parts[3]:
        return _run_page(store, catalog, config, unquote(parts[3]), asked[1], t)
    if path == "/eval/compare":
        return _compare_page(store, catalog, config, asked[1], t)
    if path == "/eval/trends":
        return _trends_page(store, catalog, config, asked[1], t)
    if (
        len(parts) == 8
        and parts[:3] == ["", "eval", "run"]
        and parts[4] == "trial"
        and all(parts[3:])
    ):
        run_id, _, arm_id, task_id, epoch = (unquote(one) for one in parts[3:8])
        return _trial_page(store, catalog, config, run_id, arm_id, task_id, epoch, t)
    return pages.said(t, 404, "Not found", "No such page.")


def runs_page(store: EvalStore, catalog: FileCatalog, config: EvalConfig, t: Pen) -> Response:
    """Every run of the catalog with its arms and how far its trials got, the newest first."""
    from assay.web import eval_drift

    drifting = eval_drift.drift_ids(store, config, catalog=catalog)
    rows = "".join(_run_row(t, store, run, drifting) for run in store.list_runs())
    shown = (
        _RUNS_TABLE.format(table=pages.table_box("runs", "Runs"), rows=rows) if rows else _NO_RUNS
    )
    return pages.page(t, 200, "Runs", _RUNS.format(runs=shown))


_PLAN = """{head}<p>What the loaded eval config would run, without running it.</p>
<dl>
<dt>Tasks</dt><dd>{tasks}</dd>
<dt>Epochs</dt><dd>{epochs}</dd>
<dt>Planned trials</dt><dd>{trials}</dd>
<dt>Max trials</dt><dd>{max_trials}</dd>
<dt>Max wall hours</dt><dd>{max_wall_hours}</dd>
<dt>Max tokens</dt><dd>{max_tokens}</dd>
<dt>Max tokens per trial</dt><dd>{max_tokens_per_trial}</dd>
</dl>
{arms}<h2>What the run could tell</h2>
<p>How many tasks the arms split on — the discordance, q — is not known before the run, so
the figures below assume q = 0.2.</p>
<dl>
<dt>MDE</dt><dd>{mde}</dd>
<dt>Power</dt><dd>{power}</dd>
</dl>
<p>Command: <code>assay eval run --config {path}</code></p>
"""
_PLAN_ARMS_TABLE = (
    """{table}<thead><tr><th scope="col">Arm</th><th scope="col">Harness</th>"""
    """<th scope="col">Model</th></tr></thead>
<tbody>
{rows}</tbody>
</table>
</div>
"""
)
_PLAN_ARM_ROW = '<tr><th scope="row">{arm}</th><td>{harness}</td><td>{model}</td></tr>\n'
_Q = 0.2  # the discordance the page assumes, as its note says: how many tasks the arms split on
_GAP = 0.05  # the gap of pass rate the page gives the power of: five points
_POWER = 0.8  # the power the smallest gap a run could tell is asked for
_WORKED_OUT = 500  # the tasks up to which the figures are counted exactly: the counting grows
# past bearing with the tasks, so beyond them the figures stand on this many and say so
_NOT_COMPUTABLE_N = "Not computable at this n"
_NO_TASKS = "Not computable: no tasks."
_NOT_SET = "not set"
_NO_PATH = "<the path of the eval config>"


def plan_page(catalog: FileCatalog, config: EvalConfig, t: Pen) -> Response:
    """What ``config`` would run, without running it: the tasks it selects over the catalog,
    its epochs and the trials they plan, each cap of its budget, an arm per row, the smallest
    gap of pass rate the run could tell and the power of a five-point one, and the command,
    naming the config by the path it was read from where it says one."""
    selection = select_tasks(catalog, config)
    path = config.given_path
    planned = plan(config, selection)
    smallest, at_gap = _figures(len(selection.tasks))
    return pages.page(
        t,
        200,
        "Plan a run",
        _PLAN.format(
            head=_head(t, "Plan a run"),  # no crumb: the page above is a destination of the nav
            tasks=t(str(len(selection.tasks))),
            epochs=t(str(planned.epochs)),
            trials=t(str(len(planned.items))),
            max_trials=t(str(config.budget.max_trials)),
            max_wall_hours=t(f"{config.budget.max_wall_hours:g}"),
            max_tokens=t(_cap(config.budget.max_tokens)),
            max_tokens_per_trial=t(_cap(config.budget.max_tokens_per_trial)),
            arms=_PLAN_ARMS_TABLE.format(
                table=pages.table_box("arms", "Arms"),
                rows="".join(
                    _PLAN_ARM_ROW.format(arm=t(arm.id), harness=t(arm.harness), model=t(arm.model))
                    for arm in config.arms
                ),
            ),
            mde=t(smallest),
            power=t(at_gap),
            path=t(path if path is not None else _NO_PATH),
        ),
    )


def _figures(tasks: int) -> tuple[str, str]:
    """For a run over ``tasks`` tasks: the smallest gap of pass rate it could tell, in points
    (dp) at the power asked for, and the power it would have for a five-point gap — each in
    words with what it stands on. Where no gap reaches the power, the first says so rather
    than a figure; where there are no tasks, both do. Beyond ``_WORKED_OUT`` tasks the figures
    stand on that many and the first says so."""
    if tasks == 0:
        return _NO_TASKS, _NO_TASKS
    count = min(tasks, _WORKED_OUT)
    on = f"{count} tasks" if count == tasks else f"{count} of the {tasks} tasks"
    smallest = mde(count, _Q)  # at the power mde asks for, 0.80, as the words below say
    told = f"{100 * _GAP:g}-point gap"
    at_gap = f"{power(count, _Q, _GAP):.2f} at {on}, q = {_Q}, for a {told}"
    if smallest == _Q:
        return _NOT_COMPUTABLE_N, at_gap
    beyond = (
        "" if count == tasks else f"; beyond {_WORKED_OUT} tasks the figure is not worked out here"
    )
    return f"{100 * smallest:.1f} dp at {on}, q = {_Q}, power {_POWER:.2f}{beyond}", at_gap


def _cap(value: int | None) -> str:
    """A budget's cap in words: its number where the config sets one, and that it sets none."""
    return _NOT_SET if value is None else f"{value:,}"


def _head(t: Pen, title: str, *crumbs: tuple[str, str]) -> str:
    """The top of an eval page: the pages beside it as crumbs — the way back to the review
    pages stands in the nav of every page — and the title."""
    crumbs_ = "".join(f'<a href="{t(one)}">{t(name)}</a>\n' for name, one in crumbs)
    return f"{crumbs_}<h1>{t(title)}</h1>\n"


def _run_page(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    run_id: str,
    query: Mapping[str, tuple[str, ...]],
    t: Pen,
) -> Response:
    """One run: what ``assay eval report --json`` prints, the same numbers laid out, and its
    trials with the statement each ran against — only an arm's or an outcome's where the query
    asks. A run that was set aside says so first of all."""
    run = store.get_run(run_id)
    if run is None:
        return pages.said(t, 404, "Not found", f"No eval run is stored for {run_id}.")
    try:
        arm, outcome = _filter_of(store, run_id, query)
    except ValueError as error:
        return pages.said(t, 404, "Not found", str(error))
    title = f"Run {run_id}"
    head = _head(t, title, ("Compare arms", "/eval/compare"))
    if run.superseded:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside these functions is as it was.
        from assay.web import eval_extra

        head += eval_extra.run_note(t, run)
    from assay.web import eval_drift

    head += eval_drift.alerts_panel(t, store, config, run_id, catalog=catalog)

    stored = store.trials(run_id)
    # Each trial's log is read once: for its row, and for the report's sums
    costs = trial_costs(catalog, stored)
    chosen = [one for one in stored if _under(one, arm, outcome)]
    shown = chosen if _first(query, "all") == "1" else chosen[:TRIAL_CAP]
    rows = "".join(_trial_row(t, catalog, one, costs.get(one.trial_id)) for one in shown)
    listed = _trials_of(t, rows, len(stored), len(chosen), len(shown), arm, outcome, run_id)
    try:
        report = build_report(store, run_id, catalog=catalog, config=config, costs=costs)
    except EmptyReportError as error:
        note = f'<p class="note">No report: {t(str(error))}.</p>\n'
        unreported = _unreported_pass_rate(t, store, run_id)
        return pages.page(t, 200, title, head + note + unreported + listed)
    # what the report says of itself, in the order a reader needs it: not all of it is there
    # yet, and then that what is there cannot be trusted
    flags = (_INCOMPLETE if report.incomplete else "") + (_UNRELIABLE if report.unreliable else "")
    if run.baseline_json is not None:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside these functions is as it was.
        from assay.web import eval_extra

        # The note's per-tier rates are the run's arm's; a run of no arm — a row a host
        # wrote by hand, the store writes the arm first — has none.
        first = report.arms[0] if report.arms else None
        head += eval_extra.baseline_note(
            t,
            run,
            [(one.tier, one.pass_at_1) for one in first.tiers] if first else [],
        )
    cut = {
        one.arm_id: cut_off(trial for trial in stored if trial.arm_id == one.arm_id)
        for one in report.arms
    }
    # Imported here and not at the module's head: a line there has the mutation gate
    # mutate the whole of this file, and what it holds beside these functions is as it was.
    from assay.web import eval_extra as _extra

    return pages.page(
        t,
        200,
        title,
        _RUN.format(
            head=head,
            status=t(report.status),
            progress=_progress(t, store.run_status(run_id)),
            seed=t(report.seed),
            sandbox=t(report.sandbox_backend),
            task_set=t(report.task_set_hash),
            prompt=t(report.prompt_hash),
            cap=t(
                _cap_words(
                    per_trial_cap(run.budget_json), report.sandbox_backend, run.token_cap_rule
                )
            ),
            share=t(_pct(report.max_excluded_share)),
            flags=flags,
            arms_table=pages.table_box("arms", "Arms"),
            arms="".join(_arm_row(t, one, run_id, cut=cut[one.arm_id]) for one in report.arms),
            pass_rate=_pass_rate(t, report.arms),
            trials=listed,
            cost_note=t(_COST_NOTE),
            json=t(_as_printed(render_json(report))),
        )
        + _extra.scorecard_section(t, report.scorecard),
    )


def _filter_of(
    store: EvalStore, run_id: str, query: Mapping[str, tuple[str, ...]]
) -> tuple[str | None, str | None]:
    """The arm and the outcome the query asks the table of trials to list, either left out; a
    value that is no arm of the run, or no outcome, is refused."""
    arm, outcome = _first(query, "arm"), _first(query, "outcome")
    if arm is not None and arm not in {one.arm_id for one in store.arms(run_id)}:
        raise ValueError(f"No arm {arm!r} is stored for run {run_id}.")
    if outcome is not None and outcome not in {one.value for one in Outcome}:
        raise ValueError(f"No such outcome: {outcome!r}.")
    return arm, outcome


def _run_path(run_id: str, query: Mapping[str, str]) -> str:
    """The path of a run's page with ``query`` behind it: the run one path segment, and each
    value of the query written as a query writes one, whatever it holds."""
    return f"/eval/run/{quote(run_id, safe='')}?{urlencode(query)}"


def _first(query: Mapping[str, tuple[str, ...]], name: str) -> str | None:
    """The first value the query gives ``name``, or ``None`` where it gives none; given more
    than once, it is read once."""
    found = query.get(name)
    return None if found is None else found[0]


def _under(trial: EvalTrial, arm: str | None, outcome: str | None) -> bool:
    """Whether the trial is of the arm and ended in the outcome; a filter left out holds
    every trial."""
    return (arm is None or trial.arm_id == arm) and (outcome is None or trial.outcome == outcome)


def _words(t: Pen, arm: str | None, outcome: str | None) -> dict[str, str]:
    """What says which arm and which outcome a list of trials is cut down to: nothing for
    either left out."""
    return {
        "of": t(_OF_ARM.format(arm=arm)) if arm is not None else "",
        "with": t(_WITH_OUTCOME.format(outcome=outcome)) if outcome is not None else "",
    }


def _trials_of(
    t: Pen,
    rows: str,
    stored: int,
    chosen: int,
    shown: int,
    arm: str | None,
    outcome: str | None,
    run_id: str,
) -> str:
    """A run's trials under their heading: the table, with the line over it that says what it
    lists wherever that is not all of them — and where more are chosen than are shown, how many
    of how many, with a link to all of them that keeps the filters. Where a filter leaves none,
    the words that say so stand instead of a table."""
    words = _words(t, arm, outcome)
    if not rows:
        return _NO_TRIALS if not stored else _NONE_OF.format(**words)
    said = all_ = ""
    if shown < chosen:
        again = {
            name: value for name, value in (("arm", arm), ("outcome", outcome)) if value is not None
        }
        again["all"] = "1"
        said = _SHOWING.format(shown=shown, total=chosen, **words)
        all_ = _SHOW_ALL.format(href=t(_run_path(run_id, again)))
    elif chosen != stored:
        said = _COUNT.format(count=chosen, trials="trial" if chosen == 1 else "trials", **words)
    note = _LISTING.format(said=said, all=all_) if said else ""
    return _TRIALS.format(note=note, table=pages.table_box("trials", "Trials"), rows=rows)


def _trial_page(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    run_id: str,
    arm_id: str,
    task_id: str,
    epoch: str,
    t: Pen,
) -> Response:
    """One trial: its facts — its tool calls among them — the statement it was planned against,
    and what the run kept."""
    if not _is_epoch(epoch):
        return pages.said(t, 404, "Not found", "No such page.")
    said = f"No such trial is stored for run {run_id}: arm {arm_id}, task {task_id}, epoch {epoch}."
    run = store.get_run(run_id)
    if run is None:
        return pages.said(t, 404, "Not found", said)
    wanted = int(epoch)
    stored = [
        one
        for one in store.trials(run_id, arm_id=arm_id)
        if one.task_id == task_id and one.epoch == wanted
    ]
    if not stored:
        return pages.said(t, 404, "Not found", said)
    (trial,) = stored
    task = t(trial.task_id)
    if catalog.get_record(trial.task_id) is not None:
        task = f'<a href="/item/{t(quote(trial.task_id, safe=""))}">{task}</a>'
    kept = [_kept(t, catalog, trial.patch_ref, "Patch", "patch", "patch")]
    graded = "The grader's error" if trial.outcome == Outcome.GRADER_ERROR.value else "Grade log"
    kept.append(_kept(t, catalog, trial.grade_log_ref, graded, "grade-log", "grade log"))
    if trial.agent_log_ref is not None:
        agent = "The error" if trial.outcome == Outcome.INFRA_ERROR.value else "Agent log"
        kept.append(_kept(t, catalog, trial.agent_log_ref, agent, "agent-log", "agent log"))
    kept.append(_transcript(t, store, catalog, trial))
    title = f"Trial {trial.arm_id} of {trial.task_id} at epoch {trial.epoch}"
    head = _head(t, title, (trial.run_id, f"/eval/run/{quote(trial.run_id, safe='')}"))
    return pages.page(
        t,
        200,
        title,
        _TRIAL.format(
            head=head,
            run_href=t(quote(trial.run_id, safe="")),
            run=t(trial.run_id),
            arm=t(trial.arm_id),
            task=task,
            epoch=t(trial.epoch),
            status=t(trial.status),
            outcome=t(trial.outcome or trial.status),
            facts=_facts(trial, t)
            + _FACT.format(
                name="Tool calls", value=t(_tool_calls(store, catalog, config, run, trial))
            ),
            flags=_flag_notes(t, trial),
            statement=_statement(t, catalog, trial),
            kept="".join(kept),
        ),
    )


def _compare_page(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    query: Mapping[str, tuple[str, ...]],
    t: Pen,
) -> Response:
    """The compare page: every arm to choose from, under its cohort, and for two arms or more
    what ``assay eval compare --json`` prints with each pair laid out, then where the pair
    named by ``a`` and ``b`` — the first two chosen where neither is named — disagrees task
    by task. With one arm chosen, the arms that can be compared with it are offered as such,
    and the others are not, each saying why. A run with no arm is not listed: it has nothing
    to choose from. An arm chosen twice is refused: laid out once per naming, it would stand
    twice in the table and on the chart."""
    arms = query.get("arm", ())
    if (again := _twice(arms)) is not None:
        return pages.said(t, 404, "Not found", f"a pair is two arms, got {again} twice")
    options = ""
    # The arms of a run that was set aside are offered only where the query asks for them,
    # as the command refuses them unless it is asked for them.
    asked_superseded = _first(query, "superseded") == "1"
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside these functions is as it was.
    from assay.eval.setup import setup_known

    # Each run with its setup as a comparison reads it: an arm is offered with another only
    # where their runs' setup is the same, as `assay eval compare` ranks them.
    runs = [
        replace(one, setup_hash=setup_known(store, one))
        for one in store.list_runs()
        if asked_superseded or not one.superseded
    ]
    # The run of a reference is what stands before its last colon, as ``ArmRef.parse`` reads it.
    chosen = [run for run in runs if any(ref.rpartition(":")[0] == run.run_id for ref in arms)]
    against = chosen[0] if len(arms) == 1 and chosen else None
    # each cohort's groups of options, a run's at a time with its arms counted, in the order
    # of the cohort's newest run
    offered: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for run in runs:
        group = ""
        ended = store.trials(run.run_id)  # each arm's option says what its own trials ended in
        for arm in store.arms(run.run_id):
            ref = f"{run.run_id}:{arm.arm_id}"
            same = against is None or run.run_id == against.run_id or _pairs(against, run)
            group += _OPTION.format(
                arm=t(ref),
                selected=" selected" if ref in arms else "",
                disabled="" if same else " disabled",
                run=t(run.run_id),
                arm_id=t(arm.arm_id),
                model=t(arm.model),
                made=t(f"{_stamped(run.created_at)} UTC"),
                status=t(run.status),
                errors=t(_errors_mark(one for one in ended if one.arm_id == arm.arm_id)),
                hint=""
                if against is None or run.run_id == against.run_id
                else f" — {_how_it_differs(against, run)}",
            )
        if not group:
            continue
        key = (run.task_set_hash, run.prompt_hash)
        offered.setdefault(key, []).append((group, group.count("<option")))
    for (task_set, prompt), members in offered.items():
        counted = sum(number for _, number in members)
        options += _GROUP.format(
            label=t(
                f"task set {task_set[7:15]} · prompt {prompt[7:15]} · {counted} "
                + ("arm" if counted == 1 else "arms")
            ),
            options="".join(group for group, _ in members),
        )
    note = result = ""
    if len(arms) < 2:  # none chosen or one: the picker, and what it still needs
        note = f'<p class="note">{t("Compare needs two arms or more.")}</p>\n'
    if len(arms) >= 2:
        try:
            compared = compare(
                store, *arms, catalog=catalog, config=config, include_superseded=asked_superseded
            )
        # EmptyComparisonError is a ValueError too, so it is read before the other
        except EmptyComparisonError as error:
            compared, note = None, f'<p class="note">{t(str(error))}.</p>\n'
        except EvalStoreError as error:  # a run that is no run, or an arm it does not have
            return pages.said(t, 404, "Not found", str(error))
        except ValueError as error:  # an arm written some other way than RUN:ARM
            return pages.said(t, 404, "Not found", str(error))
        try:
            # the task diff of the pair, which says what was dropped where nothing was compared
            # and refuses a pair that is not two of the arms chosen
            pair = _pair_of(arms, query)
            diff = _task_diff(t, store, arms, pair)
            groups = cohorts(store, *arms)
            cohort = _charted(groups, pair)
            # the cap note reads every run with an arm chosen, of the cohort charted or of another
            view = _cap_note(t, [member.run for one in groups for member in one.members])
            view += _cohort(t, cohort)
            reports = _reports(store, catalog, config, cohort, {})
            # what each arm charted cost in agent time, then in tokens
            measures = _measures(t, store, cohort, reports)
            # and what its harness reported it cost, that against its pass rate
            joined = _joins(cohort, pair)
            costs = _cost_sections(t, store, catalog, config, cohort, joined)
            # and how many tools its agent called per trial, where the pair is of one cohort
            calls = _calls_section(t, store, catalog, config, cohort, reports) if joined else ""
        except (EvalStoreError, ValueError) as error:  # the pair names no arm chosen
            return pages.said(t, 404, "Not found", str(error))
        pairs = compared.comparisons if compared is not None else ()
        view += _pass_rates(t, store, reports, arms, groups, cohort, pair, pairs)
        if compared is None:  # nothing could be compared: the note says why
            result = view + diff + measures + costs + calls
        else:
            rows = "".join(_pair_row(t, one) for one in compared.comparisons)
            result = (
                view
                + _PAIRS.format(
                    table=pages.table_box("pairs", "Pairs"),
                    rows=rows,
                    p=_p_label(arms, compared.comparisons),
                )
                + diff
                + measures
                + costs
                + calls
                + _COMPARISON.format(json=t(_as_printed(render_compare_json(compared))))
            )
        # the hatching a hatched bar is filled with, held once
        result += _hatch(measures + costs + calls)
    return pages.page(
        t,
        200,
        "Compare arms",
        _COMPARE.format(head=_head(t, "Compare arms"), options=options, note=note, result=result),
    )


def _errors_mark(trials: Iterable[EvalTrial]) -> str:
    """How many of an arm's ``trials`` ended in an infra error and in a grader error, where any
    did — "2 infra errors, 1 grader error", infra first — as its option says it after the run's
    facts; nothing where none did."""
    ended = Counter(one.outcome for one in trials)
    said = [
        f"{ended[outcome.value]} {named}" + ("" if ended[outcome.value] == 1 else "s")
        for outcome, named in _ERRORS
        if ended[outcome.value]
    ]
    return f" · {', '.join(said)}" if said else ""


def _charted(groups: Sequence[Cohort], pair: tuple[str, str]) -> Cohort:
    """The cohort of the ``pair``'s first arm: the one charted, whose arms the chart plots and
    the table of arms reads each report of; an arm chosen of another cohort is not charted.
    A human arm is of each cohort of the arms it pairs with, so where the first arm is the
    human's, the cohort charted is the one of them that holds the other arm of the pair."""
    of_first = [one for one in groups if any(str(member.ref) == pair[0] for member in one.members)]
    joined = [one for one in of_first if any(str(member.ref) == pair[1] for member in one.members)]
    return (joined or of_first)[0]


def _pairs(a: EvalRun, b: EvalRun) -> bool:
    """Whether an arm of ``a``'s run can be compared with an arm of ``b``'s: the pairing
    law of ``assay eval compare``, the human matched on the task set alone."""
    from assay.eval.compare import pair_matched

    return pair_matched(a, b)


def _how_it_differs(a: EvalRun, b: EvalRun) -> str:
    """How ``b``'s run differs from ``a``'s in what a comparison needs equal, or that it is
    the same. The runs are read with their setup as a comparison reads it: where a run of the
    two ran a setup command nobody recorded, the two are not said to be of another setup, for
    whether they ran under one is not known."""
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.setup import UNRECORDED_SETUP

    tasks, prompt, setup = _differences(a, b)
    named = [
        word
        for word, differs in (("task set", tasks), ("prompt template", prompt), ("setup", setup))
        if differs
    ]
    if not named:
        return "the same tasks, prompt and setup"
    # Such a run's setup is a name of its own, which no other run's equals: the setup is
    # among what is named.
    if any(one is not None and UNRECORDED_SETUP in one for one in (a.setup_hash, b.setup_hash)):
        return (
            f"another {', '.join(named[:-1])} and a setup not recorded"
            if len(named) > 1
            else "a setup not recorded"
        )
    return "another " + (", ".join(named[:-1]) + " and " if len(named) > 1 else "") + named[-1]


def _differences(a: EvalRun, b: EvalRun) -> tuple[bool, bool, bool]:
    """Whether ``b``'s run has another task set than ``a``'s, another prompt template, and
    another setup."""
    return (
        a.task_set_hash != b.task_set_hash,
        a.prompt_hash != b.prompt_hash,
        a.setup_hash != b.setup_hash,
    )


def _verdict_words(one: Comparison) -> str:
    """A pair's verdict, with why an unmatched one is not ranked."""
    return f"{one.verdict} ({one.unmatched_reason})" if one.unmatched_reason else one.verdict


def _pair_row(t: Pen, one: Comparison) -> str:
    return _PAIR_ROW.format(
        a=t(str(one.a)),
        b=t(str(one.b)),
        verdict=t(_verdict_words(one)),
        better=t(str(one.better) if one.better is not None else "none"),
        tasks=t(one.n_tasks),
        delta=t(_pct(one.delta)),
        ci=t(_interval(one.ci)),
        p=t(_pvalue(one.p_adjusted)),
        mde=t(_pct(one.mde)),
        status=t("incomplete" if one.incomplete else "complete"),
        dropped=t(f"{len(one.dropped_a)} / {len(one.dropped_b)}"),
    )


def _reports(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    cohort: Cohort,
    costs: Mapping[str, float | None],
) -> dict[str, Report | None]:
    """The report of each run with an arm in the ``cohort``, built as a run's page builds it
    over the ``costs`` of trials by id — none read from a log here; a run with no finished
    trial has no report."""
    reports: dict[str, Report | None] = {}
    for run_id in dict.fromkeys(member.run.run_id for member in cohort.members):
        try:
            reports[run_id] = build_report(
                store, run_id, catalog=catalog, config=config, costs=costs
            )
        except EmptyReportError:
            reports[run_id] = None
    return reports


def _pass_rates(
    t: Pen,
    store: EvalStore,
    reports: Mapping[str, Report | None],
    chosen: Sequence[str],
    groups: Sequence[Cohort],
    cohort: Cohort,
    pair: tuple[str, str],
    comparisons: Sequence[Comparison],
) -> str:
    """The pass rate per arm chosen: a chart over the arms of the ``cohort`` — the pair's first
    arm's — that have a rate, each in the colour of its key, and under it a table of every
    arm chosen, in the order chosen — each of that cohort with what its run's report says of
    it, and each of another cohort as not charted."""
    charted = cohort.members
    said = {
        (report.run_id, arm.arm_id): arm
        for report in reports.values()
        if report is not None
        for arm in report.arms
    }
    placed = {
        str(member.ref): (member, member in charted) for group in groups for member in group.members
    }
    comparison = _comparison_of(comparisons, pair)
    rows = "".join(
        _chosen_row(t, store, reports, said, member, of_first, pair, comparison)
        for member, of_first in (placed[ref] for ref in chosen)
    )
    keyed = _key_by([member.arm for member in charted])
    keys = [keyed(member.arm) for member in charted]
    points = []
    for member in charted:
        one = said.get(_key(member))
        if one is None:
            continue
        named = _arm_named(member, charted)
        if (point := _point_named(named, one, keyed(member.arm))) is not None:
            points.append(point)
    return _RATES.format(
        # the scatter below is told these keys, that it give each arm the colour it has here
        chart=charts.dot_whisker(
            points, t, id="compare", note=_dots_note(comparison, said, pair), beside=keys
        ),
        table=pages.table_box("pass-rate", "Pass rate per arm"),
        paired=t(
            f"Pass@1 on the {comparison.n_tasks if comparison is not None else 0} tasks valid"
            f" in both {pair[0]} and {pair[1]}"
        ),
        rows=rows,
        note=_wilson_note(t, store, said, charted),
    )


def _wilson_note(
    t: Pen,
    store: EvalStore,
    said: Mapping[tuple[str, str], ArmReport],
    charted: Sequence[Member],
) -> str:
    """The note under the table of arms, where an arm charted has no Wilson interval: the rule
    such an interval goes by, and for each arm that has none why it has none. Nothing where
    every arm charted has one."""
    why: list[str] = []
    for member in charted:
        if (one := said.get(_key(member))) is not None and one.wilson_ci is not None:
            continue
        trials = store.trials(member.run.run_id, arm_id=member.arm.arm_id)
        why.append(f"{member.ref}: {_wilson_why(one, split_tasks(trials))}")
    if not why:
        return ""
    told = f"{_WILSON_RULE}, so it is not defined for {'; '.join(why)}."
    return _WILSON_NOTE.format(said=t(told))


def _wilson_why(one: ArmReport | None, split: Mapping[str, Side]) -> str:
    """Why an arm charted has no Wilson interval: no trial of it finished — its run finished
    none, or its own did not while its run's report stands over its other arms —, it has no
    valid trial, or one of its tasks scores between 0 and 1 — the first of them as task ids
    are sorted, by its passes over its valid trials. Where none can be found, though the
    report gives it no interval, that is said of none in particular: a guard, for none of the
    store's writes can bring that about, and a read-only page must not answer 500 on it."""
    if one is None or one.finished_trials == 0:
        return "no finished trial"
    if one.pass_at_1 is None:
        return "no valid trial"
    first = min(split.items(), default=None)
    # None of the store's writes can leave this so; a read-only page does not answer 500
    if first is None:
        return "a task of it scores between 0 and 1"
    return f"one of its tasks scores {first[1].passed} of {first[1].valid}"


def _arm_named(member: Member, charted: Sequence[Member]) -> str:
    """How a chart names an arm among the arms it draws: by its own id where no other drawn
    has it, and by its run too where one does."""
    named = member.arm.arm_id
    if [other.arm.arm_id for other in charted].count(named) > 1:
        return str(member.ref)
    return named


def _key(member: Member) -> tuple[str, str]:
    """Where an arm's report is looked up by: its run and its own id."""
    return member.run.run_id, member.arm.arm_id


def _comparison_of(comparisons: Sequence[Comparison], pair: tuple[str, str]) -> Comparison | None:
    """The comparison of the ``pair``, where ``comparisons`` holds one; either order of the
    two arms is the pair."""
    named = set(pair)
    return next((one for one in comparisons if {str(one.a), str(one.b)} == named), None)


def _chosen_row(
    t: Pen,
    store: EvalStore,
    reports: Mapping[str, Report | None],
    said: Mapping[tuple[str, str], ArmReport],
    member: Member,
    of_first: bool,
    pair: tuple[str, str],
    comparison: Comparison | None,
) -> str:
    """One arm chosen, as the table of arms holds it: of another cohort than the first group's,
    it is said not charted and nothing more; of that cohort, with what its run's report says
    of it — or, where no report could be built, that it has no finished trial. Its mark says
    it is unreliable where the report does, and how many of its trials the token cap cut off
    where any were."""
    arm = member.arm
    named = t(_versioned(arm.harness, arm.harness_version))
    if not of_first:
        return _OTHER_ROW.format(arm=t(member.ref), said=_OTHER_COHORT)
    report = reports[member.run.run_id]
    if report is None:
        planned = len(store.trials(member.run.run_id, arm_id=arm.arm_id))
        return _CHART_ROW.format(
            arm=t(member.ref),
            model=t(arm.model),
            harness=named,
            own=NOT_MEASURED,
            ci=NOT_MEASURED,
            wilson=_NOT_DEFINED,
            trials=t(f"0 / 0 / {planned}"),
            dropped="0",
            paired=NOT_MEASURED,
            mark=_NO_FINISHED,
        )
    one = said[_key(member)]
    cut = cut_off(store.trials(member.run.run_id, arm_id=arm.arm_id))
    return _CHART_ROW.format(
        arm=t(member.ref),
        model=t(arm.model),
        harness=named,
        own=t(_rate(one.pass_at_1)),
        ci=t(_rate_interval(one.bootstrap_ci)),
        wilson=t(_NOT_DEFINED if one.wilson_ci is None else _rate_interval(one.wilson_ci)),
        trials=t(f"{one.valid_trials} / {one.finished_trials} / {one.planned_trials}"),
        dropped=t(str(len(one.dropped_tasks))),
        paired=t(_paired(comparison, pair, str(member.ref))),
        mark=t(
            _marks("unreliable" if one.unreliable else "", cut_off_mark(cut, one.finished_trials))
        ),
    )


def _marks(*said: str) -> str:
    """What tells an arm, as the cell of its marks says it: each mark that stands, a semicolon
    and a space between, and nothing where none does."""
    return "; ".join(one for one in said if one)


def _paired(comparison: Comparison | None, pair: tuple[str, str], ref: str) -> str:
    """An arm's pass rate over the tasks valid in both it and the other of the ``pair``: not
    measured where the pair was compared to nothing, and not of the pair for any other arm."""
    if ref not in pair:
        return _NOT_OF_PAIR
    if comparison is None:
        return NOT_MEASURED
    return _rate(comparison.pass_at_1_a if ref == str(comparison.a) else comparison.pass_at_1_b)


def _dots_note(
    comparison: Comparison | None, said: Mapping[tuple[str, str], ArmReport], pair: tuple[str, str]
) -> str:
    """What the chart says where a side of the pair dropped a task: its dots are each arm's
    own, and the delta between the arms is over the tasks valid in both."""
    if comparison is None or not (comparison.dropped_a or comparison.dropped_b):
        return ""
    # a comparison that dropped a task joins two arms of one cohort, each of a run the
    # chart has a report of
    arms = [ArmRef.parse(ref) for ref in pair]
    own = [said[(arm.run_id, arm.arm_id)].n_tasks for arm in arms]
    return (
        f"dots are pass@1 on each arm's own valid tasks (a: {own[0]}, b: {own[1]}); "
        f"the pairwise delta is on the {comparison.n_tasks} tasks valid in both"
    )


def _cap_note(t: Pen, runs: Sequence[EvalRun]) -> str:
    """The note on the rule a per-trial token cap is counted by, where the ``runs`` of a page
    that set a cap do not all hold one recorded rule; nothing where they do. Where two or more
    rules were recorded, each is said in its own words with the runs that recorded it, in the
    order met. A run that recorded none is named as such. A cap no backend counts, as on
    OpenShell, is passed over. A run is named once, where the page meets it first."""
    seen: set[str] = set()
    counted: dict[str, list[str]] = {}
    bare: list[str] = []
    for run in runs:
        if run.run_id in seen:
            continue
        seen.add(run.run_id)
        if per_trial_cap(run.budget_json) is None or _counts_no_tokens(run.sandbox_backend):
            continue
        if run.token_cap_rule is None:
            bare.append(run.run_id)
        else:
            counted.setdefault(run.token_cap_rule, []).append(run.run_id)
    said = ""
    if len(counted) > 1:
        held = [f"{_cap_rule_words(rule)} ({', '.join(named)})" for rule, named in counted.items()]
        said = f"{_CAP_RULE_DIFFERS}: {_and(held)}."
    if bare:
        said += f"{' ' if said else ''}{_CAP_RULE_UNRECORDED} for {_and(bare)}."
    return _CAP_NOTE.format(said=t(said)) if said else ""


def _cohort(t: Pen, cohort: Cohort) -> str:
    """The header of the cohort charted: its task set and prompt template by the first eight
    characters of each hash, the tasks planned among its arms and its budget — or that the
    arms' budgets differ — and a warning for each of budget, sandbox backend and assay
    version the arms do not hold alike. Where the cohort ran under a setup command, the setup
    is said too, by the first eight characters of its hash; a cohort that recorded none says
    nothing of it."""
    budgets = {one.run.budget_json for one in cohort.members}
    header = _COHORT.format(
        task_set=t(cohort.task_set_hash[7:15]),
        prompt=t(cohort.prompt_hash[7:15]),
        tasks=cohort.n_tasks,
        budget=t(budgets.pop() if len(budgets) == 1 else _BUDGET_DIFFERS),
        warnings=_warnings(t, cohort.members),
    )
    # Imported in the function, as `_compare_page` does.
    from assay.eval.setup import NO_SETUP, UNRECORDED_SETUP

    if cohort.setup_hash == NO_SETUP:
        return header
    held = cohort.setup_hash
    said = f"<code>{t(held[7:15])}</code>" if held.startswith("sha256:") else t(UNRECORDED_SETUP)
    return header.replace("<dt>Tasks</dt>", f"<dt>Setup</dt><dd>{said}</dd>\n<dt>Tasks</dt>")


def _alike(values: Sequence[str]) -> bool:
    """Whether every one of the ``values`` is the same."""
    return len(set(values)) == 1


def _warnings(t: Pen, members: Sequence[Member]) -> str:
    """A warning for each of budget, sandbox backend and assay version the ``members`` do not
    hold alike, naming every value there is and the first member that holds it; nothing where
    they agree on all three."""
    said = ""
    for named, value_of in (
        ("budget", attrgetter("run.budget_json")),
        ("sandbox backend", attrgetter("run.sandbox_backend")),
        ("assay version", attrgetter("run.assay_version")),
    ):
        values = [value_of(one) for one in members]
        if _alike(values):
            continue
        firsts: dict[str, str] = {}
        for member in members:
            firsts.setdefault(value_of(member), str(member.ref))
        listed = [f"{value} ({held_by})" for value, held_by in firsts.items()]
        said += _WARNING.format(said=t(f"The {named} differs: {_and(listed)}."))
    return _WARNINGS.format(items=said) if said else ""


def _and(listed: Sequence[str]) -> str:
    """``listed`` as a sentence joins them: the one alone, ``and`` between two, and commas with
    ``and`` before the last of more."""
    if len(listed) < 3:
        return " and ".join(listed)
    return ", ".join(listed[:-1]) + " and " + listed[-1]


def _p_label(arms: Sequence[str], comparisons: Sequence[Comparison]) -> str:
    """How the pairs table's p-values were adjusted: not at all with two arms, and across the
    pairs Holm's rule with more."""
    if len(arms) == 2:
        return "p (raw)"
    return f"p (Holm-adjusted, {len(comparisons)} pairs)"


def _pair_of(arms: Sequence[str], query: Mapping[str, tuple[str, ...]]) -> tuple[str, str]:
    """The pair the task diff is of, among the ``arms`` chosen: ``a`` and ``b`` as the query
    names them, the first value of each; where it names neither, the first two arms chosen;
    and where it names one, the first arm chosen that is not it."""
    a, b = query.get("a"), query.get("b")
    if a and b:
        return a[0], b[0]
    if a:
        return a[0], _another(arms, a[0])
    if b:
        return _another(arms, b[0]), b[0]
    return arms[0], _another(arms, arms[0])


def _twice(arms: Sequence[str]) -> str | None:
    """The first of the ``arms`` that is chosen again after its first choosing, where one is."""
    named: set[str] = set()
    for one in arms:
        if one in named:
            return one
        named.add(one)
    return None


def _another(arms: Sequence[str], not_this: str) -> str:
    """The first of the ``arms`` that is not ``not_this``. Among arms each chosen once there is
    one, as the page refuses an arm chosen twice before it comes to a pair."""
    return next(one for one in arms if one != not_this)


def _measures(
    t: Pen, store: EvalStore, cohort: Cohort, reports: Mapping[str, Report | None]
) -> str:
    """What each arm of the ``cohort`` charted cost in agent time, then in tokens."""
    return _time_section(t, store, cohort) + _tokens_section(t, store, cohort, reports)


def _hatch(measures: str) -> str:
    """The hatching a hatched bar is filled with, where the ``measures`` drew one: a pattern the
    page holds once, at its end."""
    return charts.HATCH if _HATCHED.search(measures) else ""


def _time_section(t: Pen, store: EvalStore, cohort: Cohort) -> str:
    """The agent time of each arm of the ``cohort`` charted: a chart over the arms that hold a
    time, and a table of every arm with the mean of its finished trials that hold a value and
    of those that passed, each with how many trials stand behind it beside how many could. A
    mean that stands on fewer than a few trials is said to."""
    found = {
        member: timed(store.trials(member.run.run_id, arm_id=member.arm.arm_id))
        for member in cohort.members
    }
    counted = [one.n for one in found.values() if one.n]
    few = f'<p class="flag">{FEW_TRIALS}</p>\n' if any(one < _FEW for one in counted) else ""
    return _TIME.format(
        rule=t(TIME_RULE),
        few=few,
        title=t(TIME_TITLE),
        chart=charts.bars(
            [
                charts.Bar(_arm_named(member, cohort.members), one.all_mean, one.passing_mean)
                for member, one in found.items()
            ],
            t,
            id="time",
            legend=("All finished trials", "Passing trials"),
            said=_seconds,
            title=TIME_TITLE,
            empty=_NO_TIME,
        ),
        table=pages.table_box("time", TIME_TITLE),
        rows="".join(_time_row(t, member, cohort.members, one) for member, one in found.items()),
    )


def _time_row(t: Pen, member: Member, charted: Sequence[Member], one: Timed) -> str:
    """One arm of the time table: each mean as the chart writes it or as not measured, and
    how many trials stand behind it; where no passing trial holds a time, that in words."""
    passing = NO_PASSING if one.p == 0 else _seconds(one.passing_mean)
    return _TIME_ROW.format(
        arm=t(_arm_named(member, charted)),
        all_mean=t(NOT_MEASURED if one.all_mean is None else _seconds(one.all_mean)),
        n=t(f"{one.n} of {one.finished}"),
        passing=t(passing),
        p=t(f"{one.p} of {one.passed}"),
    )


def _tokens_section(
    t: Pen, store: EvalStore, cohort: Cohort, reports: Mapping[str, Report | None]
) -> str:
    """The tokens of each arm of the ``cohort`` charted: a chart over the arms that hold a
    count, and a table of every arm with the mean input and the mean output over its measured
    trials, how many that is beside how many were finished, and its run's report's state for
    its counts. Where a plotted arm's rate stands on few tasks, the section says so."""
    found = {
        member: tokens(store.trials(member.run.run_id, arm_id=member.arm.arm_id))
        for member in cohort.members
    }
    return _TOKENS.format(
        few=_few_tasks(reports, [member for member, one in found.items() if one.n > 0]),
        title=t(TOKENS_TITLE),
        chart=charts.bars(
            [
                charts.Bar(_arm_named(member, cohort.members), one.mean_input, one.mean_output)
                for member, one in found.items()
            ],
            t,
            id="tokens",
            legend=("Input", "Output"),
            said=_counted,
            title=TOKENS_TITLE,
            empty=_NO_TOKENS,
        ),
        table=pages.table_box("tokens", TOKENS_TITLE),
        rows="".join(
            _token_row(t, member, cohort.members, one, _token_state(reports, member))
            for member, one in found.items()
        ),
    )


def _joins(cohort: Cohort, pair: tuple[str, str]) -> bool:
    """Whether the ``pair`` is two arms of the ``cohort`` charted."""
    return any(str(member.ref) == pair[1] for member in cohort.members)


def _cost_sections(
    t: Pen,
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    cohort: Cohort,
    joined: bool,
) -> str:
    """What each arm of the ``cohort`` charted cost, as its harness reported it, and — where
    the ``pair`` named is two arms of the cohort — each arm's cost against its pass rate. The
    one place a compare page reads a trial's log for a cost: the finished trials of the arms
    charted, and no other."""
    finished = [
        one
        for member in cohort.members
        for one in store.trials(member.run.run_id, arm_id=member.arm.arm_id)
        if one.status == "done" and one.outcome is not None
    ]
    said = trial_costs(catalog, finished)
    reports = _reports(store, catalog, config, cohort, said)
    cost = _cost_section(t, cohort, finished, said, reports)
    if not joined:
        return cost
    return cost + _cost_against_rate(t, cohort, reports)


def _cost_section(
    t: Pen,
    cohort: Cohort,
    finished: Sequence[EvalTrial],
    said: Mapping[str, float | None],
    reports: Mapping[str, Report | None],
) -> str:
    """What the harness reported for each arm of the ``cohort`` charted: a chart over the arms
    it reported a cost for, per trial and per passing trial, and a table of every arm with the
    mean of the trials it reported one for, and of those that passed, each with how many trials
    stand behind it beside how many could. Where a plotted arm's report stands on fewer than
    ten tasks, the section says so."""
    found = {member: _arm_of(reports, member) for member in cohort.members}
    own = {
        member: [
            one
            for one in finished
            if one.run_id == member.run.run_id and one.arm_id == member.arm.arm_id
        ]
        for member in cohort.members
    }
    return _COST.format(
        rule=t(COST_RULE),
        few=_few_tasks(
            reports,
            [
                member
                for member, arm in found.items()
                if arm is not None and arm.mean_cost_usd is not None
            ],
        ),
        title=t(COST_TITLE),
        chart=charts.bars(
            [
                charts.Bar(
                    _arm_named(member, cohort.members),
                    arm.mean_cost_usd if arm is not None else None,
                    arm.mean_cost_usd_passing if arm is not None else None,
                )
                for member, arm in found.items()
            ],
            t,
            id="cost",
            legend=("All finished trials", "Passing trials"),
            said=_dollars,
            title=COST_TITLE,
            empty=_NO_COST,
        ),
        table=pages.table_box("cost", COST_TITLE),
        rows="".join(
            _cost_row(t, member, cohort.members, own[member], said, found[member])
            for member in cohort.members
        ),
    )


def _cost_row(
    t: Pen,
    member: Member,
    charted: Sequence[Member],
    trials: Sequence[EvalTrial],
    said: Mapping[str, float | None],
    arm: ArmReport | None,
) -> str:
    """One arm of the cost table: each mean as the chart writes it or as not measured, and how
    many trials the harness reported a cost for beside how many were finished, and of those
    how many passed beside how many passed."""
    measured = [one for one in trials if said[one.trial_id] is not None]
    passed = [one for one in trials if one.outcome == Outcome.PASSED.value]
    return _COST_ROW.format(
        arm=t(_arm_named(member, charted)),
        all_mean=t(
            NOT_MEASURED
            if arm is None or arm.mean_cost_usd is None
            else _dollars(arm.mean_cost_usd)
        ),
        n=t(f"{len(measured)} of {len(trials)}"),
        passing=t(
            NOT_MEASURED
            if arm is None or arm.mean_cost_usd_passing is None
            else _dollars(arm.mean_cost_usd_passing)
        ),
        p=t(
            f"{len([one for one in measured if one.outcome == Outcome.PASSED.value])}"
            f" of {len(passed)}"
        ),
    )


def _cost_against_rate(t: Pen, cohort: Cohort, reports: Mapping[str, Report | None]) -> str:
    """Each arm of the ``cohort`` charted by what it cost per trial against its pass rate: a
    scatter of the arms that have both, each in the colour the chart above gives it, and a
    table of every arm with its cost, its rate and its interval — an arm without a cost says
    so and is not plotted. Where a plotted arm's report stands on fewer than ten tasks, the
    section says so."""
    found = {member: _arm_of(reports, member) for member in cohort.members}
    keyed = _key_by([member.arm for member in cohort.members])
    plotted: list[Member] = []
    spots: list[charts.Spot] = []
    for member, arm in found.items():
        if (
            arm is not None
            and arm.mean_cost_usd is not None
            and arm.pass_at_1 is not None
            and arm.bootstrap_ci is not None
        ):
            plotted.append(member)
            spots.append(
                charts.Spot(
                    _arm_named(member, cohort.members),
                    arm.mean_cost_usd,
                    arm.pass_at_1,
                    arm.bootstrap_ci[0],
                    arm.bootstrap_ci[1],
                    key=keyed(member.arm),
                )
            )
    return _COST_RATE.format(
        few=_few_tasks(reports, plotted),
        title=t(COST_RATE_TITLE),
        chart=charts.scatter(
            spots,
            t,
            id="cost-rate",
            x_said=_dollars,
            title=COST_RATE_TITLE,
            # told apart from every key the chart above draws, it gives each arm its colour
            beside=[keyed(member.arm) for member in cohort.members],
        ),
        table=pages.table_box("cost-rate", COST_RATE_TITLE),
        rows="".join(
            _cost_rate_row(t, member, cohort.members, found[member]) for member in cohort.members
        ),
    )


def _cost_rate_row(t: Pen, member: Member, charted: Sequence[Member], arm: ArmReport | None) -> str:
    """One arm of the scatter's table: its cost per trial, its pass rate and its interval, or
    that each is not measured or not defined."""
    return _COST_RATE_ROW.format(
        arm=t(_arm_named(member, charted)),
        cost=t(
            NOT_MEASURED
            if arm is None or arm.mean_cost_usd is None
            else _dollars(arm.mean_cost_usd)
        ),
        rate=t(NOT_MEASURED if arm is None or arm.pass_at_1 is None else _rate(arm.pass_at_1)),
        ci=t(
            _NOT_DEFINED
            if arm is None or arm.bootstrap_ci is None
            else _rate_interval(arm.bootstrap_ci)
        ),
    )


def _dollars(value: float) -> str:
    return f"{value:.4f}"


def _calls_section(
    t: Pen,
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    cohort: Cohort,
    reports: Mapping[str, Report | None],
) -> str:
    """The tool calls of each arm of the ``cohort`` charted, per trial: a chart over the arms
    that hold a count, and a table of every arm with the mean and the median over its finished
    trials that hold a count, how many that is beside how many were finished, how many finished
    trials hold none, and whether a cut transcript makes the figures a lower bound. An arm is
    not measured, and says why, where its run kept no transcript of its passing trials or its
    adapter emits no events. Only the finished trials of the arms charted have their
    transcripts read; where the pair named is of two cohorts the section does not stand.
    Where a plotted arm's report stands on fewer than ten tasks, the section says so."""
    stored: dict[str, Mapping[str, Any]] = {}
    found = {}
    for member in cohort.members:
        run_id = member.run.run_id
        if run_id not in stored:
            stored[run_id] = load_blob_config(catalog, member.run.config_blob)
        trials = store.trials(run_id, arm_id=member.arm.arm_id)
        found[member] = called(
            catalog, store, trials, why=unmeasured_by(stored[run_id], member.arm, config)
        )
    return _CALLS.format(
        rule=t(CALLS_RULE),
        few=_few_tasks(reports, [member for member, one in found.items() if one.n > 0]),
        title=t(CALLS_TITLE),
        chart=charts.bars(
            [
                charts.Bar(
                    _arm_named(member, cohort.members),
                    one.mean,
                    one.median,
                    lower_bound=one.lower_bound,
                )
                for member, one in found.items()
            ],
            t,
            id="tool-calls",
            legend=("Mean", "Median"),
            said=_calls,
            title=CALLS_TITLE,
            empty=_NO_CALLS,
        ),
        table=pages.table_box("tool-calls", CALLS_TITLE),
        rows="".join(_call_row(t, member, cohort.members, one) for member, one in found.items()),
    )


def _call_row(t: Pen, member: Member, charted: Sequence[Member], one: Called) -> str:
    """One arm of the tool calls table: the mean and the median as the chart writes them, each
    with "≥" before it where a cut transcript makes the figures a lower bound, or as not
    measured — with why, where the arm cannot be measured; how many finished trials hold a
    count beside how many were finished, and how many hold none; and whether the figures are
    a lower bound."""
    arm = t(_arm_named(member, charted))
    if one.unmeasured is not None:
        return _CALL_ROW.format(
            arm=arm,
            mean=t(f"{NOT_MEASURED}: {one.unmeasured}"),
            median=t(NOT_MEASURED),
            n=t(f"{one.n} of {one.finished}"),
            missing=t(_NOT_READ),
            bound=t(_NO),
        )
    bound = "≥ " if one.lower_bound else ""
    return _CALL_ROW.format(
        arm=arm,
        mean=t(f"{bound}{NOT_MEASURED if one.mean is None else _calls(one.mean)}"),
        median=t(f"{bound}{NOT_MEASURED if one.median is None else _calls(one.median)}"),
        n=t(f"{one.n} of {one.finished}"),
        missing=t(str(one.missing)),
        bound=t(_YES if one.lower_bound else _NO),
    )


def _calls(value: float) -> str:
    """Tool calls per trial as they are written: a whole number bare, else its tenth."""
    return f"{value:.0f}" if value == int(value) else f"{value:.1f}"


def _arm_of(reports: Mapping[str, Report | None], member: Member) -> ArmReport | None:
    """The ``member``'s arm as its run's ``reports`` give it; none where its run finished no
    trial and has no report."""
    report = reports[member.run.run_id]
    if report is None:
        return None
    return next(one for one in report.arms if one.arm_id == member.arm.arm_id)


def _token_state(reports: Mapping[str, Report | None], member: Member) -> str:
    """What the arm's run's ``reports`` say of its token counts — measured, partial or
    unmeasured; unmeasured where its run finished no trial and has no report."""
    arm = _arm_of(reports, member)
    return _UNMEASURED if arm is None else arm.tokens


def _few_tasks(reports: Mapping[str, Report | None], plotted: Sequence[Member]) -> str:
    """The note that an arm's figures stand on a small sample, in the words the pass rate chart
    uses: where any ``plotted`` arm's report stands on fewer than ten tasks, and nowhere
    else."""
    stood = [_arm_of(reports, member) for member in plotted]
    if all(arm is None or arm.n_tasks >= _TEN_TASKS for arm in stood):
        return ""
    return f'<p class="flag">{charts.SMALL}</p>\n'


def _token_row(t: Pen, member: Member, charted: Sequence[Member], one: Counted, state: str) -> str:
    """One arm of the tokens table: each mean as the chart writes it or as not measured, how
    many trials were measured beside how many were finished, and the state of its counts."""
    return _TOKEN_ROW.format(
        arm=t(_arm_named(member, charted)),
        mean_in=t(NOT_MEASURED if one.mean_input is None else _counted(one.mean_input)),
        mean_out=t(NOT_MEASURED if one.mean_output is None else _counted(one.mean_output)),
        n=t(f"{one.n} of {one.finished}"),
        state=t(state),
    )


def _trends_page(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    query: Mapping[str, tuple[str, ...]],
    t: Pen,
) -> Response:
    """The trends page: the runs of one cohort — one task set and one prompt template — over
    the time they were made, read by one facet. By model, with a harness held fixed, a series
    per model; by harness, with a model held fixed, a series per harness, each point noted
    with its harness's version. A point is one arm of one run, drawn at the run's time and its
    pass@1, hollow where it is incomplete. A point whose arm is unreliable is left out of the
    timeline unless the query ``unreliable`` is 1, which draws it hollow; a row of the table
    under the chart says each in words, and none is dropped. With no cohort named the form
    stands alone; a cohort
    that is none, or one read by a value no arm holds, says there are no points to plot; with
    more series than a timeline draws, the table stands alone and says so above itself, the
    unreliable points left out of it or kept as the page was asked."""
    asked = _first(query, "cohort")
    cohorts = _trend_cohorts(store)
    by_key: dict[str | None, tuple[tuple[str, str], tuple[EvalRun, ...]]] = {
        _cohort_key(one[0]): one for one in cohorts
    }
    chosen = by_key.get(asked)  # None where no cohort is asked for, as where none is named
    facet = _first(query, "facet")
    if facet not in tuple(one[0] for one in _FACETS):
        facet = BY_MODEL
    values = _fixed_values(store, chosen[1], facet) if chosen is not None else ()
    held = _first(query, "fixed") or (values[0] if values else "")
    offered = values + ((held,) if held and held not in values else ())
    # the runs of the cohort that were set aside are points only where the query asks for
    # them, as the timeline holds no result of a run that is not to be read
    asked_superseded = _first(query, "superseded") == "1"
    asked_baselines = _first(query, "baselines") == "1"
    result = ""
    if asked is not None:
        from assay.web import eval_drift

        result = _trends_of(
            t,
            store,
            catalog,
            config,
            chosen,
            facet,
            held,
            _first(query, _UNRELIABLE_QUERY) == "1",
            asked_superseded,
            asked_baselines,
            eval_drift.drift_points(store, config, catalog=catalog),
        )
    return pages.page(
        t,
        200,
        "Trends",
        _TRENDS.format(
            head=_head(t, "Trends"),  # no crumb: the page above is a destination of the nav
            cohorts="".join(
                _CHOICE.format(
                    value=t(_cohort_key(pair)),
                    chosen=" selected" if _cohort_key(pair) == asked else "",
                    words=t(f"{_hash_short(pair[0])} / {_hash_short(pair[1])}, {_runs_of(runs)}"),
                )
                for pair, runs in cohorts
            ),
            facets="".join(
                _CHOICE.format(
                    value=one, chosen=" selected" if one == facet else "", words=t(words)
                )
                for one, words in _FACETS
            ),
            fixed=(
                "".join(
                    _CHOICE.format(
                        value=t(value),
                        chosen=" selected" if value == held else "",
                        words=t(value),
                    )
                    for value in offered
                )
                if chosen is not None
                else _CHOICE.format(value="", chosen=" selected", words=_COHORT_FIRST)
            ),
            result=result,
        ),
    )


def _cohort_key(cohort: tuple[str, str]) -> str:
    """A cohort's task set and prompt as the form names it: the two hashes, a colon
    between."""
    return ":".join(cohort)


def _hash_short(value: str) -> str:
    """A hash as the cohort menu names it: the first eight of its hex digits."""
    return value.partition(":")[2][:8]


def _trend_cohorts(store: EvalStore) -> list[tuple[tuple[str, str], tuple[EvalRun, ...]]]:
    """Every cohort there are runs of, by the hashes of its task set and its prompt, each with
    its runs in the order they were made; the cohort whose first run is the oldest first, and
    where two are as old, the one whose first run is named first."""
    by_cohort: dict[tuple[str, str], list[EvalRun]] = {}
    for run in store.list_runs():
        by_cohort.setdefault((run.task_set_hash, run.prompt_hash), []).append(run)
    found = [
        (cohort, tuple(sorted(runs, key=lambda one: (one.created_at, one.run_id))))
        for cohort, runs in by_cohort.items()
    ]
    return sorted(found, key=lambda one: (one[1][0].created_at, one[1][0].run_id))


def _runs_of(runs: Sequence[EvalRun]) -> str:
    """How many runs a cohort has, in words."""
    return f"{len(runs)} run" + ("" if len(runs) == 1 else "s")


def _fixed_values(store: EvalStore, runs: Sequence[EvalRun], facet: str) -> tuple[str, ...]:
    """What the facet's other side is among the arms of the ``runs``, each once, in order: the
    harnesses where the series are models, the models where they are harnesses."""
    field = "harness" if facet == BY_MODEL else "model"
    return tuple(sorted({getattr(arm, field) for run in runs for arm in store.arms(run.run_id)}))


def _trends_of(
    t: Pen,
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    chosen: tuple[tuple[str, str], tuple[EvalRun, ...]] | None,
    facet: str,
    held: str,
    unreliable: bool,
    superseded: bool,
    baselines: bool,
    drifting: set[tuple[str, str]],
) -> str:
    """What the page shows of a cohort read by a facet, in a section of its own: the note on
    the token-cap rule where the cohort's capped runs do not all hold one recorded rule; a note
    on the runs of the cohort that were set aside, left out of the timeline unless
    ``superseded`` says the page was asked for them; a note on the points of unreliable arms,
    left out of the timeline unless ``unreliable`` says the page was asked for them; the
    timeline — or the note that there are more series than it draws — and the table of every
    point, under the timeline's title. Where there is no such cohort, or no arm of it on the
    facet's other side, the section holds the words that there are no points to plot."""
    if chosen is None:
        return _TIMELINE + _NO_POINTS
    runs = chosen[1]
    found = trends(store, catalog, config, chosen[0], facet, held, superseded, baselines)
    if not found.series:
        # no series: every run of the cohort left out, or none to begin with — the note on
        # what was set aside stands where the timeline cannot
        set_aside = () if superseded else tuple(one for one in runs if one.superseded)
        return (
            _TIMELINE
            + _NO_POINTS
            + _superseded_note(t, chosen[0], facet, held, len(set_aside), superseded)
        )
    drawn = [
        (one, charts.Track(one.name, _steps_of(one.moments, facet, unreliable), key=one.name))
        for one in found.series
    ]
    # a series with no step to draw — every point of it left out — is not on the timeline
    tracks = tuple(track for _, track in drawn if track.steps)
    stands = bool(tracks) and len(tracks) <= _DRAWN  # whether a chart is drawn
    if not tracks:
        chart = _NONE_DRAWN
    elif len(tracks) > _DRAWN:
        # counted as the table holds them, a series with nothing to draw among them
        chart = _TOO_MANY.format(count=len(drawn))
    else:
        chart = charts.timeline(tracks, t, dated=_dated, timed=_timed, id="trends")
    left_out = [moment for one in found.series for moment in one.moments if _unsound(moment)]
    set_aside = () if superseded else tuple(one for one in runs if one.superseded)
    baselines_out = (
        ()
        if baselines
        else tuple(one for one in runs if one.baseline_json is not None and not one.superseded)
    )
    groups = "".join(
        _TREND_GROUP.format(
            name=t(track.name),
            count=len(one.moments),  # every point of the series, drawn or left out
            rows="".join(
                _trend_row(t, moment, _left_out(moment, unreliable), drifting)
                for moment in one.moments
            ),
        )
        for one, track in drawn
    )
    return (
        _TIMELINE
        + _cap_note(t, runs)
        + _superseded_note(t, chosen[0], facet, held, len(set_aside), superseded)
        + _baselines_note(t, chosen[0], facet, held, len(baselines_out), baselines)
        + _unreliable_note(t, chosen[0], facet, held, len(left_out), unreliable, stands)
        + f"<h3>{t(charts.TIMELINE_TITLE)}</h3>\n"
        + chart
        + _TREND_TABLE.format(table=pages.table_box("trends", charts.TIMELINE_TITLE), groups=groups)
    )


def _unsound(moment: Moment) -> bool:
    """Whether the moment's arm is unreliable and has a rate to draw: the point the timeline
    leaves out, where the page was not asked for it. An unreliable arm with no valid trial has
    no point to leave out, and its row says so in its rate."""
    report = moment.report
    return report is not None and report.unreliable and report.pass_at_1 is not None


def _left_out(moment: Moment, unreliable: bool) -> bool:
    """Whether the timeline leaves the moment's point out, as the page is read."""
    return _unsound(moment) and not unreliable


def _steps_of(moments: Sequence[Moment], facet: str, unreliable: bool) -> tuple[charts.Step, ...]:
    """The timeline's steps for one series: each moment's but an unreliable point's, where the
    page was not asked for it. No line joins a point across one left out: the first point drawn
    after one is joined to nothing, whatever it and the runs about it hold alike."""
    steps: list[charts.Step] = []
    across = False  # a point was left out since the last one drawn
    for moment in moments:
        if _left_out(moment, unreliable):
            across = True
            continue
        step = _step_of(moment, facet)
        steps.append(replace(step, joined=False) if across and step.rate is not None else step)
        if step.rate is not None:
            across = False
    return tuple(steps)


def _superseded_note(
    t: Pen,
    cohort: tuple[str, str],
    facet: str,
    held: str,
    count: int,
    asked: bool,
) -> str:
    """The note on the ``count`` runs of the cohort that were set aside: they are left out of
    the timeline and of the table unless the page was asked for them, and where it was, nothing
    is said — the points are drawn as any others. Nothing where none was set aside."""
    if asked or not count:
        return ""
    one = count == 1
    said = (
        f"{count} superseded run{'' if one else 's'} of this cohort "
        f"{'is' if one else 'are'} left out of the timeline."
    )
    href = urlencode(
        {"cohort": _cohort_key(cohort), "facet": facet, "fixed": held, "superseded": "1"}
    )
    return (
        f'<p class="note">{t(said)} '
        f'<a href="/eval/trends?{t(href)}">Draw superseded runs</a>.</p>\n'
    )


def _baselines_note(
    t: Pen,
    cohort: tuple[str, str],
    facet: str,
    held: str,
    count: int,
    asked: bool,
) -> str:
    """The note on the ``count`` baselines of the cohort: a baseline is not a point in time
    of a harness, and is left out of the timeline unless the page was asked for it. Nothing
    where the cohort holds none."""
    if asked or not count:
        return ""
    one = count == 1
    said = (
        f"{count} baseline{'s' if not one else ''} of this cohort "
        f"{'is' if one else 'are'} left out of the timeline."
    )
    href = urlencode(
        {"cohort": _cohort_key(cohort), "facet": facet, "fixed": held, "baselines": "1"}
    )
    return (
        f'<p class="note">{t(said)} <a href="/eval/trends?{t(href)}">Draw the baselines</a>.</p>\n'
    )


def _unreliable_note(
    t: Pen,
    cohort: tuple[str, str],
    facet: str,
    held: str,
    count: int,
    unreliable: bool,
    stands: bool,
) -> str:
    """The note on the ``count`` points of a cohort whose arms are unreliable: how many are
    left out of the timeline, and the way to ask for them — or, where the page was asked for
    them, how many are drawn hollow where a chart stands, how many are not left out where none
    does for the number of series, and either way the way to leave them out. Nothing where there
    are none."""
    if not count:
        return ""
    one = count == 1
    said = _LEFT_OUT if not unreliable else _DRAWN_HOLLOW if stands else _KEPT_IN
    return said.format(
        count=count,
        point="point" if one else "points",
        be="is" if one else "are",
        href=t(_asked_again(cohort, facet, held, not unreliable)),
    )


def _asked_again(cohort: tuple[str, str], facet: str, held: str, unreliable: bool) -> str:
    """The trends page as it stands read — its cohort, its facet and its fixed value — with the
    unreliable points asked for where ``unreliable`` says so, and left out otherwise."""
    asked = {"cohort": _cohort_key(cohort), "facet": facet, "fixed": held}
    if unreliable:
        asked[_UNRELIABLE_QUERY] = "1"
    return f"/eval/trends?{urlencode(asked)}"


NO_POINT = charts.Step(at=0.0, rate=None)  # the step of an arm whose run finished no trial:
# it has no rate, so a timeline draws nothing of it and says only that in its summary


def _step_of(moment: Moment, facet: str) -> charts.Step:
    """One point of the timeline: its run's time and its pass@1, hollow where it is incomplete
    or unreliable, joined where nothing of it and the point before it differs, its harness's
    version noted where the series are harnesses, its interval where its arm has one, and the
    tasks its rate stands on."""
    report = moment.report
    if report is None:
        return NO_POINT
    at = _instant(moment.run.created_at)
    # by harness a point is noted with its version, said unknown where none was recorded
    note = (moment.arm.harness_version or UNKNOWN) if facet == BY_HARNESS else ""
    step = charts.Step(
        at=at,
        rate=report.pass_at_1,
        hollow=moment.hollow,
        joined=moment.joined,
        note=note,
        n=report.n_tasks,
    )
    if report.bootstrap_ci is not None:
        step = replace(step, low=report.bootstrap_ci[0], high=report.bootstrap_ci[1])
    return step


def _trend_row(t: Pen, moment: Moment, left_out: bool, drifting: set[tuple[str, str]]) -> str:
    """One point's row, each of its cells through the pen: when its run was made, its arm's
    model, harness and the harness's version, the run and the arm as a link to the run's page,
    and what its run's report says — the tasks its rate stands on, the rate and its interval —
    or what stands where there is none; then what tells the point: its marks, that it is not
    drawn where the timeline leaves it out, and how it differs from the point before it in its
    series. A row left out of the timeline is greyed."""
    from assay.web import eval_drift

    report, run, arm = moment.report, moment.run, moment.arm
    made = datetime.fromisoformat(run.created_at)
    return _TREND_ROW.format(
        row=_NOT_DRAWN_ROW if left_out else "<tr>",
        created=f'<time datetime="{t(made.isoformat())}">{t(made.strftime(_STAMP))}</time>',
        model=t(arm.model),
        harness=t(arm.harness),
        version=t(arm.harness_version or UNKNOWN_VERSION),
        href=t(quote(run.run_id, safe="")),
        run=t(run.run_id),
        arm=t(arm.arm_id),
        tasks=t(str(report.n_tasks)) if report is not None else t(NOT_MEASURED),
        rate=t(
            charts.NO_RATE
            if report is None or report.pass_at_1 is None
            else _rate(report.pass_at_1)
        ),
        ci=t(_rate_interval(report.bootstrap_ci)) if report is not None else t(NOT_MEASURED),
        marks=t(
            "; ".join(
                moment.marks
                + eval_drift.trend_marks(run.run_id, arm.arm_id, drifting)
                + ((_NOT_DRAWN,) if left_out else ())
                + moment.differences
            )
        ),
    )


def _instant(created: str) -> float:
    """When a run was made, in seconds since the epoch, as a timeline places its points."""
    return datetime.fromisoformat(created).timestamp()


def _dated(when: float) -> str:
    """A time on a timeline's scale by its date, in UTC as a run is stamped."""
    return datetime.fromtimestamp(when, UTC).date().isoformat()


def _timed(when: float) -> str:
    """A time on a timeline's scale by its hour and minute, in UTC."""
    return datetime.fromtimestamp(when, UTC).strftime("%H:%M")


def _task_diff(t: Pen, store: EvalStore, chosen: Sequence[str], pair: tuple[str, str]) -> str:
    """Where the ``pair`` disagrees, task by task: a table of six groups, each opened by its
    name and count. The pair must be two of the ``chosen`` arms and is refused as a comparison
    refuses an arm that is none; a pair whose runs do not join is said not to be charted
    together instead."""
    flips = task_flips(store, *pair)  # refused as a comparison refuses an arm that is none
    chosen_refs = {ArmRef.parse(one) for one in chosen}
    for named in (flips.a, flips.b):
        if named not in chosen_refs:
            raise ValueError(f"{named} is not among the arms chosen.")
    if flips.unmatched_reason is not None:
        reason = flips.unmatched_reason
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside this function is as it was.
        from assay.eval.setup import UNRECORDED_SETUP

        if "task-set hashes differ" in reason or "prompt-template hashes differ" in reason:
            return _NOT_CHARTED
        # The two ran the same tasks under the same prompts: what differs is the setup alone.
        # Where a run of them ran a command nobody recorded, whether the two ran under one
        # setup is not known, and that is said in its place.
        if UNRECORDED_SETUP in reason:
            return (
                '<p class="flag">These arms did not run under setups known to be the same,'
                " so they are not charted together.</p>\n"
            )
        return (
            '<p class="flag">These arms ran under different setups, so they are not charted'
            " together.</p>\n"
        )
    said = str(flips.a), str(flips.b)
    return _TASK_DIFF.format(
        table=pages.table_box("task-diff", t(f"Task diff: {said[0]} against {said[1]}")),
        a=t(said[0]),
        b=t(said[1]),
        groups="".join(_task_group(t, name, tasks) for name, tasks in flips.groups),
    )


def _task_group(t: Pen, name: str, tasks: Sequence[ScoredTask]) -> str:
    """One group of the task diff: its header with its count, and under it its tasks."""
    return _TASK_GROUP.format(
        name=t(name), count=len(tasks), rows="".join(_task_row(t, one) for one in tasks)
    )


def _task_row(t: Pen, one: ScoredTask) -> str:
    """One task of the diff: a link to the trial of it a reader opens, and what each arm
    made of it."""
    return _TASK_ROW.format(
        href=t(_trial_href(one.opened)),
        task=t(one.task),
        a=t(_side(one.a)),
        b=t(_side(one.b)),
    )


def _side(side: Side | None) -> str:
    """An arm's score on a task as passed over valid trials; not measured where it has none."""
    return NOT_MEASURED if side is None else str(side)


def _as_printed(text: str) -> str:
    """``text`` as a command prints it: ending in one newline."""
    return text if text.endswith("\n") else text + "\n"


def _pvalue(value: float | None) -> str:
    return "none" if value is None else f"{value:.3f}"


def _is_epoch(text: str) -> bool:
    """Whether ``text`` is an epoch as a path segment carries it: a number small enough for
    ``int`` to read, since anything longer names no page."""
    return text.isascii() and text.isdigit() and len(text) <= 9


def _facts(trial: EvalTrial, t: Pen) -> str:
    """What the trial measured, each with its name: its error, its test counts, its wall time,
    its tokens and the connections its sandbox was refused."""
    facts = ""
    if trial.error_code:
        facts += _FACT.format(name="Error", value=t(trial.error_code))
    for name, passed, total in (
        ("F2P", trial.f2p_passed, trial.f2p_total),
        ("P2P", trial.p2p_passed, trial.p2p_total),
    ):
        if total is not None:
            facts += _FACT.format(name=name, value=t(f"{passed} / {total}"))
    if trial.agent_wall_seconds is not None:
        facts += _FACT.format(name="Wall", value=t(_seconds(trial.agent_wall_seconds)))
    if trial.input_tokens is not None and trial.output_tokens is not None:
        tokens = (
            f"{trial.input_tokens + trial.output_tokens}"
            f" ({trial.input_tokens} in, {trial.output_tokens} out)"
        )
        facts += _FACT.format(name="Tokens", value=t(tokens))
    return facts + _FACT.format(name="Egress denied", value=t(trial.egress_denied))


def _tool_calls(
    store: EvalStore, catalog: FileCatalog, config: EvalConfig, run: EvalRun, trial: EvalTrial
) -> str:
    """The trial's tool calls as its facts say them: the tool-call events of the transcript the
    run kept for it, "≥" before the count where that transcript was cut; and where none can be
    read, not measured and why — the reason the comparison of arms gives the trial's arm where
    no transcript is stored for the trial, or that the one stored cannot be read. The trial's
    arm is among the run's: the store plans a trial under no other. Where the config its run
    stored cannot be read, the trial itself says why: no transcript is stored for it."""
    count, cut = tool_calls(catalog, store, trial)
    if count is not None:
        return f"≥ {count}" if cut else str(count)
    if any(one.kind == TRANSCRIPT for one in store.artifacts(trial.trial_id)):
        return f"{NOT_MEASURED}: the transcript stored for this trial cannot be read"
    arm = next(one for one in store.arms(run.run_id) if one.arm_id == trial.arm_id)
    try:
        why = unmeasured_by(load_blob_config(catalog, run.config_blob), arm, config)
    except BlobStoreError:  # the config its run stored cannot be read: the trial itself says why
        return f"{NOT_MEASURED}: no transcript is stored for this trial"
    return f"{NOT_MEASURED}: {why or 'no transcript is stored for this trial'}"


def _flag_badges(t: Pen, trial: EvalTrial) -> str:
    """The trial's flags as badges from the allowlist, a space between; ``none`` where it has
    none."""
    return " ".join(pages.badge(t, "trial_flag", one) for one in trial.flags) or "none"


def _flag_notes(t: Pen, trial: EvalTrial) -> str:
    """The trial's flags on its page: the badges, and under them a line for each that says
    what it means, or that the app knows no meaning for it."""
    if not trial.flags:
        return _NO_FLAGS
    notes = "".join(
        _FLAG_NOTE.format(name=t(one), meaning=t(MEANINGS.get(one, _NO_MEANING)))
        for one in trial.flags
    )
    return _FLAGS.format(badges=_flag_badges(t, trial), notes=notes)


def _kept(t: Pen, catalog: FileCatalog, ref: str | None, title: str, name: str, what: str) -> str:
    """What the run kept under ``ref``: its text, or why there is none to read."""
    if ref is None:
        return _KEPT_NONE.format(title=title, what=what)
    text = _stored(catalog, ref)
    if text is None:
        return _KEPT_UNREADABLE.format(title=title, what=what)
    return _KEPT.format(title=title, name=name, text=t(text))


def _stored(catalog: FileCatalog, ref: str) -> str | None:
    """The text stored under ``ref``, or ``None`` when it cannot be read."""
    try:
        return catalog.get_blob(ref).decode("utf-8", "replace")
    except (BlobStoreError, CatalogError):
        return None


def _transcript(t: Pen, store: EvalStore, catalog: FileCatalog, trial: EvalTrial) -> str:
    """The trial's transcript as ``assay eval replay`` prints it, or why there is none to read,
    and what the agent printed after it, which a run keeps whether or not it kept a
    transcript."""
    kept = store.artifacts(trial.trial_id)
    printed = "".join(_printed(t, catalog, one) for one in kept if one.kind in (STDOUT, STDERR))
    transcript = next((one for one in kept if one.kind == TRANSCRIPT), None)
    if transcript is None:
        return _KEPT_NONE.format(title="Transcript", what="transcript") + printed
    try:
        events = decode_events(load_transcript(catalog, transcript))
    except (BadTranscript, BlobStoreError, CatalogError, UnicodeDecodeError):
        return _KEPT_UNREADABLE.format(title="Transcript", what="transcript") + printed
    patch = _stored(catalog, trial.patch_ref) if trial.patch_ref else ""
    timeline = render_timeline(trial, events, truncated=transcript.truncated, patch=patch or "")
    shown = _KEPT.format(title="Transcript", name="transcript", text=t(timeline))
    return shown + printed


def _printed(t: Pen, catalog: FileCatalog, artifact: EvalArtifact) -> str:
    """What the agent printed on one stream, when it can be read."""
    titles = {STDOUT: ("stdout", "Standard output"), STDERR: ("stderr", "Standard error")}
    name, title = titles[artifact.kind]
    text = _stored(catalog, artifact.blob_ref)
    if text is None:
        return f"<h3>{title}</h3>\n<p>What was printed cannot be read.</p>\n"
    return f'<h3>{title}</h3>\n<pre id="{name}">{t(text)}</pre>\n'


def _arm_row(t: Pen, arm: ArmReport, run_id: str, *, cut: int = 0) -> str:
    """One arm of the arms table. Its name is a link to the page of the run's trials that are
    this arm's, and each outcome it counted a link to the ones that ended in it. Where ``cut``
    of its finished trials were cut off by the token cap, its tokens and its cost say so, and
    that the totals are lower bounds — beside a figure, and not beside not measured: a trial
    the cap stopped had spent only what it had spent when it stopped. The tokens and the cost
    are a figure to a line."""
    trials = (
        f"{arm.planned_trials} / {arm.valid_trials} / {arm.finished_trials} / {arm.excluded_trials}"
    )
    note = _cut_note(cut, arm)
    its = f'<a href="{t(_run_path(run_id, {"arm": arm.arm_id}))}">{t(arm.arm_id)}</a>'
    outcomes = ", ".join(
        f'<a href="{t(_run_path(run_id, {"arm": arm.arm_id, "outcome": name}))}">'
        f"{t(name)}={t(count)}</a>"
        for name, count in sorted(arm.outcome_counts.items())
    )
    return _ARM_ROW.format(
        arm=its,
        harness=t(_versioned(arm.harness, arm.harness_version)),
        model=t(arm.model),
        tasks=t(arm.n_tasks),
        epochs=t(arm.k_epochs),
        trials=t(trials),
        dropped=t(len(arm.dropped_tasks)),
        passed=t(_rate(arm.pass_at_1)),
        ci=t(_rate_interval(arm.bootstrap_ci)),
        outcomes=outcomes,
        wall=t(_measured(_seconds(arm.mean_wall_seconds))),
        tokens=_cell(t, _token_lines(arm, note)),
        denied=t(arm.egress_denied),
        cost=_cell(t, _cost_lines(arm, note)),
    )


def _cell(t: Pen, lines: Sequence[str]) -> str:
    """A cell whose ``lines`` stand one to a line, each written through the pen; read without
    the line breaks, it says what the lines say in a sentence."""
    return _LINE.join(t(one) for one in lines)


def _token_lines(arm: ArmReport, note: str) -> list[str]:
    """The lines of an arm's tokens cell: its tokens, or not measured, and after them the
    ``note`` of a cut-off where there is one."""
    return _with_note([NOT_MEASURED if arm.total_tokens is None else str(arm.total_tokens)], note)


def _cost_lines(arm: ArmReport, note: str) -> list[str]:
    """The lines of an arm's cost cell: the sum, the two means, and over how many trials, each
    on a line of its own — ``not measured`` where none of its trials reported a cost, and for
    the mean over its passing trials where none of those did — and then the ``note`` of a
    cut-off as the tokens carry it."""
    if arm.cost == "unmeasured":
        lines = [NOT_MEASURED]
    else:
        passing = (
            NOT_MEASURED
            if arm.mean_cost_usd_passing is None
            else f"{arm.mean_cost_usd_passing:.4f}"
        )
        lines = [
            f"{arm.total_cost_usd:.4f} USD total,",
            f"{arm.mean_cost_usd:.4f} per trial,",
            f"{passing} per passing trial;",
            f"{arm.measured_cost_trials} of {arm.finished_trials} trials had a cost",
        ]
    return _with_note(lines, note)


def _with_note(lines: list[str], note: str) -> list[str]:
    """An arm's figures with the ``note`` on a line after them, where there are figures. Beside
    not measured nothing stands: there is no total there to be a lower bound."""
    return [*lines, note] if note and lines[0] != NOT_MEASURED else lines


def _cut_note(cut: int, arm: ArmReport) -> str:
    """The note beside an arm's tokens and its cost where ``cut`` of its finished trials were
    cut off by the token cap, and nothing where none were."""
    said = cut_off_mark(cut, arm.finished_trials)
    return f"({said}{_LOWER_BOUNDS})" if said else ""


def _versioned(harness: str, version: str) -> str:
    """A harness and its version as a cell names them, and "version unknown" where none was
    recorded."""
    return f"{harness} {version or UNKNOWN_VERSION}"


def _pass_rate(t: Pen, arms: Sequence[ArmReport]) -> str:
    """A run's pass rate per arm: the chart over the arms that have a rate, each in the colour
    of its key, and under it the table of every arm with what the report says of it."""
    keyed = _key_by(arms)
    points = [one for arm in arms if (one := _point(arm, keyed(arm))) is not None]
    rows = [
        _rate_row(
            t,
            arm.arm_id,
            str(arm.n_tasks),
            _rate(arm.pass_at_1),
            _rate_interval(arm.bootstrap_ci),
            f"{arm.valid_trials} / {arm.finished_trials} / {arm.planned_trials}",
            str(len(arm.dropped_tasks)),
            "no valid trials" if arm.pass_at_1 is None else "unreliable" if arm.unreliable else "",
        )
        for arm in arms
    ]
    return _rate_section(charts.dot_whisker(points, t, id="run"), rows)


def _unreported_pass_rate(t: Pen, store: EvalStore, run_id: str) -> str:
    """The same table for a run whose report could not be built, as it has no finished trial:
    each arm over the trials the store holds for it, saying so; and no chart."""
    rows = []
    for arm in store.arms(run_id):
        trials = store.trials(run_id, arm_id=arm.arm_id)
        rows.append(
            _rate_row(
                t,
                arm.arm_id,
                "0",
                NOT_MEASURED,
                NOT_MEASURED,
                f"0 / 0 / {len(trials)}",
                str(len(dropped_tasks(trials))),
                "no finished trials",
            )
        )
    return _rate_section(charts.nothing_to_draw(), rows)


def _point(arm: ArmReport, key: str) -> charts.Point | None:
    """The arm as a point to draw, named by its id and coloured by ``key``, or ``None`` where
    the report gave it no rate."""
    return _point_named(arm.arm_id, arm, key)


def _point_named(named: str, arm: ArmReport, key: str) -> charts.Point | None:
    """The arm as a point to draw under the name ``named``, in the colour of ``key``, or
    ``None`` where the report gave it no rate: the report gives an arm its rate and its
    interval together or neither."""
    if arm.pass_at_1 is None:
        return None
    assert arm.bootstrap_ci is not None  # given with the rate
    low, high = arm.bootstrap_ci
    return charts.Point(named, arm.pass_at_1, low, high, arm.n_tasks, arm.unreliable, key)


def _key_by(arms: Sequence[ArmReport | EvalArm]) -> Callable[[ArmReport | EvalArm], str]:
    """What gives each of the ``arms`` of one chart its colour: its model, or its harness where
    the arms are all of one model. A key's colour is the same wherever it is named — on every
    page and whatever the order of the arms — so long as no other key on the chart falls on it,
    and so long as the arms beside it are keyed alike: a chart whose arms are all of one model
    keys them by harness, where another chart of some of them keys them by model."""
    return attrgetter("model" if len({one.model for one in arms}) > 1 else "harness")


def _rate_section(chart: str, rows: Sequence[str]) -> str:
    """The section: the chart, or the line that says there is none to draw, and under it the
    table of ``rows``."""
    return _PASS_RATE.format(
        chart=chart, table=pages.table_box("pass-rate", "Pass rate per arm"), rows="".join(rows)
    )


def _rate_row(
    t: Pen,
    arm: str,
    tasks: str,
    passed: str,
    ci: str,
    trials: str,
    dropped: str,
    mark: str,
) -> str:
    """One arm of the pass rate table, each of its cells through the pen."""
    return _RATE_ROW.format(
        arm=t(arm),
        tasks=t(tasks),
        passed=t(passed),
        ci=t(ci),
        trials=t(trials),
        dropped=t(dropped),
        mark=t(mark),
    )


def _rate(value: float | None) -> str:
    """A rate as it is written, to one decimal place in percent; ``not measured`` for none."""
    return NOT_MEASURED if value is None else f"{100 * value:.1f}%"


def _rate_interval(bounds: tuple[float, float] | None) -> str:
    """An interval as it is written, a degenerate one said so; ``not measured`` for none."""
    if bounds is None:
        return NOT_MEASURED
    said = f"[{_rate(bounds[0])}, {_rate(bounds[1])}]"
    return said + (DEGENERATE if bounds[0] == bounds[1] else "")


def _trial_row(t: Pen, catalog: FileCatalog, trial: EvalTrial, cost: float | None) -> str:
    """One trial of the table: where it was, how it ended, the statement it ran against, and
    what its harness reported as its cost."""
    ended = trial.outcome or trial.status
    if trial.error_code:
        ended = f"{ended} ({trial.error_code})"
    return _TRIAL_ROW.format(
        arm=t(trial.arm_id),
        href=t(_trial_href(trial)),
        task=t(trial.task_id),
        epoch=t(trial.epoch),
        status=t(trial.status),
        outcome=t(ended),
        statement=_statement(t, catalog, trial),
        cost=t(NOT_MEASURED if cost is None else f"{cost:.4f} USD"),
        flags=_flag_badges(t, trial),
    )


def _trial_href(trial: EvalTrial) -> str:
    """The path of a trial's page: its run, arm and task each one path segment."""
    return (
        f"/eval/run/{quote(trial.run_id, safe='')}/trial/{quote(trial.arm_id, safe='')}"
        f"/{quote(trial.task_id, safe='')}/{trial.epoch}"
    )


def _statement(t: Pen, catalog: FileCatalog, trial: EvalTrial) -> str:
    """The ref of the statement the task held when the trial was planned, as a link to its
    text when the task is a record, with a flag when the statement was edited after that."""
    if trial.statement_ref is None:
        if catalog.get_record(trial.task_id) is None:
            return t("none: the task was no record when the trial was planned")
        return t("none: the trial was planned before the ref was kept")
    # a ref is one path segment and is quoted as one; its own colon stays, for a blob is named
    # `sha256:` and its hash, and the page's links to a statement's text name it so
    ref = quote(trial.statement_ref, safe=":")
    href = f"/item/{quote(trial.task_id, safe='')}/statement/{ref}"
    said = f'<a href="{t(href)}"><code>{t(trial.statement_ref)}</code></a>'
    record = catalog.get_record(trial.task_id)
    if record is not None and record.problem_statement_ref != trial.statement_ref:
        said += f' <span class="flag">{t(EDITED)}</span>'
    return said


def _cap_words(cap: int | None, backend: str, rule: str | None) -> str:
    """A run's per-trial token cap: with how the gateway counts it by the rule the run
    recorded, with that none is recorded where the run stored none, with that the backend counts
    no tokens and holds nothing, or as none where the run set none. A rule this app knows no
    words of is named as that, and none are invented for it."""
    if cap is None:
        return "none"
    if _counts_no_tokens(backend):
        return f"{cap} (not enforced: this backend counts no tokens)"
    if rule is None:
        return f"{cap} ({_RULE_NOT_RECORDED})"
    return f"{cap} ({_cap_rule_words(rule)})"


def _counts_no_tokens(backend: str) -> bool:
    """Whether the sandbox backend ``backend`` counts no tokens, and so holds a run to no
    per-trial cap: the OpenShell backend meters nothing."""
    return backend == "openshell"


def _cap_rule_words(rule: str) -> str:
    """How the rule ``rule`` counts a per-trial token cap, in words: the words this app keeps
    for a rule's name, and for any other name that it is no rule this app knows the words of —
    none are invented for it."""
    return _CAP_RULES.get(rule) or f"{rule} is not a token-cap rule this app knows the words of"


def _pct(value: float | None) -> str:
    return "none" if value is None else f"{100 * value:.1f}%"


def _interval(bounds: tuple[float, float] | None) -> str:
    return "none" if bounds is None else "[" + ", ".join(_pct(one) for one in bounds) + "]"


def _seconds(value: float | None) -> str:
    return "none" if value is None else f"{value:.1f} s"


def _measured(written: str) -> str:
    """An arm's seconds as the table of arms writes them: "not measured" where the report has
    none, which the writer above says as "none"."""
    return NOT_MEASURED if written == "none" else written


def _counted(value: float) -> str:
    """A mean of token counts, as a count with its thousands set off."""
    return f"{value:,.0f}"


def _run_row(t: Pen, store: EvalStore, run: EvalRun, drifting: set[str]) -> str:
    """One run of the runs table: when it was made, how it stands, each of its arms as a link
    to the comparison page with that arm chosen, how many trials it holds, and how far they
    got. A run that was set aside is greyed, under its badge and its line."""
    arms = ", ".join(
        f'<a href="{t(_chosen(f"{run.run_id}:{arm.arm_id}"))}">{t(arm.arm_id)} ({t(arm.model)})</a>'
        for arm in store.arms(run.run_id)
    )
    status = store.run_status(run.run_id)
    if run.run_id in drifting:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside these functions is as it was.
        from assay.web import eval_drift

        arms = f"{arms} {eval_drift.BADGE}"
    if run.baseline_json is not None:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside these functions is as it was.
        from assay.web import eval_extra

        arms = f"{arms} {eval_extra.BADGE_HUMAN}"
    if run.superseded:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside these functions is as it was.
        from assay.web import eval_extra

        return eval_extra.runs_row(
            t,
            run,
            created=_stamped(run.created_at),
            arms=arms,
            trials=t(str(sum(status.by_status.values()))),
            progress=_progress(t, status),
        )
    return _RUN_ROW.format(
        href=t(quote(run.run_id, safe="")),
        run=t(run.run_id),
        created=t(_stamped(run.created_at)),
        status=t(run.status),
        arms=arms,
        trials=t(sum(status.by_status.values())),
        progress=_progress(t, status),
    )


def _stamped(created: str) -> str:
    """When a run was made, to the minute, in UTC as the store stamps it."""
    return datetime.fromisoformat(created).strftime("%Y-%m-%d %H:%M")


def _chosen(arm: str) -> str:
    """The path of the comparison page with ``arm`` — a run's and an arm's id — chosen."""
    return f"/eval/compare?{urlencode({'arm': arm})}"


def _progress(t: Pen, status: RunStatus) -> str:
    """How far a run got, as a bar can show it: the trials that finished — their status is
    ``done``, whatever they ended in — over all the trials planned, beside the words that say
    how far it got, which are the bar's label and go through the pen like every value."""
    return _PROGRESS.format(
        done=status.by_status.get("done", 0),
        planned=sum(status.by_status.values()),
        words=t(_how_far(status)),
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
