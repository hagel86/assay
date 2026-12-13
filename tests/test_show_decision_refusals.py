"""What ``catalog show-decision`` refuses, and the decision page ``review show`` prints.

``assay catalog show-decision TASK_ID`` refuses a task id that is not UTF-8 text — one
line on stderr naming the id the way ``ascii()`` spells it, and exit 2 — and refuses a
``--state``/``--run`` filter that matches none of the decision's kept runs, naming the run
and the task it was asked for. With neither ``--log`` nor ``--json`` it prints the plain
lines and none of what the runs printed. ``assay review show TASK_ID`` says the same
decision for a pull that earned no record: the plain lines until ``log`` is handed in, the
one JSON object when ``as_json`` is.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_decision_logs import DETAIL, TASK_ID, _config_with_a_decision

from assay.catalog.cli import run_show_decision
from assay.collect.runlog import SETUP_FAILED
from assay.config.loader import load_config
from assay.review import queue

RUNS_LINE = "runs: A run 1 exit 0 (8 B); B run 1 exit 1 (10 B); B run 2 exit 137 (11 B)"
# A task id carrying a lone surrogate: bytes no UTF-8 decode could read, so SQLite could
# never bind it and the command refuses it before the store is opened.
NOT_TEXT = "github:acme/widget:\udcff"


def test_show_decision_with_no_flags_prints_the_plain_lines_and_none_of_the_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Asked for neither ``--log`` nor ``--json``, the command prints the three plain
    lines — not what each run printed, and not a JSON object."""
    config = load_config(_config_with_a_decision(tmp_path))

    assert run_show_decision(config, TASK_ID) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"{TASK_ID}: rejected, setup_failed, at validate",
        f"detail: {DETAIL}",
        RUNS_LINE,
    ]


def test_a_task_id_that_is_not_utf8_text_is_refused_on_stderr_naming_it_with_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal is one line on stderr, naming the id as ``ascii()`` spells it; nothing
    goes to stdout, and the answer is 2, the usage-error code."""
    config = load_config(_config_with_a_decision(tmp_path))

    assert run_show_decision(config, NOT_TEXT) == 2

    said = capsys.readouterr()
    assert said.out == "", said.out
    assert said.err == (
        f"assay: catalog show-decision: task id {ascii(NOT_TEXT)} is not UTF-8 text\n"
    ), said.err


def test_a_filter_matching_no_run_names_the_task_and_the_run_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``--run`` no kept run answers names the run and the task it was asked for — not
    some stand-in for the task — and the answer is 1."""
    config = load_config(_config_with_a_decision(tmp_path))

    assert run_show_decision(config, TASK_ID, run=9) == 1

    assert capsys.readouterr().err == f"assay: no run 9 is kept for {TASK_ID}\n"


def test_review_show_of_a_decision_prints_the_plain_lines_until_the_log_is_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``review show`` of a pull that earned no record says the decision in the plain
    lines, and none of what its runs printed — that waits for ``log``."""
    config = load_config(_config_with_a_decision(tmp_path))

    assert queue.run_show(config, TASK_ID) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"{TASK_ID}: rejected, setup_failed, at validate",
        f"detail: {DETAIL}",
        RUNS_LINE,
    ]


def test_review_show_of_a_decision_as_json_prints_the_decision_object(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``review show`` with ``as_json`` prints the decision view as one JSON object: the
    flag is handed on to the printing, and with no ``log`` a run names its blob alone."""
    config = load_config(_config_with_a_decision(tmp_path))

    assert queue.run_show(config, TASK_ID, as_json=True, log=False) == 0

    view = json.loads(capsys.readouterr().out)
    assert (view["outcome"], view["code"], view["stage"]) == (
        "rejected",
        SETUP_FAILED,
        "validate",
    ), view
    assert view["detail"] == DETAIL, view
    assert [(run["state"], run["run"], run["exit_code"]) for run in view["runs"]] == [
        ("A", 1, 0),
        ("B", 1, 1),
        ("B", 2, 137),
    ], view["runs"]
    assert "log" not in view["runs"][0], view["runs"][0]
