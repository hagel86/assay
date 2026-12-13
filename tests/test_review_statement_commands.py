"""What only the statement commands' own defaults and their config's secrets reach.

``test_edit_statement.py`` holds the edit's rules and ``test_edit_statement_cli.py`` the
commands the way a user runs them; the CLI passes every flag of these two commands
explicitly, so the defaults of the two ``run_*`` functions are pinned here by calling them
with none: no statement given at all, and neither ``--original`` nor ``--ref``. The
scrubbing of the credentials the command's config resolves from the environment, and the
flags a restated statement carries, are pinned here too.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest
from test_collect_cli import source_entry
from test_edit_statement import (
    CLEAN,
    REASON,
    REVIEWER,
    TASK_ID,
    blob_files,
    open_catalog,
    stored,
    text_of,
)
from test_review import write_config

from assay.catalog.store import FileCatalog
from assay.collect.record import canary_line, restated_statement
from assay.config import load_config
from assay.review import queue
from assay.review.errors import ReviewError

SECRET = "ghp_0123456789abcdef0123456789abcdef"  # made up: no real credential has this shape


class _PipedStdin:
    """A standard input whose byte layer holds what a pipe would have delivered."""

    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


# --- edit-statement: the statement given in none of the three ways -------------------------------


def test_the_command_with_the_statement_in_no_way_refuses_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = load_config(str(write_config(tmp_path)))
    monkeypatch.setattr(sys, "stdin", _PipedStdin(b"smuggled in over the standard input"))
    with open_catalog(tmp_path / "catalog") as catalog:
        before = stored(catalog)
        files = blob_files(catalog)

    with pytest.raises(ReviewError) as excinfo:
        queue.run_edit_statement(config, TASK_ID, reviewer=REVIEWER, reason=REASON)

    assert type(excinfo.value) is ReviewError
    assert str(excinfo.value) == (
        f"cannot record an edit_statement for {TASK_ID}: say what the task asks, in one"
        " non-blank text"
    )
    assert capsys.readouterr().out == ""
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert stored(catalog) == before
        assert catalog.statement_edits(TASK_ID) == ()
        assert blob_files(catalog) == files


# --- edit-statement: the config's own secrets ----------------------------------------------------


def test_the_command_scrubs_the_secrets_its_config_resolves_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(
        tmp_path,
        sources=[
            source_entry(
                "a",
                "acme/payments-core",
                auth={"method": "token", "token_env": "ASSAY_TEST_TOKEN"},
            )
        ],
    )
    monkeypatch.setenv("ASSAY_TEST_TOKEN", SECRET)
    with open_catalog(tmp_path / "catalog"):
        pass

    done = queue.run_edit_statement(
        load_config(str(config_path)),
        TASK_ID,
        reviewer=REVIEWER,
        reason=f"the old text held {SECRET}",
        text=f"Call _drain_queue with {SECRET}.",
    )

    assert done == 0, capsys.readouterr()
    with FileCatalog(tmp_path / "catalog") as catalog:
        statement = text_of(catalog, stored(catalog))
        (row,) = catalog.statement_edits(TASK_ID)
    assert SECRET not in statement, statement
    assert "***" in statement, statement
    assert row.reason == "the old text held ***", row.reason


# --- show-statement: which text, when no flag names one ------------------------------------------


def test_show_statement_prints_the_statement_as_it_stands_unless_a_flag_names_which(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        first = text_of(catalog, stored(catalog))
        canary = canary_line(catalog.canary_id)
    config = load_config(str(config_path))
    assert (
        queue.run_edit_statement(config, TASK_ID, reviewer=REVIEWER, reason=REASON, text=CLEAN) == 0
    )
    capsys.readouterr()

    assert queue.run_show_statement(config, TASK_ID) == 0

    assert capsys.readouterr().out == f"{CLEAN}\n\n{canary}\n"

    assert queue.run_show_statement(config, TASK_ID, original=True) == 0
    assert capsys.readouterr().out == first + "\n"


# --- a restated statement's flags ----------------------------------------------------------------


def test_a_restated_statement_flags_only_the_comments_of_the_text_itself() -> None:
    own = canary_line("0f")
    assert restated_statement("Do the thing.", "0f") == (f"Do the thing.\n\n{own}", ())
    assert restated_statement("<!-- a note -->\nDo the thing.", "0f") == (
        f"Do the thing.\n\n{own}",
        ("html_comment",),
    )
    assert restated_statement("Do the thing.\n<!-- the rest goes too", "0f") == (
        f"Do the thing.\n\n{own}",
        ("html_comment", "unclosed_html_comment"),
    )
