"""The argument wiring of `assay review edit-statement`.

The help of the subcommand and of every option is behaviour: each entry is asked
for from the real CLI (`main([... , "--help"])`, which must exit 0) and asserted
on its own lines only — the metavar the entry shows and the phrases of its help —
never on a whole help block. The required options and the required choice of one
text source are asserted on the usage errors the parser refuses with: exit 1 and
the exact complaint on stderr, with `run_edit_statement` never called.
"""

from __future__ import annotations

import pytest
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word
from test_cli_main_dispatch import _fake_loaders, _Handled, _recorder

import assay.cli as cli
from assay.cli import main

# One row per option and subcommand: the --help that is asked, the token whose
# own entry is asserted on, the metavar the entry must show (None for the
# subcommand's one-line listing; a positional's entry is its metavar), and
# phrases of the entry's help.
HELP_ROWS: list[tuple[list[str], str, str | None, tuple[str, ...]]] = [
    (
        ["review", "--help"],
        "edit-statement",
        None,
        ("rewrite a pending item's problem statement", "keeping an audit row of refs"),
    ),
    (["review", "edit-statement", "--help"], "TASK_ID", "TASK_ID", ()),
    (["review", "edit-statement", "--help"], "--config", "FILE", ("the collector YAML",)),
    (
        ["review", "edit-statement", "--help"],
        "--reviewer",
        "ID",
        ("the reviewer making the edit",),
    ),
    (
        ["review", "edit-statement", "--help"],
        "--reason",
        "TEXT",
        ("why the statement is rewritten",),
    ),
    (["review", "edit-statement", "--help"], "--text", "TEXT", ("the new statement",)),
    (
        ["review", "edit-statement", "--help"],
        "--text-file",
        "F",
        ("read the new statement from F (UTF-8)",),
    ),
]

HELP_IDS = [
    f"{'-'.join(argv[:-1]) or 'assay'}-{token.lstrip('-')}" for argv, token, _, _ in HELP_ROWS
]

# Each way to leave out one required piece: the argv that is refused and the exact
# complaint the parser ends its usage error with.
USAGE_ROWS: list[tuple[list[str], str]] = [
    (
        [
            "review",
            "edit-statement",
            "github:acme/payments-core:4824",
            "--reviewer",
            "hana",
            "--reason",
            "it showed the fix",
            "--text",
            "Say what to build.",
        ],
        "the following arguments are required: --config",
    ),
    (
        [
            "review",
            "edit-statement",
            "github:acme/payments-core:4824",
            "--config",
            "collector.yaml",
            "--reason",
            "it showed the fix",
            "--text",
            "Say what to build.",
        ],
        "the following arguments are required: --reviewer",
    ),
    (
        [
            "review",
            "edit-statement",
            "github:acme/payments-core:4824",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--text",
            "Say what to build.",
        ],
        "the following arguments are required: --reason",
    ),
    (
        [
            "review",
            "edit-statement",
            "github:acme/payments-core:4824",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--reason",
            "it showed the fix",
        ],
        "one of the arguments --text --text-file --stdin is required",
    ),
]

USAGE_IDS = ["config", "reviewer", "reason", "text-source"]


@pytest.mark.parametrize(("argv", "token", "metavar", "phrases"), HELP_ROWS, ids=HELP_IDS)
def test_the_help_entry_of_every_edit_statement_option_carries_its_metavar_and_phrases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    token: str,
    metavar: str | None,
    phrases: tuple[str, ...],
) -> None:
    """Each option's own help entry shows its metavar and says what it does: the
    metavar as the entry spells it (`--text-file F`), the help's own words."""
    entry = _entry(_help_text(capsys, argv), token)
    if metavar is not None:
        wanted = f"{token} {metavar}" if token.startswith("-") else metavar
        assert _word(entry, wanted), (
            f"the help entry of {token} does not show {wanted!r}: {entry!r}"
        )
    for phrase in phrases:
        assert _word(entry, phrase), f"the help entry of {token} does not say {phrase!r}: {entry!r}"


@pytest.mark.parametrize(("argv", "complaint"), USAGE_ROWS, ids=USAGE_IDS)
def test_edit_statement_refuses_to_run_without_each_required_option(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    complaint: str,
) -> None:
    """Leaving out `--config`, `--reviewer`, `--reason` or every text source is a
    usage error: exit 1, the exact complaint on stderr, and the runner under
    `assay.cli.main` is never reached."""
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_edit_statement", _recorder(handled))

    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    out = capsys.readouterr()

    assert excinfo.value.code == 1, out.err
    assert complaint in out.err, out.err
    assert handled == [], handled
