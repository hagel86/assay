"""One ``assay collect`` run: every selected source, one catalog, exit codes (COLLECTOR 10).

Exit codes: 0 the run completed, 1 usage or config error, 2 completed with per-source
errors, 3 interrupted (``RateLimitAbandoned`` included), 4 the catalog is unavailable or
unwritable. Usage errors exit 1, not argparse's 2. A config error is detected for every
selected source before the catalog is touched, so nothing is ever half-written.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from assay.catalog.store import FileCatalog, LeaseStatus
from assay.collect import registry
from assay.collect.clone_cache import clone_cache_dir, forget_stale_clone_caches
from assay.collect.environment import (
    DockerfileFinding,
    Recipe,
    _freeze_said,
    _with_mirror,
    linted_dockerfile,
    staged_recipe,
)
from assay.collect.gate import require_linker
from assay.collect.image_cache import ImageCache, ImageEntry, image_cache_dir, image_key
from assay.collect.journal import (
    JournalError,
    RunJournal,
    check_run_id,
    counts_line,
    find_journal,
    funnel,
    page_cursor,
    read_events,
)
from assay.collect.paths import check_globs, resolve_test_paths
from assay.collect.pipeline import LEASE_TTL, collect_source
from assay.collect.validation import RunnerInstallError
from assay.config.errors import ConfigError
from assay.config.loader import config_hash, effective_source_config
from assay.config.schema import CollectorConfig, SourceConfig
from assay.config.secrets import resolve_secret, source_references
from assay.docker import ProcessRunner, _pinned, build_image, image_present
from assay.git import GitError
from assay.sources.base import SourceProvider
from assay.trackers.base import IssueTracker
from assay.transport.http import RateLimitAbandoned, TransportError

LEASE_POLL_SECONDS = 1.0  # how often a waiting run asks the catalog for the lease
LEASE_WAIT_MARGIN = timedelta(minutes=1)  # how long past one lease TTL the wait gives up


@dataclass(frozen=True)
class _Prepared:
    """One selected source with everything its run needs, built before any write."""

    source: SourceConfig
    provider: SourceProvider
    tracker: IssueTracker | None
    image_digest: str | None  # a prebuilt image: the bare digest environment.image pins
    recipe: Recipe | None  # a Dockerfile: resolved and linted, built when the source runs
    clone_credential_env: str | None
    secret_values: tuple[str, ...]  # resolved credential values; only for scrubbing logs


def run_collect(
    config: CollectorConfig,
    *,
    source_ids: Sequence[str] = (),
    dry_run: bool = False,
    no_wait: bool = False,
    env: Mapping[str, str] | None = None,
    config_dir: Path | None = None,
    resume_run_id: str | None = None,
) -> int:
    """Run every selected source once and return the process exit code (COLLECTOR 10).

    ``config_dir`` is the directory of the config file, which a relative
    ``environment.dockerfile`` resolves against; without it, the working directory.
    ``resume_run_id`` re-enters an interrupted run from its journal (E4).
    """
    environment = os.environ if env is None else env
    root = _catalog_root(config)
    pages: dict[str, datetime | None] = {}
    selected_ids: Sequence[str] = source_ids
    if resume_run_id is not None:
        # A resume re-enters the interrupted run's own source set — the ids its start
        # line recorded — never every source the config now names.
        pages = _resume_plan(root, resume_run_id, config)
        selected_ids = list(pages)
    selected = _selected(config, selected_ids)
    if dry_run:
        _dry_run(selected, environment, config=config, no_wait=no_wait, config_dir=config_dir)
        return 0
    prepared = [
        _prepare(config, source, environment, no_wait=no_wait, config_dir=config_dir)
        for source in selected
    ]
    secrets = tuple(value for entry in prepared for value in entry.secret_values)
    with FileCatalog(root) as catalog:
        holder = resume_run_id if resume_run_id is not None else f"assay-{uuid.uuid4().hex}"
        journal = RunJournal(root, holder, secrets=secrets)
        if resume_run_id is None:
            journal.run_start(
                config_hash=config_hash(config),
                sources=[entry.source.id for entry in prepared],
                credentials=sorted(
                    {
                        ref.name
                        for entry in prepared
                        for ref in source_references(entry.source, f"sources.{entry.source.id}")
                    }
                ),
            )
        else:
            # A live lease means the interrupted run is not dead: another holder's, or
            # the run's own id, kept alive by the process that is still working it.
            # Both refuse — two writers must never share one run. A lease a killed run
            # left behind is dead once its TTL runs out; only then does resume proceed.
            live = catalog.lease_holder()
            if live is not None:
                held_by = (
                    "the run's own id (the run is still running)"
                    if live == holder
                    else f"another run ({live})"
                )
                raise JournalError(f"run {holder}'s lease is held by {held_by}; resume refuses it")
            journal.resumed(
                config_hash=config_hash(config), sources=[entry.source.id for entry in prepared]
            )
        _report_removals(catalog, journal, config)
        if (
            prepared
            and not no_wait
            and not _wait_for_the_lease(
                catalog,
                holder,
                max(entry.source.environment.test_timeout for entry in prepared),
            )
        ):
            print("the catalog's lease is held by another run")
            return 0
        try:
            # Within the reach of the release: the lease is taken by now, and whatever ends
            # the run from here lets it go.
            forget_stale_clone_caches(_catalog_root(config), config.retention.clone_cache)
            workdir = Path(tempfile.mkdtemp(prefix="assay-collect-"))
            try:
                code = _run_sources(
                    config,
                    catalog,
                    prepared,
                    workdir,
                    holder,
                    no_wait=no_wait,
                    journal=journal,
                    pages=pages,
                )
                journal.run_end(state="finished" if code in (0, 2) else "aborted")
                return code
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        finally:
            journal.close()
            # Anything raising between the wait and a source's own release — a failing
            # mkdtemp, a config error mid-loop — must not hold the lease until its TTL
            # runs out. Holder-matched and idempotent: a no-op when we hold nothing.
            catalog.release_lease(holder)


def _report_removals(catalog: FileCatalog, journal: RunJournal, config: CollectorConfig) -> None:
    """Report the removals the catalog records for sources this config no longer names.

    A removed source is not in the config, so the run never builds its provider and
    never contacts its host; the removal record alone is what the run reads to say
    so, once per recorded removal, and the journal keeps the report (COLLECTOR 11).
    """
    named = {source.id for source in config.sources}
    for removal in catalog.source_removals():
        if removal.source_id in named:
            continue
        print(f"source {removal.source_id}: removed (policy {removal.policy.value}), not contacted")
        journal.source_removed(removal.source_id, removal.policy.value)


def _resume_plan(root: Path, run_id: str, config: CollectorConfig) -> dict[str, datetime | None]:
    """Refuse a run that cannot be resumed and return its sources' listing cursors.

    The returned mapping is keyed by the source ids the run's start line recorded: its
    own selection, which is the set a resume runs. A run that already ended has nothing
    to resume; a config whose digest no longer matches the run's would decide
    differently; a journal with no run start is not a resume point. Everything is
    refused before the lease, before any credential is resolved, before anything is
    written.
    """
    events = read_events(find_journal(root, run_id))
    start = next((event for event in events if event.get("kind") == "run_start"), None)
    if start is None:
        raise JournalError(f"the journal of run {run_id} has no run start; it cannot be resumed")
    end = next((event for event in events if event.get("kind") == "run_end"), None)
    if end is not None:
        raise JournalError(
            f"run {run_id} already ended ({end.get('state')}); there is nothing to resume"
        )
    stored = start.get("config_hash")
    if stored != config_hash(config):
        raise JournalError(
            f"the config no longer matches run {run_id}'s digest ({stored}); resume refuses it"
        )
    names = start.get("sources")
    sources = [str(name) for name in names] if isinstance(names, list) else []
    return {name: page_cursor(events, name) for name in sources}


def run_resume(
    config: CollectorConfig,
    *,
    run_id: str | None = None,
    env: Mapping[str, str] | None = None,
    config_dir: Path | None = None,
) -> int:
    """Re-enter an interrupted run from its journal (COLLECTOR 10, E4).

    The named run, or the latest one. The resumed run keeps the interrupted run's id —
    the same journal is appended to, and the lease is taken under that id once it is
    free: a lease still live, under another holder or the run's own id, refuses the
    resume, since the interrupted run is not dead. Its sources list from the journal's
    last finished page cursor and leave the decided pulls to the catalog's skip set.
    """
    target = run_id if run_id is not None else find_journal(_catalog_root(config), None).stem
    return run_collect(
        config,
        env=env,
        config_dir=config_dir,
        resume_run_id=Path(check_run_id(target)).stem,
    )


def run_status(config: CollectorConfig, *, run_id: str | None = None, as_json: bool = False) -> int:
    """Report one run's journal: the run state and its funnel counts (COLLECTOR 10).

    The latest run by default. The catalog is opened only for a run without a run_end
    line — the lease is what tells a running run from an interrupted one.
    """
    root = _catalog_root(config)
    path = find_journal(root, run_id)
    events = read_events(path)
    live: str | None = None
    if all(event.get("kind") != "run_end" for event in events):
        with FileCatalog(root) as catalog:
            live = catalog.lease_holder()
    report = funnel(events, run_id=_journal_run_id(events, path.stem), live_holder=live)
    if as_json:
        print(json.dumps(report, sort_keys=True))
    else:
        _print_report(report)
    return 0


def _journal_run_id(events: Sequence[Mapping[str, object]], stem: str) -> str:
    """The run id the journal's own start line names, or the file's stem."""
    for event in events:
        if event.get("kind") in ("run_start", "resumed"):
            value = event.get("run_id")
            if isinstance(value, str):
                return value
    return stem


def _print_report(report: Mapping[str, object]) -> None:
    """The human form of a funnel report: the run, its times, one line per source."""
    print(f"run {report.get('run_id')}: {report.get('state')}")
    started = report.get("started_at")
    if isinstance(started, str):
        line = f"started {started}"
        ended = report.get("ended_at")
        if isinstance(ended, str):
            line += f", ended {ended}"
        print(line)
    digest = report.get("config_hash")
    if isinstance(digest, str):
        print(f"config {digest}")
    sources = report.get("sources")
    if isinstance(sources, dict):
        for name, counts in sorted(sources.items()):
            print(f"{name}: {counts_line(counts)}")
    total = report.get("total")
    if isinstance(total, dict):
        print(f"total: {counts_line(total)}")


def _selected(config: CollectorConfig, source_ids: Sequence[str]) -> tuple[SourceConfig, ...]:
    """The sources a run processes: every one, or the named ids in the order first
    given — an id named twice runs once, at its first position."""
    if not source_ids:
        return config.sources
    known = {source.id: source for source in config.sources}
    missing = [source_id for source_id in source_ids if source_id not in known]
    if missing:
        raise ConfigError([f"sources: no source with id {missing[0]!r}"])
    seen: set[str] = set()
    chosen: list[SourceConfig] = []
    for source_id in source_ids:
        if source_id not in seen:
            seen.add(source_id)
            chosen.append(known[source_id])
    return tuple(chosen)


def _dry_run(
    selected: Sequence[SourceConfig],
    env: Mapping[str, str],
    *,
    config: CollectorConfig,
    no_wait: bool,
    config_dir: Path | None,
) -> None:
    """Print what a run would process and whether each source's credentials resolve: yes
    for a reference that resolves, no for one that does not, none needed for a source
    that names no credential reference at all — an answer, not a verified credential —
    and the test paths each source is collected under.

    Every source whose credentials resolve is also prepared exactly as the real run
    prepares it, so a source the real run refuses — an unpinned image, an unknown
    provider, a recipe the linter refuses — fails the dry run the same way, with the
    same error and exit code: a dry run's blessing is one a real run cannot
    contradict. A source whose credentials do not resolve only gets its answer. No
    catalog, no journal, no network call, nothing is built or run."""
    print(f"would process {len(selected)} source(s)")
    for source in selected:
        refs = list(source_references(source, f"sources.{source.id}"))
        answer = "none needed"
        if refs:
            answer = "yes"
            try:
                for ref in refs:
                    resolve_secret(ref, env)
            except ConfigError:
                answer = "no"
        print(f"{source.id}: credentials: {answer}")
        print(f"{source.id}: test_paths: {', '.join(resolve_test_paths(source.test_paths))}")
        if answer != "no":
            _prepare(config, source, env, no_wait=no_wait, config_dir=config_dir)


def _prepare(
    config: CollectorConfig,
    source: SourceConfig,
    env: Mapping[str, str],
    *,
    no_wait: bool,
    config_dir: Path | None,
) -> _Prepared:
    """Build everything one source's run needs; every problem here is a config error.

    The unset credential references are resolved first and reported together, so a
    source with two unset variables is told about both in one run. A Dockerfile source
    has its recipe resolved, read and linted here — every finding is a config error,
    so the build never starts while one stands. Under ``--no-wait`` the provider's
    client is built with ``max_wait`` 0: a rate-limit wait longer than none is
    abandoned at once instead of sleeping (COLLECTOR 10).
    """
    secret_values = _resolve_credentials(source, env)
    token, token_name = _host_token(source, env)
    rate_limit = replace(config.rate_limit, max_wait=timedelta(0)) if no_wait else config.rate_limit
    request = registry.ProviderRequest(
        source=source,
        token=token,
        token_name=token_name,
        retry=config.retry,
        rate_limit=rate_limit,
        backend=registry.backend(),
        sleep=registry.sleep(),
    )
    provider = registry.provider_factory(source.provider)(request)
    tracker_token, tracker_token_name = _tracker_token(source, env, token, token_name)
    tracker_username = _tracker_username(source, env)
    tracker = registry.tracker_for(
        source.issue_tracker,
        replace(
            request,
            token=tracker_token,
            token_name=tracker_token_name,
            username=tracker_username,
        ),
    )
    require_linker(source, None, tracker)
    check_globs([*source.paths.include, *source.paths.exclude, *source.test_paths])
    check_globs(source.environment.lockfiles)
    image = source.environment.image
    digest: str | None = None
    recipe: Recipe | None = None
    if image is not None:
        digest = _pinned_digest(source)
    else:
        recipe = linted_dockerfile(source, config_dir=config_dir)
        _warn(source, recipe.warnings)
    return _Prepared(
        source=source,
        provider=provider,
        tracker=tracker,
        image_digest=digest,
        recipe=recipe,
        clone_credential_env=token_name,
        secret_values=secret_values,
    )


def _warn(source: SourceConfig, warnings: Sequence[DockerfileFinding]) -> None:
    """Print the recipe's advisory findings to stderr: a network fetch in the build is
    a warning the run proceeds past, never a refusal — and it is exactly when a build is
    about to happen that the warning says something."""
    where = f"sources.{source.id}.environment.dockerfile"
    for warning in warnings:
        print(
            f"assay: source {source.id}: warning: {where}:{warning.line}:"
            f" {warning.rule}: {warning.message}",
            file=sys.stderr,
        )


def _host_token(source: SourceConfig, env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """The host credential's value and reference name, or None when the source names none."""
    if source.auth is None or source.auth.token_env is None:
        return None, None
    ref = source.auth.token_env
    value = resolve_secret(replace(ref, path=f"sources.{source.id}.auth"), env)
    return value, ref.name


def _tracker_token(
    source: SourceConfig, env: Mapping[str, str], host_token: str | None, host_name: str | None
) -> tuple[str | None, str | None]:
    """The tracker credential's value and reference name (COLLECTOR 4): its own
    ``token_env`` when it names one, the host's only when it says ``use_source_auth``.
    Without any, the tracker talks anonymously — a public repository's issues need no
    credential. A tracker credential never has to match the host credential."""
    auth = source.issue_tracker.auth
    if auth is None:
        return None, None
    if auth.use_source_auth:
        return host_token, host_name
    if auth.token_env is None:
        return None, None
    ref = replace(auth.token_env, path=f"sources.{source.id}.issue_tracker.auth")
    return resolve_secret(ref, env), auth.token_env.name


def _tracker_username(source: SourceConfig, env: Mapping[str, str]) -> str | None:
    """The tracker credential's username (E11): the value of its ``username_env``, for
    the trackers that authenticate with a username beside the token (``method: basic``).
    Without one, the tracker talks anonymously or with its token alone — the client a
    jira tracker is built with adds no header of its own either way."""
    auth = source.issue_tracker.auth
    if auth is None or auth.username_env is None:
        return None
    ref = replace(auth.username_env, path=f"sources.{source.id}.issue_tracker.auth")
    return resolve_secret(ref, env)


def _resolve_credentials(source: SourceConfig, env: Mapping[str, str]) -> tuple[str, ...]:
    """Every reference the source names must resolve; the unset ones are reported
    together, and the resolved values come back for log scrubbing only."""
    values: list[str] = []
    problems: list[str] = []
    for ref in source_references(source, f"sources.{source.id}"):
        try:
            values.append(resolve_secret(ref, env))
        except ConfigError as error:
            problems.extend(error.problems)
    if problems:
        raise ConfigError(problems)
    return tuple(values)


def _pinned_digest(source: SourceConfig) -> str:
    """The bare digest of the source's prebuilt image; anything unpinned is a config error."""
    image = source.environment.image
    assert image is not None  # only called for a source that names one
    try:
        _, digest = _pinned(image)
    except ValueError as error:
        raise ConfigError([f"sources.{source.id}.environment.image: {error}"]) from None
    return digest


def _catalog_root(config: CollectorConfig) -> Path:
    """The local directory the config's ``file://`` catalog URI names."""
    return Path(urlsplit(config.catalog).path)


def _wait_for_the_lease(catalog: FileCatalog, holder: str, timeout: timedelta) -> bool:
    """Hold the lease before the run starts, polling while another run holds it.

    A lease this poll takes is kept: ``collect_source`` renews it as the same holder and
    releases it when its run ends. The wait is one poll a second, capped at about one
    lease TTL plus a margin: a lease held past that — a clock-skewed writer's far-future
    expiry — is reported rather than polled forever, and the next run retries. A source
    that lost the lease to another run while the run was busy waits again here, the same
    path. Returns whether the lease is ours.
    """
    give_up_at = time.monotonic() + (LEASE_TTL + timeout + LEASE_WAIT_MARGIN).total_seconds()
    poll = registry.sleep()
    while catalog.acquire_lease(holder, ttl=LEASE_TTL) is LeaseStatus.UNAVAILABLE:
        if time.monotonic() >= give_up_at:
            return False
        poll(LEASE_POLL_SECONDS)
    return True


def _run_sources(
    config: CollectorConfig,
    catalog: FileCatalog,
    prepared: Sequence[_Prepared],
    workdir: Path,
    holder: str,
    *,
    no_wait: bool,
    journal: RunJournal,
    pages: Mapping[str, datetime | None],
) -> int:
    """Collect each prepared source in turn.

    A provider or git failure is that source's error (exit 2) and the remaining sources
    still run; a rate-limit wait over the maximum interrupts the run at once (exit 3).
    Every source takes its lease through the same wait: ``collect_source`` releases the
    lease when a source ends, so a lease another run took meanwhile is polled out and the
    source then runs — a lease held past a whole TTL is reported the same way as
    ``--no-wait`` reports one: held, and the run ends with 0. The journal records each
    source's end, decided or aborted.
    """
    failed = False
    images = ImageCache(image_cache_dir(_catalog_root(config)))
    frozen_by_source: dict[str, str | None] = {}
    for entry in prepared:
        effective = effective_source_config(config, entry.source.id)
        digest = entry.image_digest
        frozen: str | None = None
        if digest is None:
            recipe = entry.recipe
            assert recipe is not None  # a source without an image carries its recipe
            try:  # a build failure is that source's error: the tail, and nothing secret
                digest, frozen = _recipe_image(entry, recipe, images, journal, catalog)
            except RunnerInstallError as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                journal.source_aborted(entry.source.id, "build")
                failed = True
                continue
        frozen_by_source[entry.source.id] = frozen
        while True:
            try:
                result = collect_source(
                    effective,
                    entry.provider,
                    catalog,
                    registry.runner(),
                    image_digest=digest,
                    workdir=workdir,
                    holder=holder,
                    tracker=entry.tracker,
                    clone_credential_env=entry.clone_credential_env,
                    dockerfile_ref=entry.recipe.content_ref if entry.recipe else None,
                    journal=journal,
                    since_override=pages.get(entry.source.id),
                    secrets=entry.secret_values,
                    log_budget=config.retention.rejection_log_bytes,
                    containers=config.concurrency.containers,
                    candidates=config.concurrency.candidates_per_source,
                    clone_cache=clone_cache_dir(_catalog_root(config), entry.source.id),
                    image_cache=images,
                    docker_process=registry.build_process(),
                    recipe=entry.recipe,
                    frozen_lock_ref=frozen_by_source.get(entry.source.id),
                )
            except RateLimitAbandoned as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                journal.source_aborted(entry.source.id, "rate_limit")
                return 3
            except (TransportError, GitError, ValueError) as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                journal.source_aborted(entry.source.id, _error_class(error))
                failed = True
                break
            journal.source_finished(entry.source.id, result.stopped)
            if result.stopped == "lease_unavailable":
                if no_wait:
                    print(f"{entry.source.id}: the catalog's lease is held by another run")
                    return 0
                if not _wait_for_the_lease(catalog, holder, entry.source.environment.test_timeout):
                    print(f"{entry.source.id}: the catalog's lease is held by another run")
                    return 0
                continue
            if result.stopped == "lease_lost":
                print(
                    f"assay: source {entry.source.id}: the lease was lost mid-run",
                    file=sys.stderr,
                )
                return 3
            print(f"{entry.source.id}: {result.stopped}, {len(result.records)} new record(s)")
            break
    return 2 if failed else 0


def _recipe_image(
    entry: _Prepared,
    recipe: Recipe,
    images: ImageCache,
    journal: RunJournal,
    catalog: FileCatalog,
) -> tuple[str, str | None]:
    """The digest of the source's recipe image, and the reference of the frozen lock a
    source with a freeze and no setup had read from that image.

    The cache's entry for this recipe, this staged context and this mirror is used when
    the daemon still holds the image it names (one ``docker image inspect`` of the
    digest — a pruned image is a miss); a build and a stored entry answer a miss. One
    line on stderr says which it was. A source that names ``environment.freeze`` and no
    ``environment.setup`` has the freeze run once per image — at the build or at a reuse
    whose entry holds no reference yet — in a container of that image, and what it
    prints, read as UTF-8, neither empty nor over the cap, is stored once as a catalog
    blob; the reference lands in the entry, so a reuse never freezes again. A freeze
    that fails is said on stderr and no reference is kept: the freeze is a record, not a
    gate."""
    mirror = entry.source.environment.mirror_prefix or ""
    with staged_recipe(recipe, test_paths=entry.source.test_paths) as (staged, context):
        key = image_key(entry.source.id, recipe.content_ref, context, mirror=mirror)
        cached = images.get(key)
        if cached is not None and image_present(cached.image, process=registry.build_process()):
            print(
                f"assay: source {entry.source.id}: image {cached.image} reused",
                file=sys.stderr,
            )
            journal.image_reused(entry.source.id, cached.image)
            frozen = _frozen_at_build(entry, catalog, images, key, cached, registry.build_process())
            return cached.image, frozen
        digest = build_image(
            staged / recipe.path.name,
            staged,
            f"assay-{entry.source.id}",
            mirror=mirror,
            process=registry.build_process(),
            secrets=entry.secret_values,
        )
        images.put(key, image=digest, how="built")
    print(f"assay: source {entry.source.id}: image {digest} built", file=sys.stderr)
    journal.image_built(entry.source.id, digest)
    stored = images.get(key)
    assert stored is not None  # the put above stored it
    frozen = _frozen_at_build(entry, catalog, images, key, stored, registry.build_process())
    return digest, frozen


def _frozen_at_build(
    entry: _Prepared,
    catalog: FileCatalog,
    images: ImageCache,
    key: str,
    cached: ImageEntry,
    process: ProcessRunner,
) -> str | None:
    """The frozen lock reference of a source that names ``environment.freeze`` and no
    ``environment.setup``: the freeze runs once per image, in a container of the recipe's
    image over an empty directory assay makes (there is no candidate tree at build
    time), and its output is stored once as a catalog blob. None
    where the entry holds a reference already (a reuse never freezes again) or where the
    source names no freeze, and None — said on stderr — where the freeze fails."""
    if not entry.source.environment.freeze or entry.source.environment.setup:
        return cached.frozen_lock_ref
    if cached.frozen_lock_ref is not None:
        return cached.frozen_lock_ref
    prefix = entry.source.environment.mirror_prefix or ""
    freeze = _with_mirror(entry.source.environment.freeze, prefix)
    with tempfile.TemporaryDirectory(prefix="assay-freeze-") as empty:
        frozen = _freeze_said(
            entry.source,
            cached.image,
            Path(empty),
            freeze,
            process,
            catalog.put_blob,
        )
    if frozen is not None:
        images.put(
            key,
            image=cached.image,
            how=cached.how,
            command=cached.command,
            lock_digest=cached.lock_digest,
            frozen_lock_ref=frozen,
        )
    return frozen


def _error_class(error: Exception) -> str:
    """The journal's class for a source error: the transport family it came from."""
    if isinstance(error, TransportError):
        return "transport"
    if isinstance(error, GitError):
        return "git"
    return "value"
