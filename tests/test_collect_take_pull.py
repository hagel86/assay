"""Behaviour of ``_take_pull``: candidate layout, gold-binary errors, journal fields,
commit timestamps, the shallow snapshots and linker/tracker wiring."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import GitRepo
from test_collect_pipeline import (
    HOUR,
    IMAGE,
    SOURCE_ID,
    T0,
    Clock,
    GitInspectRunner,
    History,
    a_ticket,
    decision_of,
    good,
    link_one,
    make_effective,
    record_of,
    run_once,
    tracked,
)

from assay.catalog.store import FileCatalog, Stamp
from assay.collect.journal import RunJournal, read_events
from assay.collect.pipeline import _take_pull, collect_source
from assay.config.errors import ConfigError
from assay.config.loader import config_hash
from assay.config.schema import EnvironmentConfig, SnapshotConfig
from assay.sources.base import Commit
from assay.testing.fake_testrunner import FakeTestRunner
from assay.testing.fake_tracker import FakeTracker
from assay.trackers.base import Candidate

LOGO = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-bytes"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def catalog(tmp_path: Path, clock: Clock) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog", clock=clock) as opened:
        yield opened


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


class _LayoutRunner(FakeTestRunner):
    """Records the candidate directory's entries while validation runs."""

    def __init__(self, script: Sequence[tuple[int, str] | Exception], candidate_dir: Path) -> None:
        super().__init__(script)
        self._candidate_dir = candidate_dir
        self.entries_during_run: list[str] = []
        self.repo_is_git = False

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        if not self.entries_during_run and self._candidate_dir.is_dir():
            self.entries_during_run = sorted(p.name for p in self._candidate_dir.iterdir())
            self.repo_is_git = (self._candidate_dir / "repo" / ".git").is_dir()
        return super().run(image_digest, tree, test_cmd, timeout)


def test_a_candidate_builds_its_repo_and_three_trees_under_its_pull_number_and_forwards_timeout(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    workdir = tmp_path / "work"
    workdir.mkdir()
    candidate_dir = workdir / "1"
    custom_timeout = timedelta(seconds=77)
    effective = make_effective(
        environment=EnvironmentConfig(
            test_cmd=("python", "-m", "pytest", "tests"),
            log_parser="pytest_json",
            test_timeout=custom_timeout,
        )
    )
    runner = _LayoutRunner(good(1), candidate_dir)

    result = collect_source(
        effective,
        history.source,
        catalog,
        runner,  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert runner.entries_during_run == ["base", "repo", "with_fix", "with_tests"], (
        f"unexpected candidate layout: {runner.entries_during_run}"
    )
    assert runner.repo_is_git, "candidate repo directory did not hold a git repository"
    assert runner.calls[0].tree == candidate_dir / "base", runner.calls[0].tree
    assert runner.calls[1].tree == candidate_dir / "with_tests", runner.calls[1].tree
    assert runner.calls[4].tree == candidate_dir / "with_fix", runner.calls[4].tree
    assert {call.timeout for call in runner.calls} == {custom_timeout}, [
        call.timeout for call in runner.calls
    ]


def test_a_non_transient_git_error_fetching_gold_binaries_rejects_the_pull_at_split(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A pull with a binary gold file whose merge commit is absent from the clone fails
    # fetch_gold_binaries with a non-transient GitError, decided rejected/git_error/split.
    landed = history.land(1, binaries={"assets/logo.png": LOGO})
    history.source.add_pull(
        replace(landed.pull, merge_commit_sha="f" * 40),
        files=landed.files,
        merge_base=landed.merge_base,
    )
    runner = FakeTestRunner([])

    result = run_once(history, catalog, runner, tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    ), decision
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),), result.decisions
    assert runner.calls == [], "validation ran after a gold-binary git error"


def test_a_run_journal_records_candidate_started_and_gate_decisions_with_exact_fields(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    history.land(2, {"src/only.py": "X = 2\n"})
    workdir = tmp_path / "work"
    workdir.mkdir()
    journal = RunJournal(tmp_path / "catalog", "run-fields")
    try:
        result = collect_source(
            make_effective(),
            history.source,
            catalog,
            FakeTestRunner(good(1)),  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=workdir,
            holder="run-1",
            journal=journal,
        )
    finally:
        journal.close()

    assert result.records == ("github:acme/payments-core:1",), result
    events = read_events(journal.path)
    started = [event for event in events if event["kind"] == "candidate_started"]
    assert [(e["source"], e["task_id"], e["pull"]) for e in started] == [
        (SOURCE_ID, "github:acme/payments-core:1", 1),
        (SOURCE_ID, "github:acme/payments-core:2", 2),
    ], started
    finished = [event for event in events if event["kind"] == "candidate_finished"]
    assert [(e["source"], e["task_id"], e["outcome"], e["code"], e["stage"]) for e in finished] == [
        (SOURCE_ID, "github:acme/payments-core:1", "admitted", None, None),
        (SOURCE_ID, "github:acme/payments-core:2", "skipped", "no_test_change", "gate"),
    ], finished


def test_a_duplicate_pull_from_assembly_journals_its_decision_and_reports_it_in_results(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    # Pull 2 carries the exact same base commit and patches as pull 1: validation passes
    # and assemble() decides it as a duplicate against pull 1's content hash.
    pull2 = replace(
        landed.pull,
        number=2,
        title="Pull 2",
        merged_at=T0 + 2 * HOUR,
        updated_at=T0 + 2 * HOUR,
    )
    history.source.add_pull(pull2, files=landed.files, merge_base=landed.merge_base)
    workdir = tmp_path / "work"
    workdir.mkdir()
    journal = RunJournal(tmp_path / "catalog", "run-dup")
    try:
        result = collect_source(
            make_effective(),
            history.source,
            catalog,
            FakeTestRunner([*good(1), *good(1)]),  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=workdir,
            holder="run-1",
            journal=journal,
        )
    finally:
        journal.close()

    assert result.records == ("github:acme/payments-core:1",), result
    assert result.decisions == (("github:acme/payments-core:2", "duplicate"),), result.decisions
    events = read_events(journal.path)
    dup_events = [
        event
        for event in events
        if event["kind"] == "candidate_finished"
        and event["task_id"] == "github:acme/payments-core:2"
    ]
    assert len(dup_events) == 1, dup_events
    dup = dup_events[0]
    assert (dup["source"], dup["task_id"], dup["outcome"], dup["code"], dup["stage"]) == (
        SOURCE_ID,
        "github:acme/payments-core:2",
        "duplicate",
        "duplicate",
        "dedup",
    ), dup

    # Without a journal, an assembled Decision still records cleanly without crashing.
    pull3 = replace(
        landed.pull,
        number=3,
        title="Pull 3",
        merged_at=T0 + 3 * HOUR,
        updated_at=T0 + 3 * HOUR,
    )
    history.source.add_pull(pull3, files=landed.files, merge_base=landed.merge_base)
    without_journal = collect_source(
        make_effective(),
        history.source,
        catalog,
        FakeTestRunner(good(1)),  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-2",
        journal=None,
    )
    assert without_journal.decisions == (("github:acme/payments-core:3", "duplicate"),), (
        without_journal.decisions
    )


def test_a_tracked_pull_publishes_its_earliest_commit_time_on_the_record(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    earliest = T0 - 3 * HOUR
    later = T0 - HOUR
    merge_sha = landed.pull.merge_commit_sha or ""
    history.source.add_pull(
        landed.pull,
        files=landed.files,
        commits=[
            Commit(merge_sha, (landed.pull.base_sha,), later, later, "later commit"),
            Commit(merge_sha, (landed.pull.base_sha,), earliest, earliest, "earliest commit"),
        ],
        merge_base=landed.merge_base,
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=link_one(history, a_ticket()),
    )

    assert result.records == ("github:acme/payments-core:1",), result
    record = record_of(catalog, 1)
    assert record.source.first_commit_at == earliest, record.source.first_commit_at


def test_a_tracked_pull_with_no_commits_assembles_with_no_first_commit_time(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    history.source.add_pull(
        landed.pull, files=landed.files, commits=(), merge_base=landed.merge_base
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=link_one(history, a_ticket()),
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert record_of(catalog, 1).source.first_commit_at is None


def test_an_untracked_pull_with_no_commits_assembles_with_no_first_commit_time(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    history.source.add_pull(
        landed.pull, files=landed.files, commits=(), merge_base=landed.merge_base
    )

    result = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)

    assert result.records == ("github:acme/payments-core:1",), result
    assert record_of(catalog, 1).source.first_commit_at is None


def test_take_pull_refuses_a_tracked_source_without_a_linker_or_tracker(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    effective = tracked()
    workdir = tmp_path / "work"
    workdir.mkdir()

    with pytest.raises(ConfigError):
        _take_pull(
            landed.pull,
            effective=effective,
            provider=history.source,
            catalog=catalog,
            runner=FakeTestRunner([]),  # type: ignore[arg-type]
            stamp=Stamp("0.1.0", config_hash(effective)),
            image_digest=IMAGE,
            workdir=workdir,
            linked_tickets=None,
            tracker=None,
        )


def test_a_tracked_source_with_an_explicit_ticket_linker_does_not_resolve_a_missing_candidate(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # When linked_tickets is supplied explicitly alongside a tracker, the gate consults
    # linked_tickets without building a Candidate, so tracker.resolve must not be called.
    history.land(1)
    fake_tracker = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        link_sources=("closing_reference",),
    )
    workdir = tmp_path / "work"
    workdir.mkdir()

    result = collect_source(
        tracked(),
        history.source,
        catalog,
        FakeTestRunner(good(1)),  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
        linked_tickets=lambda _pull: ("12",),
        tracker=fake_tracker,
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert fake_tracker.asked == [], (
        f"expected explicit linker only, got asked={fake_tracker.asked}"
    )
    assert fake_tracker.resolved == [], (
        f"tracker.resolve should not run without a Candidate, got {fake_tracker.resolved}"
    )


# --- what a record carries from the run's arguments ----------------------------------------------


def test_a_tracked_pull_passes_its_candidate_text_to_the_tracker(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The candidate the gate builds carries the pull's title, body and commit messages:
    # what the tracker's linking and the hints cut are read from.
    landed = history.land(1)
    seen: list[Candidate] = []

    class Remembering(FakeTracker):
        def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
            seen.append(candidate)
            return super().link_keys(candidate)

    tracker = Remembering(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        link_sources=("closing_reference",),
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=tracker,
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert len(seen) == 1, f"expected one candidate built, got {len(seen)}"
    built = seen[0]
    assert (built.repo, built.pull_number) == ("acme/payments-core", 1), built
    assert built.title == landed.pull.title, built.title
    assert built.body == landed.pull.body, built.body
    assert built.commit_messages == (f"pull {landed.pull.number}",), built.commit_messages


def test_a_record_carries_the_recipe_digest_a_dockerfile_run_was_given(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # dockerfile_ref rides through _take_pull into the record's environment: a recipe
    # digest given to collect_source is the digest stored, not None.
    landed = history.land(1)
    recipe_digest = "sha256:" + "d0c0" * 16
    workdir = tmp_path / "work"
    workdir.mkdir()

    result = collect_source(
        make_effective(),
        history.source,
        catalog,
        FakeTestRunner(good(1)),  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
        dockerfile_ref=recipe_digest,
    )

    assert result.records == ("github:acme/payments-core:1",), result
    record = record_of(catalog, 1)
    assert record.environment.dockerfile_ref == recipe_digest, record.environment.dockerfile_ref
    assert record.source.merge_commit == landed.pull.merge_commit_sha


def runner_out(probes: dict[str, subprocess.CompletedProcess[bytes]], name: str) -> str:
    """The text one of the runner's git probes printed."""
    return probes[name].stdout.decode("utf-8", "replace").strip()


def scratches_of(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every scratch directory the pipeline makes.

    Kept alive for the length of the test, so only the run's own cleanup can remove one.
    """
    scratches: list[str] = []
    held: list[object] = []
    make_scratch: Callable[..., tempfile.TemporaryDirectory[str]] = tempfile.TemporaryDirectory

    def recording(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory[str]:
        scratch = make_scratch(*args, **kwargs)
        scratches.append(scratch.name)
        held.append(scratch)
        return scratch

    monkeypatch.setattr("tempfile.TemporaryDirectory", recording)
    monkeypatch.setattr("assay.git.tempfile.TemporaryDirectory", recording)
    return scratches


def test_a_shallow_run_passes_its_snapshot_git_into_every_smoke_tree(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The smoke trees' .git is copied from the scratch the pipeline exports, so a copy
    # from the wrong source (scratch/.GIT) or a base export into the wrong directory
    # (candidate base in XXbaseXX) leaves the trees without a working repository, and
    # the runner's probes fail.
    landed = history.land(1)
    history.land(2, {"src/only.py": "X = 2\n"})  # pull 2's merge must not be in the history
    base = landed.merge_base.base_commit
    runner = GitInspectRunner(good(1))
    scratches = scratches_of(monkeypatch)

    result = run_once(
        history,
        catalog,
        runner,
        tmp_path,
        effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
    )

    assert result.records == ("github:acme/payments-core:1",), result
    assert runner.tree_probes, "the runner inspected no tree"
    for probes in runner.tree_probes:
        assert runner_out(probes, "inside") == "true", runner_out(probes, "inside")
        assert runner_out(probes, "head") == base, runner_out(probes, "head")
        assert runner_out(probes, "rev_list") == base, runner_out(probes, "rev_list")
        assert runner_out(probes, "log_all") == base, runner_out(probes, "log_all")
        assert runner_out(probes, "remote") == "", runner_out(probes, "remote")
    # The scratch directories the run made are gone once it is over.
    assert scratches, "the run made no scratch directory"
    assert all(not Path(name).exists() for name in scratches), (
        f"scratches survived the run: {scratches}"
    )
