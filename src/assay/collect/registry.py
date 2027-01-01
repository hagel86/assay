"""Where a collect run finds its adapters (COLLECTOR 3, 4, 5.4): providers, trackers, the
test runner and the transport.

The registry is the seam between the names a config uses and the code that serves them.
``assay collect`` asks it for the provider a source names (``github``), for the tracker
its ``issue_tracker`` names (``none`` and ``github_issues``), for the test runner, and
for the transport a provider talks through. The call site never imports a concrete
adapter by name, so tests inject fakes by replacing these tables with
``monkeypatch.setattr`` — the module-level dicts and callables *are* the registry.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from assay.collect.validation import TestRunner
from assay.config.errors import ConfigError
from assay.config.schema import (
    IssueTrackerConfig,
    RateLimitConfig,
    RetryConfig,
    SourceConfig,
    default_host,
    host_identity,
)
from assay.docker import DockerTestRunner, ProcessRunner, subprocess_runner
from assay.sources.base import SourceProvider
from assay.sources.github import GitHubSource
from assay.trackers.base import IssueTracker
from assay.trackers.github_issues import GitHubIssues
from assay.trackers.jira import JiraCloud
from assay.transport.http import Backend, HttpClient, RateLimiters
from assay.transport.urllib_backend import UrllibBackend


@dataclass(frozen=True)
class ProviderRequest:
    """What a provider or tracker factory is given when the run builds one.

    ``token`` is the value the source's ``auth`` reference resolved to and ``token_name``
    its name: rate-limit budgets are shared per (host, token name). ``username`` is the
    value a tracker's ``username_env`` resolved to, for the trackers that authenticate
    with a username beside the token.
    """

    source: SourceConfig
    token: str | None
    token_name: str | None
    retry: RetryConfig
    rate_limit: RateLimitConfig
    backend: Backend
    sleep: Callable[[float], None]
    username: str | None = None


ProviderFactory = Callable[[ProviderRequest], SourceProvider]
TrackerFactory = Callable[[IssueTrackerConfig, ProviderRequest], IssueTracker | None]


def _github(request: ProviderRequest) -> SourceProvider:
    client = HttpClient(
        request.backend,
        limiters=RateLimiters(),
        token=request.token,
        token_name=request.token_name,
        retry=request.retry,
        rate_limit=request.rate_limit,
        sleep=request.sleep,
    )
    return GitHubSource(
        request.source.repo,
        client,
        host=request.source.host,
        api_base=request.source.api_base_url or "",
    )


def _none_tracker(tracker: IssueTrackerConfig, request: ProviderRequest) -> IssueTracker | None:
    """Tracker ``none`` needs no tracker: the pull text is the statement."""
    _ = tracker, request
    return None


def _github_issues(tracker: IssueTrackerConfig, request: ProviderRequest) -> IssueTracker | None:
    """GitHub issues with the tracker's credential — its own, or the host's when it says
    ``use_source_auth`` (the loader binds that reuse to the source's own host). The API
    root follows the tracker's own ``host``: an Enterprise tracker derives
    ``https://{host}/api/v3``, and the source's ``api_base_url`` stands in only when the
    tracker collects from the source's own host — it is never carried across."""
    source_host = request.source.host or default_host(request.source.provider)
    host = tracker.host or source_host
    client = HttpClient(
        request.backend,
        limiters=RateLimiters(),
        token=request.token,
        token_name=request.token_name,
        retry=request.retry,
        rate_limit=request.rate_limit,
        sleep=request.sleep,
    )
    return GitHubIssues(
        request.source.repo,
        client,
        host=host,
        api_base=(
            request.source.api_base_url or ""
            if host_identity(host) == host_identity(source_host)
            else ""
        ),
        project_keys=tracker.project_keys,
        link_patterns=tracker.link_patterns or request.source.pull_links,
    )


def _jira(tracker: IssueTrackerConfig, request: ProviderRequest) -> IssueTracker | None:
    """Jira Cloud: the site its ``host`` names, the Basic credential of its own
    ``username_env`` and ``token_env``, the client carrying no token of its own — the
    adapter builds the ``Authorization`` header itself, so no bearer value ever rides
    for the jira host, and the rate-limit budget stays keyed per (host, token name)."""
    source_host = request.source.host or default_host(request.source.provider)
    client = HttpClient(
        request.backend,
        limiters=RateLimiters(),
        token=None,
        token_name=request.token_name,
        retry=request.retry,
        rate_limit=request.rate_limit,
        sleep=request.sleep,
    )
    return JiraCloud(
        request.source.repo,
        client,
        host=tracker.host,
        username=request.username,
        token=request.token,
        project_keys=tracker.project_keys,
        link_patterns=tracker.link_patterns or request.source.pull_links,
        source_host=source_host,
    )


def _default_runner() -> TestRunner:
    return DockerTestRunner()


def _default_build_process() -> ProcessRunner:
    return subprocess_runner


def _default_backend() -> Backend:
    return UrllibBackend()


_PROVIDERS: dict[str, ProviderFactory] = {"github": _github}
_TRACKERS: dict[str, TrackerFactory] = {
    "none": _none_tracker,
    "github_issues": _github_issues,
    "jira": _jira,
}
_RUNNER: Callable[[], TestRunner] = _default_runner
_BUILD_PROCESS: Callable[[], ProcessRunner] = _default_build_process
_BACKEND: Callable[[], Backend] = _default_backend
_SLEEP: Callable[[float], None] = time.sleep


def provider_factory(name: str) -> ProviderFactory:
    """The factory for a provider name; a name no factory serves is a config error."""
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise ConfigError([f"provider: no provider is registered for {name!r}"])
    return factory


def tracker_for(tracker: IssueTrackerConfig, request: ProviderRequest) -> IssueTracker | None:
    """The tracker a source's ``issue_tracker`` names, or None when no factory serves it —
    ``none`` included, which needs no tracker at all."""
    factory = _TRACKERS.get(tracker.type)
    return None if factory is None else factory(tracker, request)


def runner() -> TestRunner:
    """The test runner a run validates candidates with."""
    return _RUNNER()


def build_process() -> ProcessRunner:
    """The process runner an environment build shells the docker CLI out through."""
    return _BUILD_PROCESS()


def backend() -> Backend:
    """The HTTP transport the providers talk through."""
    return _BACKEND()


def sleep() -> Callable[[float], None]:
    """The sleep a run waits with: the lease poll and every provider's rate-limit wait."""
    return _SLEEP
