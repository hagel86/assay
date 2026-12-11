"""The argument wiring of `assay catalog show-decision` and `review show`'s `--log` (E9).

The help of the subcommand and of each of its options is behaviour: each entry is asked for
from the real CLI (`main([... , "--help"])`, which must exit 0) and asserted on its own
lines only — the metavar the option shows and the phrases of its help — never on a whole
help block. What the parser does with what it is given is held where it is behaviour rather
than text: `--config` is required, `--state` takes A, B or C only, `--run` is read as an
integer, and `--log` and `--json` are flags that start off. What the dispatch hands the
catalog runner is read off the fake that records the call, the way the CLI tests inject
their doubles; no store, network or docker daemon is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_catalog_cli import write_config
from test_cli_catalog_and_source_arguments import _entry, _help_text, _word

import assay.catalog.cli as catalog_cli
from assay.cli import main
from assay.config.schema import CollectorConfig

# One row per option and subcommand: the --help that is asked, the token whose own entry
# is asserted on, the metavar the entry must show (None for a store_true flag; a
# positional's entry is its metavar), and phrases of the entry's help.
HELP_ROWS: list[tuple[list[str], str, str | None, tuple[str, ...]]] = [
    (
        ["catalog", "--help"],
        "show-decision",
        None,
        ("why a pull earned no record: the code, the detail and its test runs' logs",),
    ),
    (
        ["review", "show", "--help"],
        "--log",
        None,
        ("of a refused candidate, print what each of its test runs printed",),
    ),
    (["catalog", "show-decision", "--help"], "TASK_ID", "TASK_ID", ()),
    (["catalog", "show-decision", "--help"], "--config", "FILE", ("the collector YAML",)),
    (["catalog", "show-decision", "--help"], "--state", "S", ("only the runs of this state",)),
    (["catalog", "show-decision", "--help"], "--run", "N", ("only this run of them",)),
    (
        ["catalog", "show-decision", "--help"],
        "--log",
        None,
        ("print what each run printed, under its name",),
    ),
    (
        ["catalog", "show-decision", "--help"],
        "--json",
        None,
        ("print the decision as one JSON object, with every log's blob reference",),
    ),
]

HELP_IDS = [
    f"{'-'.join(argv[:-1]) or 'assay'}-{token.lstrip('-')}" for argv, token, _, _ in HELP_ROWS
]


@pytest.mark.parametrize(("argv", "token", "metavar", "phrases"), HELP_ROWS, ids=HELP_IDS)
def test_the_help_entry_of_every_decision_and_log_option_carries_its_metavar_and_phrases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    token: str,
    metavar: str | None,
    phrases: tuple[str, ...],
) -> None:
    """Each option's own help entry shows its metavar and says what it does: the
    metavar as the entry spells it (`--state S`), the help's own words."""
    entry = _entry(_help_text(capsys, argv), token)
    if metavar is not None:
        wanted = f"{token} {metavar}" if token.startswith("-") else metavar
        assert _word(entry, wanted), (
            f"the help entry of {token} does not show {wanted!r}: {entry!r}"
        )
    for phrase in phrases:
        assert _word(entry, phrase), f"the help entry of {token} does not say {phrase!r}: {entry!r}"


# --- what the parser refuses ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "value"),
    [("--state", "D"), ("--state", "a"), ("--run", "three")],
    ids=["state-D", "state-lowercase", "run-word"],
)
def test_show_decision_refuses_a_state_outside_a_b_c_and_a_run_that_is_no_number(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    value: str,
) -> None:
    """`--state` takes A, B or C only and `--run` is an integer: the parser refuses at
    exit 1, listing the three states, and the runner is never reached."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_show_decision(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(catalog_cli, "run_show_decision", fake_run_show_decision)

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "catalog",
                "show-decision",
                "github:acme/payments-core:4821",
                "--config",
                str(config),
                flag,
                value,
            ]
        )
    out = capsys.readouterr()

    assert excinfo.value.code == 1, f"{flag} {value} did not exit 1: {out.out} {out.err}"
    if flag == "--state":
        # Python 3.11 quotes each choice it lists and 3.12 does not: the quotes are the
        # interpreter's, the value and the three states are the parser's
        assert f"invalid choice: '{value}'" in out.err, out.err
        said = out.err.replace("'", "")
        assert f"argument --state: invalid choice: {value} (choose from A, B, C)" in said, out.err
    else:
        assert f"invalid int value: '{value}'" in out.err, out.err
    assert seen == [], seen


def test_show_decision_refuses_to_run_without_a_config(capsys: pytest.CaptureFixture[str]) -> None:
    """`catalog show-decision` needs `--config`: the parser refuses at exit 1 naming it,
    before any config is loaded or store opened."""
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "show-decision", "github:acme/payments-core:4821"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1, "show-decision without --config did not exit 1"
    assert "the following arguments are required: --config" in out.err, out.err


# --- what the dispatch hands the catalog runner ---------------------------------------------------


def test_show_decision_hands_the_state_run_and_flags_to_the_catalog_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--run` reaches `run_show_decision` as an int (also given as `--run=3`), `--state`
    as its string, and `--log`/`--json` as the flags they are; a bare command hands the
    defaults over: no state, no run, both flags off."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_show_decision(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(catalog_cli, "run_show_decision", fake_run_show_decision)

    rc = main(
        [
            "catalog",
            "show-decision",
            "github:acme/payments-core:4821",
            "--config",
            str(config),
            "--state",
            "B",
            "--run=3",
            "--log",
            "--json",
        ]
    )

    assert rc == 0
    assert len(seen) == 1, f"run_show_decision was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert args[1] == "github:acme/payments-core:4821", kwargs
    assert kwargs == {"state": "B", "run": 3, "log": True, "as_json": True}, kwargs

    # A bare `show-decision`: the state and the run are None, both flags start off.
    rc = main(
        ["catalog", "show-decision", "github:acme/payments-core:4821", "--config", str(config)]
    )
    assert rc == 0
    args, kwargs = seen[-1]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert kwargs == {"state": None, "run": None, "log": False, "as_json": False}, kwargs
