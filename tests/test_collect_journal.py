"""The run journal (E4): what a run writes as it progresses, and what reads it back.

Every test drives the CLI the way a user does, with the fakes injected through
``assay.collect.registry``; the journal is read back through ``assay.collect.journal``.
No test reaches the network or a docker daemon.
"""

from __future__ import annotations

import json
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
from test_collect_pipeline import History, good

import assay.collect.registry as registry
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect.journal import RunJournal, read_events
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
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_JOURNAL_TOKEN"})],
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
