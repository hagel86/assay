"""The config a command was given, the lines a refused config prints, and `--force`'s help.

`_given_config` answers the config file as the command was handed it — a collect's first of
several, None when none was — and `_config_error` prints every problem of a config the
command cannot use as ``assay: <file>: <key path>: <message>`` on stderr, naming the file
the command was given when the problem was found only after the loading. The help of
`assay review approve`'s `--force` is behaviour too: its own entry, asked of the real CLI,
says what the flag does.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from test_cli_collect_and_review_arguments import _entry, _help_screen
from test_source_cli import feed_stdin, write_config

from assay.cli import _given_config, main

# --- the config the command was given -------------------------------------------------------------

# (the value `args.config` carries, the answer `_given_config` must give)
GIVEN_ROWS: list[tuple[object, str | None]] = [
    ("collector.yaml", "collector.yaml"),
    (["cats/assay.yaml", "dogs/assay.yaml"], "cats/assay.yaml"),
    ([], None),
    (None, None),
]
GIVEN_IDS = ["one file", "the first of several", "an empty list", "nothing given"]


@pytest.mark.parametrize(("config", "expected"), GIVEN_ROWS, ids=GIVEN_IDS)
def test_the_config_given_is_answered_as_the_command_was_given_it(
    config: object, expected: str | None
) -> None:
    """The config comes back as the command was given it: a collect's first of several,
    and None when the command was given no config at all."""
    assert _given_config(argparse.Namespace(config=config)) == expected, (config, expected)


# --- the line a config refused after the loading prints -------------------------------------------


def test_a_problem_found_after_the_loading_names_the_config_the_command_was_given(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`source add` over an empty stdin is refused by a rule that runs after the loading,
    whose error carries no file of its own: the one `assay:` line names the config as the
    command was given it, on stderr alone, and the command exits 1."""
    config = write_config(tmp_path, [])
    feed_stdin(monkeypatch, "")

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err.splitlines() == [f"assay: {config}: no entry given: stdin was empty"], out.err
    assert out.out == "", out.out


# --- the help entry of review approve's --force ---------------------------------------------------


def test_the_force_flag_of_review_approve_says_what_it_does_in_its_own_entry(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--force`'s own help entry is the flag and its words, and no metavar: it takes no
    value."""
    entry = _entry(_help_screen(capsys, monkeypatch, ["review", "approve"]), "--force")
    assert entry == (
        "--force approve a brief the guardrails refuse (too short, or a placeholder);"
        " the audit row says so"
    ), entry
