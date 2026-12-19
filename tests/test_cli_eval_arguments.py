"""The arguments of `assay eval`: their wiring, their help entries, their demands."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from test_cli_eval import _write_eval_yaml

from assay import cli
from assay.eval import run as eval_run
from assay.eval.types import EvalConfig

# Every row is one entry of the help the real CLI prints at exit 0: the entry's header
# token, then exactly the words of that entry's own help, however the interpreter's
# argparse breaks the line. The assertion stays inside the option's own entry and never
# reads the whole block, since options are still being added to some commands.
_COMMAND_HELP_ROWS: tuple[tuple[tuple[str, ...], str, tuple[str, ...]], ...] = (
    (("--help",), "eval", ("run", "and", "inspect", "coding-agent", "evaluations")),
    (("eval", "--help"), "<command>", ()),
    (("eval", "--help"), "tasks", ("list", "selected", "and", "excluded", "tasks")),
    (("eval", "--help"), "run", ("run", "eval", "trials")),
    (
        ("eval", "--help"),
        "status",
        ("show", "counts", "and", "totals", "for", "an", "eval", "run"),
    ),
    (("eval", "--help"), "report", ("per-arm", "pass@1", "report", "with", "intervals")),
    (
        ("eval", "--help"),
        "compare",
        ("paired", "same-task", "comparison", "of", "two", "or", "more", "arms"),
    ),
    (
        ("eval", "--help"),
        "replay",
        ("print", "what", "a", "trial's", "agent", "printed", "and", "did"),
    ),
    (("eval", "tasks", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "tasks", "--help"), "--include-held-out", ()),
    (("eval", "tasks", "--help"), "--json", ()),
    (("eval", "run", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "run", "--help"), "--arm", ("ID",)),
    (("eval", "run", "--help"), "--limit", ("N",)),
    (("eval", "run", "--help"), "--epochs", ("K",)),
    (("eval", "run", "--help"), "--resume", ("RUN_ID",)),
    (("eval", "run", "--help"), "--dry-run", ()),
    (("eval", "run", "--help"), "--include-held-out", ()),
    (("eval", "run", "--help"), "--keep-workdirs", ()),
    (("eval", "run", "--help"), "--json", ()),
    (("eval", "status", "--help"), "RUN_ID", ()),
    (("eval", "status", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "status", "--help"), "--json", ()),
    (("eval", "report", "--help"), "RUN_ID", ()),
    (("eval", "report", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "report", "--help"), "--json", ()),
    (("eval", "compare", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "compare", "--help"), "--a", ("RUN:ARM",)),
    (("eval", "compare", "--help"), "--b", ("RUN:ARM",)),
    (("eval", "compare", "--help"), "--json", ()),
    (("eval", "replay", "--help"), "RUN_ID", ()),
    (("eval", "replay", "--help"), "TASK_ID", ()),
    (("eval", "replay", "--help"), "--arm", ("ID",)),
    (("eval", "replay", "--help"), "--epoch", ("N",)),
    (("eval", "replay", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (("eval", "replay", "--help"), "--json", ()),
    (
        ("eval", "--help"),
        "supersede",
        ("set", "a", "run", "aside", "as", "replaced", "or", "broken,", "saying", "why"),
    ),
    (("eval", "supersede", "--help"), "RUN_ID", ()),
    (("eval", "supersede", "--help"), "--config", ("FILE", "assay-eval.yaml", "path")),
    (
        ("eval", "supersede", "--help"),
        "--reason",
        ("TEXT", "why", "the", "run", "is", "set", "aside"),
    ),
    (("eval", "supersede", "--help"), "--by", ("RUN_ID", "the", "run", "that", "replaces", "it")),
    (("eval", "supersede", "--help"), "--json", ()),
    (
        ("eval", "compare", "--help"),
        "--include-superseded",
        (
            "also",
            "take",
            "arms",
            "of",
            "runs",
            "marked",
            "superseded,",
            "which",
            "are",
            "left",
            "out",
            "by",
            "default",
        ),
    ),
)

# Each command's argv up to the config file it must not go without.
_WITHOUT_CONFIG: tuple[tuple[str, ...], ...] = (
    ("eval", "tasks"),
    ("eval", "run"),
    ("eval", "status", "run-1"),
    ("eval", "report", "run-1"),
    ("eval", "compare"),
    ("eval", "replay", "run-1", "task-1"),
)


def _entries(text: str) -> dict[str, list[str]]:
    """Map each header token of an argparse help text to the tokens of its entry.

    Entries live under the section headers, and every option of these commands states
    its metavar and its help: one entry, laid out at the section's entry indent, with
    the help wrapped onto deeper-indented lines when it does not fit. An entry's tokens
    are all the words of its help, wherever the interpreter's argparse breaks them; an
    entry that carries no help ends at the next entry's line. Before the first header
    stand the usage (which wraps, and can name a positional again) and the description:
    none of that names an entry.
    """
    lines = text.splitlines()
    starts = [
        index
        for index, raw in enumerate(lines)
        if raw.strip() in ("positional arguments:", "options:")
    ]
    entries: dict[str, list[str]] = {}
    for start, stop in zip(starts, [*starts[1:], len(lines)], strict=True):
        body = lines[start + 1 : stop]
        carrying = [len(raw) - len(raw.lstrip()) for raw in body if len(raw.strip().split()) >= 2]
        standing = [len(raw) - len(raw.lstrip()) for raw in body if raw.strip()]
        if not standing:
            continue
        entry_indent = min(carrying) if carrying else min(standing)
        index = 0
        while index < len(body):
            raw = body[index]
            stripped = raw.strip()
            index += 1
            if not stripped:
                continue
            tokens = stripped.split()
            while index < len(body) and body[index].strip():
                following = body[index].strip()
                if len(body[index]) - len(body[index].lstrip()) > entry_indent:
                    tokens.extend(following.split())
                    index += 1
                else:
                    break
            entries.setdefault(tokens[0], []).extend(tokens[1:])
    return entries


def _help_output(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    """What the real CLI prints for the given command's `--help`, which must exit 0."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 0, (argv, "a --help exits 0")
    return capsys.readouterr().out


def _eval_config(tmp_path: Path) -> Path:
    """A loadable assay-eval.yaml. No catalog is seeded: the run functions are faked."""
    return _write_eval_yaml(tmp_path, tmp_path / "catalog", tmp_path / "work")


def test_the_eval_commands_describe_themselves_in_their_own_help_entries(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each eval command's listing says its help, in the words the entry spells."""
    printed: dict[tuple[str, ...], dict[str, list[str]]] = {}
    for argv, header, expected in _COMMAND_HELP_ROWS:
        entries = printed.get(argv)
        if entries is None:
            entries = _entries(_help_output(list(argv), capsys))
            printed[argv] = entries
        assert entries.get(header) == list(expected), (argv, header, expected)


def test_eval_demands_a_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    """`assay eval` with no subcommand is a usage error: exit 1, naming `<command>`."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["eval"])
    err = capsys.readouterr().err
    assert excinfo.value.code == 1, err
    assert "the following arguments are required: <command>" in err, err


def test_every_eval_command_demands_its_config_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A command of `assay eval` without `--config` is a usage error: exit 1."""
    for argv in _WITHOUT_CONFIG:
        with pytest.raises(SystemExit) as excinfo:
            cli.main(list(argv))
        err = capsys.readouterr().err
        assert excinfo.value.code == 1, (argv, err)
        # The message line names what is missing, not the usage above it (which spells
        # every option's metavar whatever is missing); `eval replay` also demands --arm,
        # and one error names both.
        _head, sep, missing = err.splitlines()[-1].partition(
            "the following arguments are required:"
        )
        assert sep, (argv, err)
        assert "--config" in missing, (argv, err)


def test_eval_replay_demands_the_arm_of_the_trial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`assay eval replay` without `--arm` is a usage error, and no trial is read."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_replay(
        config: EvalConfig,
        run_id: str,
        task_id: str,
        arm: str,
        *,
        epoch: int = 0,
        as_json: bool = False,
    ) -> int:
        _ = config
        seen["run_id"] = run_id
        seen["task_id"] = task_id
        seen["arm"] = arm
        seen["epoch"] = epoch
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_replay", fake_run_replay)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["eval", "replay", "run-5", "task-6", "--config", str(cfg)])
    err = capsys.readouterr().err
    assert excinfo.value.code == 1, err
    assert "the following arguments are required: --arm" in err, err
    assert seen == {}, seen


def test_eval_tasks_flags_reach_run_tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--include-held-out` and `--json` reach run_tasks as the booleans they name."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_tasks(
        config: EvalConfig, *, include_held_out: bool = False, as_json: bool = False
    ) -> int:
        _ = config
        seen["include_held_out"] = include_held_out
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_tasks", fake_run_tasks)
    assert cli.main(["eval", "tasks", "--config", str(cfg), "--include-held-out", "--json"]) == 0
    assert seen == {"include_held_out": True, "as_json": True}, seen
    seen.clear()
    assert cli.main(["eval", "tasks", "--config", str(cfg)]) == 0
    assert seen == {"include_held_out": False, "as_json": False}, seen


def test_eval_run_options_reach_run_cli_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`eval run` hands run_cli_eval what was asked, and its defaults when nothing was.

    A repeated `--arm` appends both arms in order; `--limit` and `--epochs` arrive as
    ints; a boolean flag is on only when given, and `--resume` carries the run's id.
    """
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_cli_eval(
        config: EvalConfig,
        *,
        arms: Sequence[str] | None = None,
        limit: int | None = None,
        epochs: int | None = None,
        resume: str | None = None,
        dry_run: bool = False,
        include_held_out: bool = False,
        keep_workdirs: bool = False,
        as_json: bool = False,
    ) -> int:
        _ = config
        seen["arms"] = arms
        seen["limit"] = limit
        seen["epochs"] = epochs
        seen["resume"] = resume
        seen["dry_run"] = dry_run
        seen["include_held_out"] = include_held_out
        seen["keep_workdirs"] = keep_workdirs
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_cli_eval", fake_run_cli_eval)
    argv = [
        "eval",
        "run",
        "--config",
        str(cfg),
        "--arm",
        "alpha",
        "--arm",
        "beta",
        "--limit",
        "3",
        "--epochs",
        "2",
        "--resume",
        "run-9",
        "--dry-run",
        "--include-held-out",
        "--keep-workdirs",
        "--json",
    ]
    assert cli.main(argv) == 0
    assert seen == {
        "arms": ["alpha", "beta"],
        "limit": 3,
        "epochs": 2,
        "resume": "run-9",
        "dry_run": True,
        "include_held_out": True,
        "keep_workdirs": True,
        "as_json": True,
    }, seen
    seen.clear()
    assert cli.main(["eval", "run", "--config", str(cfg)]) == 0
    assert seen == {
        "arms": None,
        "limit": None,
        "epochs": None,
        "resume": None,
        "dry_run": False,
        "include_held_out": False,
        "keep_workdirs": False,
        "as_json": False,
    }, seen


def test_eval_status_hands_run_status_the_run_and_its_json_wish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`eval status` names the run positionally, and `--json` only says as_json."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_status(config: EvalConfig, run_id: str, *, as_json: bool = False) -> int:
        _ = config
        seen["run_id"] = run_id
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_status", fake_run_status)
    assert cli.main(["eval", "status", "run-7", "--config", str(cfg), "--json"]) == 0
    assert seen == {"run_id": "run-7", "as_json": True}, seen
    seen.clear()
    assert cli.main(["eval", "status", "run-7", "--config", str(cfg)]) == 0
    assert seen == {"run_id": "run-7", "as_json": False}, seen


def test_eval_report_hands_run_report_the_run_and_its_json_wish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`eval report` names the run positionally, and `--json` only says as_json."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_report(
        config: EvalConfig, run_id: str, *, as_json: bool = False, baseline: object = None
    ) -> int:
        _ = config
        seen["run_id"] = run_id
        seen["as_json"] = as_json
        seen["baseline"] = baseline
        return 0

    monkeypatch.setattr(eval_run, "run_report", fake_run_report)
    assert cli.main(["eval", "report", "run-8", "--config", str(cfg), "--json"]) == 0
    assert seen == {"run_id": "run-8", "as_json": True, "baseline": None}, seen
    seen.clear()
    assert cli.main(["eval", "report", "run-8", "--config", str(cfg)]) == 0
    assert seen == {"run_id": "run-8", "as_json": False, "baseline": None}, seen


def test_eval_compare_hands_run_compare_the_a_arms_then_the_b_arms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`eval compare` gives run_compare the `--a` arms then the `--b` ones, in order,
    and an empty list when neither was given; `--include-superseded` arrives as the
    boolean it names."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_compare(
        config: EvalConfig,
        arms: Sequence[str],
        *,
        as_json: bool = False,
        include_superseded: bool = False,
        no_baseline: bool = False,
    ) -> int:
        _ = config
        seen["arms"] = list(arms)
        seen["as_json"] = as_json
        seen["include_superseded"] = include_superseded
        seen["no_baseline"] = no_baseline
        return 0

    monkeypatch.setattr(eval_run, "run_compare", fake_run_compare)
    argv = [
        "eval",
        "compare",
        "--config",
        str(cfg),
        "--a",
        "run-1:arm-a",
        "--a",
        "run-2:arm-b",
        "--b",
        "run-3:arm-c",
        "--include-superseded",
    ]
    assert cli.main(argv) == 0
    assert seen == {
        "arms": ["run-1:arm-a", "run-2:arm-b", "run-3:arm-c"],
        "as_json": False,
        "include_superseded": True,
        "no_baseline": False,
    }, seen
    seen.clear()
    assert cli.main(["eval", "compare", "--config", str(cfg)]) == 0
    assert seen == {
        "arms": [],
        "as_json": False,
        "include_superseded": False,
        "no_baseline": False,
    }, seen


def test_eval_replay_hands_run_replay_the_trial_and_its_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`eval replay` names the run, the task and the arm, and `--epoch` is an int
    whose default is 0."""
    cfg = _eval_config(tmp_path)
    seen: dict[str, object] = {}

    def fake_run_replay(
        config: EvalConfig,
        run_id: str,
        task_id: str,
        arm: str,
        *,
        epoch: int = 0,
        as_json: bool = False,
    ) -> int:
        _ = config
        seen["run_id"] = run_id
        seen["task_id"] = task_id
        seen["arm"] = arm
        seen["epoch"] = epoch
        seen["as_json"] = as_json
        return 0

    monkeypatch.setattr(eval_run, "run_replay", fake_run_replay)
    argv = [
        "eval",
        "replay",
        "run-5",
        "task-6",
        "--arm",
        "arm-a",
        "--epoch",
        "2",
        "--config",
        str(cfg),
        "--json",
    ]
    assert cli.main(argv) == 0
    assert seen == {
        "run_id": "run-5",
        "task_id": "task-6",
        "arm": "arm-a",
        "epoch": 2,
        "as_json": True,
    }, seen
    seen.clear()
    argv = ["eval", "replay", "run-5", "task-6", "--arm", "arm-a", "--config", str(cfg)]
    assert cli.main(argv) == 0
    assert seen == {
        "run_id": "run-5",
        "task_id": "task-6",
        "arm": "arm-a",
        "epoch": 0,
        "as_json": False,
    }, seen
