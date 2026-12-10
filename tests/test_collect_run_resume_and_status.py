"""``assay.collect.run``'s entry points called in this process: ``run_collect``'s
defaults, env and scratch directory, the lease it waits on, ``_report_removals``,
and what ``run_resume`` and ``run_status`` plan, refuse and print.

The CLI's argument passing is ``test_cli_main_dispatch``'s subject; here the three
functions run directly (the first run of a resume test goes through ``main``, the way
a user starts the run a resume re-enters). Fakes are injected through
``assay.collect.registry``. No test reaches the network or a docker daemon.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_collect_cli import (
    CLEAN_RECIPE,
    _FailingSource,
    dockerfile_entry,
    fake_providers,
    gated_source,
    source_entry,
    write_config,
)
from test_collect_journal import events_of, journal_of

import assay.collect.registry as registry
from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.cli import main
from assay.collect.journal import JournalError
from assay.collect.run import run_collect, run_resume, run_status
from assay.config.loader import config_hash, load_config
from assay.config.schema import RemovePolicy
from assay.sources.base import SourceProvider
from assay.testing.fake_docker import FakeDocker

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# --- run_collect: its defaults, its env, its scratch directory -----------------------------------


def test_a_run_waits_for_a_held_lease_and_then_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_collect` without --no-wait polls a held lease free and then processes: a
    no-wait default would print `held` at once and leave the watermark where it was."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    other = FileCatalog(tmp_path / "catalog")
    assert other.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
    sleeps: list[float] = []

    def free_the_lease(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            other.release_lease("another-run")

    monkeypatch.setattr(registry, "_SLEEP", free_the_lease)

    rc = run_collect(load_config(str(config)))

    assert rc == 0
    assert sleeps == [1.0, 1.0], sleeps  # one poll a second until the holder leaves
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
    other.close()


def test_a_run_resolves_its_credentials_from_the_env_it_is_handed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A credential only the env mapping answers must resolve: falling back to the
    # process environment would fail the run with an unset-variable config error.
    var = "ASSAY_RUN_COLLECT_ENV_TOKEN"
    monkeypatch.delenv(var, raising=False)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": var})],
    )
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = run_collect(load_config(str(config)), env={var: "token-value-not-in-os-environ"})

    assert rc == 0
    assert var not in os.environ  # the value really came from the mapping alone


def test_a_dry_run_under_no_wait_prepares_the_provider_with_max_wait_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dry run's blessing is one a real run cannot contradict: under --no-wait the
    # real run's client abandons rather than sleeps (max_wait 0), so the dry run's
    # provider request must carry that same zeroed rate limit.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    captured: list[Any] = []

    def capture(request: Any) -> SourceProvider:
        captured.append(request)
        return gated_source()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": capture})

    rc = run_collect(load_config(str(config)), dry_run=True, no_wait=True)

    assert rc == 0
    assert len(captured) == 1, f"expected one prepared source, got {len(captured)}"
    assert captured[0].rate_limit.max_wait == timedelta(0), captured[0].rate_limit


def test_the_run_makes_its_scratch_workdir_with_the_assay_collect_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scratch tree is named assay-collect-…: a default-prefixed, decorated or
    # uppercased name would litter the temporary directory with unidentifiable trees.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    prefixes: list[str] = []
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording(prefix: str) -> str:
        prefixes.append(prefix)
        path = real_mkdtemp(prefix=prefix)
        made.append(path)
        return path

    monkeypatch.setattr("tempfile.mkdtemp", recording)

    rc = run_collect(load_config(str(config)))

    assert rc == 0
    assert prefixes == ["assay-collect-"], prefixes
    assert len(made) == 1
    assert not Path(made[0]).exists()  # and the tree is the run's, removed at the end


def test_a_run_survives_a_scratch_workdir_it_cannot_fully_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The workdir's removal at the run's end ignores what it cannot delete: a run
    # must not die in its own cleanup because one leftover cannot be unlinked.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    stuck: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def planting(prefix: str) -> str:
        path = Path(real_mkdtemp(prefix=prefix))
        locked = path / "locked-leftover"
        locked.mkdir()
        (locked / "child.txt").write_text("stuck\n", encoding="utf-8")
        locked.chmod(0o555)  # no write permission: nothing inside can be unlinked
        stuck.append(locked)
        return str(path)

    monkeypatch.setattr("tempfile.mkdtemp", planting)
    try:
        rc = run_collect(load_config(str(config)))
    finally:
        for locked in stuck:
            locked.chmod(0o755)  # let the test's own tmp cleanup take it away again

    assert rc == 0


# --- run_collect: the lease it waits on ----------------------------------------------------------


def test_a_lease_held_past_the_wait_is_reported_in_one_plain_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The give-up report is one exact line on stdout: a script matching it must not
    # depend on a decorated or capitalised variant.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    other = FileCatalog(tmp_path / "catalog")
    other.acquire_lease("another-run", ttl=timedelta(days=3650))

    class _Clock:
        """A monotonic clock an hour a poll, so the wait gives up after the first."""

        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

    clock = _Clock()
    polls: list[float] = []

    def poll_and_jump(seconds: float) -> None:
        polls.append(seconds)
        clock.now += 3600.0

    monkeypatch.setattr(registry, "_SLEEP", poll_and_jump)
    monkeypatch.setattr("time.monotonic", clock.monotonic)

    rc = run_collect(load_config(str(config)))

    out = capsys.readouterr().out
    assert rc == 0
    assert polls == [1.0], polls  # one poll, then the cap — not a poll forever
    assert "the catalog's lease is held by another run" in out.splitlines(), out
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None  # reported, not processed
    other.close()


# --- run_resume: what it plans, what it refuses --------------------------------------------------


def test_a_resume_of_a_named_ended_run_refuses_that_run_not_the_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `run_resume` with a run id plans that run's journal: refusing the older, ended
    # run must name it — reading the latest journal instead would re-enter the
    # interrupted run nobody asked about.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    assert main(["collect", "--config", str(config)]) == 0
    first = journal_of(tmp_path).stem
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    # the real refusal happens before any source runs, so the provider the resume would
    # use is never contacted; a quiet one here keeps a mutant that reads the latest
    # journal from dying on this crashing provider instead of on the refusal itself
    fake_providers(monkeypatch, {"a": gated_source()})

    with pytest.raises(JournalError) as excinfo:
        run_resume(load_config(str(config)), run_id=first)

    assert f"run {first} already ended" in str(excinfo.value), str(excinfo.value)


def test_a_resume_refusal_names_the_state_the_run_ended_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `already ended (finished)` is what tells the reader why: a refusal that lost
    # the state leaves nothing to go on.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    assert main(["collect", "--config", str(config)]) == 0

    with pytest.raises(JournalError) as excinfo:
        run_resume(load_config(str(config)))

    assert "already ended (finished)" in str(excinfo.value), str(excinfo.value)


def test_the_resumed_line_records_the_config_digest_and_the_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The `resumed` line is the run's own record that it re-entered: it carries the
    # digest of the config as loaded, and the ids the interrupted run re-entered with.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    fake_providers(monkeypatch, {"a": gated_source()})
    loaded = load_config(str(config))

    assert run_resume(loaded) == 0

    resumed = [event for event in events_of(journal_of(tmp_path)) if event["kind"] == "resumed"]
    assert len(resumed) == 1, resumed
    assert resumed[0]["config_hash"] == config_hash(loaded), resumed[0]
    assert resumed[0]["sources"] == ["a"], resumed[0]


def test_a_resume_refused_by_the_run_s_own_live_lease_says_whose_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A lease under the run's own id means the run is still going; one under another
    # id means a different run holds it. The refusal must say which — the reader's
    # whole decision (kill the process, or wait) hangs on whose lease it is.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    run_id = journal_of(tmp_path).stem
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.acquire_lease(run_id, ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
    # the refusal comes before any source runs: a quiet provider here keeps a mutant that
    # skips the refusal from dying on the crashing one instead of on the refusal itself
    fake_providers(monkeypatch, {"a": gated_source()})

    with pytest.raises(JournalError) as excinfo:
        run_resume(load_config(str(config)))

    expected = f"run {run_id}'s lease is held by the run's own id (the run is still running)"
    assert expected in str(excinfo.value), str(excinfo.value)


def test_a_resume_resolves_credentials_from_the_env_it_is_handed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `run_resume` forwards its env to the resumed run: a credential only the mapping
    # answers must resolve on the resume too, not fall back to the process env.
    var = "ASSAY_RESUME_ENV_TOKEN"
    monkeypatch.setenv(var, "first-run-token-value")
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": var})],
    )
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    monkeypatch.delenv(var)  # the resumed run must live on the mapping alone
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = run_resume(load_config(str(config)), env={var: "resume-token-value"})

    assert rc == 0


def test_a_resume_resolves_a_dockerfile_against_the_config_s_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `run_resume` forwards config_dir: the recipe a relative environment.dockerfile
    # names is read from the config's directory, not from wherever the process
    # stands — without it the resume would refuse a config the first run accepted.
    conf = tmp_path / "conf"
    conf.mkdir()
    config = write_config(conf, [dockerfile_entry("a", "acme/a", conf, CLEAN_RECIPE)])
    # the build runs before the listing, so the crashing first run builds too: a fresh
    # scripted fake per build_process() call serves both runs
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: FakeDocker())
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = run_resume(load_config(str(config)), config_dir=conf)

    assert rc == 0
    resumed = [event for event in events_of(journal_of(conf)) if event["kind"] == "resumed"]
    assert len(resumed) == 1, resumed  # and the resume really re-entered the run


def test_a_resume_of_a_start_line_that_lost_its_sources_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A journal whose run start no longer carries a sources list is still a resume
    # point: with nothing recorded, the resume falls back to the config's own
    # selection instead of dying on a TypeError mid-plan.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})
    assert main(["collect", "--config", str(config)]) == 3
    path = journal_of(tmp_path)
    events = events_of(path)
    events[0]["sources"] = None  # the start line lost its list
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    fake_providers(monkeypatch, {"a": gated_source()})

    assert run_resume(load_config(str(config))) == 0

    resumed = [event for event in events_of(path) if event["kind"] == "resumed"]
    assert len(resumed) == 1, resumed
    assert resumed[0]["sources"] == ["a"], resumed[0]  # the config's own selection


# --- _report_removals ----------------------------------------------------------------------------


def test_a_run_reports_every_removal_the_config_no_longer_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A removal of a source the config names again skips only itself: it must not
    # stop the removals after it from being printed and journalled.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.remove_source("a", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=T0)
        catalog.remove_source(
            "gone", policy=RemovePolicy.RETIRE, removed_by="ops", removed_at=T0 + timedelta(1)
        )

    rc = main(["collect", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "source gone: removed (policy retire), not contacted" in out.splitlines(), out
    assert not any("source a: removed" in line for line in out.splitlines())
    removed = [
        event for event in events_of(journal_of(tmp_path)) if event["kind"] == "source_removed"
    ]
    assert len(removed) == 1, removed
    assert (removed[0]["source"], removed[0]["policy"]) == ("gone", "retire"), removed[0]


# --- run_status: the reports it prints -----------------------------------------------------------


def test_status_without_the_json_flag_prints_the_human_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `run_status` prints the human summary unless as_json is passed: a JSON object
    # there would break every reader of the plain `run <id>: <state>` first line.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()
    run_id = journal_of(tmp_path).stem

    rc = run_status(load_config(str(config)))

    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines(), f"status printed nothing: {out!r}"
    assert out.splitlines()[0] == f"run {run_id}: finished", out.splitlines()[0]


def test_status_names_a_run_by_its_journal_when_the_lines_do_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A journal whose lines carry no run id (a hand-repaired file, say) is reported
    # under the name it was asked for: the file's own stem.
    root = tmp_path / "catalog"
    (root / "state").mkdir(parents=True)
    (root / "state" / "hand-repaired.jsonl").write_text(
        json.dumps({"kind": "run_start", "ts": "2026-12-01T10:00:00+00:00", "sources": ["a"]})
        + "\n"
        + json.dumps({"kind": "run_end", "ts": "2026-12-01T10:05:00+00:00", "state": "finished"})
        + "\n",
        encoding="utf-8",
    )
    config = write_config(tmp_path, [source_entry("a", "acme/a")], catalog=f"file://{root}")

    rc = run_status(load_config(str(config)), run_id="hand-repaired", as_json=True)

    assert rc == 0
    report: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert report["run_id"] == "hand-repaired", report
    assert report["state"] == "finished", report


def test_status_json_prints_its_keys_sorted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `--json` prints one sort_keys object: the same bytes whatever dict order the
    # interpreter keeps — readers diff and grep that output.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = run_status(load_config(str(config)), as_json=True)

    out = capsys.readouterr().out
    assert rc == 0
    keys = list(json.loads(out, object_pairs_hook=lambda pairs: [key for key, _ in pairs]))
    assert keys == sorted(keys), out
    assert keys[0] == "config_hash", out  # not the dict's own insertion order
