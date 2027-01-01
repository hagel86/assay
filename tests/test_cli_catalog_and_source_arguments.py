"""The argument wiring of `assay catalog` and `assay source` (E9, E10).

The help of every option and subcommand is behaviour: each entry is asked for
from the real CLI (`main([... , "--help"])`, which must exit 0) and asserted on
its own lines only — the metavar the option shows and the phrases of its help —
never on a whole help block. The flag wiring is asserted on what the faked
runner under `assay.cli.main` received, and the required arguments on the usage
errors the parser refuses with.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_catalog_cli import write_config

import assay.catalog.cli as catalog_cli
import assay.catalog.source_cli as source_cli
from assay.cli import main
from assay.config.schema import CollectorConfig, RemovePolicy

# One row per option and subcommand: the --help that is asked, the token whose
# own entry is asserted on, the metavar the entry must show (None for a store_true
# flag; a positional's entry is its metavar), and phrases of the entry's help.
HELP_ROWS: list[tuple[list[str], str, str | None, tuple[str, ...]]] = [
    (["--help"], "catalog", None, ("query and retire the task catalog (E9)",)),
    (["--help"], "source", None, ("add and remove sources (E10)",)),
    (["catalog", "--help"], "list", None, ("the records matching the filters, metadata only",)),
    (
        ["catalog", "--help"],
        "show",
        None,
        ("one record: metadata, gates, verdicts and blob references (no bodies)",),
    ),
    (["catalog", "--help"], "retire", None, ("retire an admitted record, keeping every blob",)),
    (
        ["source", "--help"],
        "add",
        None,
        ("validate one source entry and append it to the config",),
    ),
    (
        ["source", "--help"],
        "remove",
        None,
        ("remove a source and record the removal policy in the catalog",),
    ),
    (["catalog", "list", "--help"], "--config", "FILE", ("the collector YAML",)),
    (["catalog", "list", "--help"], "--tenant", "T", ("exact-match tenant filter",)),
    (
        ["catalog", "list", "--help"],
        "--status",
        "S",
        ("only records in this status", "repeatable, the values are ORs"),
    ),
    (
        ["catalog", "list", "--help"],
        "--visibility",
        "V",
        ("only records with this visibility", "repeatable, the values are ORs"),
    ),
    (["catalog", "list", "--help"], "--source", "ID", ("exact-match source id filter",)),
    (
        ["catalog", "list", "--help"],
        "--json",
        None,
        ("print the records as JSON with stable keys",),
    ),
    (["catalog", "show", "--help"], "TASK_ID", "TASK_ID", ()),
    (["catalog", "show", "--help"], "--config", "FILE", ("the collector YAML",)),
    (
        ["catalog", "show", "--help"],
        "--json",
        None,
        ("print the record as one JSON object with stable keys",),
    ),
    (["catalog", "retire", "--help"], "TASK_ID", "TASK_ID", ()),
    (["catalog", "retire", "--help"], "--config", "FILE", ("the collector YAML",)),
    (["catalog", "retire", "--help"], "--reason", "TEXT", ("why it is retired",)),
    (
        ["catalog", "retire", "--help"],
        "--retired-by",
        "ID",
        ("who retires it (default: the account running the command)",),
    ),
    (["source", "add", "--help"], "--config", "FILE", ("the collector YAML",)),
    (
        ["source", "add", "--help"],
        "--entry-file",
        "F",
        ("read the entry from F (YAML or JSON; default: stdin)",),
    ),
    (["source", "add", "--help"], "--id", "ID", ("the source's id (overrides the entry)",)),
    (
        ["source", "add", "--help"],
        "--provider",
        "NAME",
        ("the provider (github, gitlab, ...) (overrides the entry)",),
    ),
    (
        ["source", "add", "--help"],
        "--repo",
        "REPO",
        ("the repository (owner/repo) (overrides the entry)",),
    ),
    (
        ["source", "add", "--help"],
        "--host",
        "HOST",
        ("the host (default: the provider's own) (overrides the entry)",),
    ),
    (
        ["source", "add", "--help"],
        "--visibility",
        "V",
        ("private, public or held_out (overrides the entry)",),
    ),
    (
        ["source", "add", "--help"],
        "--tenant",
        "T",
        ("the tenant the records belong to (overrides the entry)",),
    ),
    (
        ["source", "add", "--help"],
        "--default_branch",
        "BRANCH",
        ("the branch pulls merge to (overrides the entry)",),
    ),
    (["source", "remove", "--help"], "ID", "ID", ()),
    (["source", "remove", "--help"], "--config", "FILE", ("the collector YAML",)),
    (
        ["source", "remove", "--help"],
        "--policy",
        "NAME",
        (
            "keep, retire or purge (default: the entry's retention.on_remove,"
            " else keep; purge is refused)",
        ),
    ),
    (
        ["source", "remove", "--help"],
        "--removed-by",
        "ID",
        ("who removes it (default: the account running the command)",),
    ),
]

HELP_IDS = [
    f"{'-'.join(argv[:-1]) or 'assay'}-{token.lstrip('-')}" for argv, token, _, _ in HELP_ROWS
]

# Each flag of `source add` and the name it must reach the runner under.
OVERRIDE_ROWS: list[tuple[str, str, str]] = [
    ("--id", "id", "ledger"),
    ("--provider", "provider", "gitlab"),
    ("--repo", "repo", "acme/ledger"),
    ("--host", "host", "github.example.com"),
    ("--visibility", "visibility", "public"),
    ("--tenant", "tenant", "platform"),
    ("--default_branch", "default_branch", "develop"),
]


def _word(text: str, token: str) -> bool:
    """Whether ``token`` stands in ``text`` on its own, not glued into a longer word."""
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", text) is not None


def _entry(help_text: str, token: str) -> str:
    """One option's own help entry: the lines that begin with ``token``, whitespace
    collapsed. The usage block is dropped, so a token named only there is not one."""
    body = help_text.split("\n\n", 1)[1] if "\n\n" in help_text else help_text
    lines = body.splitlines()
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if not stripped.startswith(token) or not 0 < indent <= 4:
            continue
        taken = [stripped]
        for later in lines[index + 1 :]:
            later_stripped = later.lstrip()
            if not later_stripped or len(later) - len(later_stripped) <= indent:
                break
            taken.append(later_stripped)
        return " ".join(" ".join(taken).split())
    raise AssertionError(f"no help entry starts with {token!r}:\n{help_text}")


def _help_text(capsys: pytest.CaptureFixture[str], argv: list[str]) -> str:
    """The help the real CLI prints for ``argv``, which must exit 0."""
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 0, f"assay {' '.join(argv)} did not exit 0"
    return capsys.readouterr().out


@pytest.mark.parametrize(("argv", "token", "metavar", "phrases"), HELP_ROWS, ids=HELP_IDS)
def test_the_help_entry_of_every_catalog_and_source_option_carries_its_metavar_and_phrases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    token: str,
    metavar: str | None,
    phrases: tuple[str, ...],
) -> None:
    """Each option's own help entry shows its metavar and says what it does: the
    metavar as the entry spells it (`--status S`), the help's own words."""
    entry = _entry(_help_text(capsys, argv), token)
    if metavar is not None:
        wanted = f"{token} {metavar}" if token.startswith("-") else metavar
        assert _word(entry, wanted), (
            f"the help entry of {token} does not show {wanted!r}: {entry!r}"
        )
    for phrase in phrases:
        assert _word(entry, phrase), f"the help entry of {token} does not say {phrase!r}: {entry!r}"


@pytest.mark.parametrize(
    "argv",
    [
        ["catalog", "show", "github:acme/payments-core:4821"],
        ["catalog", "retire", "github:acme/payments-core:4821"],
        ["source", "add"],
    ],
    ids=["catalog-show", "catalog-retire", "source-add"],
)
def test_these_commands_refuse_to_run_without_a_config(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """`catalog show`, `catalog retire` and `source add` need `--config`: the parser
    refuses at exit 1 naming it, before any store or file is touched."""
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    out = capsys.readouterr()
    assert excinfo.value.code == 1, f"assay {' '.join(argv)} without --config did not exit 1"
    assert "the following arguments are required: --config" in out.err, out.err


@pytest.mark.parametrize("command", ["catalog", "source"])
def test_a_command_without_its_subcommand_names_the_command_in_the_error(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """`assay catalog` and `assay source` need a subcommand: the usage error names
    the `<command>` placeholder the usage line shows, at exit 1."""
    with pytest.raises(SystemExit) as excinfo:
        main([command])
    out = capsys.readouterr()
    assert excinfo.value.code == 1, f"assay {command} without a subcommand did not exit 1"
    assert "the following arguments are required: <command>" in out.err, out.err


def test_catalog_list_hands_the_filters_to_the_catalog_runner_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated `--status` appends and both values reach `run_list` in order; every
    filter reaches it under its own name and `--json` turns the report into JSON."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_list(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(catalog_cli, "run_list", fake_run_list)

    rc = main(
        [
            "catalog",
            "list",
            "--config",
            str(config),
            "--status",
            "admitted",
            "--status",
            "retired",
            "--tenant",
            "payments",
            "--visibility",
            "public",
            "--source",
            "payments-core",
            "--json",
        ]
    )

    assert rc == 0
    assert len(seen) == 1, f"run_list was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 1 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert kwargs == {
        "tenant": "payments",
        "statuses": ["admitted", "retired"],
        "visibilities": ["public"],
        "source_id": "payments-core",
        "as_json": True,
    }, kwargs

    # A bare `catalog list` hands the defaults over: no filter, no JSON.
    rc = main(["catalog", "list", "--config", str(config)])
    assert rc == 0
    args, kwargs = seen[-1]
    assert len(args) == 1 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert kwargs == {
        "tenant": None,
        "statuses": [],
        "visibilities": [],
        "source_id": None,
        "as_json": False,
    }, kwargs


def test_catalog_show_hands_the_task_id_and_the_json_flag_to_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`catalog show` hands the record's id positionally and `--json` as `as_json`."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_show(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(catalog_cli, "run_show", fake_run_show)

    rc = main(["catalog", "show", "github:acme/payments-core:4821", "--config", str(config)])

    assert rc == 0
    assert len(seen) == 1, f"run_show was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert args[1] == "github:acme/payments-core:4821", kwargs
    assert kwargs == {"as_json": False, "frozen_lock": False}, kwargs

    rc = main(
        ["catalog", "show", "github:acme/payments-core:4821", "--config", str(config), "--json"]
    )
    assert rc == 0
    assert seen[-1][1] == {"as_json": True, "frozen_lock": False}, seen[-1][1]


def test_catalog_retire_hands_the_reason_and_the_retired_by_to_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--reason` and `--retired-by` reach `run_retire` under their own keywords; a
    `--retired-by` left out arrives as None, the runner's own default to fill."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_retire(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(catalog_cli, "run_retire", fake_run_retire)

    rc = main(
        [
            "catalog",
            "retire",
            "github:acme/payments-core:4821",
            "--config",
            str(config),
            "--reason",
            "license change",
            "--retired-by",
            "ops",
        ]
    )

    assert rc == 0
    assert len(seen) == 1, f"run_retire was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert args[1] == "github:acme/payments-core:4821", kwargs
    assert kwargs == {"reason": "license change", "retired_by": "ops"}, kwargs

    rc = main(
        [
            "catalog",
            "retire",
            "github:acme/payments-core:4821",
            "--config",
            str(config),
            "--reason",
            "stale",
        ]
    )
    assert rc == 0
    args, kwargs = seen[-1]
    assert kwargs == {"reason": "stale", "retired_by": None}, kwargs


def test_source_add_hands_the_entry_file_and_only_the_given_overrides_to_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`source add` hands `run_add` the config path, the `--entry-file` as given and
    just the overrides whose flags were given, under their own names."""
    config = write_config(tmp_path)
    entry_file = tmp_path / "entry.yaml"
    entry_file.write_text("id: ledger\n", encoding="utf-8")
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_add(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(source_cli, "run_add", fake_run_add)

    rc = main(
        [
            "source",
            "add",
            "--config",
            str(config),
            "--entry-file",
            str(entry_file),
            "--id=ledger",
            "--tenant=platform",
        ]
    )

    assert rc == 0
    assert len(seen) == 1, f"run_add was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert args[1] == config, (args, kwargs)  # the config's path, as a Path
    assert kwargs == {
        "entry_file": str(entry_file),
        "overrides": {"id": "ledger", "tenant": "platform"},
    }, kwargs

    # No flag at all: no override reaches the runner, and the entry comes from stdin.
    rc = main(["source", "add", "--config", str(config)])
    assert rc == 0
    args, kwargs = seen[-1]
    assert args[1] == config, (args, kwargs)
    assert kwargs == {"entry_file": None, "overrides": {}}, kwargs


@pytest.mark.parametrize(("flag", "name", "value"), OVERRIDE_ROWS)
def test_each_source_add_flag_reaches_the_runner_under_its_own_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    name: str,
    value: str,
) -> None:
    """Every `source add` flag lands in `run_add`'s overrides under its own name, and
    nothing else rides along when it is the only flag given."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_add(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(source_cli, "run_add", fake_run_add)

    rc = main(["source", "add", "--config", str(config), flag, value])

    assert rc == 0
    assert len(seen) == 1, f"run_add was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert isinstance(args[0], CollectorConfig) and args[1] == config, (args, kwargs)
    assert kwargs == {"entry_file": None, "overrides": {name: value}}, kwargs


def test_source_remove_hands_the_policy_and_the_removed_by_to_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--policy` arrives at `run_remove` as the parsed `RemovePolicy` and
    `--removed-by` under its own keyword; left out, both arrive as None."""
    config = write_config(tmp_path)
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run_remove(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return 0

    monkeypatch.setattr(source_cli, "run_remove", fake_run_remove)

    rc = main(
        [
            "source",
            "remove",
            "payments-core",
            "--config",
            str(config),
            "--policy=keep",
            "--removed-by=ops",
        ]
    )

    assert rc == 0
    assert len(seen) == 1, f"run_remove was called {len(seen)} times, once expected"
    args, kwargs = seen[0]
    assert len(args) == 2 and isinstance(args[0], CollectorConfig), (args, kwargs)
    assert args[1] == "payments-core", kwargs
    assert kwargs == {"path": config, "policy": RemovePolicy.KEEP, "removed_by": "ops"}, kwargs

    rc = main(["source", "remove", "payments-core", "--config", str(config)])
    assert rc == 0
    args, kwargs = seen[-1]
    assert args[1] == "payments-core", kwargs
    assert kwargs == {"path": config, "policy": None, "removed_by": None}, kwargs
