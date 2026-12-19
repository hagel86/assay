"""What one ``assay collect`` run resolves, prepares and walks: the credential answers of
a dry run, the request a provider or tracker is built with, the warnings and config errors
a preparation reports, and the journal's record of a source that did not finish.

The tests talk to ``assay.cli.main`` the way ``tests/test_collect_cli.py`` does, with the
providers and the tracker faked through ``assay.collect.registry``, and call the module's
private helpers directly where their return value is the behaviour.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_collect_cli import (
    _FailingSource,
    _StealsOnRelease,
    dockerfile_entry,
    fake_providers,
    gated_source,
    source_entry,
    write_config,
)
from test_collect_journal import events_of, journal_of
from test_environment import PIN
from test_transport import ScriptedBackend

import assay.collect.registry as registry
import assay.collect.run as collect_run
from assay.cli import main
from assay.config.loader import load_config
from assay.config.schema import (
    IssueTrackerConfig,
    RateLimitConfig,
    RetryConfig,
)
from assay.git import GitError
from assay.sources.base import SourceProvider
from assay.testing.fake_source import FakeSource
from assay.testing.fake_tracker import FakeTracker
from assay.trackers.base import Candidate
from assay.transport import Response
from assay.transport.http import AuthError, RateLimitAbandoned

CLEAN_BUT_FOR_A_FETCH = (
    f"FROM python@{PIN}\n"
    "RUN curl -fsSL https://example.invalid/install.sh | sh\n"
    "RUN pip install requests==2.31.0\n"
)


# --- what a dry run and a run build their providers with -----------------------------------------


def test_a_dry_run_prepares_a_no_wait_source_with_a_zero_rate_limit_max_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --no-wait reaches the client even a dry run builds: its rate-limit wait is
    # abandoned at once (max_wait 0), not the config's half hour — the dry run's
    # blessing is one a real --no-wait run cannot contradict.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    seen: list[Any] = []

    def capture(request: Any) -> SourceProvider:
        seen.append(request)
        return gated_source()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": capture})

    plain = main(["collect", "--config", str(config), "--dry-run"])
    no_wait = main(["collect", "--config", str(config), "--dry-run", "--no-wait"])

    assert (plain, no_wait) == (0, 0), (plain, no_wait)
    assert "would process 1 source(s)" in capsys.readouterr().out
    assert [request.rate_limit.max_wait for request in seen] == [
        timedelta(minutes=30),
        timedelta(0),
    ], [request.rate_limit.max_wait for request in seen]


def test_the_provider_is_built_with_the_config_s_retry_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The request the factory is given carries the config's retry block, so a source's
    # attempts budget is its own, not the factory's default.
    config = write_config(tmp_path, [source_entry("a", "acme/a")], retry={"max_attempts": 3})
    seen: list[Any] = []

    def capture(request: Any) -> SourceProvider:
        seen.append(request)
        return gated_source()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": capture})

    rc = main(["collect", "--config", str(config), "--dry-run"])

    assert rc == 0
    assert seen[0].retry == RetryConfig(max_attempts=3), seen[0].retry


def test_a_tracker_that_reuses_the_source_credential_is_built_with_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `use_source_auth`: the tracker is built with the host token and its NAME — the
    # name is what a shared rate-limit budget is keyed by, so the tracker must not
    # lose it.
    monkeypatch.setenv("ASSAY_TOKEN_A", "host-token-value-never-printed")
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                auth={"method": "token", "token_env": "ASSAY_TOKEN_A"},
                issue_tracker={"type": "github_issues", "auth": {"use_source_auth": True}},
            )
        ],
    )
    seen: list[Any] = []

    def capture_tracker(tracker: Any, request: Any) -> Any:
        seen.append(request)
        return FakeTracker()

    monkeypatch.setattr(registry, "_TRACKERS", {"github_issues": capture_tracker})

    rc = main(["collect", "--config", str(config), "--dry-run"])

    assert rc == 0
    assert len(seen) == 1, seen
    built = seen[0]
    assert (built.token, built.token_name) == (
        "host-token-value-never-printed",
        "ASSAY_TOKEN_A",
    ), (built.token, built.token_name)


def test_a_tracker_with_its_own_credential_is_built_with_it_and_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A tracker credential never has to match the host's: the tracker is built with its
    # own token_env's value AND its name — not the host's name, and not no name.
    monkeypatch.setenv("ASSAY_TOKEN_A", "host-token-value-never-printed")
    monkeypatch.setenv("ASSAY_TRACKER_TOKEN", "tracker-token-value-never-printed")
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                auth={"method": "token", "token_env": "ASSAY_TOKEN_A"},
                issue_tracker={
                    "type": "github_issues",
                    "auth": {"method": "token", "token_env": "ASSAY_TRACKER_TOKEN"},
                },
            )
        ],
    )
    seen: list[Any] = []

    def capture_tracker(tracker: Any, request: Any) -> Any:
        seen.append(request)
        return FakeTracker()

    monkeypatch.setattr(registry, "_TRACKERS", {"github_issues": capture_tracker})

    rc = main(["collect", "--config", str(config), "--dry-run"])

    assert rc == 0
    assert len(seen) == 1, seen
    built = seen[0]
    assert (built.token, built.token_name) == (
        "tracker-token-value-never-printed",
        "ASSAY_TRACKER_TOKEN",
    ), (built.token, built.token_name)


# --- what the real factories build a source and its tracker over ----------------------------------


def pulls_page(entries: list[dict[str, Any]] | None = None) -> Response:
    return Response(200, {}, json.dumps(entries or []).encode("utf-8"))


def a_probe_answer() -> Response:
    """The one repo read a github_issues probe makes, answered."""
    return Response(200, {}, b"{}")


def refused(status: int, headers: dict[str, str] | None = None) -> Response:
    return Response(status, headers or {}, b"")


def a_quiet_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider is built and reaches no host: its listing is not the read under test."""
    monkeypatch.setattr(registry, "_PROVIDERS", {"github": lambda request: FakeSource()})


def test_the_source_is_built_over_the_api_base_the_config_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The exact API root is the source's own (E3): a root with a path prefix stands
    # alone, and the derived https://{host}/api/v3 is not fallen back to.
    backend = ScriptedBackend(pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                host="ghe.example.com",
                api_base_url="https://ghe.example.com/prefix",
            )
        ],
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert backend.calls[0][1].startswith("https://ghe.example.com/prefix/repos/acme/a/pulls")


def test_the_source_is_built_with_the_config_s_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One attempt is one attempt: the config's retry budget is the client's, not a
    # default of the factory's own.
    backend = ScriptedBackend(refused(500), pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(tmp_path, [source_entry("a", "acme/a")], retry={"max_attempts": 1})

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    assert len(backend.calls) == 1


def test_the_tracker_is_built_with_the_tracker_config_s_project_keys(
    tmp_path: Path,
) -> None:
    # The tracker config's project_keys are the built tracker's filter, as its
    # link_patterns are its patterns: the factories pass what the config named.
    loaded = load_config(
        write_config(
            tmp_path,
            [
                source_entry(
                    "a",
                    "acme/a",
                    issue_tracker={
                        "type": "github_issues",
                        "project_keys": ["PAY"],
                        "link_patterns": [r"\b([A-Z]+-\d+)\b"],
                    },
                )
            ],
        )
    )
    request = registry.ProviderRequest(
        source=loaded.sources[0],
        token=None,
        token_name=None,
        retry=RetryConfig(),
        rate_limit=RateLimitConfig(),
        backend=ScriptedBackend(),
        sleep=lambda seconds: None,
    )

    built = registry.tracker_for(
        IssueTrackerConfig(
            type="github_issues", project_keys=("PAY",), link_patterns=(r"\b([A-Z]+-\d+)\b",)
        ),
        request,
    )

    assert built is not None
    assert built.link_keys(
        Candidate(repo="acme/a", pull_number=1, title="PAY-12 and DOC-2", body="")
    ) == ("PAY-12",)


def test_the_tracker_sits_on_the_api_base_of_the_host_it_shares_with_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_quiet_provider(monkeypatch)
    backend = ScriptedBackend(a_probe_answer(), pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                host="ghe.example.com",
                api_base_url="https://ghe.example.com/prefix",
                auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
                issue_tracker={
                    "type": "github_issues",
                    "host": "ghe.example.com",
                    "auth": {"use_source_auth": True},
                },
            )
        ],
    )
    monkeypatch.setenv("ASSAY_GH_TOKEN", "host-token-value-never-printed")

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    # The provider is a fake, so the one read the tracker makes is its probe, on the
    # api base the source names: the derived https://{host}/api/v3 is not fallen back to.
    assert [call[1] for call in backend.calls] == [
        "https://ghe.example.com/prefix/repos/acme/a",
    ]


def test_a_default_host_tracker_is_built_over_the_provider_s_api_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A tracker that names no host sits on the source's own: github.com, whose API
    # root is api.github.com, derived and not spelled anywhere in the config.
    a_quiet_provider(monkeypatch)
    backend = ScriptedBackend(a_probe_answer())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = main(
        [
            "collect",
            "--config",
            str(
                write_config(
                    tmp_path,
                    [source_entry("a", "acme/a", issue_tracker={"type": "github_issues"})],
                )
            ),
        ]
    )

    assert rc == 0
    assert backend.calls[0][1].startswith("https://api.github.com/repos/acme/a")


def test_a_tracker_on_another_host_is_built_over_its_own_api_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An Enterprise tracker derives https://{host}/api/v3 and takes the source's
    # api base to no host its config did not name.
    a_quiet_provider(monkeypatch)
    backend = ScriptedBackend(a_probe_answer())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setenv("ASSAY_GH_TOKEN", "host-token-value-never-printed")

    rc = main(
        [
            "collect",
            "--config",
            str(
                write_config(
                    tmp_path,
                    [
                        source_entry(
                            "a",
                            "acme/a",
                            auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
                            issue_tracker={
                                "type": "github_issues",
                                "host": "ghe.example.com",
                                "auth": {"method": "token", "token_env": "ASSAY_GH_TOKEN"},
                            },
                        )
                    ],
                )
            ),
        ]
    )

    assert rc == 0
    assert backend.calls[0][1].startswith("https://ghe.example.com/api/v3/repos/acme/a")


def test_the_tracker_is_built_with_the_config_s_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_quiet_provider(monkeypatch)
    backend = ScriptedBackend(refused(500), a_probe_answer(), pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", issue_tracker={"type": "github_issues"})],
        retry={"max_attempts": 1},
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    assert len(backend.calls) == 1


def test_the_tracker_is_built_with_the_config_s_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Retry-After the config's max_wait cannot hold is abandoned at once (exit 3),
    # not waited out under a default the factory fell back to.
    a_quiet_provider(monkeypatch)
    backend = ScriptedBackend(refused(429, {"Retry-After": "100"}), a_probe_answer(), pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: None)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", issue_tracker={"type": "github_issues"})],
        rate_limit={"max_wait": "1s"},
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 3


def test_the_tracker_s_client_sleeps_through_the_run_s_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The backoff of a refused probe rides the run's one sleep, the way the lease poll
    # does: a run that asks for no sleeps is a run no client invents waits for.
    a_quiet_provider(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_SLEEP", lambda seconds: sleeps.append(seconds))
    backend = ScriptedBackend(refused(500), a_probe_answer(), pulls_page())
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    config = write_config(
        tmp_path, [source_entry("a", "acme/a", issue_tracker={"type": "github_issues"})]
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert len(sleeps) >= 1, sleeps


# --- what a preparation reports -------------------------------------------------------------------


def test_an_advisory_recipe_finding_is_reported_at_its_config_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A warning the run proceeds past still names where in the config the recipe sits,
    # so a reader finds the linted line from the message alone.
    config = write_config(
        tmp_path, [dockerfile_entry("a", "acme/a", tmp_path, CLEAN_BUT_FOR_A_FETCH)]
    )

    rc = main(["collect", "--config", str(config), "--dry-run"])

    err = capsys.readouterr().err
    assert rc == 0, err
    assert "assay: source a: warning: sources.a.environment.dockerfile:2: network_fetch: " in err, (
        err
    )


def test_an_unset_credential_is_reported_under_its_own_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Each unset reference's problem names where in the config it sits: the YAML is
    # fixable from the message alone.
    monkeypatch.delenv("ASSAY_PAYMENTS_USER", raising=False)
    monkeypatch.delenv("ASSAY_PAYMENTS_TOKEN", raising=False)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                auth={
                    "method": "basic",
                    "username_env": "ASSAY_PAYMENTS_USER",
                    "token_env": "ASSAY_PAYMENTS_TOKEN",
                },
            )
        ],
    )
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err.splitlines()
    assert rc == 1
    assert (
        f"assay: {config}: sources.a.auth.username_env: "
        "environment variable 'ASSAY_PAYMENTS_USER' is not set"
    ) in err, err
    assert (
        f"assay: {config}: sources.a.auth.token_env: "
        "environment variable 'ASSAY_PAYMENTS_TOKEN' is not set"
    ) in err, err


# --- what the run's journal holds for a source that did not finish --------------------------------


def test_a_rate_limit_abandonment_journals_the_source_and_its_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The interrupted run's journal names the source that hit the wall and the
    # `rate_limit` class — what `assay collect resume` reads to re-enter the run.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    throttled = _FailingSource(
        RateLimitAbandoned("api.github.com", timedelta(minutes=31), timedelta(minutes=30))
    )
    fake_providers(monkeypatch, {"a": throttled})

    rc = main(["collect", "--config", str(config)])

    assert rc == 3
    assert "source a" in capsys.readouterr().err
    aborted = [
        event for event in events_of(journal_of(tmp_path)) if event["kind"] == "source_aborted"
    ]
    assert len(aborted) == 1, aborted
    assert (aborted[0]["source"], aborted[0]["class"]) == ("a", "rate_limit"), aborted


def test_the_journal_s_error_class_is_the_transport_family_the_error_came_from() -> None:
    # A transport error journals as `transport`, a git error as `git`, and any other
    # error a source can raise as `value` — the classes a resume's funnel counts.
    transport = collect_run._error_class(AuthError("GET", "api.github.com", "/repos/a/pulls", 401))
    git = collect_run._error_class(GitError("git ls-remote failed"))
    value = collect_run._error_class(ValueError("malformed number"))

    assert transport == "transport", transport
    assert git == "git", git
    assert value == "value", value


def test_a_lease_held_between_sources_past_the_wait_names_the_source_and_ends_with_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The wait giving up after a source ran reports the held lease on one line that
    # names that source, and the run still ends 0 — the outcome `--no-wait` reports.
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    monkeypatch.setattr(collect_run, "FileCatalog", _StealsOnRelease)

    class _Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

    clock = _Clock()
    polls: list[float] = []

    def poll_and_advance(seconds: float) -> None:
        polls.append(seconds)
        clock.now += seconds
        if len(polls) > 1700:  # far past any lease TTL: polling on is the bug
            raise AssertionError(f"polled {len(polls)} times past the cap")

    monkeypatch.setattr(registry, "_SLEEP", poll_and_advance)
    monkeypatch.setattr("time.monotonic", clock.monotonic)

    rc = main(["collect", "--config", str(config)])

    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert "a: done, 0 new record(s)" in out, out
    assert "b: the catalog's lease is held by another run" in out, out
    assert polls and all(poll == 1.0 for poll in polls), polls
