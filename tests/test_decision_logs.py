"""What the catalog keeps of a rejection: each test run's log, and a reason in one line.

A candidate the validation rejects leaves a decision with its code, a detail that says
which state and run the rejection is about and what that run answered, and what every test
run made before it printed, each a blob the decision names. A run's output is scrubbed of
the source's credentials before it is stored, and over a size it is cut to its head and its
tail with a line saying how much was cut. The catalog keeps so many bytes of such logs
altogether: past that, the oldest rejections' logs are dropped first and their rows keep
the code and the detail. ``assay catalog show-decision`` and ``assay review show`` print
them.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from test_collect_cli import (
    IMAGE,
    fake_providers,
    gated_source,
    record_collect_source,
    source_entry,
    write_config,
)
from test_collect_pipeline import History, make_effective
from test_validation import ALL_PASS, ran

import assay.cli as cli
import assay.collect.registry as registry
from assay.catalog.blobs import BlobMissing
from assay.catalog.records import DecisionRun
from assay.catalog.store import FileCatalog
from assay.collect.pipeline import collect_source
from assay.collect.runlog import RUN_LOG_BYTES, SETUP_FAILED, RunLog, keep
from assay.collect.validation import RunnerTimeout
from assay.config import ConfigError
from assay.config.loader import load_config
from assay.testing.fake_testrunner import FakeTestRunner

TASK_ID = "github:acme/widget:1"
PIPELINE_TASK = "github:acme/payments-core:1"
# What a test command prints when the setup it runs in is broken: no report, at any exit code.
BROKEN = "npm ERR! could not find a passwd entry for the current user\n"
NO_TARGET = "make: *** No rule to make target 'test'.  Stop.\n"
NO_PYTEST = "no pytest-json report was found in the log"
TOKEN = "ghp_a-made-up-token-value"
MEBIBYTE = 1024 * 1024
Answer = tuple[int, str]


def _collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    answers: Sequence[Answer | Exception],
    *,
    token_env: str | None = None,
    **extra: Any,
) -> None:
    """Collect one merged pull of a repository whose test runs answer as scripted."""
    history = History(git_repo)
    history.land(1)
    entry = source_entry("a", "acme/widget")
    if token_env is not None:
        entry["auth"] = {"method": "token", "token_env": token_env}
    config = write_config(tmp_path, [entry], **extra)
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(answers))
    assert cli.main(["collect", "--config", str(config)]) == 0


def _decision(catalog: FileCatalog, task_id: str = TASK_ID) -> Any:
    decision = catalog.get_decision(task_id)
    assert decision is not None, f"no decision is stored for {task_id}"
    return decision


def _blob(catalog: FileCatalog, run: DecisionRun) -> bytes:
    """The blob a kept run names; a run whose log was dropped fails the test."""
    assert run.ref is not None, "the run names no blob"
    return catalog.get_blob(run.ref)


def _text(catalog: FileCatalog, run: DecisionRun) -> str:
    """The log a kept run names."""
    return _blob(catalog, run).decode("utf-8")


def _stored(catalog: FileCatalog, run: RunLog) -> DecisionRun:
    (kept,) = keep(catalog, [run])
    return kept


# --- what a rejection keeps ----------------------------------------------------------------------


def test_a_rejection_keeps_what_each_run_printed_and_says_which_runs_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    _collect(
        tmp_path,
        monkeypatch,
        git_repo,
        [(0, "at base: 214 tests ran\n"), (1, BROKEN), (1, BROKEN), (0, NO_TARGET)],
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        decision = _decision(catalog)
        assert (decision.outcome, decision.code, decision.stage) == (
            "rejected",
            SETUP_FAILED,
            "validate",
        )
        assert decision.detail == (
            f"[setup failed] state B run 1: exit 1, {NO_PYTEST}; run 2: exit 1, {NO_PYTEST};"
            f" run 3: exit 0, {NO_PYTEST}"
        ), decision.detail
        assert [(run.state, run.run, run.exit_code) for run in decision.runs] == [
            ("A", 1, 0),
            ("B", 1, 1),
            ("B", 2, 1),
            ("B", 3, 0),
        ]
        assert [_text(catalog, run) for run in decision.runs] == [
            "at base: 214 tests ran\n",
            BROKEN,
            BROKEN,
            NO_TARGET,
        ]
        # Two runs that printed the same thing name one blob.
        assert decision.runs[1].ref == decision.runs[2].ref
        assert all(run.cut == 0 for run in decision.runs)


def test_a_credential_a_run_printed_reaches_no_stored_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    history = History(git_repo)
    history.land(1)
    printed = f"fetching {TOKEN} from the registry\n{BROKEN}"
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([(0, ""), *[(1, printed)] * 3]))
    (tmp_path / "work").mkdir()

    with FileCatalog(tmp_path / "catalog") as catalog:
        collect_source(
            make_effective(),
            history.source,
            catalog,
            registry.runner(),
            image_digest=IMAGE,
            workdir=tmp_path / "work",
            holder="run-1",
            secrets=(TOKEN,),
            log_budget=64 * MEBIBYTE,
        )
        texts = [_text(catalog, run) for run in _decision(catalog, PIPELINE_TASK).runs]

    assert texts[0] == ""
    assert texts[1] == f"fetching *** from the registry\n{BROKEN}", texts[1]
    assert TOKEN not in "".join(texts)


def test_the_source_s_credentials_and_the_cap_are_handed_to_the_collector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_TOKEN_A", TOKEN)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"})],
        retention={"rejection_log_bytes": 4096},
    )
    fake_providers(monkeypatch, {"a": gated_source()})
    calls = record_collect_source(monkeypatch)

    assert cli.main(["collect", "--config", str(config)]) == 0

    assert calls[0]["secrets"] == (TOKEN,)
    assert calls[0]["log_budget"] == 4096


def test_a_log_over_the_size_keeps_its_head_and_its_tail_and_says_how_much_was_cut(
    tmp_path: Path,
) -> None:
    output = "head of the log\n" + "x" * (RUN_LOG_BYTES * 3) + "\ntail of the log\n"

    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("C", 1, 1, output))
        stored = _text(catalog, kept)

    assert stored.startswith("head of the log\nxxx"), stored[:80]
    assert stored.endswith("xxx\ntail of the log\n"), stored[-80:]
    cut = len(output.encode("utf-8")) - RUN_LOG_BYTES
    assert f"\n[... {cut} bytes cut ...]\n" in stored, stored[RUN_LOG_BYTES // 2 :][:60]
    assert kept.cut == cut
    assert len(stored.encode("utf-8")) < RUN_LOG_BYTES + 100


def test_a_log_within_the_size_is_kept_whole(tmp_path: Path) -> None:
    output = "y" * RUN_LOG_BYTES

    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("B", 1, 0, output))

        assert _text(catalog, kept) == output
        assert kept.cut == 0


def test_a_log_that_is_cut_holds_no_half_of_a_character(tmp_path: Path) -> None:
    # A character of two bytes sits where the cut would fall: the stored text is read back
    # as it is, so no broken piece of one is left at either end of what is kept.
    output = "a" + "é" * RUN_LOG_BYTES

    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("B", 1, 0, output))
        stored = _text(catalog, kept)

    head, rest = stored.split("\n[...", 1)
    tail = rest.split("]\n", 1)[1]
    assert head == "a" + "é" * ((RUN_LOG_BYTES // 2 - 1) // 2)
    assert len(tail.encode("utf-8")) in (RUN_LOG_BYTES // 2, RUN_LOG_BYTES // 2 - 1)
    kept_bytes = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    assert kept.cut == len(output.encode("utf-8")) - kept_bytes


def test_a_run_that_raised_is_kept_with_no_exit_code_and_what_it_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    over = "the test run went over its 0:15:00 time box; container assay-x was killed"
    report = ran(ALL_PASS)
    _collect(
        tmp_path,
        monkeypatch,
        git_repo,
        [
            report,
            *[report] * 3,
            RunnerTimeout(over, output="test_one PASSED\ntest_two "),
            *[report] * 2,
        ],
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        decision = _decision(catalog)
        assert (decision.code, decision.detail) == ("timeout", f"[timeout] state C run 1: {over}")
        assert (decision.runs[-1].state, decision.runs[-1].run, decision.runs[-1].exit_code) == (
            "C",
            1,
            None,
        )
        assert _text(catalog, decision.runs[-1]) == "test_one PASSED\ntest_two "


# --- the cap on the bytes the catalog keeps -------------------------------------------------------


def _decide(
    catalog: FileCatalog, number: int, runs: Sequence[DecisionRun], budget: int | None
) -> str:
    task_id = f"github:acme/widget:{number}"
    catalog.record_decision(
        task_id,
        source_id="a",
        outcome="rejected",
        code=SETUP_FAILED,
        stage="validate",
        collector_version="0.1.0",
        config_hash="sha256:" + "a" * 64,
        detail=f"why {number}",
        runs=runs,
        log_budget=budget,
    )
    return task_id


def test_past_the_cap_the_oldest_logs_are_dropped_and_their_decisions_keep_their_reason(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = [_stored(catalog, RunLog("B", 1, 1, letter * 300)) for letter in "xyz"]
        ids = [
            _decide(catalog, number, [run], budget=700) for number, run in enumerate(kept, start=1)
        ]
        first, second, third = (_decision(catalog, task_id) for task_id in ids)

        assert [(one.code, one.detail) for one in (first, second, third)] == [
            ("setup_failed", "why 1"),
            ("setup_failed", "why 2"),
            ("setup_failed", "why 3"),
        ]
        assert [[run.ref is None for run in one.runs] for one in (first, second, third)] == [
            [True],
            [False],
            [False],
        ]
        # The dropped run is still named, with what it answered.
        assert (first.runs[0].state, first.runs[0].run, first.runs[0].exit_code) == ("B", 1, 1)
        with pytest.raises(BlobMissing):
            _blob(catalog, kept[0])
        assert _blob(catalog, kept[1]) == b"y" * 300
        assert _blob(catalog, kept[2]) == b"z" * 300


def test_a_blob_two_decisions_name_stays_while_one_decision_names_it(tmp_path: Path) -> None:
    # The first and the third name one blob; dropping the first must not remove what the
    # third still reads.
    with FileCatalog(tmp_path / "catalog") as catalog:
        shared = _stored(catalog, RunLog("B", 1, 1, "the same broken setup\n"))
        own = _stored(catalog, RunLog("B", 1, 1, "o" * 300))
        first = _decide(catalog, 1, [shared], budget=None)
        second = _decide(catalog, 2, [own], budget=None)
        third = _decide(catalog, 3, [shared], budget=300)

        assert _decision(catalog, first).runs[0].ref is None
        assert _decision(catalog, second).runs[0].ref is None
        assert _text(catalog, _decision(catalog, third).runs[0]) == "the same broken setup\n"
        with pytest.raises(BlobMissing):
            _blob(catalog, own)


def test_with_no_cap_named_the_logs_are_all_kept(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = [_stored(catalog, RunLog("B", 1, 1, "z" * 500)) for _ in range(4)]
        ids = [
            _decide(catalog, number, [run], budget=None) for number, run in enumerate(kept, start=1)
        ]

        assert all(_decision(catalog, task_id).runs[0].ref is not None for task_id in ids)


def test_a_cap_of_zero_keeps_the_runs_and_no_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    _collect(
        tmp_path,
        monkeypatch,
        git_repo,
        [(0, "at base\n"), (1, BROKEN), (1, BROKEN), (1, BROKEN)],
        retention={"rejection_log_bytes": 0},
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        decision = _decision(catalog)
        assert [(run.state, run.run, run.exit_code, run.ref) for run in decision.runs] == [
            ("A", 1, 0, None),
            ("B", 1, 1, None),
            ("B", 2, 1, None),
            ("B", 3, 1, None),
        ]
        assert decision.detail.startswith("[setup failed] state B run 1: exit 1,")


def test_the_cap_is_configured_under_retention(tmp_path: Path) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    (tmp_path / "small").mkdir()
    small = write_config(
        tmp_path / "small", [source_entry("a", "acme/widget")], retention={"rejection_log_bytes": 0}
    )

    assert load_config(config).retention.rejection_log_bytes == 64 * MEBIBYTE
    assert load_config(small).retention.rejection_log_bytes == 0


@pytest.mark.parametrize("value", [-1, "many", True, 1.5])
def test_a_cap_that_is_no_whole_number_of_bytes_is_refused_naming_the_key(
    tmp_path: Path, value: object
) -> None:
    (tmp_path / "bad").mkdir()
    config = write_config(
        tmp_path / "bad",
        [source_entry("a", "acme/widget")],
        retention={"rejection_log_bytes": value},
    )

    with pytest.raises(ConfigError) as refused:
        load_config(config)
    assert any(
        problem.startswith("retention.rejection_log_bytes:") for problem in refused.value.problems
    ), refused.value.problems


# --- what the commands print ---------------------------------------------------------------------

DETAIL = "[setup failed] state B run 1: exit 1, no testcases; run 2: exit 137, no testcases"
AT_BASE = "at base\n"
FIRST_TRY = "first try\n"
SECOND_TRY = "second try\n"


def _config_with_a_decision(tmp_path: Path) -> Path:
    """A config whose catalog holds one rejected candidate with three test runs kept."""
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        runs = keep(
            catalog,
            [
                RunLog("A", 1, 0, AT_BASE),
                RunLog("B", 1, 1, FIRST_TRY),
                RunLog("B", 2, 137, SECOND_TRY),
            ],
        )
        catalog.record_decision(
            TASK_ID,
            source_id="a",
            outcome="rejected",
            code=SETUP_FAILED,
            stage="validate",
            collector_version="0.1.0",
            config_hash="sha256:" + "a" * 64,
            detail=DETAIL,
            runs=runs,
        )
    return config


def _show_decision(config: Path, *flags: str) -> int:
    return cli.main(["catalog", "show-decision", TASK_ID, "--config", str(config), *flags])


def test_show_decision_prints_the_reason_the_detail_and_the_log_of_the_run_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert _show_decision(config, "--state", "B", "--run", "2", "--log") == 0

    assert capsys.readouterr().out.splitlines() == [
        f"{TASK_ID}: rejected, setup_failed, at validate",
        f"detail: {DETAIL}",
        "runs: B run 2 exit 137 (11 B)",
        "--- state B run 2, exit 137 ---",
        "second try",
    ]


def test_show_decision_with_the_log_and_no_run_named_prints_every_run_under_its_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert _show_decision(config, "--state", "B", "--log") == 0

    assert capsys.readouterr().out.splitlines() == [
        f"{TASK_ID}: rejected, setup_failed, at validate",
        f"detail: {DETAIL}",
        "runs: B run 1 exit 1 (10 B); B run 2 exit 137 (11 B)",
        "--- state B run 1, exit 1 ---",
        "first try",
        "--- state B run 2, exit 137 ---",
        "second try",
    ]


def test_show_decision_as_json_names_the_blob_of_every_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert _show_decision(config, "--run", "2", "--json") == 0
    plain = json.loads(capsys.readouterr().out)
    assert _show_decision(config, "--run", "2", "--json", "--log") == 0
    with_log = json.loads(capsys.readouterr().out)

    assert (plain["code"], plain["detail"]) == (SETUP_FAILED, DETAIL)
    assert [
        (run["state"], run["run"], run["exit_code"], run["size"], run["cut"])
        for run in plain["runs"]
    ] == [("B", 2, 137, 11, 0)]
    assert plain["runs"][0]["ref"].startswith("sha256:")
    assert "log" not in plain["runs"][0]
    assert with_log["runs"][0]["log"] == SECOND_TRY


def test_show_decision_of_a_run_whose_log_was_dropped_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("B", 1, 1, FIRST_TRY))
        _decide(catalog, 1, [kept], budget=0)

    assert _show_decision(config, "--log") == 0

    assert capsys.readouterr().out.splitlines()[-2:] == [
        "runs: B run 1 exit 1 (log dropped)",
        "--- state B run 1, exit 1: no log is kept ---",
    ]


def test_show_decision_of_a_run_that_raised_shows_no_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("C", 3, None, ""))
        _decide(catalog, 1, [kept], budget=10_000)

    assert _show_decision(config) == 0

    assert capsys.readouterr().out.splitlines()[-1] == "runs: C run 3, the runner raised (0 B)"


def test_show_decision_of_a_decision_written_before_logs_were_kept_prints_its_code_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.record_decision(
            TASK_ID,
            source_id="a",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version="0.1.0",
            config_hash="sha256:" + "a" * 64,
        )
        assert _decision(catalog).detail == ""
        assert _decision(catalog).runs == ()

    assert _show_decision(config) == 0

    assert capsys.readouterr().out.splitlines() == [f"{TASK_ID}: skipped, not_merged, at gate"]


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (["--state", "C"], "no run of state C is kept for"),
        (["--run", "9"], "no run 9 is kept for"),
        (["--state", "A", "--run", "2"], "no run 2 of state A is kept for"),
    ],
)
def test_show_decision_of_a_run_that_is_not_kept_says_so_and_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str], said: str
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert _show_decision(config, *flags) == 1

    assert said in capsys.readouterr().err


def test_show_decision_of_a_task_neither_a_record_nor_a_decision_is_stored_for_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert (
        cli.main(["catalog", "show-decision", "github:acme/widget:99", "--config", str(config)])
        == 1
    )

    assert "github:acme/widget:99" in capsys.readouterr().err


def test_review_show_prints_the_decision_of_a_candidate_that_earned_no_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_a_decision(tmp_path)

    assert cli.main(["review", "show", TASK_ID, "--config", str(config)]) == 0
    without = capsys.readouterr().out.splitlines()
    assert cli.main(["review", "show", TASK_ID, "--config", str(config), "--log"]) == 0
    with_log = capsys.readouterr().out.splitlines()

    assert without == [
        f"{TASK_ID}: rejected, setup_failed, at validate",
        f"detail: {DETAIL}",
        "runs: A run 1 exit 0 (8 B); B run 1 exit 1 (10 B); B run 2 exit 137 (11 B)",
    ]
    assert with_log[: len(without)] == without
    assert with_log[len(without) :] == [
        "--- state A run 1, exit 0 ---",
        "at base",
        "--- state B run 1, exit 1 ---",
        "first try",
        "--- state B run 2, exit 137 ---",
        "second try",
    ]
