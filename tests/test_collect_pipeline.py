"""``collect_source``: one source, one run (COLLECTOR 5.8), over a real git repository."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import GitRepo

import assay
from assay import git
from assay.catalog.records import (
    AdmissionStatus,
    Decision,
    TaskRecord,
    TrackerInfo,
    VerificationTier,
    Watermark,
)
from assay.catalog.store import FileCatalog, LeaseStatus, Stamp
from assay.collect.journal import RunJournal, read_events
from assay.collect.pipeline import LEASE_TTL, CollectResult, collect_source, split_rejection_code
from assay.collect.record import build_statement
from assay.config.errors import ConfigError
from assay.config.loader import EffectiveSourceConfig, config_hash
from assay.config.schema import (
    EnvironmentConfig,
    IssueTrackerConfig,
    RateLimitConfig,
    RetryConfig,
    ReviewConfig,
    SnapshotConfig,
    SourceConfig,
)
from assay.git import GitError
from assay.review import queue
from assay.sources.base import Commit, MergeBase, PatchFile, PullRequest
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner
from assay.testing.fake_tracker import FakeTracker
from assay.trackers.base import IssueTracker, Ticket, TicketComment
from assay.transport.http import HttpStatusError, TransportError

IMAGE = "sha256:" + "5c9d" * 16
T0 = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
START = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
SOURCE_ID = "payments-core"


class Clock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_effective(
    max_pulls_per_run: int = 50, flake_policy: str = "instance", **source: object
) -> EffectiveSourceConfig:
    base = SourceConfig(
        id=SOURCE_ID,
        provider="github",
        repo="acme/payments-core",
        host="github.com",
        visibility="private",
        tenant="payments",
        default_branch="main",
        data_classification="internal",
        issue_tracker=IssueTrackerConfig(type="none"),
        environment=EnvironmentConfig(
            test_cmd=("python", "-m", "pytest", "tests"), log_parser="pytest_json"
        ),
    )
    return EffectiveSourceConfig(
        source=replace(base, **source),  # type: ignore[arg-type]
        collector_version="0.1.0",
        flake_runs=3,
        flake_policy=flake_policy,
        review=ReviewConfig(),
        max_pulls_per_run=max_pulls_per_run,
        retry=RetryConfig(),
        rate_limit=RateLimitConfig(),
    )


# --- a real repository and the pulls that landed in it ---------------------------------------


def hunks_of(repo: GitRepo, parent: str, merge: str, path: str) -> str:
    """The text of ``path``'s diff from its first hunk on, as a host sends it."""
    text = repo.git("diff", parent, merge, "--", path)
    return text[text.index("@@") :]


@dataclass
class Landed:
    """A pull merged into the repository, as the provider reports it."""

    pull: PullRequest
    files: list[PatchFile]
    merge_base: MergeBase


class History:
    """Pulls squash-merged one after the other into a repository on ``main``."""

    def __init__(self, repo: GitRepo, *, clone_url: str | None = None) -> None:
        self.repo = repo
        self.source = FakeSource(clone_url=clone_url or str(repo.path))
        repo.commit({"README.md": "base\n"}, "base")
        self.landed: dict[int, Landed] = {}

    def land(
        self,
        number: int,
        files: dict[str, str] | None = None,
        *,
        merged_at: datetime | None = None,
        base_ref: str = "main",
        executable: Sequence[str] = (),
        binaries: dict[str, bytes | None] | None = None,
    ) -> Landed:
        """Merge pull ``number``: by default one new test file and one new source file.

        ``binaries`` adds real binary files the way the host reports them (no patch
        text); a None value deletes one.
        """
        changes = files or {
            f"tests/test_n{number}.py": "def test_it(): ...\n",
            f"src/mod{number}.py": f"N = {number}\n",
        }
        parent = self.repo.git("rev-parse", "HEAD").strip()
        for name, text in changes.items():
            target = self.repo.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            if name in executable:
                os.chmod(target, 0o755)
        binary_status: dict[str, str] = {}
        for name, data in (binaries or {}).items():
            target = self.repo.path / name
            try:
                self.repo.git("cat-file", "-e", f"{parent}:{name}")
                existed = True
            except subprocess.CalledProcessError:
                existed = False
            if data is None:
                target.unlink()
                binary_status[name] = "removed"
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                binary_status[name] = "modified" if existed else "added"
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", f"pull {number}")
        merge = self.repo.git("rev-parse", "HEAD").strip()
        patch_files = [
            PatchFile(
                path=name,
                status="added",
                before_blob="0" * 40,
                after_blob="1" * 40,
                is_binary=False,
                diff=hunks_of(self.repo, parent, merge, name),
            )
            for name in changes
        ]
        patch_files += [
            PatchFile(
                path=name,
                status=cast(Any, binary_status[name]),
                before_blob="0" * 40,
                after_blob="1" * 40,
                is_binary=True,
                diff=None,
            )
            for name in (binaries or {})
        ]
        when = merged_at or T0 + number * HOUR
        pull = PullRequest(
            number=number,
            title=f"Pull {number}",
            body="",
            head_ref=f"fix/{number}",
            base_ref=base_ref,
            base_sha=parent,
            head_sha=merge,
            merge_commit_sha=merge,
            created_at=when - HOUR,
            updated_at=when,
            merged_at=when,
            is_merged=True,
        )
        commit = Commit(merge, (parent,), when - HOUR, when - HOUR, f"pull {number}")
        merge_base = MergeBase(parent, (merge,), parent, "squash")
        landed = Landed(pull, patch_files, merge_base)
        self.source.add_pull(pull, files=patch_files, commits=[commit], merge_base=merge_base)
        self.landed[number] = landed
        return landed

    def calls(self, name: str) -> list[tuple[str, ...]]:
        return [call for call in self.source.calls if call[0] == name]


def land_removal(history: History, number: int, paths: Sequence[str]) -> Landed:
    """Merge a pull whose diff only deletes text files, the way ``land`` merges additions."""
    parent = history.repo.git("rev-parse", "HEAD").strip()
    for name in paths:
        (history.repo.path / name).unlink()
    history.repo.git("add", "-A")
    history.repo.git("commit", "-q", "-m", f"pull {number}")
    merge = history.repo.git("rev-parse", "HEAD").strip()
    patch_files = [
        PatchFile(
            path=name,
            status="removed",
            before_blob="0" * 40,
            after_blob="1" * 40,
            is_binary=False,
            diff=hunks_of(history.repo, parent, merge, name),
        )
        for name in paths
    ]
    when = T0 + number * HOUR
    pull = PullRequest(
        number=number,
        title=f"Pull {number}",
        body="",
        head_ref=f"fix/{number}",
        base_ref="main",
        base_sha=parent,
        head_sha=merge,
        merge_commit_sha=merge,
        created_at=when - HOUR,
        updated_at=when,
        merged_at=when,
        is_merged=True,
    )
    commit = Commit(merge, (parent,), when - HOUR, when - HOUR, f"pull {number}")
    merge_base = MergeBase(parent, (merge,), parent, "squash")
    landed = Landed(pull, patch_files, merge_base)
    history.source.add_pull(pull, files=patch_files, commits=[commit], merge_base=merge_base)
    history.landed[number] = landed
    return landed


def report(outcomes: dict[str, str]) -> str:
    tests = [{"nodeid": nodeid, "outcome": outcome} for nodeid, outcome in outcomes.items()]
    return json.dumps({"tests": tests, "collectors": []})


def good(number: int) -> list[tuple[int, str]]:
    """The runner's seven answers for a pull whose one test fails before the fix, passes after."""
    test = f"tests/test_n{number}.py::test_it"
    return [(0, ""), *[(1, report({test: "failed"}))] * 3, *[(0, report({test: "passed"}))] * 3]


def never_fails(number: int) -> list[tuple[int, str]]:
    test = f"tests/test_n{number}.py::test_it"
    return [(0, ""), *[(0, report({test: "passed"}))] * 6]


class SnapshotRunner(FakeTestRunner):
    """A fake runner that also remembers which files each tree held when it was run."""

    def __init__(
        self,
        script: Sequence[tuple[int, str] | Exception],
        before_call: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__(script)
        self.trees: list[list[str]] = []
        self.before_call = before_call

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        self.trees.append(sorted(str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file()))
        if self.before_call is not None:
            self.before_call(len(self.calls) + 1)
        return super().run(image_digest, tree, test_cmd, timeout)


GIT_PROBES: dict[str, list[str]] = {
    "inside": ["rev-parse", "--is-inside-work-tree"],
    "head": ["rev-parse", "HEAD"],
    "rev_list": ["rev-list", "--all"],
    "objects": ["rev-list", "--all", "--objects"],
    "log_all": ["log", "--all", "--format=%H"],
    "remote": ["remote"],
    "refs": ["for-each-ref", "--format=%(objectname)"],
    "reflog": ["reflog"],
    "stash": ["stash", "list"],
    "status": ["status", "--porcelain", "--untracked-files=all"],
}


class GitInspectRunner(FakeTestRunner):
    """A fake runner that lists every tree it is handed and inspects each with git.

    Whether a tree holds a git repository — and what that repository's history and
    configuration are — is what the snapshot option decides (E6), for the base and
    for the two smoke trees alike. Every probe runs read-only while the tree exists;
    results are kept for the assertions after the run has removed the candidate's
    directory. ``probes`` is the first tree's probes (the base, for the tests that
    only inspect that one); ``tree_probes`` keeps every tree's.
    """

    def __init__(self, script: Sequence[tuple[int, str] | Exception]) -> None:
        super().__init__(script)
        self.tree_files: list[list[str]] = []
        self.tree_probes: list[dict[str, subprocess.CompletedProcess[bytes]]] = []
        self.probes: dict[str, subprocess.CompletedProcess[bytes]] = {}

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        self.tree_files.append(sorted(str(p.relative_to(tree)) for p in tree.rglob("*")))
        probes = {
            name: subprocess.run(["git", "-C", str(tree), *args], check=False, capture_output=True)
            for name, args in GIT_PROBES.items()
        }
        self.tree_probes.append(probes)
        if not self.probes:
            self.probes = probes
        return super().run(image_digest, tree, test_cmd, timeout)

    def out(self, name: str) -> str:
        return self.probes[name].stdout.decode("utf-8", "replace").strip()

    def rc(self, name: str) -> int:
        return self.probes[name].returncode


class CountingCatalog(FileCatalog):
    """A catalog that counts its watermark writes, delegating everything else."""

    def __init__(self, inner: FileCatalog) -> None:
        self._inner = inner
        self.writes = 0

    def set_watermark(
        self, source_id: str, watermark: Watermark, *, collector_version: str, config_hash: str
    ) -> None:
        self.writes += 1
        self._inner.set_watermark(
            source_id, watermark, collector_version=collector_version, config_hash=config_hash
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class NowhereSource(FakeSource):
    """A source whose clone URL points nowhere until ``clonable`` is set."""

    def __init__(self, clonable_url: str, nowhere: str) -> None:
        super().__init__(clone_url=clonable_url)
        self.clonable = False
        self._nowhere = nowhere

    def clone_url(self) -> str:
        self.calls.append(("clone_url",))
        return self._clone_url if self.clonable else self._nowhere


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


def run_once(
    history: History,
    catalog: FileCatalog,
    runner: FakeTestRunner,
    tmp_path: Path,
    *,
    effective: EffectiveSourceConfig | None = None,
    holder: str = "run-1",
    clone_credential_env: str | None = None,
    tracker: IssueTracker | None = None,
    journal: RunJournal | None = None,
) -> CollectResult:
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    return collect_source(
        effective or make_effective(),
        history.source,
        catalog,
        runner,  # type: ignore[arg-type]  # pytest's __test__ attribute, set per instance
        image_digest=IMAGE,
        workdir=workdir,
        holder=holder,
        tracker=tracker,
        clone_credential_env=clone_credential_env,
        journal=journal,
    )


def decision_of(catalog: FileCatalog, number: int) -> Decision:
    found = catalog.get_decision(f"github:acme/payments-core:{number}")
    assert found is not None
    return found


def record_of(catalog: FileCatalog, number: int) -> TaskRecord:
    found = catalog.get_record(f"github:acme/payments-core:{number}")
    assert found is not None
    return found


def three_kinds(history: History) -> None:
    """Pull 1 is good, pull 2 touches no test file, pull 3 never fails before its fix."""
    history.land(1)
    history.land(2, {"src/only.py": "X = 2\n"})
    history.land(3)


def three_kinds_script() -> list[tuple[int, str]]:
    return [*good(1), *never_fails(3)]


# --- the whole run -----------------------------------------------------------------------------


def test_three_pulls_give_one_record_and_two_decisions_and_the_watermark_moves_to_the_newest(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    three_kinds(history)

    result = run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path)

    assert result.stopped == "done"
    assert result.records == ("github:acme/payments-core:1",)
    assert result.decisions == (
        ("github:acme/payments-core:2", "no_test_change"),
        ("github:acme/payments-core:3", "no_fail_to_pass"),
    )
    assert record_of(catalog, 1).admission_status is AdmissionStatus.PENDING_REVIEW
    gate = decision_of(catalog, 2)
    assert (gate.outcome, gate.code, gate.stage) == ("skipped", "no_test_change", "gate")
    validation = decision_of(catalog, 3)
    assert (validation.outcome, validation.code, validation.stage) == (
        "rejected",
        "no_fail_to_pass",
        "validate",
    )
    newest = history.landed[3].pull
    assert catalog.get_watermark(SOURCE_ID) == Watermark(newest.merged_at, 3)
    assert result.watermark == Watermark(newest.merged_at, 3)


# --- flake_policy: test (E7): a pruned candidate is a record routed to review -----------------


def flaky_module_script(number: int) -> list[tuple[int, str]]:
    """A pull of three tests: one gated F2P, one stable P2P, one that flakes in B."""
    module = f"tests/test_n{number}.py"
    gated, stays, flaky = (
        f"{module}::test_gated",
        f"{module}::test_stays",
        f"{module}::test_flaky",
    )
    before = {gated: "failed", stays: "passed"}
    after = {gated: "passed", stays: "passed", flaky: "passed"}
    return [
        (0, ""),
        *[(1, report({**before, flaky: status})) for status in ("failed", "passed", "failed")],
        *[(0, report(after))] * 3,
    ]


def all_varying_script(number: int) -> list[tuple[int, str]]:
    """A pull whose only test flakes in B: nothing is left to gate after pruning."""
    test = f"tests/test_n{number}.py::test_it"
    return [
        (0, ""),
        *[(1, report({test: status})) for status in ("failed", "passed", "failed")],
        *[(0, report({test: "passed"}))] * 3,
    ]


def test_a_pruned_candidate_stays_a_record_routed_to_review_and_a_full_flake_rejects(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(
        1,
        files={
            "tests/test_n1.py": (
                "def test_gated(): ...\n\ndef test_stays(): ...\n\ndef test_flaky(): ...\n"
            ),
            "src/mod1.py": "N = 1\n",
        },
    )
    history.land(2)
    script = [*flaky_module_script(1), *all_varying_script(2)]

    effective = make_effective(flake_policy="test")
    result = run_once(history, catalog, FakeTestRunner(script), tmp_path, effective=effective)

    assert result.records == ("github:acme/payments-core:1",)
    assert result.decisions == (("github:acme/payments-core:2", "flaky"),)
    record = record_of(catalog, 1)
    assert record.flake_pruned is True
    assert record.flake_pruned_tests == ("tests/test_n1.py::test_flaky",)
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW
    rejection = decision_of(catalog, 2)
    assert (rejection.outcome, rejection.code, rejection.stage) == ("rejected", "flaky", "validate")


# --- a gold patch that holds a test (COLLECTOR 5.3): the pull waits for review ----------------


def doctest_source(number: int) -> dict[str, str]:
    """A pull whose gold file adds a function with a doctest in its docstring."""
    return {
        f"tests/test_n{number}.py": "def test_it(): ...\n",
        f"src/mod{number}.py": (
            "def add(a, b):\n"
            '    """Add two numbers.\n'
            "\n"
            "    >>> print(add(1, 2))\n"
            '    """\n'
            "    return a + b\n"
        ),
    }


def auto_review(effective: EffectiveSourceConfig) -> EffectiveSourceConfig:
    """Whatever passes the gates is admitted — unless the collector says it waits."""
    return replace(effective, review=ReviewConfig(required=False, mode="auto"))


def test_a_gold_file_that_adds_a_doctest_waits_and_a_clean_one_is_admitted(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, files=doctest_source(1))
    history.land(2)
    effective = auto_review(make_effective())

    result = run_once(
        history, catalog, FakeTestRunner([*good(1), *good(2)]), tmp_path, effective=effective
    )

    assert result.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")
    flagged = record_of(catalog, 1)
    clean = record_of(catalog, 2)
    assert flagged.admission_status is AdmissionStatus.PENDING_REVIEW
    assert flagged.rejection_code is None
    assert flagged.verification_tier is None  # a reviewer decides, never the collector
    assert flagged.inline_tests == ("src/mod1.py",)
    assert clean.admission_status is AdmissionStatus.ADMITTED
    assert clean.verification_tier is VerificationTier.AUTO
    assert clean.inline_tests == ()


def test_a_gold_file_that_adds_a_doctest_journals_the_review_outcome(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, files=doctest_source(1))
    history.land(2)
    effective = auto_review(make_effective())
    journal = RunJournal(tmp_path / "catalog", "run-review")
    try:
        result = run_once(
            history,
            catalog,
            FakeTestRunner([*good(1), *good(2)]),
            tmp_path,
            effective=effective,
            journal=journal,
        )
    finally:
        journal.close()

    assert result.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")
    finished = [
        event for event in read_events(journal.path) if event["kind"] == "candidate_finished"
    ]
    assert [(event["task_id"], event["outcome"]) for event in finished] == [
        ("github:acme/payments-core:1", "review"),
        ("github:acme/payments-core:2", "admitted"),
    ], finished


def test_a_flagged_candidate_in_the_default_human_mode_is_pending_at_severity_1(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, files=doctest_source(1))
    history.land(2)

    result = run_once(history, catalog, FakeTestRunner([*good(1), *good(2)]), tmp_path)

    assert result.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")
    flagged = record_of(catalog, 1)
    clean = record_of(catalog, 2)
    assert flagged.admission_status is AdmissionStatus.PENDING_REVIEW
    assert clean.admission_status is AdmissionStatus.PENDING_REVIEW
    assert queue.item_severity(flagged) == 1
    assert queue.item_severity(clean) == 0


def test_decisions_and_the_watermark_carry_the_build_and_config_stamp(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    three_kinds(history)
    effective = make_effective()

    run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path, effective=effective)

    for number in (2, 3):
        decision = decision_of(catalog, number)
        assert decision.collector_version == assay.__version__
        assert decision.config_hash == config_hash(effective)
    stamp = catalog.get_watermark_stamp(SOURCE_ID)
    assert stamp is not None
    assert (stamp.collector_version, stamp.config_hash) == (
        assay.__version__,
        config_hash(effective),
    )


def test_the_runner_sees_the_base_the_base_plus_tests_and_the_fixed_tree(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    runner = SnapshotRunner(good(1))

    run_once(history, catalog, runner, tmp_path)

    base = ["README.md"]
    with_tests = ["README.md", "tests/test_n1.py"]
    with_fix = ["README.md", "src/mod1.py", "tests/test_n1.py"]
    assert runner.trees == [base, *[with_tests] * 3, *[with_fix] * 3]
    assert {call.image_digest for call in runner.calls} == {IMAGE}
    assert {call.test_cmd for call in runner.calls} == {("python", "-m", "pytest", "tests")}


def test_the_record_holds_the_validated_tests_and_the_image(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)

    run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)

    record = record_of(catalog, 1)
    assert record.fail_to_pass == ("tests/test_n1.py::test_it",)
    assert record.environment.image_digest == IMAGE
    assert record.source.base_commit == landed.merge_base.base_commit
    assert record.source.merge_commit == landed.pull.merge_commit_sha
    assert record.source.first_commit_at == landed.pull.created_at


def test_the_default_snapshot_holds_no_git_anywhere(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    runner = GitInspectRunner(good(1))

    result = run_once(history, catalog, runner, tmp_path)

    assert result.records == ("github:acme/payments-core:1",)
    # The base tree is no repository at all: every git probe refuses, and no path of
    # any tree the validation sees sits under .git.
    for name in GIT_PROBES:
        assert runner.rc(name) != 0
    assert len(runner.tree_files) == 7  # A once, B and C flake_runs times each
    assert runner.tree_files[0] == ["README.md"]
    for files in runner.tree_files:
        assert not any(name.startswith(".git") for name in files)


def test_a_shallow_snapshot_holds_a_git_repository_whose_history_ends_at_the_base(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # Pull 2 lands after pull 1, so the repository the snapshot is exported from holds
    # commits after pull 1's base — the future the export must not carry (E6).
    landed = history.land(1)
    history.land(2, {"src/only.py": "X = 2\n"})  # skipped at the gate; its merge is future
    runner = GitInspectRunner(good(1))
    effective = make_effective(snapshot=SnapshotConfig(history="shallow"))

    result = run_once(history, catalog, runner, tmp_path, effective=effective)

    assert result.records == ("github:acme/payments-core:1",)
    base = landed.merge_base.base_commit
    assert runner.rc("inside") == 0
    assert runner.out("head") == base
    assert runner.out("rev_list") == base
    assert runner.out("log_all") == base
    assert runner.out("remote") == ""
    assert runner.out("refs") == ""
    assert runner.out("reflog") == ""
    assert runner.out("stash") == ""
    assert (runner.rc("status"), runner.out("status")) == (0, "")
    assert ".git/HEAD" in runner.tree_files[0]
    plain = {name for name in runner.tree_files[0] if not name.startswith(".git")}
    assert plain == {"README.md"}
    base_objects = set(runner.out("objects").split("\n"))

    def probed(tree: dict[str, subprocess.CompletedProcess[bytes]], name: str) -> str:
        return tree[name].stdout.decode("utf-8", "replace").strip()

    for files, probes, patched in (
        # B, first of its three visits: the tests patch alone. C: the tests patch is
        # already applied to the clone, so C is the pull's head tree, as ever.
        (runner.tree_files[1], runner.tree_probes[1], {"tests/test_n1.py"}),
        (runner.tree_files[4], runner.tree_probes[4], {"tests/test_n1.py", "src/mod1.py"}),
    ):
        # B and C are snapshots too: the same shallow .git as A — history ending at
        # the base, nothing beyond it — with the patch living on the working tree.
        assert ".git/HEAD" in files
        assert probed(probes, "head") == base
        assert probed(probes, "rev_list") == base
        assert probed(probes, "remote") == ""
        assert set(probed(probes, "objects").split("\n")) == base_objects
        assert set(probed(probes, "status").split("\n")) == {f"?? {name}" for name in patched}
        assert {name for name in files if not name.startswith(".git")} == {
            "README.md",
            *(name.rsplit("/", 1)[0] for name in patched),  # the dirs the patch creates
            *patched,
        }


def scratches_of(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every scratch directory the run makes, the pipeline's and git's alike.

    What is recorded is kept alive for the length of the test, so nothing the run
    created is ever cleaned by garbage collection: only the run's own cleanup can
    remove a recorded directory.
    """
    scratches: list[str] = []
    held: list[object] = []
    make_scratch: Callable[..., tempfile.TemporaryDirectory[str]] = tempfile.TemporaryDirectory
    make_dir: Callable[..., str] = tempfile.mkdtemp

    def recording(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory[str]:
        scratch = make_scratch(*args, **kwargs)
        scratches.append(scratch.name)
        held.append(scratch)
        return scratch

    def recording_dir(*args: object, **kwargs: object) -> str:
        scratches.append(make_dir(*args, **kwargs))
        return scratches[-1]

    monkeypatch.setattr("tempfile.TemporaryDirectory", recording)
    monkeypatch.setattr("tempfile.mkdtemp", recording_dir)
    return scratches


def land_gone_files(history: History) -> None:
    """The base gains two tracked text files, and pull 1 deletes them: ``src/gone.py``
    with its gold patch, ``tests/test_gone.py`` with its test patch."""
    history.repo.commit(
        {"src/gone.py": "GONE = True\n", "tests/test_gone.py": "def test_gone(): ...\n"}
    )
    land_removal(history, 1, ("src/gone.py", "tests/test_gone.py"))


def status_of(
    tree_probes: list[dict[str, subprocess.CompletedProcess[bytes]]], index: int
) -> set[str]:
    lines = tree_probes[index]["status"].stdout.decode("utf-8", "replace").splitlines()
    return {line for line in lines if line}


def test_a_shallow_smoke_tree_carries_the_patch_deletions(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A patch may delete files the base tracks, and the overlay the smoke trees were
    # built with only adds and overwrites: a deleted file stayed behind in B and C. The
    # trees must hold the patch's deletions — gone from the working tree, shown by git
    # as tracked removals against the shallow base — and the scratch their .git was
    # borrowed from must be gone once the run is done.
    land_gone_files(history)
    scratches = scratches_of(monkeypatch)
    runner = GitInspectRunner(good(1))

    result = run_once(
        history,
        catalog,
        runner,
        tmp_path,
        effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
    )

    assert result.records == ("github:acme/payments-core:1",)
    # A holds the base with both files still tracked; B and C hold the deletions.
    assert "src/gone.py" in runner.tree_files[0]
    assert "tests/test_gone.py" in runner.tree_files[0]
    assert "tests/test_gone.py" not in runner.tree_files[1]  # B: the test patch deleted it
    assert "src/gone.py" not in runner.tree_files[4]  # C: the gold patch deleted it
    assert "tests/test_gone.py" not in runner.tree_files[4]
    # git sees the deletions as tracked removals against the shallow base, not a
    # clean tree and not untracked leftovers.
    assert status_of(runner.tree_probes, 1) == {" D tests/test_gone.py"}
    assert status_of(runner.tree_probes, 4) == {" D src/gone.py", " D tests/test_gone.py"}
    assert scratches  # the smoke trees' scratch export ran
    assert all(not Path(name).exists() for name in scratches)


def test_a_failed_smoke_tree_copy_leaves_no_scratch_behind(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The scratch the smoke trees borrow their .git from is removed on every exit: a
    # failure while copying it into a tree surfaces as the error it is, and the
    # scratch is still gone.
    land_gone_files(history)
    scratches = scratches_of(monkeypatch)
    real_copytree: Callable[..., object] = shutil.copytree

    def fails_on_a_git_copy(*args: object, **kwargs: object) -> object:
        if str(args[1]).endswith("/.git"):
            raise OSError("the copy of .git failed")
        return real_copytree(*args, **kwargs)

    monkeypatch.setattr("shutil.copytree", fails_on_a_git_copy)

    raised: OSError | None = None
    try:
        run_once(
            history,
            catalog,
            FakeTestRunner(good(1)),
            tmp_path,
            effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
        )
    except OSError as error:
        raised = error

    assert isinstance(raised, OSError)
    assert scratches
    assert all(not Path(name).exists() for name in scratches)


def test_a_run_leaves_nothing_in_the_work_directory(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    three_kinds(history)

    run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path)

    # A clone kept between runs is kept outside the work directory; of a run that keeps
    # nothing, the clone goes with the work directory, as the candidates' directories did.
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) == []


def test_nothing_of_the_work_directory_is_touched_before_a_candidate_needs_a_clone(
    history: History, catalog: FileCatalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_kinds(history)
    stale = tmp_path / "work" / "cache" / "left-by-an-earlier-run"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale\n", encoding="utf-8")
    seen_when_listed: list[bool] = []
    list_merged_pulls = history.source.list_merged_pulls

    def listing(since: datetime) -> object:
        seen_when_listed.append(stale.exists())
        return list_merged_pulls(since)

    monkeypatch.setattr(history.source, "list_merged_pulls", listing)

    result = run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path)

    # A run with nothing to clone contacts nothing: what an earlier run left is still
    # there when the pulls are listed. The first candidate that needs the clone finds no
    # clone in it and makes one over it, and the pulls come out as they do with nothing
    # left there.
    assert seen_when_listed == [True]
    assert not stale.exists()
    assert result.stopped == "done" and result.records == ("github:acme/payments-core:1",)
    assert [task for task, _code in result.decisions] == [
        "github:acme/payments-core:2",
        "github:acme/payments-core:3",
    ]
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) == []


def test_a_run_with_nothing_to_validate_never_clones(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, {"src/only.py": "X = 1\n"})

    run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert history.calls("clone_url") == []
    assert list((tmp_path / "work").iterdir()) == []


# --- the skip set ------------------------------------------------------------------------------


def snapshot(catalog: FileCatalog) -> tuple[object, ...]:
    ids = catalog.known_task_ids(SOURCE_ID)
    return (
        ids,
        [catalog.get_record(task_id) for task_id in ids],
        [catalog.get_decision(task_id) for task_id in ids],
        catalog.get_watermark(SOURCE_ID),
        catalog.get_watermark_stamp(SOURCE_ID),
    )


def test_a_second_run_with_no_new_merges_fetches_no_diff_and_changes_no_row(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    three_kinds(history)
    run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path)
    before = snapshot(catalog)
    diffs_before = len(history.calls("get_diff"))
    clock.now += 3 * HOUR

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, holder="run-2")

    assert len(history.calls("get_diff")) == diffs_before
    assert snapshot(catalog) == before
    assert (result.records, result.decisions) == ((), ())
    assert result.known == (1, 2, 3)
    assert result.stopped == "done"


def test_a_second_run_over_a_reopened_catalog_fetches_no_diff_and_changes_no_row(
    history: History, clock: Clock, tmp_path: Path
) -> None:
    # The skip set lives in the catalog, not in the process: with the catalog closed and
    # reopened on the same directory, a pull the first run recorded and pulls it decided
    # are still skipped without a fetch and without a row change.
    three_kinds(history)
    with FileCatalog(tmp_path / "catalog", clock=clock) as first:
        first_run = run_once(history, first, FakeTestRunner(three_kinds_script()), tmp_path)

    assert first_run.records == ("github:acme/payments-core:1",)
    assert (first_run.known, first_run.decisions) == (
        (),
        (
            ("github:acme/payments-core:2", "no_test_change"),
            ("github:acme/payments-core:3", "no_fail_to_pass"),
        ),
    )

    with FileCatalog(tmp_path / "catalog", clock=clock) as second:
        before = snapshot(second)
        diffs_before = len(history.calls("get_diff"))
        clock.now += 3 * HOUR

        result = run_once(history, second, FakeTestRunner([]), tmp_path, holder="run-2")

        assert len(history.calls("get_diff")) == diffs_before
        assert snapshot(second) == before

    assert (result.records, result.decisions) == ((), ())
    assert result.known == (1, 2, 3)
    assert result.stopped == "done"


def test_the_provider_is_asked_since_the_cutoff_then_the_watermark_less_the_overlap(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The listing window reaches the provider as ``since``: a first run asks from the
    # cutoff at midnight UTC and a pull merged before it is never listed; a later run
    # asks from the stored watermark less the overlap.
    cutoff = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    effective = make_effective(cutoff_date=date(2026, 11, 1), watermark_overlap=timedelta(hours=12))
    history.land(9, merged_at=datetime(2026, 10, 20, 9, 0, tzinfo=UTC))  # before the cutoff
    history.land(2)  # T0 + 2h = 2026-11-20 10:00 UTC

    first = run_once(history, catalog, FakeTestRunner(good(2)), tmp_path, effective=effective)

    assert history.calls("list_merged_pulls") == [("list_merged_pulls", str(cutoff))]
    assert first.records == ("github:acme/payments-core:2",)
    assert first.known == ()
    assert catalog.get_record("github:acme/payments-core:9") is None
    assert catalog.get_decision("github:acme/payments-core:9") is None
    assert first.watermark == Watermark(datetime(2026, 11, 20, 10, 0, tzinfo=UTC), 2)

    history.land(3)  # T0 + 3h = 2026-11-20 11:00 UTC
    later = run_once(history, catalog, FakeTestRunner(good(3)), tmp_path, effective=effective)

    assert history.calls("list_merged_pulls") == [
        ("list_merged_pulls", str(cutoff)),
        ("list_merged_pulls", "2026-11-19 22:00:00+00:00"),
    ]
    assert later.records == ("github:acme/payments-core:3",)
    assert later.known == (2,)
    assert later.watermark == Watermark(datetime(2026, 11, 20, 11, 0, tzinfo=UTC), 3)


def test_a_pull_merged_after_the_first_run_is_the_only_one_the_second_run_processes(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    three_kinds(history)
    run_once(history, catalog, FakeTestRunner(three_kinds_script()), tmp_path)
    history.land(4)
    mark = len(history.calls("get_diff"))
    runner = FakeTestRunner(good(4))

    result = run_once(history, catalog, runner, tmp_path, holder="run-2")

    assert [call[1] for call in history.calls("get_diff")[mark:]] == ["4"]
    assert result.records == ("github:acme/payments-core:4",)
    assert len(runner.calls) == 7
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[4].pull.merged_at, 4)


# --- the bound and the watermark ---------------------------------------------------------------


def test_max_pulls_per_run_stops_the_watermark_at_the_last_pull_it_took(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    for number in (1, 2, 3):
        history.land(number)
    effective = make_effective(max_pulls_per_run=2)

    first = run_once(
        history, catalog, FakeTestRunner([*good(1), *good(2)]), tmp_path, effective=effective
    )

    assert first.stopped == "max_pulls"
    assert first.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[2].pull.merged_at, 2)
    assert catalog.get_record("github:acme/payments-core:3") is None

    second = run_once(
        history, catalog, FakeTestRunner(good(3)), tmp_path, effective=effective, holder="run-2"
    )

    assert second.stopped == "done"
    assert second.records == ("github:acme/payments-core:3",)
    assert second.known == (1, 2)
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[3].pull.merged_at, 3)


def test_the_bound_counts_pulls_the_run_decides_not_pulls_the_catalog_already_holds(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    for number in (1, 2, 3, 4):
        history.land(number)
    effective = make_effective(max_pulls_per_run=2)
    run_once(history, catalog, FakeTestRunner([*good(1), *good(2)]), tmp_path, effective=effective)

    second = run_once(
        history,
        catalog,
        FakeTestRunner([*good(3), *good(4)]),
        tmp_path,
        effective=effective,
        holder="run-2",
    )

    assert second.records == ("github:acme/payments-core:3", "github:acme/payments-core:4")
    assert second.known == (1, 2)
    assert second.stopped == "done"


def test_a_crash_in_the_runner_leaves_no_row_for_the_pull_and_the_next_run_redoes_it(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    for number in (1, 2):
        history.land(number)
    crash: list[tuple[int, str] | Exception] = [
        *good(1),
        (0, ""),
        RuntimeError("the machine went away"),
    ]

    with pytest.raises(RuntimeError, match="went away"):
        run_once(history, catalog, FakeTestRunner(crash), tmp_path)

    assert catalog.get_record("github:acme/payments-core:2") is None
    assert catalog.get_decision("github:acme/payments-core:2") is None
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)

    again = run_once(history, catalog, FakeTestRunner(good(2)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:2",)
    assert again.known == (1,)


# --- clone failures are source-level ----------------------------------------------------------


def test_a_failed_cache_clone_aborts_the_run_and_the_pull_is_retried(
    history: History, catalog: FileCatalog, clock: Clock, git_repo: GitRepo, tmp_path: Path
) -> None:
    source = NowhereSource(str(git_repo.path), str(tmp_path / "nowhere"))
    history.source = source
    history.land(1)

    with pytest.raises(GitError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None
    with second_catalog(tmp_path, clock) as other:
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED
        other.release_lease("other")

    source.clonable = True
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_failed_candidate_clone_aborts_the_run_and_the_pull_is_retried(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    for number in (1, 2):
        history.land(number)

    def wreck(call: int) -> None:
        if call == 7:  # the first candidate's last run: break the cache clone in place
            shutil.rmtree(tmp_path / "work" / "cache" / ".git")

    runner = SnapshotRunner([*good(1), *good(2)], before_call=wreck)

    with pytest.raises(GitError):
        run_once(history, catalog, runner, tmp_path)

    assert catalog.get_record("github:acme/payments-core:2") is None
    assert catalog.get_decision("github:acme/payments-core:2") is None
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)

    again = run_once(history, catalog, FakeTestRunner(good(2)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:2",)
    assert again.known == (1,)


def test_the_watermark_never_moves_back(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    for number in (1, 2, 3):
        history.land(number, {"src/only.py": f"X = {number}\n"})
    ahead = Watermark(cast("datetime", history.landed[3].pull.merged_at) + HOUR, 99)
    catalog.set_watermark(
        SOURCE_ID, ahead, collector_version="0.0.1", config_hash=config_hash(make_effective())
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert [code for _, code in result.decisions] == ["no_test_change"] * 3
    assert catalog.get_watermark(SOURCE_ID) == ahead
    assert result.watermark == ahead


def test_a_watermark_with_the_same_time_but_a_lower_number_is_not_written_back(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    when = T0 + HOUR
    history.land(1, {"src/a.py": "A = 1\n"}, merged_at=when)
    history.land(2, {"src/b.py": "B = 1\n"}, merged_at=when)
    ahead = Watermark(when, 2)
    catalog.set_watermark(
        SOURCE_ID, ahead, collector_version="0.0.1", config_hash=config_hash(make_effective())
    )

    run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert catalog.get_watermark(SOURCE_ID) == ahead


def test_a_second_run_over_a_known_pull_writes_no_watermark(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The pull's mark equals the stored one, so the stored row is not written back.
    history.land(1)
    run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)
    counting = CountingCatalog(catalog)

    result = run_once(history, counting, FakeTestRunner([]), tmp_path, holder="run-2")

    assert result.known == (1,)
    assert counting.writes == 0
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)


def test_the_watermark_takes_the_pull_that_merged_last_not_the_higher_number(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The listing walks merge order: pull 2 merged an hour before pull 1.
    history.land(1, {"src/a.py": "A = 1\n"}, merged_at=T0 + 3 * HOUR)
    history.land(2, {"src/b.py": "B = 2\n"}, merged_at=T0 + 1 * HOUR)

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert result.decisions == (
        ("github:acme/payments-core:2", "no_test_change"),
        ("github:acme/payments-core:1", "no_test_change"),
    )
    assert catalog.get_watermark(SOURCE_ID) == Watermark(T0 + 3 * HOUR, 1)
    assert result.watermark == Watermark(T0 + 3 * HOUR, 1)


def test_a_known_pull_ahead_of_a_rewound_watermark_moves_the_watermark_forward(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)
    rewound = Watermark(T0, 0)
    catalog.set_watermark(
        SOURCE_ID, rewound, collector_version="0.0.1", config_hash=config_hash(make_effective())
    )
    mark = len(history.calls("get_diff"))

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, holder="run-2")

    assert result.known == (1,)
    assert history.calls("get_diff")[mark:] == []
    assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)
    assert result.watermark == Watermark(history.landed[1].pull.merged_at, 1)


def test_a_run_that_stops_lease_lost_does_not_regress_a_stored_watermark(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    # The watermark is stored at pull 2 before the run, and pull 1 — merged an hour
    # earlier — is still in the window. Settling pull 1 must leave the watermark at 2:
    # the pipeline never asks (its own newer-check against the stored mark), and the
    # store would refuse the write if it did. Pin: both guards already hold.
    for number in (1, 2):
        history.land(number)
    ahead = Watermark(history.landed[2].pull.merged_at, 2)
    catalog.set_watermark(
        SOURCE_ID, ahead, collector_version="0.0.1", config_hash=config_hash(make_effective())
    )
    counting = CountingCatalog(catalog)
    with second_catalog(tmp_path, clock) as other:
        timeout = make_effective().source.environment.test_timeout

        def steal(call: int) -> None:
            if call == 7:  # the first candidate's last runner call
                clock.now += LEASE_TTL + timeout + timedelta(minutes=1)
                assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED

        runner = SnapshotRunner([*good(1), *good(2)], before_call=steal)

        result = run_once(history, counting, runner, tmp_path)

        assert result.stopped == "lease_lost"
        assert result.records == ("github:acme/payments-core:1",)
        assert counting.writes == 0
        assert catalog.get_watermark(SOURCE_ID) == ahead
        assert result.watermark == ahead
        assert catalog.get_watermark_stamp(SOURCE_ID) == Stamp(
            "0.0.1", config_hash(make_effective())
        )


# --- the lease ---------------------------------------------------------------------------------


def second_catalog(tmp_path: Path, clock: Clock) -> FileCatalog:
    return FileCatalog(tmp_path / "catalog", clock=clock)


def test_a_long_run_keeps_the_lease_because_it_is_renewed_before_each_candidate(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    for number in (1, 2, 3):
        history.land(number)
    probes: list[LeaseStatus] = []
    with second_catalog(tmp_path, clock) as other:

        def tick(call: int) -> None:
            clock.now += timedelta(minutes=1)
            probes.append(other.acquire_lease("other", ttl=LEASE_TTL))

        runner = SnapshotRunner([*good(1), *good(2), *good(3)], before_call=tick)
        result = run_once(history, catalog, runner, tmp_path)

        assert result.stopped == "done"
        assert len(probes) == 21
        assert probes == [LeaseStatus.UNAVAILABLE] * 21
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


def test_a_run_that_lost_its_lease_stops_before_the_next_candidate(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    for number in (1, 2):
        history.land(number)
    with second_catalog(tmp_path, clock) as other:
        timeout = make_effective().source.environment.test_timeout

        def stall(call: int) -> None:
            if call == 7:  # the last run of the first candidate
                clock.now += LEASE_TTL + timeout + timedelta(minutes=1)
                assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED

        runner = SnapshotRunner([*good(1), *good(2)], before_call=stall)
        mark = len(history.calls("get_diff"))

        result = run_once(history, catalog, runner, tmp_path)

        assert result.stopped == "lease_lost"
        assert result.records == ("github:acme/payments-core:1",)
        assert [call[1] for call in history.calls("get_diff")[mark:]] == ["1"]
        assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)
        assert len(runner.calls) == 7


def test_a_validation_longer_than_the_ttl_keeps_the_lease_by_renewing_before_every_call(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    probes: list[LeaseStatus] = []
    with second_catalog(tmp_path, clock) as other:

        def tick(call: int) -> None:
            # The probe sees the lease a renewal has just refreshed; the tick then
            # pushes the clock past the TTL, so only a renewal before every call
            # keeps the lease from one call to the next.
            probes.append(other.acquire_lease("other", ttl=LEASE_TTL))
            clock.now += LEASE_TTL + timedelta(minutes=1)

        result = run_once(history, catalog, SnapshotRunner(good(1), before_call=tick), tmp_path)

        assert result.stopped == "done"
        assert result.records == ("github:acme/payments-core:1",)
        assert probes == [LeaseStatus.UNAVAILABLE] * 7
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


def test_a_runner_call_that_lasts_the_test_timeout_leaves_the_lease_held(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    timeout = make_effective().source.environment.test_timeout
    with second_catalog(tmp_path, clock) as other:

        def tick(call: int) -> None:
            if call == 1:
                clock.now += timeout
                assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.UNAVAILABLE

        run_once(history, catalog, SnapshotRunner(good(1), before_call=tick), tmp_path)


def test_a_validation_that_loses_the_lease_stops_the_run_and_writes_nothing_for_the_pull(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    for number in (1, 2):
        history.land(number)
    with second_catalog(tmp_path, clock) as other:
        timeout = make_effective().source.environment.test_timeout

        def steal(call: int) -> None:
            if call == 8:  # the second candidate's first runner call
                clock.now += LEASE_TTL + timeout + timedelta(minutes=1)
                assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED

        runner = SnapshotRunner([*good(1), *good(2)], before_call=steal)
        mark = len(history.calls("get_diff"))

        result = run_once(history, catalog, runner, tmp_path)

        assert result.stopped == "lease_lost"
        assert result.records == ("github:acme/payments-core:1",)
        assert [call[1] for call in history.calls("get_diff")[mark:]] == ["1", "2"]
        assert catalog.get_record("github:acme/payments-core:2") is None
        assert catalog.get_decision("github:acme/payments-core:2") is None
        assert catalog.get_watermark(SOURCE_ID) == Watermark(history.landed[1].pull.merged_at, 1)
        assert len(runner.calls) == 8
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


def test_a_candidate_loses_the_lease_mid_run_and_its_directory_is_removed(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    # The candidate's directory is removed when the pull is done, on a lease_lost as on
    # any other end: the run's work directory is left empty.
    for number in (1, 2):
        history.land(number)
    with second_catalog(tmp_path, clock) as other:
        timeout = make_effective().source.environment.test_timeout

        def steal(call: int) -> None:
            if call == 8:  # the second candidate's first runner call
                clock.now += LEASE_TTL + timeout + timedelta(minutes=1)
                assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED

        runner = SnapshotRunner([*good(1), *good(2)], before_call=steal)

        result = run_once(history, catalog, runner, tmp_path)

        assert result.stopped == "lease_lost"
        assert sorted(entry.name for entry in (tmp_path / "work").iterdir()) == []


def test_a_run_that_cannot_take_the_lease_does_nothing(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    with second_catalog(tmp_path, clock) as other:
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED

        result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert result == CollectResult("lease_unavailable", (), (), (), None)
    assert history.source.calls == []
    assert catalog.known_task_ids(SOURCE_ID) == ()
    assert catalog.get_watermark(SOURCE_ID) is None


def test_the_lease_is_released_when_the_run_ends_and_when_it_crashes(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    with second_catalog(tmp_path, clock) as other:
        run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED
        other.release_lease("other")

        history.land(2)
        with pytest.raises(RuntimeError):
            run_once(history, catalog, FakeTestRunner([(0, ""), RuntimeError("boom")]), tmp_path)

        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


def test_the_lease_ttl_is_ten_minutes() -> None:
    assert LEASE_TTL == timedelta(minutes=10)


def test_a_source_with_a_tracker_and_no_linker_fails_before_the_lease_or_any_fetch(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    effective = make_effective(issue_tracker=IssueTrackerConfig(type="github_issues"))

    with pytest.raises(ConfigError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path, effective=effective)

    assert history.source.calls == []
    with second_catalog(tmp_path, clock) as other:
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


def test_a_source_with_a_glob_ending_in_a_slash_fails_before_the_lease_or_any_fetch(
    history: History, catalog: FileCatalog, clock: Clock, tmp_path: Path
) -> None:
    history.land(1)
    effective = make_effective(paths=replace(make_effective().source.paths, include=("src/",)))

    with pytest.raises(ConfigError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path, effective=effective)

    assert history.source.calls == []
    with second_catalog(tmp_path, clock) as other:
        assert other.acquire_lease("other", ttl=LEASE_TTL) is LeaseStatus.ACQUIRED


# --- the gates ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "files", "code"),
    [
        ({"base_ref": "dev"}, None, "merge_target"),
        ({}, {"tests/test_x.py": "def test_x(): ...\n", "docs/a.md": "a\n"}, "path_filtered"),
    ],
)
def test_a_gate_rejection_is_a_skipped_decision_at_the_gate(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    kwargs: dict[str, object],
    files: dict[str, str] | None,
    code: str,
) -> None:
    history.land(1, files, **kwargs)  # type: ignore[arg-type]
    effective = make_effective(paths=replace(make_effective().source.paths, exclude=("docs/**",)))

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, effective=effective)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == ("skipped", code, "gate")
    assert result.decisions == (("github:acme/payments-core:1", code),)


def test_a_pull_failing_both_gates_is_decided_by_the_metadata_gate_without_a_fetch(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A wrong merge target and no test change: whichever gate runs first writes the code.
    history.land(1, {"src/only.py": "X = 1\n"}, base_ref="dev")

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "merge_target",
        "gate",
    )
    assert result.decisions == (("github:acme/payments-core:1", "merge_target"),)
    assert history.calls("get_diff") == []


def test_a_pull_whose_merge_kind_is_unknown_is_skipped_at_the_merge_base_stage(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    history.source.add_pull(
        landed.pull,
        files=landed.files,
        merge_base=MergeBase(None, (), landed.pull.base_sha, "unknown"),
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "merge_kind_unknown",
        "merge_base",
    )
    assert result.decisions == (("github:acme/payments-core:1", "merge_kind_unknown"),)


def test_an_unknown_merge_kind_is_skipped_even_when_a_base_commit_is_reported(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A provider may break MergeBase's own rule and report a base alongside an unknown
    # kind; the stage checks the base as well as the kind, so the pull is still skipped.
    landed = history.land(1, {"src/anchor.py": "A = 1\n"})
    hostile = object.__new__(MergeBase)
    object.__setattr__(hostile, "base_commit", landed.pull.base_sha)
    object.__setattr__(hostile, "landed", ())
    object.__setattr__(hostile, "base_sha_reported", landed.pull.base_sha)
    object.__setattr__(hostile, "kind", "unknown")
    history.source.add_pull(
        landed.pull,
        files=[text("tests/test_a.py"), text("src/a.py"), no_text("src/__init__.py")],
        merge_base=hostile,
    )

    run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "merge_kind_unknown",
        "merge_base",
    )


def test_a_pull_whose_split_would_reject_is_still_decided_at_the_merge_base_stage(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The pull passes both gates, but its gold side holds a binary file and its merge kind
    # is unknown: whichever stage runs first writes the decision the run keeps.
    landed = history.land(1, {"src/anchor.py": "A = 1\n"})
    history.source.add_pull(
        landed.pull,
        files=[text("tests/test_a.py"), binary("src/logo.png")],
        merge_base=MergeBase(None, (), landed.pull.base_sha, "unknown"),
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "merge_kind_unknown",
        "merge_base",
    )
    assert result.decisions == (("github:acme/payments-core:1", "merge_kind_unknown"),)


# --- the gold side's binary blobs (E5) ---------------------------------------------------

LOGO = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
ICON = b"\x00\x01\x02\x03icon"


def test_a_binary_gold_file_is_fetched_and_the_pull_becomes_a_record(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, binaries={"assets/logo.png": LOGO})
    runner = FakeTestRunner(good(1))

    result = run_once(history, catalog, runner, tmp_path)

    assert result.records == ("github:acme/payments-core:1",)
    record = record_of(catalog, 1)
    assert len(record.gold_binaries) == 1
    entry = record.gold_binaries[0]
    assert (entry.path, entry.mode, entry.status) == ("assets/logo.png", "100644", "added")
    assert entry.size == len(LOGO)
    assert entry.sha256 is not None
    assert catalog.get_blob(entry.sha256) == LOGO  # read back, digest verified
    assert len(runner.calls) == 7  # the rebuilt tree matched, so validation ran
    assert history.calls("get_file") == []  # the fetch came from the cache clone, not the API


def test_a_modified_binary_gold_file_is_fetched_at_the_head_commit(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, binaries={"assets/logo.png": ICON})
    history.land(2, binaries={"assets/logo.png": LOGO})
    runner = FakeTestRunner([*good(1), *good(2)])

    run_once(history, catalog, runner, tmp_path)

    added = record_of(catalog, 1).gold_binaries[0]
    modified = record_of(catalog, 2).gold_binaries[0]
    assert added.status == "added"
    assert added.sha256 is not None
    assert catalog.get_blob(added.sha256) == ICON
    assert modified.status == "modified"
    assert modified.sha256 is not None
    assert catalog.get_blob(modified.sha256) == LOGO  # the head's bytes, not the base's


def test_a_deleted_binary_gold_file_is_an_entry_without_a_blob(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1, binaries={"assets/icon.bin": ICON})
    history.land(2, binaries={"assets/icon.bin": None})
    runner = FakeTestRunner([*good(1), *good(2)])

    result = run_once(history, catalog, runner, tmp_path)

    assert result.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")
    entry = record_of(catalog, 2).gold_binaries[0]
    assert (entry.path, entry.status) == ("assets/icon.bin", "deleted")
    assert entry.sha256 is None
    assert entry.size == 0


def test_a_renamed_binary_gold_file_is_rejected_as_no_patch_text(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1, {"src/anchor.py": "A = 1\n"})
    history.source.add_pull(
        landed.pull,
        files=[
            text("tests/test_a.py"),
            PatchFile("src/logo.png", "renamed", "0" * 40, "1" * 40, True, None, "src/old.png"),
        ],
        merge_base=landed.merge_base,
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "no_patch_text",
        "split",
    )
    assert result.records == ()


def test_a_gold_binary_over_the_blob_cap_skips_as_gold_too_large(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    from assay.collect.binary_gold import DEFAULT_BLOB_CAP

    landed = history.land(
        1,
        {"tests/test_n1.py": "def test_it(): ...\n"},
        binaries={"assets/huge.png": b"\0" * (DEFAULT_BLOB_CAP + 1)},
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "gold_too_large",
        "split",
    )
    assert result.records == ()
    assert result.watermark == Watermark(landed.pull.merged_at, 1)  # the pull stays settled


def test_a_gold_binary_at_the_blob_cap_becomes_a_record(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    from assay.collect.binary_gold import DEFAULT_BLOB_CAP

    history.land(
        1,
        {"tests/test_n1.py": "def test_it(): ...\n"},
        binaries={"assets/huge.png": b"\0" * DEFAULT_BLOB_CAP},
    )
    runner = FakeTestRunner(good(1))

    result = run_once(history, catalog, runner, tmp_path)

    assert result.records == ("github:acme/payments-core:1",)
    entry = record_of(catalog, 1).gold_binaries[0]
    assert entry.size == DEFAULT_BLOB_CAP  # == the cap is allowed; one more is not


def test_a_gold_binary_on_a_path_that_leaves_the_tree_is_rejected(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    seeded(history, [text("tests/test_a.py"), binary("../escape.png")])

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "unsafe_binary_path",
        "split",
    )
    assert result.records == ()


def test_the_fetched_binary_is_in_the_tree_the_post_fix_runs_grade(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The gold is reconstructible in the with_fix tree the C runs grade: the fetched
    # blobs are written there beside the text patches, not only into the checked work
    # tree the reproduction check compares.
    history.land(1, binaries={"assets/logo.png": LOGO})
    runner = SnapshotRunner(good(1))

    run_once(history, catalog, runner, tmp_path)

    assert "assets/logo.png" in runner.trees[4]  # the first post-fix (C) run's tree
    assert "assets/logo.png" not in runner.trees[1]  # the pre-fix (B) tree, as text left it


def test_a_transient_failure_at_the_head_fetch_aborts_the_run(
    history: History, catalog: FileCatalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A timeout at the fetch is the machine's, not the pull's: the run aborts with
    # nothing written and is retried, never decided git_error.
    history.land(1, binaries={"assets/logo.png": LOGO})

    def timed_out(repo: Path, commit: str, path: str) -> object:
        raise GitError("git ls-tree timed out after 600s", 124, "")

    monkeypatch.setattr(git, "entry_at", timed_out)

    with pytest.raises(GitError):
        run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark("payments-core") is None


# --- the split stage: reproduction and patch text ----------------------------------------------


def test_a_pull_whose_patches_do_not_rebuild_the_merge_tree_is_rejected_at_the_split_stage(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A new executable script: the text diff cannot carry the mode, so the rebuilt tree differs.
    history.land(
        1,
        {"tests/test_n1.py": "def test_it(): ...\n", "src/run.sh": "#!/bin/sh\necho hi\n"},
        executable=("src/run.sh",),
    )
    runner = FakeTestRunner([])

    result = run_once(history, catalog, runner, tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert runner.calls == []
    assert catalog.get_record("github:acme/payments-core:1") is None


def test_a_tree_mismatch_enters_the_skip_set(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(
        1,
        {"tests/test_n1.py": "def test_it(): ...\n", "src/run.sh": "#!/bin/sh\necho hi\n"},
        executable=("src/run.sh",),
    )
    run_once(history, catalog, FakeTestRunner([]), tmp_path)
    mark = len(history.calls("get_diff"))

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, holder="run-2")

    assert history.calls("get_diff")[mark:] == []
    assert result.known == (1,)


def test_a_base_commit_git_cannot_check_out_rejects_the_pull_as_git_error(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A base commit the repository does not hold: checkout fails, and the pull is
    # decided like any other git failure instead of crashing the run.
    landed = history.land(1)
    ghost = "b" * 40
    history.source.add_pull(
        landed.pull,
        files=landed.files,
        merge_base=MergeBase(
            ghost, landed.merge_base.landed, landed.merge_base.base_sha_reported, "squash"
        ),
    )
    runner = FakeTestRunner([])

    try:
        result = run_once(history, catalog, runner, tmp_path)
    except GitError:
        raise AssertionError(
            "a checkout GitError aborted the run instead of deciding the pull"
        ) from None

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert runner.calls == []
    assert catalog.get_record("github:acme/payments-core:1") is None

    again = run_once(history, catalog, FakeTestRunner([]), tmp_path, holder="run-2")

    assert again.known == (1,)
    assert again.decisions == ()


def test_a_merge_commit_git_cannot_compare_rejects_the_pull_as_git_error(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The rebuilt trees would be compared with a merge commit the repository does not
    # hold: git fails at the comparison, and the pull is decided like any other git
    # failure, not as one whose trees match.
    landed = history.land(1)
    history.source.add_pull(
        replace(landed.pull, merge_commit_sha="f" * 40),
        files=landed.files,
        merge_base=landed.merge_base,
    )
    runner = FakeTestRunner([])

    try:
        result = run_once(history, catalog, runner, tmp_path)
    except GitError:
        raise AssertionError(
            "a tree_mismatch GitError aborted the run instead of deciding the pull"
        ) from None

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert runner.calls == []


def test_a_shallow_export_git_cannot_do_rejects_the_pull_as_git_error(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shallow snapshot's git fails on the pull, not the machine: decided like the
    # checkout's failure beside it, never crashing the run.
    history.land(1)

    def refuses(*args: object, **kwargs: object) -> object:
        raise GitError("git fetch failed", 128, "fatal: bad object")

    monkeypatch.setattr("assay.git.export_history", refuses)
    runner = FakeTestRunner([])

    try:
        result = run_once(
            history,
            catalog,
            runner,
            tmp_path,
            effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
        )
    except GitError:
        raise AssertionError(
            "an export_history GitError aborted the run instead of deciding the pull"
        ) from None

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert runner.calls == []
    assert catalog.get_record("github:acme/payments-core:1") is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.known == (1,)  # the decision stands; the pull is not decided twice
    assert again.decisions == ()


def test_a_shallow_export_timeout_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A timeout is git's transient failure (returncode 124), not the pull's: the run
    # aborts like a clone failure, writes nothing for the pull, and the pull is retried.
    history.land(1)

    def timed_out(*args: object, **kwargs: object) -> object:
        raise GitError("git fetch timed out after 600s", 124, "")

    monkeypatch.setattr("assay.git.export_history", timed_out)

    with pytest.raises(GitError):
        run_once(
            history,
            catalog,
            FakeTestRunner([]),
            tmp_path,
            effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def refuse_the_smoke_export(monkeypatch: pytest.MonkeyPatch, error: GitError) -> list[Path]:
    """Refuse only the smoke trees' export — the base snapshot's still happens, so the
    second ``export_history`` call is the one the refusal lands on."""
    calls: list[Path] = []
    real_export: Callable[..., None] = git.export_history

    def refuses(*args: object, **kwargs: object) -> None:
        calls.append(cast("Path", args[1]))
        if len(calls) > 1:
            raise error
        real_export(*args, **kwargs)

    monkeypatch.setattr("assay.git.export_history", refuses)
    return calls


def test_a_smoke_export_git_cannot_do_rejects_the_pull_as_git_error(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The smoke trees' export can fail on the pull too, after the base snapshot's has
    # succeeded: decided like that export's failure beside it, never crashing the run.
    history.land(1)
    calls = refuse_the_smoke_export(
        monkeypatch, GitError("git fetch failed", 128, "fatal: bad object")
    )
    runner = FakeTestRunner([])

    try:
        result = run_once(
            history,
            catalog,
            runner,
            tmp_path,
            effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
        )
    except GitError:
        raise AssertionError(
            "a smoke export_history GitError aborted the run instead of deciding the pull"
        ) from None

    assert len(calls) == 2  # the base snapshot's export and the smoke trees'
    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "git_error",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert runner.calls == []
    assert catalog.get_record("github:acme/payments-core:1") is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.known == (1,)  # the decision stands; the pull is not decided twice
    assert again.decisions == ()


def test_a_smoke_export_timeout_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A smoke export timeout is git's transient failure (returncode 124), not the
    # pull's: the run aborts like the base export's, nothing written, retried next run.
    history.land(1)
    calls = refuse_the_smoke_export(
        monkeypatch, GitError("git fetch timed out after 600s", 124, "")
    )

    with pytest.raises(GitError):
        run_once(
            history,
            catalog,
            FakeTestRunner([]),
            tmp_path,
            effective=make_effective(snapshot=SnapshotConfig(history="shallow")),
        )

    assert len(calls) == 2  # the base snapshot's export and the smoke trees'
    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_checkout_timeout_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A timeout is git's transient failure (returncode 124), not the pull's: the run
    # aborts like a clone failure, writes nothing for the pull, and the pull is retried.
    history.land(1)

    def timed_out(*args: object, **kwargs: object) -> object:
        raise GitError("git checkout timed out after 600s", 124, "")

    monkeypatch.setattr("assay.git.checkout", timed_out)

    with pytest.raises(GitError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_tree_comparison_timeout_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A timeout is git's transient failure (returncode 124), not the pull's: the run
    # aborts like a clone failure, writes nothing for the pull, and the pull is retried.
    history.land(1)

    def timed_out(*args: object, **kwargs: object) -> object:
        raise GitError("git diff-tree timed out after 600s", 124, "")

    monkeypatch.setattr("assay.git.tree_mismatch", timed_out)

    with pytest.raises(GitError):
        run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_checkout_git_error_caused_by_a_full_disk_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A full disk is the machine's failure, not the pull's: like a timeout, a git
    # failure with an OSError underneath it aborts the run with nothing written for the
    # pull, and the source retries next run.
    history.land(1)

    def full_disk(*args: object, **kwargs: object) -> object:
        try:
            raise OSError(28, "No space left on device")
        except OSError as cause:
            raise GitError("git checkout failed (exit 1): write error", 1, "write error") from cause

    monkeypatch.setattr("assay.git.checkout", full_disk)

    try:
        run_once(history, catalog, FakeTestRunner([]), tmp_path)
    except GitError:
        pass
    else:
        raise AssertionError(
            "a checkout GitError caused by a full disk decided the pull instead of aborting"
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_tree_comparison_git_error_caused_by_a_full_disk_aborts_the_run_and_the_pull_is_retried(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A full disk is the machine's failure, not the pull's: like a timeout, a git
    # failure with an OSError underneath it aborts the run with nothing written for the
    # pull, instead of the git_error a genuine mismatch earns.
    history.land(1)

    def full_disk(*args: object, **kwargs: object) -> object:
        try:
            raise OSError(28, "No space left on device")
        except OSError as cause:
            raise GitError(
                "git write-tree failed (exit 1): write error", 1, "write error"
            ) from cause

    monkeypatch.setattr("assay.git.tree_mismatch", full_disk)

    try:
        run_once(history, catalog, FakeTestRunner([]), tmp_path)
    except GitError:
        pass
    else:
        raise AssertionError(
            "a tree_mismatch GitError caused by a full disk decided the pull instead of aborting"
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


FULL_DISK_STDERR = [
    "Out of diskspace",
    "fatal: unable to write file: No space left on device",
    "error: Disk quota exceeded",
]


@pytest.mark.parametrize("stderr", FULL_DISK_STDERR)
def test_a_checkout_git_error_whose_stderr_names_a_full_disk_aborts_and_retries(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stderr: str,
) -> None:
    # A disk full can reach the error as git's own stderr text under a plain exit code
    # (a probe on a full tmpfs gives exit 128), with no OSError beneath the error: the
    # stderr text alone must say the machine failed, not the pull.
    history.land(1)

    def disk_full(*args: object, **kwargs: object) -> object:
        raise GitError(f"git checkout failed (exit 128): {stderr}", 128, stderr)

    monkeypatch.setattr("assay.git.checkout", disk_full)

    try:
        run_once(history, catalog, FakeTestRunner([]), tmp_path)
    except GitError:
        pass
    else:
        raise AssertionError(
            "a checkout GitError whose stderr names a full disk decided the pull"
            " instead of aborting"
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


@pytest.mark.parametrize("stderr", FULL_DISK_STDERR)
def test_a_tree_comparison_git_error_whose_stderr_names_a_full_disk_aborts_and_retries(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stderr: str,
) -> None:
    # Like at checkout: git's disk-full stderr under a plain exit code, no OSError
    # beneath the error, aborts the run instead of the git_error a real mismatch earns.
    history.land(1)

    def disk_full(*args: object, **kwargs: object) -> object:
        raise GitError(f"git write-tree failed (exit 128): {stderr}", 128, stderr)

    monkeypatch.setattr("assay.git.tree_mismatch", disk_full)

    try:
        run_once(history, catalog, FakeTestRunner([]), tmp_path)
    except GitError:
        pass
    else:
        raise AssertionError(
            "a tree_mismatch GitError whose stderr names a full disk decided the pull"
            " instead of aborting"
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None

    monkeypatch.undo()
    again = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, holder="run-2")

    assert again.records == ("github:acme/payments-core:1",)


def test_a_checkout_git_error_whose_message_names_a_full_disk_but_whose_stderr_does_not_is_decided(
    history: History,
    catalog: FileCatalog,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Only the stderr is the machine's word: a message that happens to say "disk full"
    # while the stderr is blank carries no git wording to match, so the pull is decided
    # git_error like any other checkout failure instead of aborting the run.
    history.land(1)

    def talkative(*args: object, **kwargs: object) -> object:
        raise GitError("git checkout failed: no space left on device somewhere", 1, "")

    monkeypatch.setattr("assay.git.checkout", talkative)

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == ("rejected", "git_error", "split")
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert result.stopped == "done"


def no_text(path: str, status: str = "added", **extra: object) -> PatchFile:
    """A file the host sends without patch text, though it is not binary."""
    return PatchFile(
        path=path,
        status=status,  # type: ignore[arg-type]
        before_blob="2" * 40,
        after_blob="2" * 40 if status == "renamed" else "3" * 40,
        is_binary=False,
        diff=None,
        **extra,  # type: ignore[arg-type]
    )


def text(path: str) -> PatchFile:
    return PatchFile(path, "added", "0" * 40, "1" * 40, False, "@@ -0,0 +1 @@\n+x\n")


def binary(path: str) -> PatchFile:
    return PatchFile(path, "added", "0" * 40, "1" * 40, True, None)


def seeded(history: History, files: list[PatchFile]) -> None:
    landed = history.land(1, {"src/anchor.py": "A = 1\n"})
    history.source.add_pull(landed.pull, files=files, merge_base=landed.merge_base)


@pytest.mark.parametrize(
    ("files", "code"),
    [
        (
            [
                text("tests/test_a.py"),
                text("src/a.py"),
                no_text("src/b.py", "renamed", previous_filename="src/old.py"),
            ],
            "no_patch_text",
        ),
        ([text("tests/test_a.py"), text("src/a.py"), no_text("src/__init__.py")], "no_patch_text"),
        (
            [text("tests/test_a.py"), no_text("tests/__init__.py"), text("src/a.py")],
            "no_patch_text",
        ),
        (
            [
                text("tests/test_a.py"),
                no_text("tests/test_b.py", "renamed", previous_filename="tests/old.py"),
                text("src/a.py"),
            ],
            "no_patch_text",
        ),
        # E5: a gold binary no longer rejects at the split — it goes to the head fetch.
        # The seeded repository has no src/logo.png at the merge commit, so the fetch of
        # this added binary is the pull's own broken reproduction: git_error.
        ([text("tests/test_a.py"), text("src/a.py"), binary("src/logo.png")], "git_error"),
        (
            [text("tests/test_a.py"), text("src/a.py"), binary("tests/data.bin")],
            "binary_test_patch",
        ),
        (
            [
                text("tests/test_a.py"),
                text("src/a.py"),
                binary("src/logo.png"),
                no_text("src/__init__.py"),
            ],
            "binary_gold_patch",
        ),
        (
            [text("tests/test_a.py"), text("src/a.py"), no_text("src/gone.py", "removed")],
            "binary_gold_patch",
        ),
        (
            [text("tests/test_a.py"), text("src/a.py"), no_text("src/big.py", "modified")],
            "binary_gold_patch",
        ),
    ],
    ids=[
        "pure rename (gold)",
        "empty added file (gold)",
        "empty added file (test)",
        "pure rename (test)",
        "real binary (gold)",
        "real binary (test)",
        "binary beside an empty file",
        "empty removed file",
        "modified file without text",
    ],
)
def test_files_without_patch_text_are_told_apart_from_binary_files(
    history: History, catalog: FileCatalog, tmp_path: Path, files: list[PatchFile], code: str
) -> None:
    seeded(history, files)

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == ("rejected", code, "split")
    assert result.decisions == (("github:acme/payments-core:1", code),)


def test_a_rename_only_on_the_custom_test_side_is_no_patch_text(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The split's sides follow the source's test_paths, and so must the code a rejection
    # is told apart under: a pure rename that only a custom test_paths puts on the test
    # side rejects as no_patch_text, not as binary_test_patch.
    effective = make_effective(test_paths=("specs/**",))
    seeded(
        history,
        [
            text("tests/test_a.py"),
            text("specs/feature.py"),
            no_text("specs/renamed.md", "renamed", previous_filename="specs/old.md"),
        ],
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, effective=effective)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "no_patch_text",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "no_patch_text"),)


def test_a_default_test_file_the_custom_test_paths_demote_to_gold_is_no_patch_text(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The gold side of the rejection is the source's gold side: a textless rename that
    # only the default matcher would call a test file is not a binary_gold_patch.
    effective = make_effective(test_paths=("tests/**",))
    seeded(
        history,
        [
            text("tests/test_a.py"),
            no_text("pkg/test_x.py", "renamed", previous_filename="pkg/old.py"),
        ],
    )

    result = run_once(history, catalog, FakeTestRunner([]), tmp_path, effective=effective)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "no_patch_text",
        "split",
    )
    assert result.decisions == (("github:acme/payments-core:1", "no_patch_text"),)


@pytest.mark.parametrize(
    ("files", "code"),
    [
        # empty_test_patch is not here: a pull split would call test-side-empty is the
        # same pull the diff gate rejects first as no_test_change (one matcher, both
        # stages), so no pull reaches the split stage carrying that code.
        ([text("tests/test_a.py")], "empty_gold_patch"),
        (
            [text("tests/test_a.py"), text("src/a.py"), no_text("src/m.py", "changed")],
            "mode_change",
        ),
    ],
)
def test_the_other_split_codes_pass_through_unchanged(
    history: History, catalog: FileCatalog, tmp_path: Path, files: list[PatchFile], code: str
) -> None:
    seeded(history, files)

    run_once(history, catalog, FakeTestRunner([]), tmp_path)

    assert decision_of(catalog, 1).code == code


@pytest.mark.parametrize(
    "code",
    ["empty_test_patch", "empty_gold_patch", "mode_change", "a_code_a_future_split_may_add"],
)
def test_split_codes_the_stage_does_not_reinterpret_pass_through(code: str) -> None:
    # Only the two binary codes are re-read against the source's test_paths; every
    # other code — empty_test_patch included, though no live pull carries it — passes
    # through unchanged.
    files = [text("tests/test_a.py"), text("src/a.py")]

    assert split_rejection_code(files, code, ("tests/**",)) == code


def test_a_patch_that_does_not_apply_is_rejected_at_the_split_stage(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    landed = history.land(1)
    stale = [
        replace(landed.files[0], diff="@@ -1 +1 @@\n-never there\n+x\n", status="modified"),
        landed.files[1],
    ]
    history.source.add_pull(landed.pull, files=stale, merge_base=landed.merge_base)
    runner = FakeTestRunner([])

    run_once(history, catalog, runner, tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "patch_does_not_apply",
        "split",
    )
    assert runner.calls == []


def test_a_gold_patch_that_does_not_apply_is_rejected_as_patch_does_not_apply(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The test patch applies cleanly; the gold patch is stale. Its failure is its own
    # code, not the binary-file code of the side it happened to land on.
    landed = history.land(1)
    stale = [
        landed.files[0],
        replace(landed.files[1], diff="@@ -1 +1 @@\n-never there\n+x\n", status="modified"),
    ]
    history.source.add_pull(landed.pull, files=stale, merge_base=landed.merge_base)
    runner = FakeTestRunner([])

    run_once(history, catalog, runner, tmp_path)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "patch_does_not_apply",
        "split",
    )
    assert runner.calls == []


# the credential helper for a private source's cache clone


CLONE_TOKEN = "tok-E3pipe4Rt8mZq1"  # made up: no real credential has this shape
CLONE_VAR = "ASSAY_E3_PIPE_TOKEN"


def record_clones(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every ``git.clone`` call of the run, as ``(url, keyword arguments)``, recorded and
    then no-op'd: the wiring is the behaviour here, not the clone."""
    clones: list[tuple[str, dict[str, Any]]] = []

    def spy(url: str, dest: Path, **kwargs: Any) -> None:
        clones.append((url, dict(kwargs)))

    monkeypatch.setattr(git, "clone", spy)
    return clones


def record_processes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every process argv of the run, recorded while the real process starts."""
    argvs: list[list[str]] = []
    real = subprocess.Popen

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, argv: list[str], *args: Any, **kwargs: Any) -> None:
            argvs.append(list(argv))
            super().__init__(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    return argvs


def test_a_source_with_a_token_env_clones_the_cache_through_the_helper(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CLONE_VAR, CLONE_TOKEN)
    monkeypatch.setattr(
        history.source, "clone_url", lambda: "https://github.com/acme/payments-core.git"
    )
    history.land(1)
    clones = record_clones(monkeypatch)
    argvs = record_processes(monkeypatch)

    result = run_once(
        history, catalog, FakeTestRunner(good(1)), tmp_path, clone_credential_env=CLONE_VAR
    )

    # the recorded clone never runs, so the candidate is rejected at its checkout: it did
    # reach the clone stage
    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    assert len(clones) == 2
    cache_url, cache_kwargs = clones[0]
    assert cache_url == "https://github.com/acme/payments-core.git"
    assert cache_kwargs == {"credential_env": CLONE_VAR}
    candidate_url, candidate_kwargs = clones[1]
    assert candidate_url.endswith("/cache")  # the candidate clone is from the local cache
    assert candidate_kwargs == {}  # and needs no credential
    joined = " ".join(word for argv in argvs for word in argv)
    assert CLONE_TOKEN not in joined
    assert CLONE_TOKEN not in str(argvs)


def test_a_source_without_a_token_configures_no_helper(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        history.source, "clone_url", lambda: "https://github.com/acme/payments-core.git"
    )
    history.land(1)
    clones = record_clones(monkeypatch)

    result = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)

    assert result.decisions == (("github:acme/payments-core:1", "git_error"),)
    cache_url, cache_kwargs = clones[0]
    assert cache_url == "https://github.com/acme/payments-core.git"
    assert cache_kwargs == {"credential_env": None}


# --- a tracked source: the ticket, the hints and the pull-statement fallback -----


def tracked(ticket_cfg: IssueTrackerConfig | None = None) -> EffectiveSourceConfig:
    return make_effective(issue_tracker=ticket_cfg or IssueTrackerConfig(type="github_issues"))


def a_ticket(key: str = "12") -> Ticket:
    return Ticket(key, "Ticket title", "Ticket body", "open", T0)


def link_one(history: History, ticket: Ticket) -> FakeTracker:
    """A tracker that links pull 1 to ``ticket`` and seeds no comments."""
    return FakeTracker(
        keys_by_number={1: (ticket.key,)},
        tickets={ticket.key: ticket},
        link_sources=("closing_reference",),
    )


def test_a_tracked_pull_records_its_ticket_as_the_statement(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=link_one(history, a_ticket()),
    )

    assert result.records == ("github:acme/payments-core:1",)
    record = record_of(catalog, 1)
    assert record.tracker == TrackerInfo(
        kind="github_issues",
        host="github.com",
        ticket_id="12",
        ticket_created_at=T0,
        statement_source="ticket",
        link_sources=("closing_reference",),
    )
    assert catalog.get_blob(record.problem_statement_ref) == build_statement(
        "Ticket title", "Ticket body", catalog.canary_id
    ).encode("utf-8")
    assert record.hints_ref is None  # no comments were seeded


def test_the_tracked_pull_fetches_its_commits_once_not_once_per_stage(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)

    run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=link_one(history, a_ticket()),
    )

    assert [call[1] for call in history.calls("get_commits")] == ["1"]


def test_hints_from_before_the_first_commit_are_stored_as_a_blob(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    early = TicketComment("1", "worker", T0 - timedelta(hours=2), T0 - timedelta(hours=2), "early")
    late = TicketComment("2", "worker", T0 + timedelta(hours=2), T0 + timedelta(hours=2), "late")
    fake = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        comments={"12": (early, late)},
        link_sources=("closing_reference",),
    )

    run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, effective=tracked(), tracker=fake)

    record = record_of(catalog, 1)
    assert record.hints_ref is not None
    assert catalog.get_blob(record.hints_ref) == b"early"


def test_include_hints_false_stores_no_hints_blob(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    early = TicketComment("1", "worker", T0 - timedelta(hours=2), T0 - timedelta(hours=2), "early")
    fake = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        comments={"12": (early,)},
        link_sources=("closing_reference",),
    )

    run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(IssueTrackerConfig(type="github_issues", include_hints=False)),
        tracker=fake,
    )

    assert record_of(catalog, 1).hints_ref is None


def test_leak_flags_describe_the_ticket_text_the_statement_was_built_from(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    ticket = Ticket("12", "Ticket title", "<!-- the fix is gold.py -->\nTicket body", "open", T0)

    run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(),
        tracker=link_one(history, ticket),
    )

    record = record_of(catalog, 1)
    assert record.gates.leak_flags == ("html_comment",)
    assert b"gold.py" not in catalog.get_blob(record.problem_statement_ref)


def test_an_ambiguous_link_is_a_gate_skip_that_never_fetches_the_diff(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)

    result = run_once(
        history,
        catalog,
        FakeTestRunner([]),
        tmp_path,
        effective=tracked(),
        tracker=FakeTracker(ambiguous=(1,)),
    )

    assert (decision_of(catalog, 1).outcome, decision_of(catalog, 1).code) == (
        "skipped",
        "link_ambiguous",
    )
    assert decision_of(catalog, 1).stage == "gate"
    assert result.decisions == (("github:acme/payments-core:1", "link_ambiguous"),)
    assert history.calls("get_diff") == []


def test_a_key_that_resolves_to_no_ticket_skips_as_no_linked_ticket(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # The key linked at the gate, but the tracker's resolve answers None — the issue
    # endpoint answered with a pull-request object: with the pull's own text
    # disallowed, there is no statement to build and the pull is skipped. A read the
    # host refuses (404 among it) is not this path: that aborts with no decision.
    history.land(1)

    result = run_once(
        history,
        catalog,
        FakeTestRunner(never_fails(1)),
        tmp_path,
        effective=tracked(),
        tracker=FakeTracker(keys_by_number={1: ("99",)}),
    )

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "no_linked_ticket",
        "gate",
    )
    assert result.records == ()
    assert history.calls("get_diff") == []


def test_allow_pull_statement_lets_a_pull_without_any_ticket_through(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(IssueTrackerConfig(type="github_issues", allow_pull_statement=True)),
        tracker=FakeTracker(),  # links nothing at all
    )

    assert result.records == ("github:acme/payments-core:1",)
    record = record_of(catalog, 1)
    assert record.tracker.statement_source == "pull_request"
    assert record.tracker.ticket_id is None


def test_allow_pull_statement_also_covers_a_key_that_resolves_to_no_ticket(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    fake = FakeTracker(keys_by_number={1: ("99",)})  # the key resolves to no ticket

    run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=tracked(IssueTrackerConfig(type="github_issues", allow_pull_statement=True)),
        tracker=fake,
    )

    assert fake.resolved == [1]  # the tracker was asked, and the pull still assembled
    record = record_of(catalog, 1)
    assert record.tracker.statement_source == "pull_request"


def test_a_tracker_error_is_the_run_s_error_and_writes_nothing_for_the_pull(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    fake = FakeTracker(  # the key links; the resolution itself fails
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        errors={1: TransportError("the tracker is unreachable")},
        link_sources=("closing_reference",),
    )

    with pytest.raises(TransportError):
        run_once(
            history, catalog, FakeTestRunner(good(1)), tmp_path, effective=tracked(), tracker=fake
        )

    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_watermark("payments-core") is None  # retried next run


def test_the_probe_runs_once_per_source_not_once_per_candidate(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)
    history.land(2)
    fake = FakeTracker(  # both pulls link the same live ticket
        keys_by_number={1: ("12",), 2: ("12",)},
        tickets={"12": a_ticket()},
        link_sources=("closing_reference",),
    )

    result = run_once(
        history,
        catalog,
        FakeTestRunner([*good(1), *good(2)]),
        tmp_path,
        effective=tracked(),
        tracker=fake,
    )

    assert fake.probes == 1  # one repo probe per run, before the first candidate
    assert result.records == ("github:acme/payments-core:1", "github:acme/payments-core:2")


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_refused_probe_aborts_the_source_with_no_decision(
    status: int, history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    """A probe the tracker repo refuses — unauthorized, forbidden, or a repo that is
    gone — is the tracker-read abort: the exception rides out of ``collect_source``
    with no decision, no record and no watermark move, retried next run."""
    fake = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        probe_error=HttpStatusError("GET", "api.github.com", "/repos/acme/payments-core", status),
        link_sources=("closing_reference",),
    )

    with pytest.raises(TransportError):
        run_once(
            history, catalog, FakeTestRunner(good(1)), tmp_path, effective=tracked(), tracker=fake
        )

    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None  # retried next run


def test_a_403_on_the_issue_still_aborts_the_source_with_no_decision(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    """A forbidden ticket read stays the source's error after a good probe — only a
    404 resolves to no ticket. Nothing is written for the pull."""
    history.land(1)
    fake = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        errors={
            1: HttpStatusError("GET", "api.github.com", "/repos/acme/payments-core/issues/12", 403)
        },
        link_sources=("closing_reference",),
    )

    with pytest.raises(TransportError):
        run_once(
            history, catalog, FakeTestRunner(good(1)), tmp_path, effective=tracked(), tracker=fake
        )

    assert catalog.get_decision("github:acme/payments-core:1") is None
    assert catalog.get_record("github:acme/payments-core:1") is None
    assert catalog.get_watermark(SOURCE_ID) is None  # retried next run


def test_tracker_none_still_records_the_pull_statement_with_no_tracker(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.land(1)

    result = run_once(
        history,
        catalog,
        FakeTestRunner(good(1)),
        tmp_path,
        effective=make_effective(issue_tracker=IssueTrackerConfig(type="none")),
    )

    record = record_of(catalog, 1)
    assert result.records == ("github:acme/payments-core:1",)
    assert record.tracker.kind == "none"
    assert record.tracker.statement_source == "pull_request"
    assert history.calls("get_commits") == [("get_commits", "1")]


def test_the_hints_are_cut_at_the_earliest_commit_not_the_latest(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    """A pull with two commits: hints stop before the first author time, not the last."""
    history.land(1)
    landed = history.landed[1]
    early, late = landed.pull.created_at, landed.pull.updated_at  # one hour apart
    history.source.add_pull(
        landed.pull,
        files=landed.files,
        commits=[
            Commit(landed.pull.head_sha, (landed.pull.base_sha,), early, early, "pull 1"),
            Commit(landed.pull.head_sha, (landed.pull.base_sha,), late, late, "pull 1, amended"),
        ],
        merge_base=landed.merge_base,
    )
    between = TicketComment(
        "1",
        "worker",
        early + timedelta(minutes=30),
        early + timedelta(minutes=30),
        "between",
    )
    before = TicketComment(
        "2", "worker", early - timedelta(hours=1), early - timedelta(hours=1), "before"
    )
    fake = FakeTracker(
        keys_by_number={1: ("12",)},
        tickets={"12": a_ticket()},
        comments={"12": (before, between)},
        link_sources=("closing_reference",),
    )

    run_once(history, catalog, FakeTestRunner(good(1)), tmp_path, effective=tracked(), tracker=fake)

    record = record_of(catalog, 1)
    assert record.hints_ref is not None
    assert catalog.get_blob(record.hints_ref) == b"before"
