"""The arguments of `assay collect` and `assay review`, asked of the real CLI.

Help is behaviour: each test runs `assay.cli.main([... , "--help"])` (exit 0) and asserts on
one option's own entry, which must be exactly the metavar as the help shows it plus the words
of that option's help — never a whole help screen, because options are still being added to
some commands, and never a containment, because a mutated entry that kept the old words as a
substring would pass it. The terminal width is pinned so the wrapping is the same wherever it
runs. The value-bearing arguments are asserted by behaviour, with fakes handed to `main` the
way the existing tests hand theirs.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from assay.cli import main

TOP = ["--help"]
EVAL = ["eval"]
EVAL_DRIFT = ["eval", "drift"]
COLLECT = ["collect"]
STATUS = ["collect", "status"]
RESUME = ["collect", "resume"]
REVIEW = ["review"]
LIST = ["review", "list"]
SHOW = ["review", "show"]
APPROVE = ["review", "approve"]
REJECT = ["review", "reject"]
CHANGES = ["review", "request-changes"]

# (the command, the option's token, its metavar as the help shows it, the words of its own help)
ROWS: list[tuple[list[str], str, str | None, str]] = [
    (TOP, "--version", None, "show the assay version and exit"),
    (EVAL, "drift", None, "alert on drift between runs of one arm"),
    (EVAL_DRIFT, "--config", "FILE", "assay-eval.yaml path"),
    (
        EVAL_DRIFT,
        "--run",
        "RUN_ID",
        "the runs to read; a run not stored, set aside or a baseline is refused",
    ),
    (EVAL_DRIFT, "--fail-on-alert", None, "exit 1 on any alert"),
    (TOP, "collect", None, "run one collect pass over the configured sources"),
    (TOP, "review", None, "the sign-off queue: list, show and decide pending items (E8)"),
    (COLLECT, "--config", "FILE", "the collector YAML; repeatable, and each may be a glob"),
    (COLLECT, "--source", "ID", "collect only this source; repeatable"),
    (
        COLLECT,
        "--dry-run",
        None,
        "list what would be processed and whether each credential resolves",
    ),
    (COLLECT, "--no-wait", None, "exit 0 at once when another run holds the catalog's lease"),
    (
        COLLECT,
        "--jobs",
        "N",
        "collect this many configs at once (default: all of them, at most one a processor)",
    ),
    (COLLECT, "status", None, "report a run's journal: its state and funnel counts (E4)"),
    (COLLECT, "resume", None, "re-enter an interrupted run from its journal (E4)"),
    (STATUS, "--config", "FILE", "the collector YAML"),
    (STATUS, "--run", "ID", "the run to report (default: the latest)"),
    (STATUS, "--json", None, "print the funnel as JSON with stable keys"),
    (RESUME, "--config", "FILE", "the collector YAML"),
    (RESUME, "--run", "ID", "the run to resume (default: the latest)"),
    (REVIEW, "list", None, "every item waiting for a verdict, with its severity"),
    (REVIEW, "show", None, "one item: its record, gates, pruned tests, leak flags and severity"),
    (REVIEW, "approve", None, "admit a pending item, carrying the reviewer's labels and pruning"),
    (REVIEW, "reject", None, "refuse a pending item as review_rejected"),
    (REVIEW, "request-changes", None, "record a note on a pending item and keep it in the queue"),
    (LIST, "--config", "FILE", "the collector YAML"),
    (LIST, "--json", None, "print the items as JSON with stable keys"),
    (SHOW, "--config", "FILE", "the collector YAML"),
    (SHOW, "--json", None, "print the item as one JSON object with stable keys"),
    (APPROVE, "--config", "FILE", "the collector YAML"),
    (APPROVE, "--reviewer", "ID", "the reviewer signing the verdict"),
    (APPROVE, "--bucket", "B", "the difficulty bucket (required when severity > 0)"),
    (APPROVE, "--brief", "TEXT", "the requirements brief (required when severity > 0)"),
    (APPROVE, "--brief-file", "F", "read the requirements brief from F"),
    (APPROVE, "--prune-f2p", "ID", "remove this fail-to-pass test; repeatable (needs --reason)"),
    (APPROVE, "--reason", "TEXT", "why the fail-to-pass tests named by --prune-f2p go"),
    (REJECT, "--config", "FILE", "the collector YAML"),
    (REJECT, "--reviewer", "ID", "the reviewer signing the verdict"),
    (REJECT, "--reason", "TEXT", "why it is refused"),
    (CHANGES, "--config", "FILE", "the collector YAML"),
    (CHANGES, "--reviewer", "ID", "the reviewer signing the verdict"),
    (CHANGES, "--note", "TEXT", "what the collector or a reviewer must fix"),
]


def _help_screen(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> str:
    """`assay <argv> --help` as the real CLI prints it: exit 0, the help on stdout."""
    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as excinfo:
        main([*argv, "--help"])
    assert excinfo.value.code == 0, (argv, excinfo.value.code)
    return capsys.readouterr().out


def _usage(text: str) -> str:
    """A help screen's usage block: the `usage:` line plus its wrapped lines, joined."""
    lines = text.splitlines()
    assert lines and lines[0].startswith("usage: "), text[:100]
    parts = [lines[0]]
    for line in lines[1:]:
        stripped = line.lstrip()
        if not stripped or len(line) == len(stripped):
            break
        parts.append(stripped)
    return " ".join(parts)


def _entry(text: str, token: str) -> str:
    """One option's own help entry: the line naming it plus its wrapped lines, joined, with
    runs of whitespace collapsed — the formatter pads the help column, the words are the
    behaviour."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped == token or stripped.startswith(f"{token} "):
            indent = len(line) - len(stripped)
            parts = [stripped]
            for later in lines[index + 1 :]:
                later_stripped = later.lstrip()
                if not later_stripped or len(later) - len(later_stripped) <= indent:
                    break
                parts.append(later_stripped)
            return " ".join(" ".join(parts).split())
    raise AssertionError(f"no help entry for {token!r} in:\n{text}")


def _fake_load(path: object) -> object:
    """The loader fake: the --config value passes through as the loaded configuration."""
    return path


@pytest.mark.parametrize(
    ("argv", "token", "metavar", "words"),
    ROWS,
    ids=[f"{' '.join(row[0])} {row[1]}" for row in ROWS],
)
def test_a_help_entry_is_the_option_metavar_and_its_own_words(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    token: str,
    metavar: str | None,
    words: str,
) -> None:
    """Each option's help entry is exactly its metavar and its own help words, as printed."""
    entry = _entry(_help_screen(capsys, monkeypatch, argv), token)
    expected = f"{token} {metavar} {words}" if metavar is not None else f"{token} {words}"
    assert entry == expected, (argv, token, entry, expected)


def test_the_top_level_help_names_the_program_and_the_command_placeholder(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`assay --help`: the usage opens `usage: assay`, offers `<command> ...`, and the
    harness description stands under it, alone on its line."""
    text = _help_screen(capsys, monkeypatch, [])
    usage = _usage(text)
    assert usage.startswith("usage: assay "), usage
    assert "<command> ..." in usage, usage
    assert "Harness-agnostic evaluation harness for coding agents." in [
        line.strip() for line in text.splitlines()
    ], text


@pytest.mark.parametrize("command", [COLLECT, REVIEW], ids=["collect", "review"])
def test_a_command_with_subcommands_offers_the_command_placeholder(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    """`collect --help` and `review --help` each offer `<command> ...` in their usage."""
    usage = _usage(_help_screen(capsys, monkeypatch, command))
    assert "<command> ..." in usage, (command, usage)


@pytest.mark.parametrize("verb", ["show", "approve", "reject", "request-changes"])
def test_a_review_verb_shows_its_item_argument_as_the_task_id_metavar(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """The pending item the reviewer names is shown as `TASK_ID` in the verb's help."""
    text = _help_screen(capsys, monkeypatch, ["review", verb])
    assert _entry(text, "TASK_ID") == "TASK_ID", (verb, text)


def test_a_repeated_source_reaches_the_collect_run_in_the_order_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--source a --source b` appends both, in order, to the one collect run."""
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run_collect(config: object, **kwargs: object) -> int:
        calls.append((config, dict(kwargs)))
        return 0

    monkeypatch.setattr("assay.cli.load_config", _fake_load)
    monkeypatch.setattr("assay.cli.run_collect", fake_run_collect)

    rc = main(["collect", "--config", "collector.yaml", "--source", "a", "--source", "b"])

    assert rc == 0, rc
    assert [config for config, _ in calls] == [Path("collector.yaml")], calls
    assert [kwargs.get("source_ids") for _, kwargs in calls] == [["a", "b"]], calls


def test_collect_without_a_source_hands_the_run_an_empty_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no `--source`, the run is invoked with an empty selection, not None."""
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run_collect(config: object, **kwargs: object) -> int:
        calls.append((config, dict(kwargs)))
        return 0

    monkeypatch.setattr("assay.cli.load_config", _fake_load)
    monkeypatch.setattr("assay.cli.run_collect", fake_run_collect)

    rc = main(["collect", "--config", "collector.yaml"])

    assert rc == 0, rc
    assert calls[0][1].get("source_ids") == [], calls


def test_a_status_run_id_and_json_flag_reach_the_status_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`collect status --run R --json` hands the run id and the JSON flag to the run;
    without them, the defaults (the latest, human text) are what it hands."""
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run_status(config: object, **kwargs: object) -> int:
        calls.append((config, dict(kwargs)))
        return 0

    monkeypatch.setattr("assay.cli.load_config", _fake_load)
    monkeypatch.setattr("assay.cli.run_status", fake_run_status)

    rc = main(["collect", "status", "--config", "collector.yaml", "--run", "run-9", "--json"])

    assert rc == 0, rc
    assert calls == [("collector.yaml", {"run_id": "run-9", "as_json": True})], calls

    calls.clear()
    rc = main(["collect", "status", "--config", "collector.yaml"])

    assert rc == 0, rc
    assert calls == [("collector.yaml", {"run_id": None, "as_json": False})], calls


def test_a_resume_run_id_reaches_the_resume_run_with_the_configs_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`collect resume --run R` hands the run id, and the config's directory, to the run."""
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run_resume(config: object, **kwargs: object) -> int:
        calls.append((config, dict(kwargs)))
        return 0

    monkeypatch.setattr("assay.cli.load_config", _fake_load)
    monkeypatch.setattr("assay.cli.run_resume", fake_run_resume)

    rc = main(["collect", "resume", "--config", "collector.yaml", "--run", "run-7"])

    assert rc == 0, rc
    config, kwargs = calls[0]
    assert config == "collector.yaml", calls
    assert kwargs.get("run_id") == "run-7", calls
    assert kwargs.get("config_dir") == Path("collector.yaml").absolute().parent, calls


def test_an_approve_hands_the_verdict_the_reviewers_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approve hand-off: reviewer, bucket, brief file, prunes and reason, as given."""
    calls: list[tuple[object, object, dict[str, object]]] = []

    def fake_run_approve(config: object, task_id: object, **kwargs: object) -> int:
        calls.append((config, task_id, dict(kwargs)))
        return 0

    monkeypatch.setattr("assay.cli.load_config", _fake_load)
    monkeypatch.setattr("assay.cli.run_approve", fake_run_approve)

    rc = main(
        [
            "review",
            "approve",
            "github:acme/payments-core:1",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--bucket",
            "1_4_h",
            "--brief-file",
            "brief.txt",
        ]
    )

    assert rc == 0, rc
    config, task_id, kwargs = calls[0]
    assert (config, task_id) == ("collector.yaml", "github:acme/payments-core:1"), calls
    assert kwargs.get("reviewer") == "hana", calls
    assert kwargs.get("bucket") == "1_4_h", calls
    assert kwargs.get("brief") is None, calls
    assert kwargs.get("brief_file") == "brief.txt", calls
    assert kwargs.get("prune_f2p") == [], calls
    assert kwargs.get("reason") is None, calls


@pytest.mark.parametrize("verb", ["show", "approve", "reject", "request-changes"])
def test_a_review_verb_without_its_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], verb: str
) -> None:
    """`review <verb>` without the collector YAML is a usage error naming --config: exit 1."""
    with pytest.raises(SystemExit) as excinfo:
        main(["review", verb, "github:acme/payments-core:1"])

    err = capsys.readouterr().err
    assert excinfo.value.code == 1, (verb, excinfo.value.code, err)
    assert "the following arguments are required: --config" in err, (verb, err)


def test_drift_without_the_config_is_a_usage_error_naming_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`eval drift` without the eval YAML is a usage error naming --config."""
    with pytest.raises(SystemExit) as excinfo:
        main(["eval", "drift"])

    err = capsys.readouterr().err
    assert excinfo.value.code == 1, (excinfo.value.code, err)
    assert "the following arguments are required: --config" in err, err


@pytest.mark.parametrize(
    ("verb", "tail", "missing"),
    [
        ("approve", ["--config", "collector.yaml"], "--reviewer"),
        ("reject", ["--config", "collector.yaml", "--reviewer", "hana"], "--reason"),
        (
            "request-changes",
            ["--config", "collector.yaml", "--note", "the statement"],
            "--reviewer",
        ),
        ("request-changes", ["--config", "collector.yaml", "--reviewer", "hana"], "--note"),
    ],
    ids=["approve-reviewer", "reject-reason", "changes-reviewer", "changes-note"],
)
def test_a_verdict_without_a_required_value_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], verb: str, tail: list[str], missing: str
) -> None:
    """A verdict missing one required value is a usage error naming that option: exit 1."""
    with pytest.raises(SystemExit) as excinfo:
        main(["review", verb, "github:acme/payments-core:1", *tail])

    err = capsys.readouterr().err
    assert excinfo.value.code == 1, (verb, missing, excinfo.value.code, err)
    assert f"the following arguments are required: {missing}" in err, (verb, missing, err)
