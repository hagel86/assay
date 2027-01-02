"""The ``collect_source`` pipeline for one source (COLLECTOR 5.8).

``collect_source`` mines one source once. It checks the config first — a source with a
tracker but no ticket linker, or a glob ending in ``/``, raises ``ConfigError`` before
the lease and before any provider call. It then takes the catalog's lease: a lease it
cannot take ends the run at once with ``lease_unavailable``, nothing fetched, nothing
written. It walks the listing window since the source's watermark in order. A pull the
catalog already holds is skipped without a fetch, but still moves the watermark
forward. Every other pull is taken only while the run stays under its
``max_pulls_per_run`` bound and still holds the lease, renewed before each candidate
and again before every runner call, so a validation longer than the TTL cannot outlive
it; past the bound the run stops with ``max_pulls`` before the pull is touched, and a
renewal it cannot take stops it with ``lease_lost``, before a candidate or between the
runner calls of one. A taken pull passes, in order, the
metadata gate, the diff gate, the merge base, the split — whose gold side's binary
files (E5) are fetched from the cache clone at the pull's head commit and stored as
blobs beside the diff, a pull that cannot be held that way deciding instead — the
rebuilt trees (cloned lazily, once per run, into ``workdir/cache`` — or, for a source
cloned over a transport, into the clone the run keeps between runs and fetches into; the
fetched binaries are written into the with_fix tree so text patch plus blobs rebuild the
head)
— the snapshot those trees start from is a bare export of the base commit's tree unless
the source's ``snapshot.history`` is ``shallow``, in which case it is a git repository
whose history stops at the base commit (E6) — for a statement the pull's own text
stands for under ``issue_tracker.allow_pull_statement``, its rewrite by the source's
rewriter before any tree is built and its reading for the fix once the base tree exists
(:mod:`assay.collect.statement`) — and the A/B/C validation — each stage
writing a skipped or rejected decision — and a
pull that passes them all is assembled into a task record. A git failure at the
checkout, the head fetch of those binaries, or in the reproduction check rejects
the pull as ``git_error``; a git timeout, and a git failure with an OSError underneath
it — a full disk, a failing device — are transient: like a clone failure, the source's
and not the pull's, aborting the run with nothing written, retried next run. The
watermark moves forward after every settled pull, never backwards. A normal
end is ``done``. A runner crash other than a timeout or an install failure propagates:
the pull keeps no row, the watermark stays before it, the lease is released and the
candidate's directory is removed.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Literal

import assay
from assay import git
from assay.catalog.records import Decision, StatementRewriter, Watermark
from assay.catalog.store import FileCatalog, LeaseStatus, Stamp
from assay.collect.binary_gold import Fetched, Refused, fetch_gold_binaries, materialize
from assay.collect.clone_cache import clone_up_to_date, is_a_path
from assay.collect.diffsplit import Rejected, Split, split_diff
from assay.collect.environment import OverlayRejected, Recipe, install_overlay
from assay.collect.gate import (
    TicketLinker,
    diff_code,
    metadata_code,
    require_linker,
    with_caches,
)
from assay.collect.image_cache import ImageCache
from assay.collect.journal import JOURNAL_PAGE_SIZE, RunJournal
from assay.collect.paths import check_globs, is_test_path
from assay.collect.record import assemble, build_statement
from assay.collect.resources import with_limits
from assay.collect.runlog import RunLog, keep
from assay.collect.statement import (
    PullStatement,
    RewriteFailed,
    find_leaks,
    fix_facts,
    rewrite_statement,
)
from assay.collect.validation import Rejected as ValidationRejected
from assay.collect.validation import TestRunner, Trees, describe, run_tests, validate
from assay.collect.window import window_since
from assay.config.loader import EffectiveSourceConfig, config_hash
from assay.docker import ProcessRunner, subprocess_runner
from assay.git import GitError
from assay.sources.base import PatchFile, PullRequest, SourceProvider
from assay.trackers.base import Candidate, IssueTracker, Resolved
from assay.trackers.linking import LinkAmbiguous

LEASE_TTL = timedelta(minutes=10)
_GIT_TIMEOUT = 124  # the code _run gives a git command that ran past its timeout

Stopped = Literal["done", "max_pulls", "lease_unavailable", "lease_lost"]


@dataclass(frozen=True)
class CollectResult:
    """What one run did: why it stopped, the task ids stored as records, the
    ``(task id, code)`` of every decision it wrote, the pull numbers the catalog already
    held, and the source's watermark when it ended."""

    stopped: Stopped
    records: tuple[str, ...]
    decisions: tuple[tuple[str, str], ...]
    known: tuple[int, ...]
    watermark: Watermark | None


def split_rejection_code(files: Sequence[PatchFile], code: str, test_paths: Sequence[str]) -> str:
    """The decision code for a split rejection ``code`` over ``files``.

    The sides follow the source's ``test_paths``, the same matcher that split the diff.
    ``binary_test_patch`` and ``binary_gold_patch`` name the side whose file could not
    be patched. A file without patch text that no patch could carry anyway — a pure
    rename or an empty added file, neither binary nor a removal or content change — is
    not that failure: a side holding only such files rejects as ``no_patch_text``
    instead. Every other code passes through unchanged.
    """
    if code == "binary_test_patch":
        side = [file for file in files if is_test_path(file.path, test_paths)]
    elif code == "binary_gold_patch":
        side = [file for file in files if not is_test_path(file.path, test_paths)]
    else:
        return code
    without_text = [file for file in side if not file.diff]
    renames_or_empty = [
        file for file in without_text if not file.is_binary and file.status in ("renamed", "added")
    ]
    if renames_or_empty and len(renames_or_empty) == len(without_text):
        return "no_patch_text"
    return code


def _newer(mark: Watermark, stored: Watermark | None) -> bool:
    """Whether ``mark`` is strictly after ``stored`` in (merged at, pull number) order;
    any mark is after none, and an equal or older mark never is."""
    if stored is None or stored.last_merged_at is None:
        return True
    if mark.last_merged_at is None:
        return False
    return (mark.last_merged_at, mark.last_pull_number) > (
        stored.last_merged_at,
        stored.last_pull_number,
    )


_TRANSIENT_STDERR = (
    # git's own disk-full wordings, reached as plain stderr under an ordinary exit
    # code, with no OSError beneath the error to vouch for them (a probe on a full
    # tmpfs fails with exit 128 and "Out of diskspace").
    "no space left on device",
    "out of diskspace",
    "disk quota exceeded",
)


def _transient(error: GitError) -> bool:
    """Whether a git failure is the machine's rather than the pull's: a timeout (git's
    exit 124), an OSError underneath the error — a full disk, a failing device — or
    disk-full text in the error's stderr under an ordinary exit code. Such a failure
    aborts the run with nothing written, retried next run, instead of deciding the
    pull."""
    if error.returncode == _GIT_TIMEOUT:
        return True
    cause = error.__cause__ or error.__context__
    if isinstance(cause, OSError):
        return True
    stderr = (error.stderr or "").lower()
    return any(phrase in stderr for phrase in _TRANSIENT_STDERR)


def _pull_statement(
    catalog: FileCatalog,
    pull: PullRequest,
    rewrite: tuple[str, StatementRewriter] | None,
    split: Split,
    files: Sequence[PatchFile],
    test_paths: Sequence[str],
    base_tree: Path,
) -> PullStatement:
    """What became of a statement the pull's own text stands for, read against ``base_tree``.

    What a solver reads is the rewrite when the source's rewriter made one, and the pull's
    own title and body otherwise. It is read for the fix against the gold patch, the test
    patch, the pull's files that are no tests and the base tree as it stands.
    """
    title, body = (rewrite[0], "") if rewrite else (pull.title, pull.body)
    text = build_statement(title, body, catalog.canary_id)
    facts = fix_facts(
        split.gold_patch,
        split.test_patch,
        [file.path for file in files if not is_test_path(file.path, test_paths)],
        base_tree,
    )
    return PullStatement(
        text=text,
        rewriter=None if rewrite is None else rewrite[1],
        leaks=find_leaks(text, facts),
        gold_paths=facts.gold_paths,
        fix_identifiers=facts.new_identifiers,
    )


class _LeaseLost(Exception):
    """The lease could not be renewed before a runner call: the run stops at once."""


class _RenewingRunner:
    """A runner that renews the run's lease before delegating every call, so a
    validation longer than the TTL cannot lose the lease mid-candidate."""

    __test__: ClassVar[bool] = False

    def __init__(
        self, runner: TestRunner, catalog: FileCatalog, holder: str, ttl: timedelta
    ) -> None:
        self._ttl = ttl
        self._runner = runner
        self._catalog = catalog
        self._holder = holder

    def renew(self) -> None:
        """Renew the lease, as before every container starts, on the thread that asks."""
        if self._catalog.acquire_lease(self._holder, ttl=self._ttl) is LeaseStatus.UNAVAILABLE:
            raise _LeaseLost(f"the lease for {self._holder} expired before a runner call")

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        self.renew()
        return run_tests(
            self._runner, image_digest, tree, test_cmd, timeout, report_path, on_output
        )

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        """Start a container where the caller is and renew nothing: for a run set beside
        another, under the renewal the thread that asked for it made."""
        return run_tests(
            self._runner,
            image_digest,
            tree,
            test_cmd,
            timeout,
            report_path=report_path,
            on_output=on_output,
        )


def _take_pull(
    pull: PullRequest,
    *,
    effective: EffectiveSourceConfig,
    provider: SourceProvider,
    catalog: FileCatalog,
    runner: TestRunner,
    stamp: Stamp,
    image_digest: str,
    workdir: Path,
    linked_tickets: TicketLinker | None,
    tracker: IssueTracker | None = None,
    dockerfile_ref: str | None = None,
    journal: RunJournal | None = None,
    secrets: Sequence[str] = (),
    log_budget: int | None = None,
    make_cache: Callable[[], Path],
    image_cache: ImageCache | None = None,
    docker_process: ProcessRunner = subprocess_runner,
    recipe: Recipe | None = None,
    frozen_lock_ref: str | None = None,
) -> tuple[str | None, list[tuple[str, str]]]:
    """Take one candidate through the stages; return the task id of the record it earned,
    if any, and the ``(task id, code)`` of every decision a stage wrote for it.

    The candidate's directory under ``workdir`` is removed when it is done, on a
    rejection as on a crash; a runner crash other than a timeout or an install failure
    propagates and leaves nothing written for the pull. ``make_cache`` brings the run's
    cache clone, holding everything the source has, before the candidate's trees are
    cloned off it: that clone is local and carries no credential. ``tracker``, when given, is asked
    for the pull's ticket keys at the metadata gate; the candidate it needs is built
    once, on the first ask, and carries the commit messages the closing references scan.
    ``dockerfile_ref`` is the recipe content digest a record stores beside the image
    digest when the environment was built from a Dockerfile (None for a prebuilt one).
    ``image_cache`` and ``docker_process`` run the source's ``environment.setup`` overlay
    (COLLECTOR 5.4): the candidate validates in the cached or committed digest the
    overlay answers, the install reading a copy of the candidate's commit tree — made
    for it, gone once it has run — and ``recipe`` is the source's recipe, for the
    rebuild a failed overlay triggers.
    ``journal``, when given, records the candidate's start and its decisions. A refusal
    by the validation stores the refusal in one line and every test run made before it,
    its output scrubbed of ``secrets``, under ``log_budget`` bytes of logs in all.

    A statement the pull's own text stands for (``allow_pull_statement``, no ticket) is
    rewritten by the source's ``statement_rewriter`` before any tree is built, and read
    for the fix against the base tree before any run is made (section 7): a rewriter that
    writes no statement rejects as ``statement_rewrite_failed``, and more leaks than the
    source's ``leak_reject_threshold`` as ``statement_leak``, each at the ``statement``
    stage.
    """
    source = effective.source
    task_id = f"{source.provider}:{source.repo}:{pull.number}"
    decisions: list[tuple[str, str]] = []
    candidate: Candidate | None = None
    if journal is not None:
        journal.candidate_started(source.id, task_id, pull.number)

    def decide(
        outcome: str,
        code: str,
        stage: str,
        detail: str = "",
        runs: Sequence[RunLog] = (),
    ) -> None:
        """Store the decision the pull just earned — said in ``detail``, with the test
        runs ``runs`` made before it — and remember it for the result."""
        catalog.record_decision(
            task_id,
            source_id=source.id,
            outcome=outcome,
            code=code,
            stage=stage,
            collector_version=stamp.collector_version,
            config_hash=stamp.config_hash,
            detail=detail,
            runs=keep(catalog, runs, secrets),
            log_budget=log_budget,
        )
        if journal is not None:
            journal.candidate_finished(source.id, task_id, outcome, code, stage)
        decisions.append((task_id, code))

    def gate_linker(gate_pull: PullRequest) -> Sequence[str]:
        """The tracker's keys for this pull; builds the candidate on the first ask."""
        nonlocal candidate
        if candidate is None:
            commits = provider.get_commits(gate_pull.number)
            candidate = Candidate(
                repo=source.repo,
                pull_number=gate_pull.number,
                title=gate_pull.title,
                body=gate_pull.body,
                commit_messages=tuple(commit.message for commit in commits),
                first_commit_at=min((commit.author_at for commit in commits), default=None),
            )
        return tracker.link_keys(candidate) if tracker is not None else ()

    gate_link = (
        linked_tickets
        if linked_tickets is not None
        else (gate_linker if tracker is not None else None)
    )
    try:
        code = metadata_code(pull, source, gate_link)
    except LinkAmbiguous:
        decide("skipped", "link_ambiguous", "gate")
        return None, decisions
    if code is not None:
        decide("skipped", code, "gate")
        return None, decisions
    # The gate found keys; the tracker now resolves the one key it serves: the ticket
    # and the comments that precede the pull's first commit. A key that resolves to a
    # pull request object — or, past the run's repo probe, to an issue that is gone
    # (404) — resolves to None: no statement can be built from it, so the pull skips
    # unless the config allows the pull's own text to stand in. A tracker read the
    # host refuses — 401, 403 — propagates: the source's error, not a decision,
    # retried next run.
    resolved: Resolved | None = None
    if tracker is not None and candidate is not None:
        resolved = tracker.resolve(candidate)
        if resolved is None and not source.issue_tracker.allow_pull_statement:
            decide("skipped", "no_linked_ticket", "gate")
            return None, decisions
    files = provider.get_diff(pull.number)
    code = diff_code(files, source)
    if code is not None:
        decide("skipped", code, "gate")
        return None, decisions
    merge_base = provider.resolve_merge_base(pull)
    base_commit = merge_base.base_commit
    if merge_base.kind == "unknown" or base_commit is None:
        decide("skipped", "merge_kind_unknown", "merge_base")
        return None, decisions
    split = split_diff(files, source.test_paths)
    if isinstance(split, Rejected):
        decide("rejected", split_rejection_code(files, split.code, source.test_paths), "split")
        return None, decisions

    # A statement the pull's own text stands for is rewritten when the source names a
    # rewriter: with the test patch in hand, and before any tree is built.
    pulled = resolved is None and source.issue_tracker.allow_pull_statement
    rewrite: tuple[str, StatementRewriter] | None = None
    if pulled and source.statement_rewriter:
        try:
            rewrite = rewrite_statement(
                source.statement_rewriter,
                title=pull.title,
                body=pull.body,
                test_patch=split.test_patch,
                language=source.language,
            )
        except RewriteFailed:
            decide("rejected", "statement_rewrite_failed", "statement")
            return None, decisions

    candidate_dir = workdir / str(pull.number)
    statement: PullStatement | None = None
    try:
        cache = make_cache()  # each comes through the one that brings the clone, and waits
        # The gold side's binaries (E5) are read from the cache clone at the pull's head
        # — the merge commit the change produced, never a second fetch over the network
        # — before any tree is built, so a refusal decides the pull before its
        # reproduction runs, and the entries can be written into the rebuilt with_fix
        # tree.
        fetched: tuple[Fetched, ...] = ()
        if split.gold_binaries:
            head_sha = pull.merge_commit_sha
            assert head_sha is not None  # a merged pull carries the commit its trees rebuild
            try:
                entries = fetch_gold_binaries(cache, head_sha, split.gold_binaries)
            except GitError as error:
                if _transient(error):  # the machine's failure: abort, retried next run
                    raise
                decide("rejected", "git_error", "split")
                return None, decisions
            if isinstance(entries, Refused):
                outcome = "skipped" if entries.code == "gold_too_large" else "rejected"
                decide(outcome, entries.code, "split")
                return None, decisions
            fetched = entries
        repo = candidate_dir / "repo"
        git.clone(str(cache), repo)
        try:
            git.checkout(repo, base_commit)
        except GitError as error:
            if _transient(error):  # the machine's failure: abort, retried next run
                raise
            decide("rejected", "git_error", "split")
            return None, decisions
        base = candidate_dir / "base"
        if effective.source.snapshot.history == "shallow":
            # A harness under test that needs git (E6): the snapshot is a repository
            # whose history stops at the base commit. A failure is decided like the
            # checkout's just above — the pull's git_error, unless it is transient,
            # the machine's, and the run's.
            try:
                git.export_history(repo, base, base_commit)
            except GitError as error:
                if _transient(error):
                    raise
                decide("rejected", "git_error", "split")
                return None, decisions
        else:
            git.export_tree(repo, base)
        trees = Trees(base, candidate_dir / "with_tests", candidate_dir / "with_fix")
        for patch, tree in (
            (split.test_patch, trees.with_tests),
            (split.gold_patch, trees.with_fix),
        ):
            if patch:  # a gold side of binaries only carries no text to apply
                applies, _ = git.apply_check(repo, patch)
                if not applies:
                    decide("rejected", "patch_does_not_apply", "split")
                    return None, decisions
                git.apply(repo, patch)
            shutil.copytree(repo, tree, ignore=shutil.ignore_patterns(".git"))
        if effective.source.snapshot.history == "shallow":
            # A harness under test that needs git needs it in every tree (E6): the
            # base's shallow repository is exported once into a scratch directory and
            # only its .git is copied into B and C — their working trees are the plain
            # repo export above, so a file the patch deletes is deleted there too, and
            # the patch lives on the working tree alone, in no history, no object. A
            # failure is decided like the base export's just above.
            with tempfile.TemporaryDirectory() as tmp:
                scratch = Path(tmp) / "base"
                try:
                    git.export_history(repo, scratch, base_commit)
                except GitError as error:
                    if _transient(error):
                        raise
                    decide("rejected", "git_error", "split")
                    return None, decisions
                for tree in (trees.with_tests, trees.with_fix):
                    shutil.copytree(scratch / ".git", tree / ".git")
        if fetched:  # text patch plus binary blobs rebuild the head tree (E5): in the
            # reproduction's work tree, whose match the check below compares, and in the
            # with_fix tree the post-fix runs grade
            materialize(repo, fetched)
            materialize(trees.with_fix, fetched)
        merge_commit = pull.merge_commit_sha
        assert merge_commit is not None  # a merged pull carries the commit its trees rebuild
        try:
            mismatch = git.tree_mismatch(repo, merge_commit)
        except GitError as error:
            if _transient(error):  # the machine's failure: abort, retried next run
                raise
            # A decision stores a code, not a detail, so this text reaches nothing —
            # it only has to be truthy: git's real failure text, same git_error as a
            # genuine mismatch.
            mismatch = str(error)
        if mismatch:
            decide("rejected", "git_error", "split")
            return None, decisions
        if pulled:
            statement = _pull_statement(
                catalog, pull, rewrite, split, files, source.test_paths, trees.base
            )
            threshold = source.leak_reject_threshold
            if threshold is not None and len(statement.leaks) > threshold:
                decide("rejected", "statement_leak", "statement")
                return None, decisions
        run_digest = image_digest
        lock = ""
        frozen = frozen_lock_ref
        if source.environment.setup and image_cache is not None:
            # The install reads the candidate's own commit — the dependency files its
            # entry is keyed by — and writes into the tree it reads: it runs over a copy
            # of tree C, thrown away once the overlay has run, so A, B and C stay as
            # the patches made them.
            install_tree = candidate_dir / "install"
            try:
                shutil.copytree(trees.with_fix, install_tree)
                run_digest, lock, frozen = install_overlay(
                    source,
                    image_digest=image_digest,
                    dockerfile_ref=(dockerfile_ref if dockerfile_ref is not None else image_digest),
                    tree=install_tree,
                    cache=image_cache,
                    process=docker_process,
                    secrets=secrets,
                    recipe=recipe,
                    journal=journal,
                    put_blob=catalog.put_blob,
                )
            except OverlayRejected as rejected:
                decide("rejected", "env_install", "validate", rejected.detail)
                return None, decisions
            finally:
                shutil.rmtree(install_tree, ignore_errors=True)
        validation = validate(
            runner,
            image_digest=run_digest,
            trees=trees,
            test_cmd=source.environment.test_cmd,
            timeout=source.environment.test_timeout,
            flake_runs=effective.flake_runs,
            flake_policy=effective.flake_policy,
            log_parser=source.environment.log_parser or "pytest_json",
            report_path=source.environment.report_path,
            build_failure_as_fail=source.build_failure_as_fail,
        )
    finally:
        shutil.rmtree(candidate_dir, ignore_errors=True)
    if isinstance(validation, ValidationRejected):
        decide("rejected", validation.code, "validate", describe(validation), validation.runs)
        return None, decisions
    if candidate is not None:  # a tracked pull fetched its commits for the gate already
        first_commit_at = candidate.first_commit_at
    else:
        commits = provider.get_commits(pull.number)
        first_commit_at = min((commit.author_at for commit in commits), default=None)
    assembled = assemble(
        catalog,
        inline_tests=split.ambiguous,
        effective=effective,
        pull=pull,
        base_commit=base_commit,
        first_commit_at=first_commit_at,
        split=split,
        validation=validation,
        image_digest=run_digest,
        resolved=resolved,
        dockerfile_ref=dockerfile_ref,
        gold_binaries=fetched,
        statement=statement,
        lock_digest=lock,
        frozen_lock_ref=frozen,
    )
    if isinstance(assembled, Decision):
        if journal is not None:
            journal.candidate_finished(
                source.id, task_id, assembled.outcome, assembled.code, assembled.stage
            )
        decisions.append((task_id, assembled.code))
        return None, decisions
    if journal is not None:
        # A flake-pruned record (E7), one with a test excused from B by a build failure,
        # one whose statement the pull's own text stood for, and one whose gold patch
        # holds a test (5.3) never auto-admit: each waits for review, and the funnel
        # counts it there rather than among the admitted.
        waits = (
            validation.flake_pruned
            or bool(validation.excused_tests)
            or statement is not None
            or bool(assembled.inline_tests)
        )
        outcome = "review" if waits else "admitted"
        journal.candidate_finished(source.id, assembled.task_id, outcome, None, None)
    return assembled.task_id, decisions


def collect_source(
    effective: EffectiveSourceConfig,
    provider: SourceProvider,
    catalog: FileCatalog,
    runner: TestRunner,
    *,
    image_digest: str,
    workdir: Path,
    holder: str,
    linked_tickets: TicketLinker | None = None,
    tracker: IssueTracker | None = None,
    clone_credential_env: str | None = None,
    dockerfile_ref: str | None = None,
    journal: RunJournal | None = None,
    since_override: datetime | None = None,
    secrets: Sequence[str] = (),
    log_budget: int | None = None,
    containers: int | None = None,
    candidates: int = 1,
    clone_cache: Path | None = None,
    image_cache: ImageCache | None = None,
    docker_process: ProcessRunner = subprocess_runner,
    recipe: Recipe | None = None,
    frozen_lock_ref: str | None = None,
) -> CollectResult:
    """Mine one source once; see the module docs for the order of the stages.

    ``clone_credential_env`` names the environment variable the source's cache clone
    answers its credential from (the name only; the value reaches git through the
    environment) — the host token's variable for a private source, ``None`` for a public
    one. ``tracker`` is the source's issue tracker; a source with a tracker but neither
    a tracker nor a ticket linker is a config error before the lease. ``dockerfile_ref``
    is the recipe content digest a record stores beside the image digest when the
    environment was built from a Dockerfile (None for a prebuilt image). ``journal``,
    when given, records the listing pages, the candidates and the source's end.
    ``since_override`` replaces the watermark's listing window — a resume lists from the
    journal's last finished page cursor instead (E4). ``secrets`` are the source's
    resolved credentials, scrubbed from the test logs a refusal keeps; ``log_budget``
    is the most the catalog keeps of such logs in all. ``containers`` is how many of the
    run's test containers may be going at once, in whatever asks for them: with a runner
    that can stop a run it set beside another, a candidate's runs of C then go beside its
    runs of B. ``None`` — a config that says nothing — is one container for every two of
    the machine's processors. ``candidates`` is how many of the source's candidates are
    taken at once, each on a thread of its own and never more than the run has containers;
    under a runner that cannot end a run going on another thread they are taken one after
    another, on this thread. ``clone_cache`` is where the source's clone is kept between
    runs: the first candidate that needs trees finds it there and brings it up to date,
    and it stays when the run ends, dated by every run that reaches the source, until no
    run has for ``retention.clone_cache``. A source reached by a path on this machine keeps
    nothing, nor does a run given ``None``: the clone is made in ``workdir`` and goes with
    it. ``image_cache`` and ``docker_process`` run the source's ``environment.setup``
    overlay per candidate (COLLECTOR 5.4); ``recipe`` is the source's recipe, for the
    rebuild a failed overlay triggers. A source that names no setup — or a caller that
    hands no cache — runs every candidate in the image the run handed in, as it always
    did.
    """
    import threading

    from assay.collect.beside import Beside, ends_of
    from assay.collect.containers import ContainerBudget
    from assay.collect.together import Together

    source = effective.source
    require_linker(source, linked_tickets, tracker)
    check_globs([*source.paths.include, *source.paths.exclude, *source.test_paths])
    given = with_limits(with_caches(runner, source), source)  # refused, before the lease
    ttl = LEASE_TTL + source.environment.test_timeout
    if catalog.acquire_lease(holder, ttl=ttl) is LeaseStatus.UNAVAILABLE:
        return CollectResult("lease_unavailable", (), (), (), None)
    if clone_cache is not None:  # this run reached the source: it dates the clone it keeps
        with contextlib.suppress(FileNotFoundError):
            os.utime(clone_cache)
    stamp = Stamp(collector_version=assay.__version__, config_hash=config_hash(effective))
    able = hasattr(given, "stop")  # a runner that can end a run going on another thread
    budget = ContainerBudget.for_the_run(containers) if able else None
    ends = ends_of(given) if able else None
    at_once = 1 if budget is None else min(candidates, budget.permits)
    of_thread = threading.local()
    besided: dict[int, Beside] = {}  # by a thread taking candidates: what ends its run beside

    def take(
        pull: PullRequest, handed: FileCatalog, handed_journal: RunJournal | None
    ) -> tuple[str | None, list[tuple[str, str]]]:
        """One candidate, on the thread that asks for it, through the catalog and the
        journal it was handed."""
        runner = getattr(of_thread, "runner", None)
        if runner is None:  # each thread's runner is made there, on its first candidate
            runner = _RenewingRunner(given, handed, holder, ttl)
            if budget is not None:
                beside = Beside.around(runner, budget, given)
                besided[threading.get_ident()] = beside
                runner = beside
            of_thread.runner = runner
        return _take_pull(
            pull,
            effective=effective,
            provider=provider,
            catalog=handed,
            runner=runner,
            stamp=stamp,
            image_digest=image_digest,
            workdir=workdir,
            linked_tickets=linked_tickets,
            tracker=tracker,
            dockerfile_ref=dockerfile_ref,
            journal=handed_journal,
            secrets=secrets,
            log_budget=log_budget,
            make_cache=make_the_cache,
            image_cache=image_cache,
            docker_process=docker_process,
            recipe=recipe,
            frozen_lock_ref=frozen_lock_ref,
        )

    cache_lock = threading.Lock()
    brought: Path | None = None  # the run's cache clone, once it has been brought

    def make_the_cache() -> Path:
        """The run's cache clone, brought once a run by the first candidate that comes to
        need trees, into a clone that holds everything the source has, and every later
        candidate's: whichever worker brings it, no two do, and none is handed the clone
        before it is brought (git puts the clone's directory there before its contents, so
        whether the directory is there says nothing of the clone). A clone kept between
        runs is fetched into where it is whole and the source's own, and made afresh where
        it is not; of a source reached by a path on this machine nothing is kept."""
        nonlocal brought
        with cache_lock:
            if brought is None:
                url = provider.clone_url()
                kept = clone_cache if clone_cache is not None and not is_a_path(url) else None
                where = kept if kept is not None else workdir / "cache"
                clone_up_to_date(url, where, credential_env=clone_credential_env)
                brought = where
            assert brought is not None
            return brought

    line = Together(
        at_once,
        catalog=catalog,
        journal=journal,
        take=take,
        ends=ends,
    )
    known_ids = set(catalog.known_task_ids(source.id))
    stored = catalog.get_watermark(source.id)
    since = since_override if since_override is not None else window_since(stored, source)
    records: list[str] = []
    decisions: list[tuple[str, str]] = []
    known: list[int] = []
    processed = 0
    stopped: Stopped = "done"
    page_number = 0
    page: list[PullRequest] = []  # the listing's pulls moved over since the last page line

    def finish_page() -> None:
        """Journal the listing's pulls moved over since the last page line, if any."""
        nonlocal page_number
        if journal is not None and page:
            last = page[-1]
            journal.page(source.id, page_number, len(page), (last.merged_at, last.number))
        page_number += 1
        page.clear()

    def settle() -> None:
        """Move over the candidates that have finished, in the listing's order and up to the
        first that has not: the result, the watermark and the journal's pages."""
        nonlocal stored
        for place in line.settled():
            pull = place.pull
            if place.known:
                known.append(pull.number)
            else:
                assert place.answer is not None  # a candidate the line moved over has answered
                taken, taken_decisions = place.answer
                if taken is not None:
                    records.append(taken)
                decisions.extend(taken_decisions)
            mark = Watermark(pull.merged_at, pull.number)
            if _newer(mark, stored):
                catalog.set_watermark(
                    source.id,
                    mark,
                    collector_version=stamp.collector_version,
                    config_hash=stamp.config_hash,
                )
                stored = mark
            page.append(pull)
            if len(page) == JOURNAL_PAGE_SIZE:
                finish_page()

    try:
        if tracker is not None:
            # One repo probe per run, before the first candidate links: a tracker repo
            # that is gone or unreadable is the source's error — nothing written,
            # retried next run — not a refusal to decide per candidate.
            tracker.probe()
        for pull in provider.list_merged_pulls(since):
            task_id = f"{source.provider}:{source.repo}:{pull.number}"
            if task_id in known_ids:
                line.known(pull)
            else:
                if processed >= effective.max_pulls_per_run:
                    stopped = "max_pulls"
                    break
                processed += 1
                if catalog.acquire_lease(holder, ttl=ttl) is LeaseStatus.UNAVAILABLE:
                    stopped = "lease_lost"
                    break
                if not line.take(pull):  # a candidate in flight has failed: none more is taken
                    break
            settle()
        line.wait()
        settle()
        finish_page()
    except _LeaseLost:
        stopped = "lease_lost"
    finally:
        line.close()  # the workers have ended
        for beside in besided.values():  # a run set beside may outlast the validation that asked
            beside.stop()  # for it: nothing goes on once the lease is let go
        finish_page()  # a crash mid-chunk still leaves the pulls it got through journaled
        catalog.release_lease(holder)
        if workdir.is_dir():  # a clone kept between runs is kept elsewhere: the source's
            for entry in workdir.iterdir():  # work directory is emptied of everything in it
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
    return CollectResult(
        stopped,
        tuple(records),
        tuple(decisions),
        tuple(known),
        catalog.get_watermark(source.id),
    )
