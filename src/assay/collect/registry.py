"""Where a collect run finds its adapters (COLLECTOR 3, 5.4): providers, trackers, the
test runner and the transport.

The registry is the seam between the names a config uses and the code that serves them.
``assay collect`` asks it for the provider a source names (``github`` in this batch), for
the ticket linker its tracker needs (``none`` in this batch), for the test runner, and
for the transport a provider talks through. The call site never imports a concrete
adapter by name, so tests inject fakes by replacing these tables with
``monkeypatch.setattr`` — the module-level dicts and callables *are* the registry.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from assay.collect.gate import TicketLinker
from assay.collect.validation import TestRunner
from assay.config.errors import ConfigError
from assay.config.schema import IssueTrackerConfig, RateLimitConfig, RetryConfig, SourceConfig
from assay.docker import DockerTestRunner
from assay.sources.base import SourceProvider
from assay.sources.github import GitHubSource
from assay.transport.http import Backend, HttpClient, RateLimiters
from assay.transport.urllib_backend import UrllibBackend


@dataclass(frozen=True)
class ProviderRequest:
    """What a provider or tracker factory is given when the run builds one.

    ``token`` is the value the source's ``auth`` reference resolved to and ``token_name``
    its name: rate-limit budgets are shared per (host, token name).
    """

    source: SourceConfig
    token: str | None
    token_name: str | None
    retry: RetryConfig
    rate_limit: RateLimitConfig
    backend: Backend
    sleep: Callable[[float], None]


ProviderFactory = Callable[[ProviderRequest], SourceProvider]
TrackerFactory = Callable[[IssueTrackerConfig, ProviderRequest], TicketLinker | None]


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


def _none_tracker(tracker: IssueTrackerConfig, request: ProviderRequest) -> TicketLinker | None:
    """Tracker ``none`` needs no linker: the pull text is the statement (E1 adds trackers)."""
    _ = tracker, request
    return None


def _default_runner() -> TestRunner:
    return DockerTestRunner()


def _default_backend() -> Backend:
    return UrllibBackend()


_PROVIDERS: dict[str, ProviderFactory] = {"github": _github}
_TRACKERS: dict[str, TrackerFactory] = {"none": _none_tracker}
_RUNNER: Callable[[], TestRunner] = _default_runner
_BACKEND: Callable[[], Backend] = _default_backend
_SLEEP: Callable[[float], None] = time.sleep


def provider_factory(name: str) -> ProviderFactory:
    """The factory for a provider name; a name no factory serves is a config error."""
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise ConfigError([f"provider: no provider is registered for {name!r}"])
    return factory


def linker_for(tracker: IssueTrackerConfig, request: ProviderRequest) -> TicketLinker | None:
    """The ticket linker for a tracker type, or None when no factory serves it."""
    factory = _TRACKERS.get(tracker.type)
    return None if factory is None else factory(tracker, request)


def runner() -> TestRunner:
    """The test runner a run validates candidates with."""
    return _RUNNER()


def backend() -> Backend:
    """The HTTP transport the providers talk through."""
    return _BACKEND()


def sleep() -> Callable[[float], None]:
    """The sleep a run waits with: the lease poll and every provider's rate-limit wait."""
    return _SLEEP
