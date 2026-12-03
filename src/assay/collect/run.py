"""One ``assay collect`` run: every selected source, one catalog, exit codes (COLLECTOR 10).

Exit codes: 0 the run completed, 1 usage or config error, 2 completed with per-source
errors, 3 interrupted (``RateLimitAbandoned`` included), 4 the catalog is unavailable or
unwritable. Usage errors exit 1, not argparse's 2. A config error is detected for every
selected source before the catalog is touched, so nothing is ever half-written.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from assay.catalog.store import FileCatalog, LeaseStatus
from assay.collect import registry
from assay.collect.environment import DockerfileFinding, Recipe, build_recipe, linted_dockerfile
from assay.collect.gate import require_linker
from assay.collect.paths import check_globs
from assay.collect.pipeline import LEASE_TTL, collect_source
from assay.collect.validation import RunnerInstallError
from assay.config.errors import ConfigError
from assay.config.loader import effective_source_config
from assay.config.schema import CollectorConfig, SourceConfig
from assay.config.secrets import resolve_secret, source_references
from assay.docker import _pinned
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
) -> int:
    """Run every selected source once and return the process exit code (COLLECTOR 10).

    ``config_dir`` is the directory of the config file, which a relative
    ``environment.dockerfile`` resolves against; without it, the working directory.
    """
    environment = os.environ if env is None else env
    selected = _selected(config, source_ids)
    if dry_run:
        _dry_run(selected, environment)
        return 0
    prepared = [
        _prepare(config, source, environment, no_wait=no_wait, config_dir=config_dir)
        for source in selected
    ]
    with FileCatalog(_catalog_root(config)) as catalog:
        holder = f"assay-{uuid.uuid4().hex}"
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
            workdir = Path(tempfile.mkdtemp(prefix="assay-collect-"))
            try:
                return _run_sources(config, catalog, prepared, workdir, holder, no_wait=no_wait)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        finally:
            # Anything raising between the wait and a source's own release — a failing
            # mkdtemp, a config error mid-loop — must not hold the lease until its TTL
            # runs out. Holder-matched and idempotent: a no-op when we hold nothing.
            catalog.release_lease(holder)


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


def _dry_run(selected: Sequence[SourceConfig], env: Mapping[str, str]) -> None:
    """Print what a run would process and whether each source's credentials resolve: yes
    for a reference that resolves, no for one that does not, none needed for a source
    that names no credential reference at all — an answer, not a verified credential."""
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
    tracker = registry.tracker_for(
        source.issue_tracker, replace(request, token=tracker_token, token_name=tracker_token_name)
    )
    require_linker(source, None, tracker)
    check_globs([*source.paths.include, *source.paths.exclude, *source.test_paths])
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
) -> int:
    """Collect each prepared source in turn.

    A provider or git failure is that source's error (exit 2) and the remaining sources
    still run; a rate-limit wait over the maximum interrupts the run at once (exit 3).
    Every source takes its lease through the same wait: ``collect_source`` releases the
    lease when a source ends, so a lease another run took meanwhile is polled out and the
    source then runs — a lease held past a whole TTL is reported the same way as
    ``--no-wait`` reports one: held, and the run ends with 0.
    """
    failed = False
    for entry in prepared:
        effective = effective_source_config(config, entry.source.id)
        digest = entry.image_digest
        if digest is None:
            recipe = entry.recipe
            assert recipe is not None  # a source without an image carries its recipe
            try:  # a build failure is that source's error: the tail, and nothing secret
                digest = build_recipe(
                    recipe,
                    f"assay-{entry.source.id}",
                    test_paths=entry.source.test_paths,
                    process=registry.build_process(),
                    secrets=entry.secret_values,
                )
            except RunnerInstallError as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                failed = True
                continue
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
                )
            except RateLimitAbandoned as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                return 3
            except (TransportError, GitError, ValueError) as error:
                print(f"assay: source {entry.source.id}: {error}", file=sys.stderr)
                failed = True
                break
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
