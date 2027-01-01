"""The run journal (E4): what a run writes as it progresses, and what reads it back.

Every test drives the CLI the way a user does, with the fakes injected through
``assay.collect.registry``; the journal is read back through ``assay.collect.journal``.
No test reaches the network or a docker daemon.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from test_collect_cli import (
    _FailingSource,
    fake_providers,
    gated_source,
    source_entry,
    write_config,
)
from test_collect_pipeline import History, good, report

import assay.collect.registry as registry
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect.journal import (
    JournalError,
    RunJournal,
    find_journal,
    funnel,
    page_cursor,
    read_events,
)
from assay.config.loader import config_hash, load_config
from assay.git import GitError
from assay.testing.fake_testrunner import FakeTestRunner
from assay.transport.http import RateLimitAbandoned


def journal_of(tmp_path: Path) -> Path:
    """The one journal a single-source test run leaves under the catalog's state dir."""
    state = tmp_path / "catalog" / "state"
    files = sorted(state.glob("*.jsonl")) if state.is_dir() else []
    assert len(files) == 1, f"expected one journal under {state}, found {files}"
    return files[0]


def events_of(path: Path) -> list[dict[str, Any]]:
    """The journal's events, read through the reader under test."""
    events = read_events(path)
    assert events, f"the journal at {path} holds no readable event"
    return events


def kinds(events: list[dict[str, Any]]) -> list[str]:
    return [str(event.get("kind")) for event in events]


def _parses_as_object(line: bytes) -> bool:
    """True when one raw journal line is one JSON object, the way a written line must be."""
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def _first_line_start(path: Path) -> datetime:
    """The started_at the journal's first line carries (the default-run ordering)."""
    first = json.loads(path.read_bytes().split(b"\n")[0])
    return datetime.fromisoformat(str(first["ts"]))


def report_of(capsys: Any) -> dict[str, Any]:
    """The JSON report `collect status --json` printed on stdout."""
    out = capsys.readouterr().out
    assert out.startswith("{"), f"status printed no JSON report: {out!r}"
    report: dict[str, Any] = json.loads(out)
    return report


def run_a_history_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    *,
    runner: FakeTestRunner | None = None,
) -> Path:
    """One good pull through a full run; the journal it leaves behind is the subject."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner or FakeTestRunner(good(1)))

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    return config


# --- the file, and the run's first and last line -------------------------------------------------


def test_a_run_writes_one_journal_under_the_catalog_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """The journal is one JSON-lines file named after the run id, beside the catalog."""
    run_a_history_pull(tmp_path, monkeypatch, git_repo)

    state = tmp_path / "catalog" / "state"
    files = sorted(state.glob("*.jsonl")) if state.is_dir() else []
    assert len(files) == 1, f"expected one journal under {state}, found {files}"
    name = files[0].name
    assert name.startswith("assay-") and name.endswith(".jsonl")
    assert len(name) == len("assay-") + 32 + len(".jsonl")  # the run id is a uuid hex


def test_run_start_carries_the_run_id_the_config_digest_and_source_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """The first line names the run, the config digest it ran under and its sources."""
    config = run_a_history_pull(tmp_path, monkeypatch, git_repo)
    path = journal_of(tmp_path)

    first = events_of(path)[0]
    assert first["kind"] == "run_start"
    assert first["run_id"] == path.stem
    assert first["config_hash"] == config_hash(load_config(str(config)))
    assert first["sources"] == ["a"]
    started = datetime.fromisoformat(str(first["ts"]))
    assert started.tzinfo is not None  # an aware instant, not a naive local time


def test_run_end_names_the_state_and_closes_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """A completed run's last line is a run_end whose state is finished."""
    run_a_history_pull(tmp_path, monkeypatch, git_repo)
    events = events_of(journal_of(tmp_path))

    assert events[-1]["kind"] == "run_end"
    assert events[-1]["state"] == "finished"
    assert datetime.fromisoformat(str(events[-1]["ts"])).tzinfo is not None


def test_a_rate_limit_abandonment_ends_the_run_as_aborted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An exit-3 run writes run_end aborted: it stopped on purpose, mid-run."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    throttled = _FailingSource(
        RateLimitAbandoned("api.github.com", timedelta(minutes=31), timedelta(minutes=30))
    )
    fake_providers(monkeypatch, {"a": throttled})

    rc = main(["collect", "--config", str(config)])

    assert rc == 3
    events = events_of(journal_of(tmp_path))
    assert events[-1]["kind"] == "run_end"
    assert events[-1]["state"] == "aborted"
    assert "source a" in capsys.readouterr().err


# --- the run's progress -------------------------------------------------------------------------


def test_pages_candidates_and_the_source_end_are_journaled_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """A run over one admitted and one gate-skipped pull journals both candidates, the
    page that listed them and the source's own end, in the order they happened."""
    history = History(git_repo)
    history.land(1)  # admitted
    history.land(2, base_ref="develop")  # skipped at the gate: merge_target
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    events = events_of(journal_of(tmp_path))
    assert kinds(events) == [
        "run_start",
        "candidate_started",
        "candidate_finished",
        "candidate_started",
        "candidate_finished",
        "page",
        "source_finished",
        "run_end",
    ]
    admitted, skipped = events[2], events[4]
    assert admitted["task_id"] == "github:acme/payments-core:1"
    assert (admitted["outcome"], admitted["code"]) == ("admitted", None)
    assert skipped["task_id"] == "github:acme/payments-core:2"
    assert (skipped["outcome"], skipped["code"], skipped["stage"]) == (
        "skipped",
        "merge_target",
        "gate",
    )
    page = events[5]
    assert page["source"] == "a"
    assert page["page"] == 0
    assert page["pulls"] == 2
    merged_at = history.landed[2].pull.merged_at
    assert merged_at is not None
    assert page["cursor"] == [merged_at.isoformat(), 2]
    assert events[6]["source"] == "a" and events[6]["stopped"] == "done"


def test_a_source_error_is_journaled_as_an_aborted_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source that dies mid-listing is journaled as aborted; the run still ends."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(GitError("git ls-remote failed"))})

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    events = events_of(journal_of(tmp_path))
    aborted = [event for event in events if event["kind"] == "source_aborted"]
    assert len(aborted) == 1
    assert (aborted[0]["source"], aborted[0]["class"]) == ("a", "git")
    assert events[-1]["kind"] == "run_end" and events[-1]["state"] == "finished"
    assert "source a" in capsys.readouterr().err


def test_a_crash_leaves_a_readable_prefix_without_a_run_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run killed mid-listing leaves its run_start flushed and no run_end: the crash
    is visible in the journal, which is how a resume finds it."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})

    monkeypatch.setattr(RunJournal, "close", lambda self: None)  # no clean-up flush: the
    # prefix must already be on disk, which is what per-line flushing buys (E4)

    rc = main(["collect", "--config", str(config)])

    assert rc == 3
    assert kinds(events_of(journal_of(tmp_path))) == ["run_start"]
    assert "interrupted" in capsys.readouterr().err


# --- secrets stay out ----------------------------------------------------------------------------


def test_a_resolved_credential_value_never_reaches_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the variable's NAME is journaled; the value it resolves to appears nowhere."""
    secret = "ASSAY-CANARY-journal-9f27c1-token-value"
    monkeypatch.setenv("ASSAY_JOURNAL_TOKEN", secret)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                f"acme/x-{secret}",  # the task ids name the repo: a journaled string would
                auth={"method": "token", "token_env": "ASSAY_JOURNAL_TOKEN"},  # carry it
            )
        ],
    )
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    path = journal_of(tmp_path)
    assert secret.encode("utf-8") not in path.read_bytes()
    first = events_of(path)[0]
    assert first["kind"] == "run_start"
    assert first["credentials"] == ["ASSAY_JOURNAL_TOKEN"]
    assert secret not in json.dumps(first)


def test_every_written_line_is_scrubbed_of_the_run_s_secret_values(tmp_path: Path) -> None:
    """The writer scrubs the run's resolved values out of any string it is handed."""
    journal = RunJournal(tmp_path / "catalog", "assay-unit", secrets=("unit-secret-value",))
    journal.append({"kind": "candidate_started", "detail": "pull names unit-secret-value inside"})

    assert journal.path.is_file(), "the journal line was not written"
    text = journal.path.read_text(encoding="utf-8")
    assert "unit-secret-value" not in text
    assert "unit-***-value" in text or "***" in text


def test_a_secret_that_json_escapes_is_scrubbed_before_the_line_is_encoded(
    tmp_path: Path,
) -> None:
    """Scrubbing happens on the event's strings before JSON encodes them: a secret
    holding a quote, a backslash, a non-ASCII letter or a newline reaches the file
    only in json.dumps' escaped form otherwise, where a scrub of the raw value —
    applied to the encoded line — cannot reach it."""
    secrets = (
        'tok"en\\secret-123456',  # a double quote and a backslash
        "tökén-secret-123456789",  # non-ASCII, which json.dumps escapes to \\uXXXX
        "new\nline-secret-12345678",  # a newline, which json.dumps escapes to \\n
    )
    journal = RunJournal(tmp_path / "catalog", "assay-escaped", secrets=secrets)
    for secret in secrets:
        journal.append({"kind": "candidate_started", "detail": f"mentions {secret} inline"})

    text = journal.path.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in text
        escaped = json.dumps(secret)[1:-1]  # the form json.dumps writes inside a literal
        assert escaped not in text, f"{secret!r} leaked as its escaped form {escaped!r}"
    events = read_events(journal.path)
    assert len(events) == 3
    assert events[0]["detail"] == "mentions *** inline"


# --- the writer keeps the run alive, and the reader tolerates a torn tail ------------------------


def test_a_journal_write_failure_warns_and_the_run_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A journal that cannot be written is a warning on stderr, never a lost run."""
    state = tmp_path / "catalog" / "state"
    state.parent.mkdir(parents=True)
    state.write_text("not a directory", encoding="utf-8")

    run_a_history_pull(tmp_path, monkeypatch, git_repo)

    err = capsys.readouterr().err
    assert "journal" in err
    assert err.count("cannot be written") == 1  # warned once, not once per failed line
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_record("github:acme/payments-core:1") is not None


def test_a_torn_last_line_is_dropped_on_read(tmp_path: Path) -> None:
    """A crash mid-line leaves a partial last line: the reader takes the prefix."""
    journal = RunJournal(tmp_path / "catalog", "assay-torn")
    journal.append({"kind": "run_start", "n": 1})
    journal.append({"kind": "run_end", "n": 2})
    journal.path.parent.mkdir(parents=True, exist_ok=True)  # where the writer's lines would sit
    with journal.path.open("ab") as tail:
        tail.write(b'{"kind": "run_')  # a crash mid-line: no newline, half an object

    events = read_events(journal.path)

    assert len(events) == 2
    assert [event["kind"] for event in events] == ["run_start", "run_end"]


def test_a_second_run_appends_its_own_journal_and_keeps_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """Runs are append-only against their own file: a second run writes a second file."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    assert main(["collect", "--config", str(config)]) == 0
    files = sorted((tmp_path / "catalog" / "state").glob("*.jsonl"))
    assert len(files) == 1
    first_bytes = files[0].read_bytes()
    assert main(["collect", "--config", str(config)]) == 0

    assert files[0].read_bytes() == first_bytes  # the first run's journal is untouched
    assert len(sorted((tmp_path / "catalog" / "state").glob("*.jsonl"))) == 2


# --- status: the funnel a journal reports ---------------------------------------------------------


def _run_start(source: str) -> dict[str, object]:
    return {
        "kind": "run_start",
        "ts": "2026-12-01T10:00:00+00:00",
        "run_id": "assay-x",
        "config_hash": "sha256:aa",
        "sources": [source],
        "credentials": [],
    }


def test_the_funnel_counts_stages_per_source_and_in_total() -> None:
    """Counts come from the journal's own lines: pages, candidates, decisions, aborts."""
    events: list[dict[str, object]] = [
        _run_start("a"),
        {"kind": "candidate_started", "source": "a", "task_id": "t1", "pull": 1},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t1",
            "outcome": "skipped",
            "code": "no_test_change",
            "stage": "gate",
        },
        {"kind": "candidate_started", "source": "a", "task_id": "t2", "pull": 2},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t2",
            "outcome": "rejected",
            "code": "flaky",
            "stage": "validate",
        },
        {"kind": "candidate_started", "source": "a", "task_id": "t3", "pull": 3},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t3",
            "outcome": "duplicate",
            "code": "duplicate",
            "stage": "dedup",
        },
        {"kind": "page", "source": "a", "page": 0, "pulls": 2, "cursor": None},
        {"kind": "source_aborted", "source": "b", "class": "rate_limit"},
    ]

    report = funnel(events, run_id="assay-x", live_holder=None)

    per_source = {
        "listed": 2,
        "candidates": 3,
        "skipped": {"no_test_change": 1},
        "admitted": 0,
        "review": 0,
        "rejected": 1,
        "duplicate": 1,
        "aborted": 0,
    }
    zero: dict[str, object] = {key: ({} if key == "skipped" else 0) for key in per_source}
    assert report == {
        "run_id": "assay-x",
        "state": "interrupted",  # no run_end, no live lease
        "started_at": "2026-12-01T10:00:00+00:00",
        "ended_at": None,
        "config_hash": "sha256:aa",
        "sources": {"a": per_source, "b": zero | {"aborted": 1}},
        "total": {
            "listed": 2,
            "candidates": 3,
            "skipped": {"no_test_change": 1},
            "admitted": 0,
            "review": 0,
            "rejected": 1,
            "duplicate": 1,
            "aborted": 1,
        },
    }


def test_the_funnel_counts_a_pruned_candidate_as_review() -> None:
    """A candidate flake pruning sent to the queue (E7) is its own outcome, not admitted."""
    events: list[dict[str, object]] = [
        _run_start("a"),
        {"kind": "candidate_started", "source": "a", "task_id": "t1", "pull": 1},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t1",
            "outcome": "review",
            "code": None,
            "stage": None,
        },
    ]

    report = funnel(events, run_id="assay-x", live_holder=None)

    assert report["sources"] == {
        "a": {
            "listed": 0,
            "candidates": 1,
            "skipped": {},
            "admitted": 0,
            "review": 1,
            "rejected": 0,
            "duplicate": 0,
            "aborted": 0,
        }
    }
    assert report["total"] == report["sources"]["a"]


def test_the_funnel_reports_a_live_run_and_an_ended_one() -> None:
    """A live lease held by the run itself reads running; a run_end line wins."""
    running = funnel([_run_start("a")], run_id="assay-x", live_holder="assay-x")
    assert running.get("state") == "running"

    finished = funnel(
        [
            _run_start("a"),
            {"kind": "run_end", "ts": "2026-12-01T10:05:00+00:00", "state": "finished"},
        ],
        run_id="assay-x",
        live_holder="someone-else",
    )
    assert finished.get("state") == "finished"
    assert finished.get("ended_at") == "2026-12-01T10:05:00+00:00"


def test_status_prints_the_latest_run_as_a_human_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """`collect status` names the run, its state and the funnel in plain lines."""
    history = History(git_repo)
    history.land(1)  # admitted
    history.land(2, base_ref="develop")  # skipped: merge_target
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    assert ": finished" in out
    assert "admitted 1" in out
    assert "review 0" in out
    assert "skipped 1 (merge_target 1)" in out
    assert "listed 2" in out
    assert "total:" in out


def test_status_json_has_stable_keys_and_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """`--json` prints one stable-key object: run, state, funnel per source and total."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("{"), f"status printed no JSON report: {out!r}"
    report = json.loads(out)
    assert set(report) == {
        "run_id",
        "state",
        "started_at",
        "ended_at",
        "config_hash",
        "sources",
        "total",
    }
    assert report["state"] == "finished"
    assert report["ended_at"] is not None
    assert report["config_hash"] == config_hash(load_config(str(config)))
    assert report["sources"]["a"] == {
        "listed": 1,
        "candidates": 1,
        "skipped": {},
        "admitted": 1,
        "review": 0,
        "rejected": 0,
        "duplicate": 0,
        "aborted": 0,
    }
    assert report["total"] == report["sources"]["a"]
    counts = report["sources"]["a"]
    assert set(counts) == {
        "listed",
        "candidates",
        "skipped",
        "admitted",
        "review",
        "rejected",
        "duplicate",
        "aborted",
    }


def flaky_module_script(number: int) -> list[tuple[int, str]]:
    """A pull of three tests: one gated F2P, one stable P2P, one that flakes in B."""
    module = f"tests/test_n{number}.py"
    gated, stays, flaky = f"{module}::test_gated", f"{module}::test_stays", f"{module}::test_flaky"
    before = {gated: "failed", stays: "passed"}
    after = {gated: "passed", stays: "passed", flaky: "passed"}
    return [
        (0, ""),
        *[(1, report({**before, flaky: status})) for status in ("failed", "passed", "failed")],
        *[(0, report(after))] * 3,
    ]


def test_a_pruned_candidate_journals_review_and_status_counts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """flake_policy test with auto review: the pruned record waits, journaled as review."""
    history = History(git_repo)
    history.land(
        1,
        files={
            "tests/test_n1.py": (
                "def test_gated(): ...\n\ndef test_stays(): ...\n\ndef test_flaky(): ...\n"
            ),
            "src/mod1.py": "N = 1\n",
        },
    )
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")], flake_policy="test")
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(flaky_module_script(1)))

    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()  # drop the collect run's own summary before the status report

    finished = [
        event
        for event in events_of(journal_of(tmp_path))
        if event.get("kind") == "candidate_finished"
    ]
    outcomes = [(str(event["task_id"]), str(event["outcome"]), event["code"]) for event in finished]
    assert outcomes == [("github:acme/payments-core:1", "review", None)]

    assert main(["collect", "status", "--config", str(config), "--json"]) == 0
    counts = report_of(capsys)["sources"]["a"]
    assert counts.get("review") == 1
    assert counts.get("admitted") == 0


def test_status_reports_each_selected_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """Two sources appear as two funnel entries and in the total."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert sorted(report["sources"]) == ["a", "b"]
    assert report["total"]["candidates"] == 2
    total = report["total"]
    assert isinstance(total, dict)
    assert total["skipped"] == {"merge_target": 2}


def test_status_without_a_journal_is_a_clear_non_zero_error(tmp_path: Path, capsys: Any) -> None:
    """No run has ever journalled under this catalog: named, non-zero, no catalog made."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])

    rc = main(["collect", "status", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "no run journal" in err
    assert not (tmp_path / "catalog").exists()


def test_status_selects_a_named_run_and_refuses_an_unknown_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """`--run` reads that run's journal; an unknown id is named and non-zero."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    first = journal_of(tmp_path).stem
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--run", first, "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["run_id"] == first
    assert report["state"] == "finished"

    rc = main(["collect", "status", "--config", str(config), "--run", "assay-nope"])

    err = capsys.readouterr().err
    assert rc == 1
    assert "assay-nope" in err


BAD_RUN_IDS = ["", "..", "a/b", "a\\b", "/abs/one", "with\0nul"]


@pytest.mark.parametrize("bad", BAD_RUN_IDS)
def test_status_refuses_a_run_id_that_is_not_a_plain_id(
    tmp_path: Path, capsys: Any, bad: str
) -> None:
    """A ``--run`` that is a path, not a plain id, is refused before any path is
    built: ``/abs/one`` would name any file on the machine, ``..`` climbs out, ``\0``
    crashes the open, and the rest are not ids at all."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])

    rc = main(["collect", "status", "--config", str(config), "--run", bad])

    err = capsys.readouterr().err
    assert rc == 1, f"run id {bad!r} exited {rc}"
    assert "not a plain run id" in err


@pytest.mark.parametrize("bad", BAD_RUN_IDS)
def test_resume_refuses_a_run_id_that_is_not_a_plain_id(
    tmp_path: Path, capsys: Any, bad: str
) -> None:
    """Resume applies the same rule, before a run id could be silently rewritten
    into one of its path's parts."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])

    rc = main(["collect", "resume", "--config", str(config), "--run", bad])

    err = capsys.readouterr().err
    assert rc == 1, f"run id {bad!r} exited {rc}"
    assert "not a plain run id" in err


def test_status_reads_a_crashed_run_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """No run_end and no lease: interrupted, with no ended_at."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["state"] == "interrupted"
    assert report["ended_at"] is None
    rc = main(["collect", "status", "--config", str(config)])
    assert rc == 0
    assert "interrupted" in capsys.readouterr().out


def test_status_reads_a_run_still_holding_the_lease_as_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """No run_end but the lease is live under the run's own id: running."""
    from datetime import timedelta

    from assay.catalog.store import LeaseStatus

    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    capsys.readouterr()
    run_id = journal_of(tmp_path).stem
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.acquire_lease(run_id, ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["state"] == "running"


def test_status_reads_an_aborted_run_as_aborted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A run that stopped on purpose mid-way (exit 3) reads aborted."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    throttled = _FailingSource(
        RateLimitAbandoned("api.github.com", timedelta(minutes=31), timedelta(minutes=30))
    )
    fake_providers(monkeypatch, {"a": throttled})
    assert main(["collect", "--config", str(config)]) == 3
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["state"] == "aborted"
    assert report["ended_at"] is not None


# --- resume: re-enter an interrupted run ---------------------------------------------------------


class CrashAt(FakeTestRunner):
    """A runner that dies mid-candidate on call ``crash_at``, the way a killed run would."""

    def __init__(
        self, script: Sequence[tuple[int, str]], crash_at: int, error: BaseException | None = None
    ) -> None:
        super().__init__(script)
        self._crash_at = crash_at
        self._error = error or KeyboardInterrupt("crash hook")

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        if len(self.calls) + 1 >= self._crash_at:
            raise self._error
        return super().run(image_digest, tree, test_cmd, timeout)


def catalog_rows(root: Path) -> tuple[list[tuple[str, str, str, str]], list[tuple[str, str, str]]]:
    """The decision rows and the identity rows of a catalog, timestamp-free, in order."""
    db = sqlite3.connect(root / "catalog.sqlite")
    try:
        decisions = db.execute(
            "SELECT task_id, outcome, code, stage FROM decisions ORDER BY task_id"
        ).fetchall()
        records = db.execute(
            "SELECT task_id, content_hash, admission_status FROM records ORDER BY task_id"
        ).fetchall()
    finally:
        db.close()
    return decisions, records


def three_pull_history(git_repo: GitRepo) -> History:
    """One gate-skipped pull and two good ones: the shape the resume tests reuse."""
    history = History(git_repo)
    history.land(1, base_ref="develop")  # skipped at the gate: merge_target
    history.land(2)
    history.land(3)
    return history


def test_resume_reproduces_the_uninterrupted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """Interrupt a run mid-candidate, resume it, and its rows equal a clean run's —
    reached without re-listing the pages the first run had already finished."""
    history = three_pull_history(git_repo)
    full = FakeTestRunner([*good(2), *good(3)])
    (tmp_path / "ref").mkdir()
    (tmp_path / "main").mkdir()
    config_ref = write_config(
        tmp_path / "ref",
        [source_entry("a", "acme/payments-core")],
        catalog=f"file://{tmp_path / 'cat-ref'}",
    )
    config_main = write_config(
        tmp_path / "main",
        [source_entry("a", "acme/payments-core")],
        catalog=f"file://{tmp_path / 'cat-main'}",
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: full)
    assert main(["collect", "--config", str(config_ref)]) == 0

    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config_main)]) == 3
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(2), *good(3)]))

    rc = main(["collect", "resume", "--config", str(config_main)])

    assert rc == 0
    ref_rows = catalog_rows(tmp_path / "cat-ref")
    assert ref_rows == catalog_rows(tmp_path / "cat-main")
    ref_decisions, ref_records = ref_rows
    assert ref_decisions == [("github:acme/payments-core:1", "skipped", "merge_target", "gate")]
    assert [row[0] for row in ref_records] == [
        "github:acme/payments-core:2",
        "github:acme/payments-core:3",
    ]
    # the resume listed from the first run's last finished page cursor, not the window
    listings = history.calls("list_merged_pulls")
    assert len(listings) == 3
    cursor = history.landed[1].pull.merged_at
    assert cursor is not None
    assert listings[-1] == ("list_merged_pulls", str(cursor))
    # pull 1 is never fetched, in any segment; the clean run, the crash and the
    # resume each fetched exactly pull 2, and the clean run and resume also pull 3
    assert history.calls("get_diff") == [
        ("get_diff", "2"),
        ("get_diff", "3"),
        ("get_diff", "2"),
        ("get_diff", "2"),
        ("get_diff", "3"),
    ]


def test_resume_appends_to_the_same_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """The resumed run continues the interrupted run's journal: one file, a resumed line."""
    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(2), *good(3)]))

    assert main(["collect", "resume", "--config", str(config)]) == 0

    files = sorted((tmp_path / "catalog" / "state").glob("*.jsonl"))
    assert len(files) == 1
    events = events_of(files[0])
    assert kinds(events).count("resumed") == 1
    assert kinds(events)[0] == "run_start"
    assert events[-1]["kind"] == "run_end" and events[-1]["state"] == "finished"
    # the crash run took pulls 1 (decided) and 2 (interrupted); the resume re-took
    # pull 2 and took pull 3 — pull 1, now decided, was never started again
    assert kinds(events).count("candidate_started") == 4
    assert kinds(events).count("candidate_finished") == 3
    resumed = next(event for event in events if event["kind"] == "resumed")
    assert resumed["run_id"] == files[0].stem


def test_resume_repairs_a_torn_tail_before_it_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A crash mid-line leaves a partial JSON line with no trailing newline; a resume
    must drop that torn tail before appending, so its first line is not welded onto
    the partial one into one unreadable line — status still reads the whole journal."""
    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    path = journal_of(tmp_path)
    data = path.read_bytes()
    lines = data.split(b"\n")
    assert lines[-1] == b""
    # a kill -9 mid-line: cut the last line in half, leaving a partial JSON line
    path.write_bytes(b"\n".join(lines[:-2]) + b"\n" + lines[-2][:20])
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(2), *good(3)]))

    assert main(["collect", "resume", "--config", str(config)]) == 0

    raw_lines = path.read_bytes().split(b"\n")[:-1]  # the trailing empty piece aside
    unwritable = [line for line in raw_lines if not _parses_as_object(line)]
    assert not unwritable, (
        f"the journal holds {len(unwritable)} unreadable line(s): {unwritable[:1]!r}"
    )
    events = events_of(path)
    assert kinds(events).count("resumed") == 1
    assert events[-1]["kind"] == "run_end" and events[-1]["state"] == "finished"
    capsys.readouterr()  # the resume's own stdout, before status's report is read

    assert main(["collect", "status", "--config", str(config), "--json"]) == 0
    report = report_of(capsys)
    assert report["state"] == "finished"
    assert report["total"]["listed"] == 3
    assert report["total"]["candidates"] == 4
    assert report["total"]["admitted"] == 2
    assert report["total"]["skipped"] == {"merge_target": 1}


def test_resume_refuses_a_finished_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A run that already ended is not resumed: named, non-zero, nothing re-run."""
    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([*good(2), *good(3)]))
    assert main(["collect", "--config", str(config)]) == 0
    diffs_before = len(history.calls("get_diff"))

    rc = main(["collect", "resume", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "nothing to resume" in err
    assert len(history.calls("get_diff")) == diffs_before  # nothing was fetched again


def test_resume_refuses_a_config_that_no_longer_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A config edited since the run started would decide differently: refused."""
    import yaml

    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    document = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    document["sources"][0]["tenant"] = "moved"
    config.write_text(yaml.safe_dump(document), encoding="utf-8")

    rc = main(["collect", "resume", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "no longer matches" in err
    # the crash run's settled rows stand; the refusal added nothing and fetched nothing
    assert catalog_rows(tmp_path / "catalog")[0] == [
        ("github:acme/payments-core:1", "skipped", "merge_target", "gate")
    ]
    assert len(history.calls("get_diff")) == 1  # pull 2 only, in the crashed run


def test_resume_runs_only_the_interrupted_run_s_own_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A run started with ``--source a`` re-enters only a: the source set the run's
    start line recorded is what a resume runs, not every source the config names."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    assert main(["collect", "--config", str(config), "--source", "a"]) == 0
    path = journal_of(tmp_path)
    # interrupt: the run_end line is gone, every other line stands
    kept = [line for line in path.read_bytes().split(b"\n") if line and b'"run_end"' not in line]
    path.write_bytes(b"\n".join(kept) + b"\n")
    capsys.readouterr()

    assert main(["collect", "resume", "--config", str(config)]) == 0

    events = events_of(path)
    resumed = next(event for event in events if event["kind"] == "resumed")
    assert resumed["sources"] == ["a"]
    touched = [
        (str(event["kind"]), str(event.get("source")))
        for event in events
        if event["kind"] in ("page", "candidate_started", "source_finished")
    ]
    from_b = [pair for pair in touched if pair[1] == "b"]
    assert not from_b, f"resume of a --source a run collected source b: {from_b}"
    assert ("page", "a") in touched  # and a itself was actually re-run


def test_resume_refuses_a_live_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """Another run holds the catalog's lease right now: refused, not waited out."""
    from assay.catalog.store import LeaseStatus

    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert (
            catalog.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
        )
    monkeypatch.setattr(
        registry, "_SLEEP", lambda seconds: (_ for _ in ()).throw(KeyboardInterrupt("no waiting"))
    )

    rc = main(["collect", "resume", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "held by another run" in err


def test_resume_refuses_the_run_s_own_live_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """The interrupted run's own process may still be alive, holding the lease under the
    run id itself: a live lease is a live run, so resume refuses it and writes nothing."""
    from assay.catalog.store import LeaseStatus

    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    run_id = journal_of(tmp_path).stem
    # the run itself is still going: it holds (renews) the lease under its own holder id
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.acquire_lease(run_id, ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED

    rc = main(["collect", "resume", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1, f"resume of a run whose own lease is live exited {rc}"
    assert "resume refuses" in err
    # nothing was written: the journal gained no resumed line (and still ends mid-run)
    assert kinds(events_of(journal_of(tmp_path))).count("resumed") == 0
    assert kinds(events_of(journal_of(tmp_path)))[-1] != "run_end"


# --- pins: the details the mutants went after -----------------------------------------------------


@pytest.mark.parametrize("n", [99, 100, 101, 200])
def test_pages_are_journaled_in_chunks_of_exactly_one_hundred(
    n: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """A source with more pulls than one page journals a page line the moment the
    hundredth pull lands in it — chunk boundaries of exactly ``JOURNAL_PAGE_SIZE`` —
    and the trailing partial chunk when its loop ends. The page number counts the
    finished chunks, so a mid-loop flush cannot hide in a single final line."""
    history = History(git_repo)
    for number in range(1, n + 1):
        history.land(number, base_ref="develop")  # gate-skipped: no diff is ever fetched
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner([]))

    assert main(["collect", "--config", str(config)]) == 0

    pages = [
        (int(event["page"]), int(event["pulls"]), int(event["cursor"][1]))
        for event in events_of(journal_of(tmp_path))
        if event["kind"] == "page"
    ]
    full, remainder = divmod(n, 100)
    expected = [(index, 100, 100 * (index + 1)) for index in range(full)]
    if remainder:
        expected.append((full, remainder, n))
    assert pages == expected, f"pulls {n}: journaled pages {pages}, expected {expected}"


def test_status_without_run_reports_the_newest_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """The default is the latest run by its recorded start, not the first file found."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()
    journals = sorted((tmp_path / "catalog" / "state").glob("*.jsonl"))
    assert len(journals) == 2
    newest = max(journals, key=lambda path: _first_line_start(path))

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["run_id"] == newest.stem  # the later run, whichever file name it drew


def test_status_reads_an_expired_lease_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A lease row whose TTL ran out is not a live lease: interrupted, not running."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    capsys.readouterr()
    run_id = journal_of(tmp_path).stem
    # a process killed outright leaves its lease row behind; one past its TTL is not live
    db = sqlite3.connect(tmp_path / "catalog" / "catalog.sqlite")
    try:
        db.execute(
            "INSERT OR REPLACE INTO lease (id, holder, expires_at) VALUES (1, ?, ?)",
            (run_id, "2020-01-01T00:00:00+00:00"),
        )
        db.commit()
    finally:
        db.close()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["state"] == "interrupted"


def test_resume_refuses_a_journal_without_a_run_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A journal whose first line is not its run's start is not a resume point."""
    history = three_pull_history(git_repo)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: CrashAt([*good(2), *good(3)], crash_at=1))
    assert main(["collect", "--config", str(config)]) == 3
    path = journal_of(tmp_path)
    events = events_of(path)
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events[1:]), encoding="utf-8"
    )  # the run_start line is gone

    rc = main(["collect", "resume", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "no run start" in err


def test_the_page_cursor_is_the_last_finished_page_s() -> None:
    """Several page lines in: the cursor a resume lists from is the last one's."""
    events = [
        {
            "kind": "page",
            "source": "a",
            "page": 0,
            "pulls": 100,
            "cursor": ["2026-12-01T09:00:00+00:00", 100],
        },
        {
            "kind": "page",
            "source": "a",
            "page": 1,
            "pulls": 3,
            "cursor": ["2026-12-01T10:00:00+00:00", 103],
        },
        {
            "kind": "page",
            "source": "b",
            "page": 0,
            "pulls": 1,
            "cursor": ["2026-12-01T08:00:00+00:00", 7],
        },
    ]

    assert page_cursor(events, "a") == datetime.fromisoformat("2026-12-01T10:00:00+00:00")
    assert page_cursor(events, "b") == datetime.fromisoformat("2026-12-01T08:00:00+00:00")
    assert page_cursor(events, "c") is None


def test_status_of_a_finished_run_does_not_recreate_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """A closed run is read from its journal alone: the catalog stays untouched."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))
    assert main(["collect", "--config", str(config)]) == 0
    # the catalog database goes away; the journal under state/ is what status reads
    (tmp_path / "catalog" / "catalog.sqlite").unlink()
    capsys.readouterr()

    rc = main(["collect", "status", "--config", str(config), "--json"])

    report = report_of(capsys)
    assert rc == 0
    assert report["state"] == "finished"
    assert not (tmp_path / "catalog" / "catalog.sqlite").exists()


def test_a_bound_run_journals_stopped_max_pulls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """A source stopped by `max_pulls_per_run` journals that reason, done it is not."""
    history = History(git_repo)
    history.land(1)
    history.land(2)
    entry = source_entry("a", "acme/payments-core")
    config = write_config(tmp_path, [entry], max_pulls_per_run=1)
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    finished = [
        event for event in events_of(journal_of(tmp_path)) if event["kind"] == "source_finished"
    ]
    assert finished == [
        {**finished[0], "kind": "source_finished", "source": "a", "stopped": "max_pulls"}
    ]


def test_a_failed_build_is_journaled_as_a_build_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A source whose image build fails is journaled aborted with the build class."""
    from test_collect_cli import CLEAN_RECIPE, dockerfile_entry

    from assay.testing.fake_docker import FakeDocker

    config = write_config(tmp_path, [dockerfile_entry("a", "acme/a", tmp_path, CLEAN_RECIPE)])
    fake_providers(monkeypatch, {"a": gated_source()})
    monkeypatch.setattr(
        registry, "_BUILD_PROCESS", lambda: FakeDocker(build_results=[(1, "", "no")])
    )
    capsys.readouterr()

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    aborted = [
        event for event in events_of(journal_of(tmp_path)) if event["kind"] == "source_aborted"
    ]
    assert aborted == [{**aborted[0], "kind": "source_aborted", "source": "a", "class": "build"}]


def test_the_funnel_sums_repeated_reasons_within_one_source() -> None:
    """Two skips of one reason in a single source count twice, not once."""
    events: list[dict[str, object]] = [
        _run_start("a"),
        {"kind": "candidate_started", "source": "a", "task_id": "t1", "pull": 1},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t1",
            "outcome": "skipped",
            "code": "merge_target",
            "stage": "gate",
        },
        {"kind": "candidate_started", "source": "a", "task_id": "t2", "pull": 2},
        {
            "kind": "candidate_finished",
            "source": "a",
            "task_id": "t2",
            "outcome": "skipped",
            "code": "merge_target",
            "stage": "gate",
        },
    ]

    report = funnel(events, run_id="assay-x", live_holder=None)

    sources = report["sources"]
    assert isinstance(sources, dict)
    entry = sources["a"]
    assert entry == {
        "listed": 0,
        "candidates": 2,
        "skipped": {"merge_target": 2},
        "admitted": 0,
        "review": 0,
        "rejected": 0,
        "duplicate": 0,
        "aborted": 0,
    }
    total = report["total"]
    assert isinstance(total, dict)
    assert total["skipped"] == {"merge_target": 2}


# --- pins the whole-file judgment of journal.py surfaced ----------------------------


def test_the_page_line_holds_a_none_cursor_for_a_page_without_a_cursor(tmp_path: Path) -> None:
    journal = RunJournal(tmp_path, "run-1")
    journal.page("a", 0, 1, (None, 3))
    journal.page("a", 1, 1, None)
    journal.close()

    events = read_events(journal.path)
    assert events[0]["cursor"] == [None, 3]
    assert events[1]["cursor"] is None


def test_page_cursor_answers_none_for_a_cursor_whose_time_is_not_text(
    tmp_path: Path,
) -> None:
    events = [{"kind": "page", "source": "a", "page": 0, "pulls": 1, "cursor": [None, 3]}]

    assert page_cursor(events, "a") is None


def test_page_cursor_answers_none_for_an_empty_cursor(tmp_path: Path) -> None:
    events = [{"kind": "page", "source": "a", "page": 0, "pulls": 1, "cursor": []}]

    assert page_cursor(events, "a") is None


def test_find_journal_without_a_run_id_answers_the_latest_started_journal(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    early = tmp_path / "state" / "early.jsonl"
    late = tmp_path / "state" / "late.jsonl"
    early.write_text(json.dumps({"kind": "run_start", "ts": "2026-01-01T00:00:00+00:00"}) + "\n")
    late.write_text(json.dumps({"kind": "run_start", "ts": "2026-06-01T00:00:00+00:00"}) + "\n")
    os.utime(early, (1_000_000, 1_000_000))
    os.utime(late, (2_000_000, 2_000_000))

    assert find_journal(tmp_path, None) == late


def test_find_journal_falls_back_to_the_mtime_when_no_journal_records_a_start(
    tmp_path: Path,
) -> None:
    (tmp_path / "state").mkdir()
    old = tmp_path / "state" / "old.jsonl"
    new = tmp_path / "state" / "new.jsonl"
    old.write_text("not a start line\n")
    new.write_text("not a start line either\n")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))

    assert find_journal(tmp_path, None) == new


def test_an_image_built_event_names_the_source_and_the_digest(tmp_path: Path) -> None:
    journal = RunJournal(tmp_path, "run-1")

    journal.image_built("a", "sha256:" + "aa" * 32)
    journal.image_overlaid("b", "sha256:" + "bb" * 32, "sha256:" + "cc" * 32)
    journal.image_rebuilt("c", "sha256:" + "dd" * 32)
    journal.image_reused("d", "sha256:" + "ee" * 32)
    journal.close()

    events = read_events(journal.path)
    built = next(event for event in events if event["kind"] == "image_built")
    overlaid = next(event for event in events if event["kind"] == "image_overlaid")
    rebuilt = next(event for event in events if event["kind"] == "image_rebuilt")
    reused = next(event for event in events if event["kind"] == "image_reused")
    assert (built["source"], built["digest"]) == ("a", "sha256:" + "aa" * 32)
    assert (overlaid["source"], overlaid["digest"], overlaid["lock"]) == (
        "b",
        "sha256:" + "bb" * 32,
        "sha256:" + "cc" * 32,
    )
    assert (rebuilt["source"], rebuilt["digest"]) == ("c", "sha256:" + "dd" * 32)
    assert (reused["source"], reused["digest"]) == ("d", "sha256:" + "ee" * 32)


def test_a_source_aborted_event_is_one_json_object_with_a_time(tmp_path: Path) -> None:
    journal = RunJournal(tmp_path, "run-1")
    journal.source_aborted("a", "transport")
    journal.close()

    events = read_events(journal.path)
    assert events[0]["kind"] == "source_aborted"
    assert events[0]["source"] == "a"
    assert datetime.fromisoformat(str(events[0]["ts"])) is not None


def test_the_funnel_counts_a_source_across_repeated_events(tmp_path: Path) -> None:
    events: list[dict[str, object]] = [
        {"kind": "run_start", "ts": "2026-01-01T00:00:00+00:00", "run_id": "r", "sources": ["a"]},
        {"kind": "page", "source": "a", "page": 0, "pulls": 2, "cursor": None},
        {"kind": "page", "source": "a", "page": 1, "pulls": 3, "cursor": None},
        {"kind": "candidate_finished", "source": "a", "outcome": "admitted", "code": None},
        {"kind": "candidate_finished", "source": "a", "outcome": "admitted", "code": None},
        {"kind": "candidate_finished", "source": "a", "outcome": "review", "code": None},
        {"kind": "candidate_finished", "source": "a", "outcome": "rejected", "code": "x"},
        {"kind": "candidate_finished", "source": "a", "outcome": "rejected", "code": "y"},
        {"kind": "candidate_finished", "source": "a", "outcome": "rejected", "code": "z"},
        {"kind": "candidate_finished", "source": "a", "outcome": "duplicate", "code": None},
        {"kind": "candidate_finished", "source": "a", "outcome": "duplicate", "code": None},
        {"kind": "source_aborted", "source": "a", "class": "git"},
        {"kind": "run_end", "ts": "2026-01-02T00:00:00+00:00", "state": "finished"},
    ]

    report = funnel(events, run_id="r", live_holder=None)
    sources = report["sources"]
    assert isinstance(sources, dict)
    entry = sources["a"]
    assert entry["listed"] == 5
    assert entry["admitted"] == 2
    assert entry["review"] == 1
    assert entry["rejected"] == 3
    assert entry["duplicate"] == 2
    assert entry["aborted"] == 1


def test_the_counts_line_joins_two_skip_reasons_with_a_comma() -> None:
    from assay.collect.journal import counts_line

    line = counts_line({"listed": 1, "skipped": {"no_test_change": 1, "not_merged": 2}})

    assert "no_test_change 1, not_merged 2" in line, line


def test_read_events_names_the_number_of_a_line_that_is_not_json(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    path.write_text('{"kind": "run_start"}\nnot json\n', encoding="utf-8")

    with pytest.raises(JournalError) as exc:
        read_events(path)
    assert "line 2" in str(exc.value)


def test_read_events_names_the_number_of_a_line_that_is_not_an_object(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    path.write_text('{"kind": "run_start"}\n[1, 2]\n', encoding="utf-8")

    with pytest.raises(JournalError) as exc:
        read_events(path)
    assert "line 2" in str(exc.value)
