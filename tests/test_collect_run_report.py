"""The report ``collect status`` prints and the run id it names a journal by.

``_print_report`` is the human half of ``collect status`` (the ``--json`` half is the
funnel mapping itself, pinned in ``test_collect_journal``); ``_journal_run_id`` is which
run a journal says it is. Both are driven here directly — a change must run in this
process to be seen — and one test drives ``collect status`` itself, the way the CLI
calls them, after a real run left a journal behind.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_collect_cli import fake_providers, gated_source, source_entry, write_config
from test_collect_journal import journal_of

from assay.cli import main
from assay.collect.journal import funnel
from assay.collect.run import _journal_run_id, _print_report

# --- the run id a journal names ------------------------------------------------------------------


def test_the_run_id_the_journal_start_line_names_wins_over_the_file_s_stem() -> None:
    # Status names the run the journal recorded, not the file it was found under: a
    # journal read from a renamed or copied stem still reports the run id its own
    # start line carries.
    events: list[dict[str, object]] = [
        {
            "kind": "run_start",
            "ts": "2026-12-01T10:00:00+00:00",
            "run_id": "assay-journal",
            "config_hash": "sha256:aa",
            "sources": ["a"],
            "credentials": [],
        },
        {"kind": "page", "source": "a", "page": 0, "pulls": 1, "cursor": None},
    ]

    assert _journal_run_id(events, "assay-renamed") == "assay-journal", events


def test_a_resumed_line_names_the_run_too() -> None:
    # A resume appends its own line to the run's journal; that line names the run just
    # as the start line does, so a journal holding only it is still the run's.
    events: list[dict[str, object]] = [{"kind": "resumed", "run_id": "assay-resumed"}]

    assert _journal_run_id(events, "assay-other") == "assay-resumed", events


def test_a_start_line_whose_run_id_is_no_text_is_passed_over() -> None:
    # A run_id that is not a string — a damaged line — is no name to report; the next
    # start or resume line that does name one wins.
    events: list[dict[str, object]] = [
        {"kind": "run_start", "run_id": None},
        {"kind": "resumed", "run_id": "assay-late"},
    ]

    assert _journal_run_id(events, "assay-stem") == "assay-late", events


def test_a_journal_with_no_start_line_is_named_by_its_file() -> None:
    # No start or resume line at all — a headless tail of a journal, or an empty one —
    # leaves the file's own name as the run id.
    tail: list[dict[str, object]] = [{"kind": "page", "source": "a", "page": 0, "pulls": 1}]
    assert _journal_run_id(tail, "assay-onlyfile") == "assay-onlyfile", tail
    nothing: list[dict[str, object]] = []
    assert _journal_run_id(nothing, "assay-empty") == "assay-empty"


# --- the human report ----------------------------------------------------------------------------


def _finished_two_source_report() -> dict[str, object]:
    """A finished run's funnel report over two sources, built by the real funnel: b
    (admitted, one skipped) was listed and journaled before a (rejected, aborted)."""
    events: list[dict[str, object]] = [
        {
            "kind": "run_start",
            "ts": "2026-12-01T10:00:00+00:00",
            "run_id": "assay-x",
            "config_hash": "sha256:aa",
            "sources": ["b", "a"],
            "credentials": [],
        },
        {"kind": "page", "source": "b", "page": 0, "pulls": 2, "cursor": None},
        {"kind": "candidate_started", "source": "b", "task_id": "t1", "pull": 1},
        {
            "kind": "candidate_finished",
            "source": "b",
            "task_id": "t1",
            "outcome": "admitted",
            "code": None,
            "stage": None,
        },
        {"kind": "candidate_started", "source": "b", "task_id": "t2", "pull": 2},
        {
            "kind": "candidate_finished",
            "source": "b",
            "task_id": "t2",
            "outcome": "skipped",
            "code": "merge_target",
            "stage": "gate",
        },
        {"kind": "page", "source": "a", "page": 0, "pulls": 1, "cursor": None},
        {"kind": "candidate_started", "source": "a", "task_id": "t3", "pull": 3},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t3",
            "outcome": "rejected",
            "code": "flaky",
            "stage": "validate",
        },
        {"kind": "source_aborted", "source": "a", "class": "rate_limit"},
        {"kind": "run_end", "ts": "2026-12-01T10:05:00+00:00", "state": "finished"},
    ]
    return funnel(events, run_id="assay-x", live_holder=None)


def test_the_report_prints_the_run_its_times_its_digest_and_each_source_s_funnel(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The human form is one line per fact: the run and its state, started and ended on
    one line, the config digest, one counts line per source in name order, the total."""
    _print_report(_finished_two_source_report())

    out = capsys.readouterr().out
    assert out == (
        "run assay-x: finished\n"
        "started 2026-12-01T10:00:00+00:00, ended 2026-12-01T10:05:00+00:00\n"
        "config sha256:aa\n"
        "a: listed 1, candidates 1, admitted 0, review 0, rejected 1, duplicate 0,"
        " skipped 0, aborted 1\n"
        "b: listed 2, candidates 2, admitted 1, review 0, rejected 0, duplicate 0,"
        " skipped 1 (merge_target 1), aborted 0\n"
        "total: listed 3, candidates 3, admitted 1, review 0, rejected 1, duplicate 0,"
        " skipped 1 (merge_target 1), aborted 1\n"
    ), out


def test_a_run_with_no_end_line_prints_its_start_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A run whose journal holds no run_end — interrupted, or still running — has no end
    # to report: the started line stands without any `ended` on it.
    events: list[dict[str, object]] = [
        {
            "kind": "run_start",
            "ts": "2026-12-01T10:00:00+00:00",
            "run_id": "assay-open",
            "config_hash": "sha256:bb",
            "sources": ["a"],
            "credentials": [],
        },
    ]
    _print_report(funnel(events, run_id="assay-open", live_holder=None))

    out = capsys.readouterr().out
    assert out == (
        "run assay-open: interrupted\n"
        "started 2026-12-01T10:00:00+00:00\n"
        "config sha256:bb\n"
        "a: listed 0, candidates 0, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 0, aborted 0\n"
        "total: listed 0, candidates 0, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 0, aborted 0\n"
    ), out


def test_a_report_without_a_start_prints_the_run_line_and_the_total_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # No start line in the events: no time line, no digest, no source lines — the run's
    # line and the empty total are all there is.
    _print_report(funnel([], run_id="assay-bare", live_holder=None))

    out = capsys.readouterr().out
    assert out == (
        "run assay-bare: interrupted\n"
        "total: listed 0, candidates 0, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 0, aborted 0\n"
    ), out


# --- collect status prints that report ------------------------------------------------------------


def test_collect_status_prints_the_journal_s_report_as_those_plain_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The wiring end to end: after a real run, `collect status` prints the human form —
    # the run line, the times on one line, the digest, the source's funnel, the total —
    # and names the run the journal records.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()
    run_id = journal_of(tmp_path).stem

    assert main(["collect", "status", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    lines = out.splitlines()
    counts = (
        "listed 1, candidates 1, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 1 (merge_target 1), aborted 0"
    )
    assert lines[0] == f"run {run_id}: finished", lines
    started = lines[1]
    assert started.startswith("started "), lines
    assert ", ended " in started, lines  # the run ended: both times on one line
    assert lines[2].startswith("config sha256:"), lines
    assert lines[3] == f"a: {counts}", lines
    assert lines[4] == f"total: {counts}", lines
