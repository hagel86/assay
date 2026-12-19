"""The app's pages: plain HTML built from escaped text.

Each function returns the body of one page, never the page around it: the app sets the body
into :data:`LAYOUT`, under the nav every page shares (:meth:`Pen.nav`), and escapes the title
itself. Everything a body holds that came from a pull, a reviewer or a test run passes through
:class:`Pen` once, on its way into a template. The templates are plain strings with
``str.format`` placeholders; the script and the style sheet are files under ``static/``, so no
page needs an inline one and the content security policy allows none.
"""

from __future__ import annotations

import html
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urlencode

from assay.catalog.records import (
    LEAK_KINDS,
    AdmissionStatus,
    ReviewVerdict,
    StatementEdit,
    TaskRecord,
)
from assay.config.redact import scrub
from assay.eval.flags import MEANINGS as TRIAL_FLAGS
from assay.review.queue import HUMAN_BUCKETS, item_severity

STATUSES: tuple[str, ...] = tuple(status.value for status in AdmissionStatus)
# Each status, and every status at once, as a page says it in words
STATUS_WORDS: Mapping[str, str] = {
    "all": "All",
    **{one: one.replace("_", " ").capitalize() for one in STATUSES},
}
# What a badge may name after its group: a severity of COLLECTOR's 0-3 scale, an admission
# status, a leak flag, a flag of an eval trial. A value outside its group's list is a neutral
# badge, and a value's text is never part of a class.
SEVERITIES: tuple[str, ...] = tuple(str(one) for one in range(4))
LEAK_FLAGS: tuple[str, ...] = (*LEAK_KINDS, "html_comment", "unclosed_html_comment")
_KNOWN: Mapping[str, tuple[str, ...]] = {
    "severity": SEVERITIES,
    "status": STATUSES,
    "flag": LEAK_FLAGS,
    "trial_flag": tuple(TRIAL_FLAGS),
}
_BADGE = '<span class="badge badge-{group}-{suffix}">{text}</span>'

LAYOUT = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>assay review – {title}</title>
<link rel="stylesheet" href="/static/app.css">
<script src="/static/app.js" defer></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
{nav}<main id="main" tabindex="-1">
{body}
</main>
</body>
</html>
"""
_NAV = '<nav aria-label="Review app">\n{links}</nav>\n'
_TABLE = (
    '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="{name}-caption">\n'
    '<table class="{name}">\n<caption id="{name}-caption">{caption}</caption>\n'
)
_QUEUE_LINK = '<a href="/"{here}>Review</a>\n'
_EVAL_LINK = '<a href="{href}"{here}>Evals</a>\n'
_COMPARE_LINK = '<a href="/eval/compare"{here}>Compare</a>\n'
_TRENDS_LINK = '<a href="/eval/trends"{here}>Trends</a>\n'
_QUEUE = """<h1>Queue</h1>
<form method="get" action="/">
<p><label>Source <select name="source">
{sources}
</select></label>
<label>Status <select name="status">
{statuses}
</select></label>
<button type="submit">Show</button></p>
</form>
{chips}{table}<thead>
<tr>
<th>Task</th><th>Source</th><th>Severity</th><th>Leak flags</th><th>F2P</th><th>P2P</th>
<th>Merged</th></tr>
</thead>
<tbody>
{rows}
</tbody>
</table>
</div>
"""
_QUEUE_ROW = (
    '<tr><td><a href="/item/{href}">{task}</a></td><td>{source}</td><td>{severity}</td>'
    "<td>{flags}</td><td>{f2p}</td><td>{p2p}</td><td>{merged}</td></tr>\n"
)
_QUEUE_NONE = '<tr><td colspan="7">No items.</td></tr>\n'
# the statuses of the queue as chips — a list, and not a nav: the nav is the one way back
_CHIPS = '<ul class="chips" aria-label="Statuses">\n{items}</ul>\n'
_CHIP = '<li><a href="/?{query}"{current}>{said}</a></li>\n'
_CURRENT = ' aria-current="true"'
# the way on from an item to the next pending one
_NEXT = '<p class="next"><a href="/item/{href}">Next pending item</a></p>\n'
_NO_PENDING = '<p class="next">No pending items.</p>\n'
_OPTION = '<option value="{value}"{selected}>{text}</option>\n'
_HEAD = """<h1>{task}</h1>
<p>{status}, severity {severity}</p>
<p>source {source}, pull {pull}, merged {merged}</p>
"""
# a notice and an error are each a live region: the first is spoken as a status, the second —
# what the reviewer has to act on — as an alert
_NOTE = '<div role="{role}"><p class="{kind}">{text}</p></div>\n'
_ROLES: Mapping[str, str] = {"notice": "status", "error": "alert"}
_STATEMENT = """<section id="statement"><h2>Problem statement</h2>
<pre class="statement prose">{text}</pre>
{history}</section>
"""
_HISTORY = """<h3>Statement history</h3>
<ol class="history">
{edits}</ol>
"""
_EDIT = (
    "<li>{when} by {reviewer}: {reason}"
    ' <a href="/item/{href}/statement/{before}">the text before</a>,'
    ' <a href="/item/{href}/statement/{after}">the text after</a></li>\n'
)
_TESTS = """<section id="tests"><h2>Tests</h2>
<h3>Fail to pass ({f2p_count})</h3>{f2p}
<h3>Pass to pass ({p2p_count})</h3>{p2p}
<h3>Pruned by review</h3>{review_pruned}
<h3>Pruned as flaky</h3>{flake_pruned}
<h3>Excused at base</h3>{excused}
</section>
"""
_LIST = '<ul class="tests">{items}</ul>'
_ITEM = "<li>{item}</li>"
_NONE = "<p>none</p>"
_GATES = """<section id="gates"><h2>Gates</h2>
<dl class="gates">
<dt>G1 oracle</dt><dd>{g1}</dd>
<dt>G2 pre-fix failure</dt><dd>{g2}</dd>
<dt>G3 flake runs</dt><dd>{g3}</dd>
<dt>G4 exploit</dt><dd>{g4}</dd>
<dt>Redactions</dt><dd>{redactions}</dd>
</dl>
<p>leak flags: {flags}</p>
<p>leaked from the fix: {leaks}</p>
<p>statement: {statement}</p>
{inline}</section>
"""
# What a reviewer does with a gold patch that holds a test or a doctest (COLLECTOR 5.3),
# said on the page beside the paths.
_INLINE_CHECK = (
    "The validating tests may be the agent's to write: check that the statement or the"
    " brief says what they must check, or reject."
)
_VERDICTS = """<section id="verdicts"><h2>Verdicts</h2>
{verdicts}</section>
"""
_VERDICT_LIST = '<ol class="verdicts">\n{items}</ol>\n'
_VERDICT = "<li>{when} by {reviewer}: {verdict}{reasons}</li>\n"
_BRIEF = """<section id="brief"><h2>Requirements brief</h2>
<p>{brief}</p>
<p>Difficulty bucket: {bucket}</p></section>
"""
_PATCHES = """<section id="patches"><h2>Patches</h2>
<details open><summary>Test patch</summary><pre class="patch">{tests}</pre></details>
<details><summary>Gold patch</summary><pre class="patch">{gold}</pre></details>
</section>
"""
_DECISION = """<h1>{task}</h1>
<p>source {source}</p>
<section id="decision"><h2>Decision</h2>
<p>{outcome}, {code}, at {stage}</p>
{detail}{runs}</section>
"""
_RUN = """<details open><summary>{heading} ({size} B)</summary>
<pre class="log">{log}</pre></details>
"""
_RUN_KEPT = "<p>{heading}, no log is kept</p>\n"
_DETAIL = "<p>detail: {text}</p>\n"
_SAID = """<h1>{title}</h1>
<p>{text}</p>
"""
_ACTIONS = """<section id="actions"><h2>Actions</h2>
<form method="post" action="/item/{href}/approve">
<input type="hidden" name="csrf" value="{token}">
<p><label>Reviewer <input name="reviewer" value="{reviewer}" required></label></p>
<p><label>Bucket
<select name="bucket"><option value="">none</option>{buckets}</select></label></p>
<p><label>Requirements brief<br>
<textarea name="brief" rows="6" cols="80">{brief}</textarea></label></p>
<fieldset><legend>Prune fail-to-pass tests</legend>
{prunes}
<p><label>Why <input name="prune_reason" value="{prune_reason}"></label></p></fieldset>
<p><label><input type="checkbox" name="force" value="yes"{force}>
Approve as it is, past the brief's guardrail</label></p>
<p><button type="submit">Approve</button></p>
</form>
<form method="post" action="/item/{href}/reject">
<input type="hidden" name="csrf" value="{token}">
<p><label>Reviewer <input name="reviewer" value="{reviewer}" required></label></p>
<p><label>Reason<br><textarea name="reason" rows="3" cols="80">{reason}</textarea></label></p>
<p><button type="submit" class="danger">Reject</button></p>
</form>
<form method="post" action="/item/{href}/request-changes">
<input type="hidden" name="csrf" value="{token}">
<p><label>Reviewer <input name="reviewer" value="{reviewer}" required></label></p>
<p><label>Note<br><textarea name="note" rows="3" cols="80">{note}</textarea></label></p>
<p><button type="submit">Request changes</button></p>
</form>
</section>
"""
_BUCKET = '<option value="{bucket}"{selected}>{bucket}</option>\n'
_PRUNE = (
    '<p><label><input type="checkbox" name="prune" value="{test}"{checked}> {test}</label></p>\n'
)
RETIRE_HINT = '<section id="closed"><p>To change it, retire it and review it again.</p></section>\n'


class Pen:
    """Writes a value into a page: scrubbed of the credential values, then HTML-escaped. A page's
    pen also knows the way on from every page — the eval pages, when ``eval_runs`` is their
    path — and the path asked for, ``current``; it writes the nav that holds the first and
    marks the second."""

    def __init__(
        self, secrets: Sequence[str], *, eval_runs: str | None = None, current: str = ""
    ) -> None:
        self._secrets = tuple(secrets)
        self._eval_runs = eval_runs
        self._current = current

    def __call__(self, value: object) -> str:
        return html.escape(scrub(str(value), self._secrets), quote=True)

    def nav(self, *, mark: bool) -> str:
        """The nav every page opens with: the review queue, and the eval runs, the comparison
        of arms and the trends when there are eval pages to go to. With ``mark``, a link that
        opens the page asked for says so with ``aria-current="page"``, which is how a reader
        is told where they are; without it — the nav of a page that refuses what was asked —
        no link says so, as no page was given."""
        links = _QUEUE_LINK.format(here=self._mark("/") if mark else "")
        if self._eval_runs is not None:
            links += _EVAL_LINK.format(
                href=self(self._eval_runs), here=self._mark(self._eval_runs) if mark else ""
            )
            links += _COMPARE_LINK.format(here=self._mark("/eval/compare") if mark else "")
            links += _TRENDS_LINK.format(here=self._mark("/eval/trends") if mark else "")
        return _NAV.format(links=links)

    def _mark(self, href: str) -> str:
        """What a link to ``href`` says when the page asked for is that page, which is the same
        page with or without the slash it may end in."""
        if not self._current or self._current.rstrip("/") != href.rstrip("/"):
            return ""
        return ' aria-current="page"'


class Form:
    """The fields of a posted form: the first value of a name, or all of them."""

    def __init__(self, pairs: Sequence[tuple[str, str]]) -> None:
        self._pairs = tuple(pairs)

    def get(self, name: str) -> str:
        return next((value for key, value in self._pairs if key == name), "")

    def all(self, name: str) -> tuple[str, ...]:
        return tuple(value for key, value in self._pairs if key == name)


@dataclass(frozen=True)
class Response:
    """One answer of the app."""

    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    location: str | None = None
    # The methods the path answers, said with a 405.
    allow: str | None = None


def page(
    t: Pen, status: int, title: str, body: str, *, allow: str | None = None, mark: bool = True
) -> Response:
    """A page: ``body`` set into the layout under ``title``. With ``mark`` false its nav marks
    no link as the page the reader is on."""
    return Response(
        status,
        LAYOUT.format(title=t(title), nav=t.nav(mark=mark), body=body).encode("utf-8"),
        allow=allow,
    )


def said(t: Pen, status: int, title: str, text: str, *, allow: str | None = None) -> Response:
    """A page that says one thing and nothing of the catalog: a refusal, whose nav marks no
    page as the one the reader is on."""
    body = _SAID.format(title=t(title), text=t(text))
    return page(t, status, title, body, allow=allow, mark=False)


def json_answer(status: int, view: dict[str, object]) -> Response:
    """One JSON object, its keys sorted, as the script of a page reads it."""
    return Response(
        status,
        json.dumps(view, sort_keys=True).encode("utf-8"),
        "application/json; charset=utf-8",
    )


def item_href(task_id: str) -> str:
    """The item's path segment: its task id, escaped for a URL."""
    return quote(task_id, safe="")


def table_box(name: str, caption: str) -> str:
    """What a table opens with: its caption, and the box it scrolls in — a region a keyboard
    enters, named by the caption's ``id``. ``name`` is the table's own and tells the tables of a
    page apart; it is a word of the page's, as is ``caption``, which comes escaped when it was
    given."""
    return _TABLE.format(name=name, caption=caption)


def _listed(t: Pen, items: Sequence[object]) -> str:
    """The items as one list, or ``none``."""
    if not items:
        return _NONE
    return _LIST.format(items="".join(_ITEM.format(item=t(one)) for one in items))


def badge(t: Pen, group: Literal["severity", "status", "flag", "trial_flag"], value: object) -> str:
    """``value`` of a ``group`` — an item's severity, its admission status, one of its leak
    flags, a flag of an eval trial — as a badge: a span whose class names the group and, when
    the value is one the app knows, the value; any other value is ``neutral``. The class is
    looked up in the group's list and never built from the value; the value itself is shown
    as text, escaped."""
    text = str(value)
    suffix = text if text in _KNOWN[group] else "neutral"
    return _BADGE.format(group=group, suffix=suffix, text=t(value))


def _badges(t: Pen, flags: Sequence[str]) -> str:
    """Each leak flag as a badge, a space between; ``none`` where there is none."""
    return " ".join(badge(t, "flag", one) for one in flags) or "none"


def _option(t: Pen, value: str, text: str, chosen: str) -> str:
    return _OPTION.format(
        value=t(value), selected=" selected" if value == chosen else "", text=t(text)
    )


def queue_page(
    t: Pen,
    records: Sequence[TaskRecord],
    sources: Sequence[str],
    *,
    source: str,
    status: str,
    chips: str = "",
) -> str:
    """The queue: one row per record, the filters as they stand, and — where ``chips`` is
    given — the statuses as chips between the two."""
    rows = "".join(
        _QUEUE_ROW.format(
            href=t(item_href(record.task_id)),
            task=t(record.task_id),
            source=t(record.source.source_id),
            severity=badge(t, "severity", item_severity(record)),
            flags=_badges(t, record.gates.leak_flags),
            f2p=t(len(record.fail_to_pass)),
            p2p=t(len(record.pass_to_pass)),
            merged=t(record.source.merged_at.date().isoformat()),
        )
        for record in records
    )
    options = [_option(t, "", "every source", source)]
    options += [_option(t, one, one, source) for one in sources]
    statuses = [_option(t, "all", "every status", status)]
    statuses += [_option(t, one, one, status) for one in STATUSES]
    return _QUEUE.format(
        table=table_box("queue", f"{STATUS_WORDS[status]} items"),
        sources="".join(options),
        statuses="".join(statuses),
        chips=chips,
        rows=rows or _QUEUE_NONE,
    )


def status_chips(t: Pen, statuses: Sequence[str], current: str) -> str:
    """The statuses as chips, each a link to the queue read by it that says how many items
    stand under it — of the catalog's records, whose statuses are ``statuses``, one each — and
    one more for every status at once; the chip of ``current`` — the status the queue is read
    by — says it is current, as a chip may, and never as a page."""
    counts = dict.fromkeys(STATUSES, 0)  # every status is counted, those with no item as zero
    for one in statuses:
        counts[one] += 1
    said = [(one, counts[one]) for one in STATUSES] + [
        ("all", sum(counts[one] for one in STATUSES))
    ]
    return _CHIPS.format(
        items="".join(
            _CHIP.format(
                query=urlencode({"status": one}),
                current=_CURRENT if one == current else "",
                said=t(f"{STATUS_WORDS[one]} ({count})"),
            )
            for one, count in said
        )
    )


def item_page(
    t: Pen,
    record: TaskRecord,
    read: Callable[[str], str],
    verdicts: Sequence[ReviewVerdict],
    edits: Sequence[StatementEdit],
    note: tuple[str, str] | None = None,
    actions: str = "",
    *,
    nxt: str | None = None,
) -> str:
    """One item of the queue or of the catalog: all a reviewer reads before a verdict, then
    ``actions``. ``nxt``, by keyword, is the task id of the next pending item, the way on
    from this one; an empty string where none is left, which says so; and ``None``, where
    nothing is asked about it, says nothing."""
    href = t(item_href(record.task_id))
    gates = record.gates
    leaks = ", ".join(f"{one.kind} ({one.detail})" for one in record.statement_leaks)
    history = ""
    if edits:
        history = _HISTORY.format(
            edits="".join(
                _EDIT.format(
                    when=t(one.decided_at.isoformat()),
                    reviewer=t(one.reviewer),
                    reason=t(one.reason),
                    href=href,
                    before=t(one.old_ref),
                    after=t(one.new_ref),
                )
                for one in edits
            )
        )
    verdict_rows = "".join(
        _VERDICT.format(
            when=t(one.decided_at.isoformat()),
            reviewer=t(one.reviewer),
            verdict=t(one.verdict),
            reasons=t(f" — {'; '.join(one.reasons)}" if one.reasons else ""),
        )
        for one in verdicts
    )
    excused = [f"{one.test_id} ({one.package})" for one in record.excused_tests]
    inline = ""
    if record.inline_tests:
        inline = (
            f"<p>tests inside the gold patch: {t(', '.join(record.inline_tests))}</p>\n"
            f"<p>{t(_INLINE_CHECK)}</p>\n"
        )
    body = _HEAD.format(
        task=t(record.task_id),
        status=badge(t, "status", record.admission_status.value),
        severity=badge(t, "severity", item_severity(record)),
        source=t(record.source.source_id),
        pull=t(record.source.pull_id),
        merged=t(record.source.merged_at.date().isoformat()),
    )
    if note is not None:
        body += _NOTE.format(kind=t(note[0]), role=_ROLES[note[0]], text=t(note[1]))
    if nxt is not None:
        body += _NO_PENDING if nxt == "" else _NEXT.format(href=t(item_href(nxt)))
    body += _STATEMENT.format(text=t(read(record.problem_statement_ref)), history=history)
    body += _TESTS.format(
        f2p_count=t(len(record.fail_to_pass)),
        f2p=_listed(t, record.fail_to_pass),
        p2p_count=t(len(record.pass_to_pass)),
        p2p=_listed(t, record.pass_to_pass),
        review_pruned=_listed(t, record.review_pruned_tests),
        flake_pruned=_listed(t, record.flake_pruned_tests),
        excused=_listed(t, excused),
    )
    body += _GATES.format(
        g1=t("pass" if gates.g1_oracle else "fail"),
        g2=t("pass" if gates.g2_pre_fix_failure else "fail"),
        g3=t(gates.g3_flake_runs),
        g4=t(gates.g4_exploit),
        redactions=t(gates.redactions),
        flags=_badges(t, gates.leak_flags),
        leaks=t(leaks or "none"),
        statement=t(record.tracker.statement_source),
        inline=inline,
    )
    body += _VERDICTS.format(
        verdicts=_VERDICT_LIST.format(items=verdict_rows) if verdict_rows else _NONE
    )
    body += _BRIEF.format(
        brief=t(record.requirements_brief or "none"), bucket=t(record.difficulty.human_bucket)
    )
    body += _PATCHES.format(
        tests=t(read(record.test_patch_ref)), gold=t(read(record.gold_patch_ref))
    )
    return body + actions


def actions_block(t: Pen, record: TaskRecord, token: str, typed: Form) -> str:
    """The three verdicts as forms for a pending item, each carrying the token and what the
    reviewer has typed into it."""
    ticked = typed.all("prune")
    return _ACTIONS.format(
        href=t(item_href(record.task_id)),
        token=t(token),
        reviewer=t(typed.get("reviewer")),
        buckets="".join(
            _BUCKET.format(
                bucket=t(one), selected=" selected" if one == typed.get("bucket") else ""
            )
            for one in HUMAN_BUCKETS
        ),
        brief=t(typed.get("brief")),
        prunes="".join(
            _PRUNE.format(test=t(one), checked=" checked" if one in ticked else "")
            for one in record.fail_to_pass
        ),
        prune_reason=t(typed.get("prune_reason")),
        force=" checked" if typed.all("force") else "",
        reason=t(typed.get("reason")),
        note=t(typed.get("note")),
    )


def decision_page(t: Pen, decision: dict[str, object]) -> str:
    """A pull that earned no record: why, in one line, and what its test runs printed."""
    runs = decision["runs"]
    assert isinstance(runs, list)  # built by decision_view
    return _DECISION.format(
        task=t(decision["task_id"]),
        source=t(decision["source_id"]),
        outcome=t(decision["outcome"]),
        code=t(decision["code"]),
        stage=t(decision["stage"]),
        detail=_DETAIL.format(text=t(decision["detail"])) if decision["detail"] else "",
        runs="".join(_run_block(t, run) for run in runs),
    )


def _run_block(t: Pen, run: dict[str, object]) -> str:
    answered = "the runner raised" if run["exit_code"] is None else f"exit {run['exit_code']}"
    heading = f"{run['state']} run {run['run']}, {answered}"
    if run["log"] is None:
        return _RUN_KEPT.format(heading=t(heading))
    return _RUN.format(heading=t(heading), size=t(run["size"]), log=t(run["log"]))


HINT = "A hint, never a block: it says whether the draft shows the fix, and nothing more."
_EDITOR = """<section id="editor"><h2>Edit the statement</h2>
<p>The fail-to-pass tests a solver must pass from this text alone:<ul class="tests">{tests}</ul></p>
<form method="post" action="/item/{href}/statement">
<input type="hidden" name="csrf" value="{token}">
<p><label>Reviewer <input name="reviewer"{reviewer} required></label></p>
<p><label>Reason <input name="reason"{reason} required></label></p>
<div class="draft">
<p><label>Statement as it stands<br>
<textarea id="current" rows="16" cols="80" readonly>{statement}</textarea></label></p>
<p><label>Statement<br>
<textarea id="draft" name="text" rows="16" cols="80" required>{text}</textarea></label></p>
</div>
<p><button type="button" id="preview">Preview</button>
<button type="submit">Save statement</button></p>
</form>
<p id="preview-status" role="status"></p>
<p class="hint">{hint}</p>
<ul id="hints"></ul>
<pre id="diff"></pre>
</section>
"""
_VERSION = """<a href="/item/{href}">{task}</a>
<h1>{task}</h1>
<p>{said}</p>
<pre class="statement prose">{text}</pre>
<p><a href="/item/{href}">Back to the item</a></p>
"""


def _typed(t: Pen, form: Form, name: str) -> str:
    """The ``value`` attribute of an input a reviewer has typed into, or nothing."""
    typed = form.get(name)
    return f' value="{t(typed)}"' if typed else ""


def editor_block(t: Pen, record: TaskRecord, token: str, statement: str, typed: Form) -> str:
    """The statement editor of a pending item: the statement as it stands in a box of its own,
    the draft in the box beside it — what the reviewer has typed still in it — and where the
    preview is written."""
    return _EDITOR.format(
        tests="".join(_ITEM.format(item=t(one)) for one in record.fail_to_pass),
        href=t(item_href(record.task_id)),
        token=t(token),
        statement=t(statement),
        reviewer=_typed(t, typed, "reviewer"),
        reason=_typed(t, typed, "reason"),
        text=t(typed.get("text") or statement),
        hint=t(HINT),
    )


def version_page(t: Pen, task_id: str, said: str, text: str) -> str:
    """One text of an item's statement: which it is — under a crumb to the item — and the text."""
    return _VERSION.format(task=t(task_id), said=t(said), text=t(text), href=t(item_href(task_id)))
