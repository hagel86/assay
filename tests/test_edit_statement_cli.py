"""The two commands of a statement edit: `review edit-statement` and `review show-statement`.

The catalog is the one ``test_edit_statement`` builds, over a tmp dir named by a collector
YAML. Every command but one runs through ``assay.cli.main`` the way a user does; the text file
is read in this process under a C locale, because a mutation gate changes only the code a test
runs in its own process.
"""

from __future__ import annotations

import io
import json
import locale
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_edit_statement import (
    CLEAN,
    LEAKY,
    REASON,
    REVIEWER,
    TASK_ID,
    open_catalog,
    stored,
    text_of,
)
from test_review import write_config

from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect.record import canary_line
from assay.config import load_config
from assay.review import queue

ACCENTED = "Le relevé dit EXPIRÉ : une carte cadeau expirée est refusée sans remboursement."
UNKNOWN = "github:acme/payments-core:99"


def edit_command(config: Path, *options: str) -> list[str]:
    return [
        "review",
        "edit-statement",
        TASK_ID,
        "--config",
        str(config),
        "--reviewer",
        REVIEWER,
        "--reason",
        REASON,
        *options,
    ]


def show_command(config: Path, *options: str) -> list[str]:
    return ["review", "show-statement", TASK_ID, "--config", str(config), *options]


def statement_in(root: Path) -> str:
    with FileCatalog(root) as catalog:
        return text_of(catalog, stored(catalog))


# --- edit-statement --------------------------------------------------------------------------


def test_edit_statement_rewrites_the_text_and_says_how_the_item_now_stands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        old = stored(catalog).problem_statement_ref

    done = main(edit_command(config, "--text", CLEAN))

    assert done == 0
    assert capsys.readouterr().out == f"{TASK_ID}: statement edited, severity 1\n"
    with FileCatalog(tmp_path / "catalog") as catalog:
        after = stored(catalog)
        assert text_of(catalog, after) == f"{CLEAN}\n\n{canary_line(catalog.canary_id)}"
        (row,) = catalog.statement_edits(TASK_ID)
        assert (row.reviewer, row.reason, row.old_ref) == (REVIEWER, REASON, old)
        assert row.new_ref == after.problem_statement_ref
        # The instant is the command's own: aware, and now.
        assert abs((datetime.now(UTC) - row.decided_at).total_seconds()) < 60


def test_the_same_text_again_is_announced_as_unchanged_and_leaves_no_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass
    assert main(edit_command(config, "--text", CLEAN)) == 0
    capsys.readouterr()

    assert main(edit_command(config, "--text", CLEAN)) == 0

    assert capsys.readouterr().out == f"{TASK_ID}: statement unchanged, severity 1\n"
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert len(catalog.statement_edits(TASK_ID)) == 1


def test_the_text_is_read_from_a_file_as_utf_8_by_this_process_even_where_the_locale_is_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass
    config = load_config(str(config_path))
    text_file = tmp_path / "statement.md"
    text_file.write_text(ACCENTED, encoding="utf-8")
    own = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        done = queue.run_edit_statement(
            config, TASK_ID, reviewer=REVIEWER, reason=REASON, text_file=str(text_file)
        )
    finally:
        locale.setlocale(locale.LC_CTYPE, own)

    assert done == 0, capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert text_of(catalog, stored(catalog)) == (
            f"{ACCENTED}\n\n{canary_line(catalog.canary_id)}"
        )


def test_a_text_file_that_is_not_utf_8_is_refused_and_nothing_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass
    before = statement_in(tmp_path / "catalog")
    text_file = tmp_path / "statement.md"
    text_file.write_bytes(ACCENTED.encode("latin-1"))

    done = main(edit_command(config, "--text-file", str(text_file)))

    out = capsys.readouterr()
    assert done == 2, (done, out.out, out.err)
    assert out.err == (
        f"assay: cannot record an edit_statement for {TASK_ID}: text file {text_file} is not"
        " UTF-8\n"
    )
    assert statement_in(tmp_path / "catalog") == before


def test_the_text_is_read_from_the_standard_input_as_utf_8_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass
    # A text layer of another codec: the command must read the bytes, not the layer.
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(ACCENTED.encode("utf-8")), encoding="latin-1")
    )

    assert main(edit_command(config, "--stdin")) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert text_of(catalog, stored(catalog)) == (
            f"{ACCENTED}\n\n{canary_line(catalog.canary_id)}"
        )


@pytest.mark.parametrize(
    ("options", "complaint"),
    [
        ([], "one of the arguments --text --text-file --stdin is required"),
        (["--text", CLEAN, "--stdin"], "argument --stdin: not allowed with argument --text"),
        (
            ["--text", CLEAN, "--text-file", "elsewhere.md"],
            "argument --text-file: not allowed with argument --text",
        ),
    ],
    ids=["none", "text-and-stdin", "text-and-file"],
)
def test_the_text_is_given_in_exactly_one_way(
    options: list[str], complaint: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass

    with pytest.raises(SystemExit) as excinfo:
        main(edit_command(config, *options))

    assert excinfo.value.code == 1
    assert complaint in capsys.readouterr().err


BLANK = (
    f"cannot record an edit_statement for {TASK_ID}: say what the task asks, in one non-blank text"
)
NO_CANARY = (
    f"cannot edit the statement of {TASK_ID}: the stored statement carries no canary, so the"
    " record is damaged"
)


@pytest.mark.parametrize(
    ("how", "text", "message"),
    [
        pytest.param(
            "admitted",
            CLEAN,
            f"cannot edit the statement of {TASK_ID}: it is admitted, not pending_review",
            id="admitted",
        ),
        pytest.param("blank", "   ", BLANK, id="blank-text"),
        pytest.param("no-canary", CLEAN, NO_CANARY, id="no-canary"),
    ],
)
def test_a_refused_edit_prints_its_reason_on_stderr_exits_2_and_writes_nothing(
    how: str, text: str, message: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    if how == "admitted":
        with open_catalog(tmp_path / "catalog") as catalog:
            pending = stored(catalog)
            catalog.upsert_record(replace(pending, admission_status=AdmissionStatus.ADMITTED))
    else:
        with open_catalog(tmp_path / "catalog", with_canary=how != "no-canary"):
            pass
    before = statement_in(tmp_path / "catalog")

    done = main(edit_command(config, "--text", text))

    out = capsys.readouterr()
    assert done == 2, (done, out.out, out.err)
    assert out.err == f"assay: {message}\n"
    assert out.out == ""
    assert statement_in(tmp_path / "catalog") == before


# --- show-statement ----------------------------------------------------------------------------


def test_show_statement_prints_the_text_as_it_stands_and_original_the_first_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        first = text_of(catalog, stored(catalog))
    assert main(edit_command(config, "--text", "One.")) == 0
    assert main(edit_command(config, "--text", "Two.")) == 0
    capsys.readouterr()

    assert main(show_command(config)) == 0
    assert capsys.readouterr().out.startswith("Two.\n\n")
    assert main(show_command(config, "--original")) == 0
    assert capsys.readouterr().out == first + "\n"
    # Any text of the history reads by its ref: the first, by the ref the first edit replaced.
    with FileCatalog(tmp_path / "catalog") as catalog:
        old = catalog.statement_edits(TASK_ID)[0].old_ref
    assert main(show_command(config, "--ref", old)) == 0
    assert capsys.readouterr().out == first + "\n"


def test_original_is_the_text_as_it_stands_when_nothing_replaced_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        first = text_of(catalog, stored(catalog))

    assert main(show_command(config, "--original")) == 0

    assert capsys.readouterr().out == first + "\n"


def test_show_statement_prints_a_statement_that_carries_no_canary_as_it_stands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog", with_canary=False):
        pass

    assert main(show_command(config)) == 0

    assert capsys.readouterr().out == LEAKY + "\n"


def test_show_statement_of_an_unknown_item_says_so_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)

    done = main(["review", "show-statement", UNKNOWN, "--config", str(config)])

    out = capsys.readouterr()
    assert done == 1
    assert out.err == f"assay: no record is stored for {UNKNOWN}\n"
    assert out.out == ""


def test_a_statement_blob_that_no_longer_hashes_to_its_ref_is_refused_with_exit_4(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        ref = stored(catalog).problem_statement_ref
        (catalog.root / "blobs" / ref[7:9] / ref[7:]).write_bytes(b"z" * 40)

    done = main(show_command(config))

    out = capsys.readouterr()
    assert done == 4, (done, out.out, out.err)
    assert out.err.startswith(f"assay: blob {ref} is corrupt: its content hashes to sha256:")
    assert out.out == ""


def test_a_statement_blob_that_is_no_text_is_refused_with_exit_4_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog") as catalog:
        # Stored under its own digest, so the digest check passes it: only reading it as text
        # finds that it is none.
        unreadable = catalog.put_blob(b"\xff\xfe\x00garbage")
        catalog.upsert_record(replace(stored(catalog), problem_statement_ref=unreadable))

    try:
        done = main(show_command(config))
    except UnicodeDecodeError as error:
        pytest.fail(f"the command died on the statement: {error!r}")

    out = capsys.readouterr()
    assert done == 4, (done, out.out, out.err)
    assert out.err == f"assay: blob {unreadable} is not UTF-8 text\n"
    assert out.out == ""


# --- the queue's listing -----------------------------------------------------------------------


def test_review_list_json_carries_each_item_s_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with open_catalog(tmp_path / "catalog"):
        pass
    assert main(edit_command(config, "--text", CLEAN)) == 0
    capsys.readouterr()

    assert main(["review", "list", "--config", str(config), "--json"]) == 0

    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 1
    history = listed["items"][0].get("statement_history")
    assert history is not None and [one["reviewer"] for one in history] == [REVIEWER]
