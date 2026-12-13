"""The argument wiring of `assay review show-statement`.

The help of every option and subcommand is behaviour: each entry is asked for
from the real CLI (`main([... , "--help"])`, which must exit 0) and asserted on
its own lines only — the metavar the option shows and the phrases of its help —
never on a whole help block. What `main` hands `run_show_statement` is asserted
with the doubles `test_cli_main_dispatch` injects, and the parser's refusals on
the exact usage error it prints, at exit 1.

The `--stdin` row is edit-statement's: the parser line that spells it sits just
above `show-statement`'s block, and that line's mutants came with this range.
"""

from __future__ import annotations

import pytest
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word
from test_cli_main_dispatch import _CONFIG, _fake_loaders, _Handled, _recorder

from assay import cli

# One row per option and subcommand: the --help that is asked, the token whose
# own entry is asserted on, the metavar the entry must show (None for a
# store_true flag; a positional's entry is its metavar), and phrases of the
# entry's help.
HELP_ROWS: list[tuple[list[str], str, str | None, tuple[str, ...]]] = [
    (
        ["review", "--help"],
        "show-statement",
        None,
        ("print an item's problem statement: as it stands, as it first was, or by its ref",),
    ),
    (["review", "show-statement", "--help"], "TASK_ID", "TASK_ID", ()),
    (["review", "show-statement", "--help"], "--config", "FILE", ("the collector YAML",)),
    (
        ["review", "show-statement", "--help"],
        "--original",
        None,
        ("the text the first edit replaced; with no edit, the statement as it stands",),
    ),
    (
        ["review", "show-statement", "--help"],
        "--ref",
        "REF",
        ("print the statement blob REF names: any text of the history",),
    ),
    (
        ["review", "edit-statement", "--help"],
        "--stdin",
        None,
        ("read the new statement from the standard input",),
    ),
]

HELP_IDS = [
    f"{'-'.join(argv[:-1]) or 'assay'}-{token.lstrip('-')}" for argv, token, _, _ in HELP_ROWS
]

# Each shape of the question and what the runner must be told was asked.
WHICH_TEXT_ROWS: list[tuple[list[str], dict[str, object]]] = [
    ([], {"original": False, "ref": None}),
    (["--original"], {"original": True, "ref": None}),
    (["--ref", "sha256:" + "a1b2" * 16], {"original": False, "ref": "sha256:" + "a1b2" * 16}),
]

# An invocation the parser refuses, and the one error line it must end on.
REFUSAL_ROWS: list[tuple[list[str], str]] = [
    (
        ["review", "show-statement", "github:acme/payments-core:4821"],
        "assay review show-statement: error: the following arguments are required: --config",
    ),
    (
        ["review", "show-statement"],
        "assay review show-statement: error: the following arguments are required:"
        " TASK_ID, --config",
    ),
    (
        [
            "review",
            "show-statement",
            "github:acme/payments-core:4821",
            "--config",
            "collector.yaml",
            "--original",
            "--ref",
            "sha256:" + "a1b2" * 16,
        ],
        "assay review show-statement: error: argument --ref: not allowed with argument --original",
    ),
]

REFUSAL_IDS = ["no-config", "no-item", "original-and-ref"]


@pytest.mark.parametrize(("argv", "token", "metavar", "phrases"), HELP_ROWS, ids=HELP_IDS)
def test_the_help_entry_of_every_show_statement_option_carries_its_metavar_and_phrases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    token: str,
    metavar: str | None,
    phrases: tuple[str, ...],
) -> None:
    """Each option's own help entry shows its metavar and says what it does: the
    metavar as the entry spells it (`--config FILE`), the help's own words."""
    entry = _entry(_help_text(capsys, argv), token)
    if metavar is not None:
        wanted = f"{token} {metavar}" if token.startswith("-") else metavar
        assert _word(entry, wanted), (
            f"the help entry of {token} does not show {wanted!r}: {entry!r}"
        )
    for phrase in phrases:
        assert _word(entry, phrase), f"the help entry of {token} does not say {phrase!r}: {entry!r}"


@pytest.mark.parametrize(
    ("options", "expected"), WHICH_TEXT_ROWS, ids=["as-it-stands", "original", "by-ref"]
)
def test_show_statement_hands_the_item_and_which_text_it_was_asked_for_to_the_runner(
    monkeypatch: pytest.MonkeyPatch, options: list[str], expected: dict[str, object]
) -> None:
    """The item's id goes positionally after the config and the chosen text under
    its own keyword; with no choice given, the runner is told the statement as it
    stands."""
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_show_statement", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "show-statement",
            "github:acme/payments-core:4824",
            "--config",
            "c.yaml",
            *options,
        ]
    )

    assert rc == 0
    assert handled == [((_CONFIG, "github:acme/payments-core:4824"), expected)], handled


@pytest.mark.parametrize(("argv", "refusal"), REFUSAL_ROWS, ids=REFUSAL_IDS)
def test_show_statement_refuses_these_inputs_with_the_parser_s_own_error_line(
    capsys: pytest.CaptureFixture[str], argv: list[str], refusal: str
) -> None:
    """An invocation the parser refuses prints its usage, then the one error line
    naming what is missing or conflicting, at exit 1 — and nothing on stdout."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    out = capsys.readouterr()

    assert excinfo.value.code == 1, f"assay {' '.join(argv)} was not refused at exit 1"
    lines = out.err.splitlines()
    assert lines[0].startswith("usage: assay review show-statement"), out.err
    assert lines[-1] == refusal, out.err
    assert out.out == "", out.out
