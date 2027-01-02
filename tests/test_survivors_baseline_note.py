"""The survivors the mutation gate named in the baseline note, closed one by one.

A baseline run's page opens with the piece `baseline_note` renders: the refusal card
where the blob the run carries is no record the reader takes, and the record's facts
where it does — with the fallbacks where the recorder left the by-line and the instant
out. Beside, the two lines a text report prints where a scorecard was asked for and no
baseline stands: a human run says it is the baseline itself, an agent run says none of
its task set is recorded. The records are built to pass the reader `read_record` (a
label that is a string, two counts that are ints), so a default beside a key the reader
always requires is never read and is recorded equivalent, not pinned.
"""

from __future__ import annotations

import json

from assay.eval.report import Report, Scorecard, render_text
from assay.eval.store import EvalRun
from assay.web.eval_extra import baseline_note
from assay.web.pages import Pen

_T = Pen(())  # no credential values: the piece only escapes here

_NOW = "2026-12-19T09:00:00+00:00"
_TASKS = "sha256:" + "b" * 64
_PROMPT = "sha256:" + "c" * 64


def _run(baseline_json: str | None) -> EvalRun:
    """A human run of the store's own shape, carrying the baseline blob given."""
    return EvalRun(
        run_id="run-1",
        created_at=_NOW,
        finished_at=None,
        status="finished",
        config_hash="sha256:" + "a" * 64,
        config_blob="sha256:" + "a" * 64,
        task_set_hash=_TASKS,
        prompt_hash=_PROMPT,
        seed=11,
        sandbox_backend="human",
        budget_json="{}",
        assay_version="0.1.0",
        baseline_json=baseline_json,
    )


_REFUSAL = (
    '<p class="warning">This run is a human baseline.</p>\n'
    "<p class=\"note\">The record of run 'run-1' cannot be read as a baseline.</p>\n"
)


def test_a_refused_blob_renders_the_refusal_card_whole() -> None:
    """A blob the reader refuses — a string that is no JSON, a list, an object with no
    label — renders the card and nothing else: the warning that the run is a human
    baseline, then the note naming the run, the two lines exactly as spelled.

    Kills assay.web.eval_extra.x_baseline_note__mutmut_6 (the warning wrapped in XX),
    _7 and _8 (the warning recased), _9 (the run named None), _10 (the note's tail
    wrapped in XX) and _11 (the note's tail recased).
    """
    for blob in ("not json", "[]", '{"tasks": 2, "passed": 1}'):
        assert baseline_note(_T, _run(blob), ()) == _REFUSAL


def test_a_record_that_misses_its_recorder_or_its_instant_renders_the_refusal_card() -> None:
    """A record the reader takes carries its recorder and its instant: one that misses
    either is refused by the reader, and the piece renders the refusal card naming the
    run — not the facts with an empty instant, which said nothing of the miss."""
    bare = _run(json.dumps({"label": "x", "tasks": 2, "passed": 1}))
    assert baseline_note(_T, bare, ()) == _REFUSAL


def test_a_record_taken_renders_its_facts_and_their_fallbacks() -> None:
    """A record the reader takes renders the warning and the facts: label, recorder,
    instant, the two counts, each as the record holds it. Where the record names no
    recorder — the none the recorder writes when nobody is named — the note says
    nobody recorded it, and the instant stands as the record holds it.

    Kills assay.web.eval_extra.x_baseline_note__mutmut_42 (the fallback wrapped in
    XX) and _43 (the fallback recased) — the fallbacks only a record that names no
    recorder reaches — and, with the record above, _44 (the instant read as None),
    _45 (the instant's key as XXatXX) and _46 (the key recased)."""
    whole = _run(
        json.dumps({"label": "a person", "by": "hana", "at": _NOW, "tasks": 2, "passed": 1})
    )
    assert baseline_note(_T, whole, ()) == (
        '<p class="warning">This run is a human baseline.</p>\n'
        "<dl>\n"
        "<dt>Label</dt><dd>a person</dd>\n"
        "<dt>Recorded by</dt><dd>hana</dd>\n"
        f"<dt>Recorded at</dt><dd>{_NOW}</dd>\n"
        "<dt>Tasks</dt><dd>2</dd>\n"
        "<dt>Passed</dt><dd>1</dd>\n"
        "</dl>\n"
    )
    bare = _run(json.dumps({"label": "a person", "by": None, "at": _NOW, "tasks": 2, "passed": 1}))
    assert baseline_note(_T, bare, ()) == (
        '<p class="warning">This run is a human baseline.</p>\n'
        "<dl>\n"
        "<dt>Label</dt><dd>a person</dd>\n"
        "<dt>Recorded by</dt><dd>nobody recorded</dd>\n"
        f"<dt>Recorded at</dt><dd>{_NOW}</dd>\n"
        "<dt>Tasks</dt><dd>2</dd>\n"
        "<dt>Passed</dt><dd>1</dd>\n"
        "</dl>\n"
    )


def _report(backend: str, scorecard: Scorecard) -> Report:
    """A report of the shape `render_text` reads, with the backend and scorecard given."""
    return Report(
        run_id="run-1",
        status="finished",
        task_set_hash=_TASKS,
        prompt_hash=_PROMPT,
        seed=11,
        sandbox_backend=backend,
        max_excluded_share=0.1,
        incomplete=False,
        unreliable=False,
        arms=(),
        scorecard=scorecard,
    )


def _head(backend: str) -> tuple[str, ...]:
    """The head lines a report of these facts opens with."""
    return (
        "run_id: run-1  status: finished",
        f"sandbox_backend: {backend}  seed: 11",
        f"task_set_hash: {_TASKS}",
        f"prompt_hash: {_PROMPT}",
        "setup_hash: not recorded",
        "note: intervals describe this task set (1-3 repositories), not all code.",
        "",
    )


def _lines(*lines: str) -> str:
    """A report's text as its lines, each ending in one newline and the last in one."""
    return "\n".join(lines) + "\n"


def test_a_human_run_asked_for_a_baseline_says_itself_the_baseline() -> None:
    """A human run whose scorecard was asked for, with no baseline recorded under it,
    says the run itself is the baseline and no comparison stands. The line whole, on the
    human backend.

    Kills assay.eval.report.x_render_text__mutmut_108 and _109 (the backend compared to
    something else, so the agent's line is printed instead), _111 (the line wrapped in
    XX) and _112 (the line recased).
    """
    assert render_text(_report("human", Scorecard(None, True, ()))) == _lines(
        *_head("human"),
        "Scorecard",
        "  this run is a baseline: no comparison",
    )


def test_an_agent_run_asked_for_a_baseline_says_none_is_recorded() -> None:
    """An agent run whose scorecard was asked for, with no baseline of the same task set
    recorded, says so. The line whole, on a backend that is not the human's; the human
    run beside it above is what tells the backend comparison apart.
    """
    assert render_text(_report("docker", Scorecard(None, True, ()))) == _lines(
        *_head("docker"),
        "Scorecard",
        "  no baseline of the same task set is recorded",
    )
