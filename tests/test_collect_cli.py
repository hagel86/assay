"""`assay collect` through the console entry point: the run, its exit codes, the registry.

The CLI never imports a concrete adapter, so every test injects its fakes through
``assay.collect.registry`` (``monkeypatch.setattr`` on the module's tables) and talks to
``assay.cli.main`` the way a user does. No test reaches the network or a docker daemon.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import GitRepo
from test_collect_pipeline import History, good
from test_environment import PIN
from test_transport import ScriptedBackend

import assay.catalog.migrations as migrations
import assay.collect.registry as registry
import assay.collect.run as collect_run
from assay import git
from assay.catalog.errors import CatalogError, CatalogSchemaGap, CatalogSchemaTooNew
from assay.catalog.records import AdmissionStatus, Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.cli import main
from assay.collect.image_cache import ImageCache
from assay.collect.pipeline import CollectResult
from assay.config.schema import (
    EnvironmentConfig,
    IssueTrackerConfig,
    RateLimitConfig,
    RetryConfig,
    SourceConfig,
)
from assay.git import GitError
from assay.sources.base import Commit, PullRequest, SourceProvider
from assay.testing.fake_docker import FakeDocker, inspect_record
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner
from assay.trackers.base import Candidate
from assay.transport import Response
from assay.transport.http import AuthError, RateLimitAbandoned

IMAGE = "registry.example.net/assay/payments@sha256:" + "ab12" * 16
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def source_entry(source_id: str, repo: str, **overrides: Any) -> dict[str, Any]:
    """A public GitHub source with a prebuilt image: the first-slice combination."""
    entry: dict[str, Any] = {
        "id": source_id,
        "provider": "github",
        "repo": repo,
        "visibility": "public",
        "tenant": "platform",
        "default_branch": "main",
        "issue_tracker": {"type": "none"},
        "environment": {
            "image": IMAGE,
            "test_cmd": ["python", "-m", "pytest", "tests"],
            "log_parser": "pytest_json",
        },
    }
    for key, value in overrides.items():
        if value is None:
            entry.pop(key, None)
        elif isinstance(value, dict) and isinstance(entry.get(key), dict):
            entry[key] = {**entry[key], **value}
        else:
            entry[key] = value
    return entry


def write_config(tmp_path: Path, sources: list[dict[str, Any]], **extra: Any) -> Path:
    """The first-slice document: auto review (every source public), the catalog beside it."""
    document: dict[str, Any] = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "review": {"required": False, "mode": "auto"},
        "sources": sources,
    }
    document.update(extra)
    path = tmp_path / "collector.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def fake_providers(monkeypatch: pytest.MonkeyPatch, by_id: dict[str, SourceProvider]) -> None:
    """Serve the named fakes from the registry's provider table."""
    monkeypatch.setattr(
        registry, "_PROVIDERS", {"github": lambda request: by_id[request.source.id]}
    )


def skipped_pull(number: int) -> PullRequest:
    """A merged pull whose target is not the default branch: the metadata gate skips it."""
    return PullRequest(
        number=number,
        title=f"Pull {number}",
        body="",
        head_ref=f"fix/{number}",
        base_ref="develop",
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_commit_sha="c" * 40,
        created_at=T0,
        updated_at=T0,
        merged_at=T0,
        is_merged=True,
    )


def gated_source() -> FakeSource:
    """A fake provider with one pull the metadata gate skips: no diff is ever fetched."""
    return FakeSource().add_pull(skipped_pull(1))


class _FailingSource(SourceProvider):
    """A provider whose listing raises the seeded error as soon as it is advanced."""

    name = "github"

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.listings = 0

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        self.listings += 1
        raise self._error

    def get_pull(self, number: int) -> PullRequest:
        raise AssertionError("not reached")

    def get_diff(self, number: int) -> list[Any]:
        raise AssertionError("not reached")

    def get_commits(self, number: int) -> list[Any]:
        raise AssertionError("not reached")

    def get_file(self, path: str, ref: str) -> bytes:
        raise AssertionError("not reached")

    def clone_url(self) -> str:
        raise AssertionError("not reached")

    def resolve_merge_base(self, pull: PullRequest) -> Any:
        raise AssertionError("not reached")


# --- the run ------------------------------------------------------------------------------------


def test_two_sources_are_both_processed_and_exit_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One run processes every configured source and exits 0."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
        assert catalog.get_watermark("b") == Watermark(T0, 1)
    out = capsys.readouterr().out
    assert "a: done, " in out and "b: done, " in out


def test_source_filter_leaves_the_other_watermark_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--source a` processes a and does not touch b's watermark."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(config), "--source", "a"])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
        assert catalog.get_watermark("b") is None


def test_a_repeated_source_runs_once_in_the_order_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `--source a --source b --source a` names a twice: the selection is the named ids
    # in the order first given, not a sequence of runs — a runs once, before b.
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(
        ["collect", "--config", str(config), "--source", "a", "--source", "b", "--source", "a"]
    )

    assert rc == 0
    reported = [line for line in capsys.readouterr().out.splitlines() if ": done," in line]
    assert reported == ["a: done, 0 new record(s)", "b: done, 0 new record(s)"]


def test_dry_run_prints_each_credential_answer_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--dry-run` says yes or no per source and leaves the catalog unwritten."""
    monkeypatch.delenv("ASSAY_TOKEN_A", raising=False)
    config = write_config(
        tmp_path,
        [
            source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"}),
            source_entry("b", "acme/b"),
        ],
    )

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    # the whole printed line: a suffix tacked onto the answer must not read as the answer
    assert "a: credentials: no" in out.splitlines()
    assert "b: credentials: none needed" in out.splitlines()
    assert not (tmp_path / "catalog").exists()


def test_dry_run_says_none_needed_for_a_source_without_a_credential_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # "yes" for a source that names no credential at all would read as a verified
    # credential; the honest answer is that none is needed.
    config = write_config(tmp_path, [source_entry("b", "acme/b")])

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "b: credentials: none needed" in out


def test_dry_run_reports_resolved_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source whose environment variable is set reads yes, and the value stays hidden."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "value-not-shown-anywhere")
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"})],
    )

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "a: credentials: yes" in out
    assert "value-not-shown-anywhere" not in out


def test_dry_run_touches_no_git_and_no_catalog_or_work_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --dry-run is read-only past the config: it prints the plan and answers, and no
    # git command runs, no catalog.sqlite appears, no work directory is made.
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])

    def no_git(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"--dry-run ran git or made a work directory: {args} {kwargs}")

    monkeypatch.setattr("assay.git._run", no_git)
    monkeypatch.setattr("assay.git.clone", no_git)
    monkeypatch.setattr(tempfile, "mkdtemp", no_git)

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "would process 2 source(s)" in out
    assert "a: credentials: none needed" in out
    assert "b: credentials: none needed" in out
    assert sorted(path.name for path in tmp_path.iterdir()) == ["collector.yaml"]


def test_a_dry_run_refuses_an_unpinned_image_exactly_as_the_real_run_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The real run exits 1 on an unpinned image; a dry run that read "would process"
    # for it would bless what the real run refuses. --dry-run must refuse it too, with
    # the real run's own stderr — and still write nothing and run nothing.
    entry = source_entry(
        "a", "acme/a", environment={"image": "registry.example.net/assay/payments:latest"}
    )
    config = write_config(tmp_path, [entry])

    dry_rc = main(["collect", "--config", str(config), "--dry-run"])
    dry = capsys.readouterr()
    assert dry_rc == 1
    assert not (tmp_path / "catalog").exists()

    real_rc = main(["collect", "--config", str(config)])
    real = capsys.readouterr()
    assert real_rc == 1
    assert dry.err == real.err


def test_a_dry_run_refuses_a_lint_failing_dockerfile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A recipe the linter refuses fails the real run with exit 1 before the build; the
    # dry run must fail the same way and name the same findings, building nothing.
    config = write_config(
        tmp_path,
        [
            dockerfile_entry(
                "a",
                "acme/a",
                tmp_path,
                "FROM python:3.11-slim\nRUN pip install requests==2.31.0\n",
            )
        ],
    )

    rc = main(["collect", "--config", str(config), "--dry-run"])

    err = capsys.readouterr().err
    assert rc == 1
    assert "sources.a.environment.dockerfile:1: unpinned_base" in err
    assert not (tmp_path / "catalog").exists()


def test_a_dry_run_of_a_valid_source_still_prints_the_plan_and_exit_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The prepare a dry run now shares with the real run touches nothing: no git
    # command, no work directory, no catalog — a valid source still reads as a plan.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])

    def no_git(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"--dry-run ran git or made a work directory: {args} {kwargs}")

    monkeypatch.setattr("assay.git._run", no_git)
    monkeypatch.setattr("assay.git.clone", no_git)
    monkeypatch.setattr(tempfile, "mkdtemp", no_git)

    rc = main(["collect", "--config", str(config), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "would process 1 source(s)" in out
    assert "a: credentials: none needed" in out
    assert sorted(path.name for path in tmp_path.iterdir()) == ["collector.yaml"]


def test_a_good_pull_is_admitted_under_auto_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """required false + mode auto + all public: a pull that passes every gate is admitted."""
    history = History(git_repo)
    history.land(1)
    config = write_config(tmp_path, [source_entry("a", "acme/payments-core")])
    fake_providers(monkeypatch, {"a": history.source})
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert record.admission_status is AdmissionStatus.ADMITTED


# --- config errors: exit 1, nothing written ------------------------------------------------------


def test_an_unknown_provider_is_a_config_error_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider the loader knows but no factory serves exits 1 before anything is written."""
    config = write_config(tmp_path, [source_entry("a", "acme/a", provider="gitlab")])

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "gitlab" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


def test_an_inline_token_is_a_config_error_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pasted credential in the config exits 1 at load, before the catalog exists."""
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "sk-live-0123456789"})],
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "token_env" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


# --- interrupted: exit 3 -------------------------------------------------------------------------


def test_keyboard_interrupt_is_reported_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A signal under way ends the run with 3, named on stderr, not a traceback."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": _FailingSource(KeyboardInterrupt())})

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 3
    assert "assay: interrupted" in err
    assert "Traceback" not in err


# --- catalog: exit 4 -----------------------------------------------------------------------------


def test_an_unwritable_catalog_exits_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A catalog that cannot be created ends the run with 4 and names the path."""
    config = write_config(
        tmp_path, [source_entry("a", "acme/a")], catalog="file:///dev/null/assay/catalog"
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 4
    assert "/dev/null" in capsys.readouterr().err


def test_a_too_new_catalog_schema_exits_4(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A database at a schema this build does not know ends the run with 4 (F4)."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.close()
    conn = sqlite3.connect(tmp_path / "catalog" / "catalog.sqlite")
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(CatalogSchemaTooNew):
        FileCatalog(tmp_path / "catalog")

    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    rc = main(["collect", "--config", str(config)])

    assert rc == 4
    assert isinstance(CatalogSchemaTooNew(), CatalogError)
    assert CatalogSchemaTooNew.code == "catalog_schema_too_new"
    assert "catalog schema version 99" in capsys.readouterr().err


def test_a_gapped_catalog_schema_exits_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Migrations that cannot bridge the database's version end the run with 4 (F4)."""
    gap = CatalogSchemaGap("catalog schema version 3 has no migration to 5")
    assert isinstance(gap, CatalogError) and gap.code == "catalog_schema_gap"
    monkeypatch.setattr(migrations, "apply", lambda conn: (_ for _ in ()).throw(gap))

    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    rc = main(["collect", "--config", str(config)])

    assert rc == 4
    assert "catalog schema version 3 has no migration to 5" in capsys.readouterr().err


# --- per-source errors: exit 2, the other sources still run --------------------------------------


def test_an_auth_error_fails_one_source_and_the_other_is_processed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source that cannot authenticate is that source's error; the run still serves the rest."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    refused = _FailingSource(AuthError("GET", "api.github.com", "/repos/acme/a/pulls", 401))
    fake_providers(monkeypatch, {"a": refused, "b": gated_source()})

    rc = main(["collect", "--config", str(config)])

    assert rc == 2
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None
        assert catalog.get_watermark("b") == Watermark(T0, 1)


def test_a_git_error_fails_one_source_and_the_other_is_processed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source whose listing dies with a GitError is that source's error: exit 2, named."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(
        monkeypatch, {"a": _FailingSource(GitError("git ls-remote failed")), "b": gated_source()}
    )

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 2
    assert "source a" in err
    assert "git ls-remote failed" in err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None
        assert catalog.get_watermark("b") == Watermark(T0, 1)


def test_a_value_error_fails_one_source_and_the_other_is_processed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source whose listing dies with a ValueError is that source's error: exit 2, named."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(
        monkeypatch, {"a": _FailingSource(ValueError("malformed number")), "b": gated_source()}
    )

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 2
    assert "source a" in err
    assert "malformed number" in err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None
        assert catalog.get_watermark("b") == Watermark(T0, 1)


def test_rate_limit_abandoned_interrupts_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rate-limit wait over the maximum stops the whole run with 3, resumable."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    throttled = _FailingSource(
        RateLimitAbandoned("api.github.com", timedelta(minutes=31), timedelta(minutes=30))
    )
    fake_providers(monkeypatch, {"a": throttled, "b": gated_source()})

    rc = main(["collect", "--config", str(config)])

    assert rc == 3
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("b") is None


def test_no_secret_value_reaches_stdout_or_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run that fails around its credentials never prints the credential's value.

    Unlike the fakes above, this provider receives the run's request and reads the
    token off it — the way a real adapter would carry the credential — so the leak
    check guards a value that genuinely reached the provider, not one that never
    entered the run at all."""
    secret = "ASSAY-CANARY-7f3a9b2c1e-master-secret"
    monkeypatch.setenv("ASSAY_CANARY_TOKEN", secret)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a", "acme/a", auth={"method": "token", "token_env": "ASSAY_CANARY_TOKEN"}
            ),
            source_entry("b", "acme/b"),
        ],
    )
    seen: list[str | None] = []

    class _TokenCarryingSource(SourceProvider):
        """A provider that reads the token off its run's request, then fails at once."""

        name = "github"

        def __init__(self, request: Any) -> None:
            seen.append(request.token)

        def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
            raise AuthError("GET", "api.github.com", "/repos/acme/a/pulls", 401)

        def get_pull(self, number: int) -> PullRequest:
            raise AssertionError("not reached")

        def get_diff(self, number: int) -> list[Any]:
            raise AssertionError("not reached")

        def get_file(self, path: str, ref: str) -> bytes:
            raise AssertionError("not reached")

        def get_commits(self, number: int) -> list[Any]:
            raise AssertionError("not reached")

        def clone_url(self) -> str:
            raise AssertionError("not reached")

        def resolve_merge_base(self, pull: PullRequest) -> Any:
            raise AssertionError("not reached")

    def by_source(request: Any) -> SourceProvider:
        if request.source.id == "a":
            return _TokenCarryingSource(request)
        return gated_source()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": by_source})

    rc = main(["collect", "--config", str(config)])

    captured = capsys.readouterr()
    assert rc == 2
    assert seen == [secret]  # the token really reached the provider the leak check guards
    assert secret not in captured.out + captured.err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("b") == Watermark(T0, 1)


# --- the lease: wait, or --no-wait ---------------------------------------------------------------


def test_waiting_for_the_lease_proceeds_when_it_frees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --no-wait a run polls each second until the holder leaves, then processes."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    other = FileCatalog(tmp_path / "catalog")
    assert other.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
    sleeps: list[float] = []

    def free_the_lease(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            other.release_lease("another-run")

    monkeypatch.setattr(registry, "_SLEEP", free_the_lease)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert sleeps == [1.0, 1.0, 1.0]
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
    other.close()


def test_a_held_lease_exits_0_at_once_with_no_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--no-wait` leaves a held lease alone: exit 0, nothing processed, no waiting."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    other = FileCatalog(tmp_path / "catalog")
    assert other.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_SLEEP", sleeps.append)

    rc = main(["collect", "--config", str(config), "--no-wait"])

    assert rc == 0
    assert sleeps == []
    assert "held by another run" in capsys.readouterr().out
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None
    other.close()


def test_a_crash_after_the_lease_is_taken_releases_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run that dies between taking the lease and its first source — a failing
    # mkdtemp, a config error mid-loop — must not hold the lease until its TTL runs
    # out: the next run can take it at once.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})

    def explode(prefix: str) -> str:
        raise OSError("no space left on the temporary filesystem")

    monkeypatch.setattr("tempfile.mkdtemp", explode)

    with pytest.raises(OSError):
        main(["collect", "--config", str(config)])

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert (
            catalog.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
        )


def test_the_run_removes_its_scratch_workdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run's scratch workdir (the clone cache, the candidate trees) is removed when
    # the run ends — a `pass` there would litter one mkdtemp tree per run.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording(prefix: str) -> str:
        path = real_mkdtemp(prefix=prefix)
        made.append(path)
        return path

    monkeypatch.setattr("tempfile.mkdtemp", recording)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert len(made) == 1
    assert not Path(made[0]).exists()


def test_losing_the_lease_mid_run_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A renewal the run cannot take stops it with 3: interrupted, resumable, named."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    class LeaseDiesAtThirdTake(FileCatalog):
        """A catalog whose lease can be taken twice, then is gone for good."""

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.attempts = 0

        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            self.attempts += 1
            if self.attempts > 2:
                return LeaseStatus.UNAVAILABLE
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

    monkeypatch.setattr(collect_run, "FileCatalog", LeaseDiesAtThirdTake)

    rc = main(["collect", "--config", str(config)])

    assert rc == 3
    assert "the lease was lost mid-run" in capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None  # the pull never settled: a is redone
        assert catalog.get_watermark("b") is None  # the run stopped at a: b never ran


# --- --no-wait reaches the transport -------------------------------------------------------------


def _throttled_listing(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A scripted host that answers 429 with Retry-After: 7, then an empty page."""
    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_SLEEP", sleeps.append)
    backend = ScriptedBackend(
        Response(429, {"Retry-After": "7"}, b"{}"),
        Response(200, {}, b"[]"),
    )
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    return sleeps


def test_no_wait_builds_a_transport_that_abandons_instead_of_sleeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With --no-wait the client carries max_wait 0: a 7 s Retry-After is abandoned, unslept."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    sleeps = _throttled_listing(monkeypatch)

    rc = main(["collect", "--config", str(config), "--no-wait"])

    assert rc == 3
    assert sleeps == []
    assert "rate limit" in capsys.readouterr().err


def test_without_no_wait_the_transport_sleeps_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same script without --no-wait: the client sleeps out Retry-After and succeeds."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    sleeps = _throttled_listing(monkeypatch)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert sleeps == [7.0]


def test_an_unknown_source_id_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--source nope` names the id and exits 1 before the catalog exists."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])

    rc = main(["collect", "--config", str(config), "--source", "nope"])

    assert rc == 1
    assert "nope" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


# --- gap pins from the mutation round ------------------------------------------------------------

# --- gap pins from the mutation round ------------------------------------------------------------


def test_the_resolved_host_token_and_its_name_reach_the_provider_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry request carries the credential's value and the reference's name."""
    captured: list[Any] = []
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"})],
    )
    monkeypatch.setenv("ASSAY_TOKEN_A", "token-value-never-printed")

    def capture(request: Any) -> SourceProvider:
        captured.append(request)
        return gated_source()

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": capture})

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert captured[0].token == "token-value-never-printed"
    assert captured[0].token_name == "ASSAY_TOKEN_A"


def test_an_unresolved_credential_is_a_config_error_on_a_real_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reference no environment variable answers stops the run with 1, unwritten."""
    monkeypatch.delenv("ASSAY_TOKEN_A", raising=False)
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"})],
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "ASSAY_TOKEN_A" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


def test_an_unresolved_username_env_is_a_config_error_on_a_real_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every reference a source names must resolve: a basic auth's username_env too."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "token-value-never-printed")
    monkeypatch.delenv("ASSAY_PAYMENTS_USER", raising=False)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                auth={
                    "method": "basic",
                    "username_env": "ASSAY_PAYMENTS_USER",
                    "token_env": "ASSAY_TOKEN_A",
                },
            )
        ],
    )
    fake_providers(monkeypatch, {"a": gated_source()})

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "ASSAY_PAYMENTS_USER" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


def test_unset_references_are_reported_together_in_one_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The unset ones are reported together: a source with two references and neither
    # variable set names both in one run, not one at a time per run.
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

    err = capsys.readouterr().err
    assert rc == 1
    assert "ASSAY_PAYMENTS_USER" in err
    assert "ASSAY_PAYMENTS_TOKEN" in err
    assert not (tmp_path / "catalog").exists()


def test_a_source_without_a_prebuilt_image_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Dockerfile source whose recipe cannot be used is refused with 1."""
    entry = source_entry("a", "acme/a")
    entry["environment"] = {
        "dockerfile": "env/a.Dockerfile",
        "test_cmd": ["python", "-m", "pytest", "tests"],
        "log_parser": "pytest_json",
    }
    config = write_config(tmp_path, [entry])

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "environment" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


def test_a_tracker_without_a_linker_refuses_the_run_before_any_source_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tracker no factory serves is a config error for the whole run: a never starts."""
    config = write_config(
        tmp_path,
        [
            source_entry("a", "acme/a"),
            source_entry("b", "acme/b", issue_tracker={"type": "linear"}),
        ],
    )

    rc = main(["collect", "--config", str(config)])

    assert rc == 1
    assert "linear" in capsys.readouterr().err
    assert not (tmp_path / "catalog").exists()


@pytest.mark.parametrize(
    ("expires_at", "why"),
    [("not-a-timestamp", "unparseable"), ("2026-12-01T12:00:00", "offset-naive")],
)
def test_an_unreadable_lease_expiry_is_exit_4_not_a_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expires_at: str,
    why: str,
) -> None:
    # A lease row whose expiry the catalog cannot read — garbage, or a timestamp with
    # no offset — makes the catalog unusable: exit 4, a message, no traceback.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.acquire_lease("skewed-writer", ttl=timedelta(minutes=10))
        db = sqlite3.connect(tmp_path / "catalog" / "catalog.sqlite")
        try:
            db.execute("UPDATE lease SET expires_at = ?", (expires_at,))
            db.commit()
        finally:
            db.close()

    try:
        rc = main(["collect", "--config", str(config)])
    except (ValueError, TypeError):
        raise AssertionError(
            f"an {why} lease expiry crashed the run instead of exiting 4"
        ) from None

    assert rc == 4
    assert "lease" in capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None


def test_a_lease_held_past_a_lease_ttl_is_reported_not_polled_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A far-future expiry (a clock-skewed writer) must not be polled forever: the wait
    # gives up at about one lease TTL plus the source's test_timeout plus a margin and
    # reports the lease as held — the same outcome as --no-wait, and the next run retries.
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    other = FileCatalog(tmp_path / "catalog")
    other.acquire_lease("skewed-writer", ttl=timedelta(days=3650))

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

    assert rc == 0
    assert "held by another run" in capsys.readouterr().out
    assert len(polls) == 1560  # 1s polls: 10m lease + 15m test_timeout + 1m margin
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") is None
    other.close()


def test_a_waited_for_lease_is_kept_for_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease the wait takes is not released for the run to re-take under contention."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})

    class StealsReleasedLease(FileCatalog):
        """Whatever holder releases the lease, another run takes it at once."""

        def release_lease(self, holder: str) -> None:
            super().release_lease(holder)
            self.acquire_lease("another-run", ttl=timedelta(minutes=10))

    monkeypatch.setattr(collect_run, "FileCatalog", StealsReleasedLease)
    other = FileCatalog(tmp_path / "catalog")
    assert other.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED

    def free_the_lease(seconds: float) -> None:
        other.release_lease("another-run")

    monkeypatch.setattr(registry, "_SLEEP", free_the_lease)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
    other.close()


class _StealsOnRelease(FileCatalog):
    """Whatever holder releases the lease, another run takes it at once."""

    def release_lease(self, holder: str) -> None:
        super().release_lease(holder)
        self.acquire_lease("another-run", ttl=timedelta(minutes=10))


def test_a_lease_taken_between_two_sources_is_waited_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source whose lease another run took while the run was busy waits, then runs."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    monkeypatch.setattr(collect_run, "FileCatalog", _StealsOnRelease)
    other = FileCatalog(tmp_path / "catalog")
    sleeps: list[float] = []

    def free_the_lease(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            other.release_lease("another-run")

    monkeypatch.setattr(registry, "_SLEEP", free_the_lease)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
        assert catalog.get_watermark("b") == Watermark(T0, 1)
    assert sleeps == [1.0, 1.0, 1.0]
    assert "b: done" in capsys.readouterr().out
    other.close()


def test_no_wait_reports_a_later_source_held_after_an_earlier_one_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under `--no-wait` a source whose lease was taken is reported; earlier sources ran."""
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    monkeypatch.setattr(collect_run, "FileCatalog", _StealsOnRelease)
    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_SLEEP", sleeps.append)

    rc = main(["collect", "--config", str(config), "--no-wait"])

    assert rc == 0
    assert sleeps == []
    assert "b: the catalog's lease is held by another run" in capsys.readouterr().out
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("a") == Watermark(T0, 1)
        assert catalog.get_watermark("b") is None


def test_a_failing_source_is_named_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A per-source error names the source that failed, not just the HTTP problem."""
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    refused = _FailingSource(AuthError("GET", "api.github.com", "/repos/acme/a/pulls", 401))
    fake_providers(monkeypatch, {"a": refused})

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 2
    assert "source a" in err


def test_every_config_problem_reaches_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI reports every loader problem, not only the first."""
    first = source_entry("a", "acme/a", auth={"method": "token", "token_env": "sk-live-0123456789"})
    second = source_entry("b", "acme/b", pull_links=["(unclosed"])
    config = write_config(tmp_path, [first, second])

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "token_env" in err
    assert "pull_links" in err


def test_the_real_github_factory_sends_the_bearer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Through the registry's github factory, the resolved credential is the client's token."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "bearer-value-never-printed")
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": "ASSAY_TOKEN_A"})],
    )
    backend = ScriptedBackend(Response(200, {}, b"[]"))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    captured = capsys.readouterr()
    assert "bearer-value-never-printed" not in captured.out
    assert "bearer-value-never-printed" not in captured.err
    method, url, headers = backend.calls[0]
    assert method == "GET" and url.startswith("https://api.github.com/repos/acme/a/pulls")
    assert headers["Authorization"] == "Bearer bearer-value-never-printed"


def test_the_real_github_factory_uses_a_configured_api_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source with an api_base_url talks to that root, through the registry's factory."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "bearer-value-never-printed")
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                # the base names the source's own host: the loader binds them
                host="ghe.example",
                api_base_url="https://ghe.example/api/v3",
                auth={"method": "token", "token_env": "ASSAY_TOKEN_A"},
            )
        ],
    )
    backend = ScriptedBackend(Response(200, {}, b"[]"))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    method, url, headers = backend.calls[0]
    assert method == "GET"
    assert url.startswith("https://ghe.example/api/v3/repos/acme/a/pulls")
    assert headers["Authorization"] == "Bearer bearer-value-never-printed"
    assert "bearer-value-never-printed" not in url


def test_the_real_github_factory_keeps_a_ghe_host_s_own_api_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without api_base_url, an Enterprise host's root is https://{host}/api/v3 — never
    the github.com default the factory could fall back to."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "bearer-value-never-printed")
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/a",
                host="ghe.example.com",
                auth={"method": "token", "token_env": "ASSAY_TOKEN_A"},
            )
        ],
    )
    backend = ScriptedBackend(Response(200, {}, b"[]"))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    method, url, headers = backend.calls[0]
    assert method == "GET"
    assert url.startswith("https://ghe.example.com/api/v3/repos/acme/a/pulls")
    assert headers["Authorization"] == "Bearer bearer-value-never-printed"


# the clone credential of a private source


PIPE_TOKEN_VAR = "ASSAY_E3_RUN_TOKEN"
PIPE_TOKEN = "tok-E3run6Yw3nBv5"  # made up: no real credential has this shape


def record_collect_source(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every ``collect_source`` call of the run, with its keyword arguments; the run is
    short-circuited to ``done``."""
    calls: list[dict[str, Any]] = []

    def spy(
        effective: Any, provider: Any, catalog: Any, runner: Any, **kwargs: Any
    ) -> CollectResult:
        calls.append(dict(kwargs))
        return CollectResult("done", (), (), (), None)

    monkeypatch.setattr(collect_run, "collect_source", spy)
    return calls


def test_a_source_with_a_token_env_hands_its_name_to_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(
        tmp_path,
        [source_entry("a", "acme/a", auth={"method": "token", "token_env": PIPE_TOKEN_VAR})],
    )
    monkeypatch.setenv(PIPE_TOKEN_VAR, PIPE_TOKEN)
    fake_providers(monkeypatch, {"a": gated_source()})
    calls = record_collect_source(monkeypatch)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert calls
    assert calls[0].get("clone_credential_env") == PIPE_TOKEN_VAR


def test_a_source_without_auth_hands_no_token_name_to_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/a")])
    fake_providers(monkeypatch, {"a": gated_source()})
    calls = record_collect_source(monkeypatch)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert calls
    assert "clone_credential_env" in calls[0]
    assert calls[0]["clone_credential_env"] is None


def test_a_dockerfile_source_hands_the_build_seam_and_the_recipe_to_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's image cache, the docker seam the environment builds shell out
    through, and the source's own recipe ride the same ``collect_source`` call as the
    rest of the run's wiring. Kills ``assay.collect.run.x__run_sources__mutmut_57``,
    ``_58``, ``_59``, ``_77``, ``_78`` and ``_79``: an argument dropped from that call
    lands nowhere else — a pipeline left no image cache reuses nothing, a pipeline
    left with the default seam builds through a real subprocess, and a pipeline left
    with no recipe can neither rebuild nor freeze once per image."""
    text = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/a", tmp_path, text)])
    fake_providers(monkeypatch, {"a": gated_source()})
    calls = record_collect_source(monkeypatch)
    fake = FakeDocker(
        build_results=[(0, "", "")],
        inspect_results=[(0, inspect_record(IMAGE), "")],
    )
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    assert main(["collect", "--config", str(config)]) == 0

    assert calls
    # the recipe image was built before the candidate ran: _prepare left the source
    # with no digest, so the run built one
    assert "build" in [call.argv[1] for call in fake.calls], fake.calls
    assert isinstance(calls[0].get("image_cache"), ImageCache)
    assert calls[0].get("docker_process") is fake
    assert calls[0].get("recipe") is not None
    assert calls[0]["recipe"].content_ref.startswith("sha256:")


# --- a tracked source through the registry: the ticket the run records ------------

TRACKER_TOKEN = "tracker-token-value-never-printed"
HOST_TOKEN = "host-token-value-never-printed"
REPO_URL = "https://api.github.com/repos/acme/payments-core"
ISSUE_URL = f"{REPO_URL}/issues/12"


def tracked_source(**tracker: Any) -> dict[str, Any]:
    """A public source whose issues live on github.com, hosted by its own token."""
    return source_entry(
        "a",
        "acme/payments-core",
        auth={"method": "token", "token_env": "ASSAY_TOKEN_A"},
        issue_tracker={"type": "github_issues", **tracker},
    )


def a_linked_tracker(monkeypatch: pytest.MonkeyPatch) -> ScriptedBackend:
    """An issue 12 with one comment, served to the tracker the registry builds."""
    issue = {
        "number": 12,
        "title": "Ticket title",
        "body": "Ticket body",
        "state": "open",
        "created_at": "2026-11-01T10:00:00Z",
    }
    backend = ScriptedBackend(
        Response(200, {}, b'{"id": 1, "full_name": "acme/payments-core"}'),  # the probe
        Response(200, {}, json.dumps(issue).encode("utf-8")),
        Response(200, {}, json.dumps([]).encode("utf-8")),
    )
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    return backend


def run_a_tracked_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    entry: dict[str, Any],
    backend: ScriptedBackend,
    body: str = "closes #12",
    message: str = "pull 1",
    *,
    author_at: datetime | None = None,
    committer_at: datetime | None = None,
) -> int:
    """One good pull through a full run with its provider faked and its runner scripted."""
    history = History(git_repo)
    landed = history.land(1)
    # The tracker links from the pull's own text: the pull closes issue 12.
    history.source.add_pull(
        replace(landed.pull, body=body),
        files=landed.files,
        commits=[
            Commit(
                landed.pull.head_sha,
                (landed.pull.base_sha,),
                author_at or landed.pull.created_at,
                committer_at or landed.pull.created_at,
                message,
            )
        ],
        merge_base=landed.merge_base,
    )
    # The clone is local (the fake provider's URL is the seed repository); only the
    # credential-helper configuration is dropped — the tracker's credential is what is
    # under test here, and the helper itself is pinned by E3's own tests.
    plain_clone = git.clone
    monkeypatch.setattr("assay.git.clone", lambda url, dest, **_: plain_clone(url, dest))
    config = write_config(tmp_path, [entry])
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setenv("ASSAY_TOKEN_A", HOST_TOKEN)
    monkeypatch.setenv("ASSAY_TRACKER_TOKEN", TRACKER_TOKEN)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)
    return main(["collect", "--config", str(config)])


def test_a_github_issues_source_records_its_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """A source whose tracker is github_issues links, resolves and records the ticket."""
    backend = a_linked_tracker(monkeypatch)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert (record.tracker.kind, record.tracker.ticket_id) == ("github_issues", "12")
        assert record.tracker.statement_source == "ticket"
        assert record.tracker.link_sources == ("closing_reference",)
        statement = catalog.get_blob(record.problem_statement_ref)
        assert statement is not None and b"Ticket body" in statement
    assert backend.calls[0][1] == REPO_URL  # the probe, on the source's own api root
    issue_url, comments_url = backend.calls[1][1], backend.calls[2][1]
    assert issue_url == ISSUE_URL
    assert comments_url == ISSUE_URL + "/comments?per_page=100"


def test_the_tracker_rides_the_host_credential_when_it_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    backend = a_linked_tracker(monkeypatch)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 0
    assert [call[2].get("Authorization") for call in backend.calls][:1] == [f"Bearer {HOST_TOKEN}"]
    assert all(HOST_TOKEN not in call[1] for call in backend.calls)


def test_a_tracker_with_its_own_credential_does_not_use_the_host_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    backend = a_linked_tracker(monkeypatch)

    rc = run_a_tracked_pull(
        tmp_path,
        monkeypatch,
        git_repo,
        tracked_source(auth={"method": "token", "token_env": "ASSAY_TRACKER_TOKEN"}),
        backend,
    )

    assert rc == 0
    assert [call[2].get("Authorization") for call in backend.calls][:1] == [
        f"Bearer {TRACKER_TOKEN}"
    ]


def test_a_tracker_on_an_enterprise_host_talks_to_its_api_v3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    backend = a_linked_tracker(monkeypatch)
    entry = tracked_source(auth={"use_source_auth": True})
    entry["host"] = "ghe.example.com"

    rc = run_a_tracked_pull(tmp_path, monkeypatch, git_repo, entry, backend)

    assert rc == 0
    assert [call[1] for call in backend.calls] == [
        "https://ghe.example.com/api/v3/repos/acme/payments-core",  # the probe
        "https://ghe.example.com/api/v3/repos/acme/payments-core/issues/12",
        "https://ghe.example.com/api/v3/repos/acme/payments-core/issues/12/comments?per_page=100",
    ]


@pytest.mark.parametrize(
    ("tracker_host", "expected_root"),
    [
        ("ghe-b.example", "https://ghe-b.example/api/v3"),
        (None, "https://ghe-a.example/api/v3"),
    ],
    ids=["the tracker's own host", "the source's host"],
)
def test_a_tracker_calls_the_api_root_its_own_host_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    tracker_host: str | None,
    expected_root: str,
) -> None:
    """Gauntlet probe B: a source on ghe-a.example with an api base, a tracker whose
    host is ghe-b.example with its own token — the tracker's requests and its token
    stay on the host its config names, and the source's api base is never carried
    across. A tracker on the source's own host keeps the source's api base."""
    backend = a_linked_tracker(monkeypatch)
    tracker = {} if tracker_host is None else {"host": tracker_host}
    entry = tracked_source(auth={"method": "token", "token_env": "ASSAY_TRACKER_TOKEN"}, **tracker)
    entry["host"] = "ghe-a.example"
    entry["api_base_url"] = "https://ghe-a.example/api/v3"

    rc = run_a_tracked_pull(tmp_path, monkeypatch, git_repo, entry, backend)

    assert rc == 0
    assert [call[1] for call in backend.calls] == [
        f"{expected_root}/repos/acme/payments-core",  # the probe
        f"{expected_root}/repos/acme/payments-core/issues/12",
        f"{expected_root}/repos/acme/payments-core/issues/12/comments?per_page=100",
    ]
    if tracker_host is not None:  # the source's api base never crosses to the tracker's host
        assert all("ghe-a.example" not in call[1] for call in backend.calls)
    sent = [call[2].get("Authorization") for call in backend.calls]
    assert sent == [f"Bearer {TRACKER_TOKEN}"] * len(sent)
    assert all(HOST_TOKEN not in call[1] for call in backend.calls)


def test_a_tracker_that_cannot_authenticate_is_that_source_error_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    backend = ScriptedBackend(Response(401, {}, b'{"message": "Bad credentials"}'))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    err = capsys.readouterr().err
    assert rc == 2
    assert "source a" in err
    assert HOST_TOKEN not in err and TRACKER_TOKEN not in err


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_tracker_read_aborts_the_source_with_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any, status: int
) -> None:
    """A tracker read the host refuses — a bad credential, a forbidden read, on the
    probe or on the issue — is the source's error, the transient family: nothing at
    all is written for the pull (no `no_linked_ticket` decision among it), the
    watermark stays before it, and the run exits 2."""
    backend = ScriptedBackend(Response(status, {}, b'{"message": "refused"}'))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 2
    assert "source a" in capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_decision("github:acme/payments-core:1") is None
        assert catalog.get_record("github:acme/payments-core:1") is None
        assert catalog.get_watermark("a") is None  # retried next run


def test_an_issue_refusal_after_a_good_probe_aborts_the_source_with_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """The parametrized refusal above is consumed by the repo probe, so the issue-level
    refusal needs its own case: past a good probe, the issue read answering 401 is
    still the source's error — nothing at all is written for the pull, and the run
    exits 2 like any refused tracker read."""
    backend = ScriptedBackend(
        Response(200, {}, b'{"id": 1, "full_name": "acme/payments-core"}'),  # the probe
        Response(401, {}, b'{"message": "refused"}'),  # the issue read
    )
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 2
    assert backend.calls[0][1] == REPO_URL  # the probe was good; the refusal hit the issue
    assert backend.calls[1][1] == ISSUE_URL
    assert "source a" in capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_decision("github:acme/payments-core:1") is None
        assert catalog.get_record("github:acme/payments-core:1") is None
        assert catalog.get_watermark("a") is None  # retried next run


def test_a_refused_tracker_probe_aborts_the_source_with_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    """The run's one probe — a GET on the tracker's repo endpoint, before the first
    candidate links — is the tracker read whose 404 aborts the source: the refused URL
    is the repo endpoint, nothing is written, and the run exits 2 like any refused
    tracker read."""
    backend = ScriptedBackend(Response(404, {}, b'{"message": "Not Found"}'))
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 2
    assert backend.calls[0][1] == REPO_URL  # the probe, not an issue read
    assert "source a" in capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_decision("github:acme/payments-core:1") is None
        assert catalog.get_record("github:acme/payments-core:1") is None
        assert catalog.get_watermark("a") is None  # retried next run


def test_an_issue_404_after_a_good_probe_skips_as_no_linked_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """Past a good repo probe, a 404 on the pull's own issue is a ticket that is gone,
    not the source's error: the pull skips as `no_linked_ticket`, the run continues,
    and the watermark moves past it — no more stall on a deleted issue."""
    backend = ScriptedBackend(
        Response(200, {}, b'{"id": 1, "full_name": "acme/payments-core"}'),  # the probe
        Response(404, {}, b'{"message": "Not Found"}'),  # the issue read
    )
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, tracked_source(auth={"use_source_auth": True}), backend
    )

    assert rc == 0
    assert [call[1] for call in backend.calls][:2] == [REPO_URL, ISSUE_URL]
    with FileCatalog(tmp_path / "catalog") as catalog:
        decision = catalog.get_decision("github:acme/payments-core:1")
        assert decision is not None
        assert (decision.outcome, decision.code, decision.stage) == (
            "skipped",
            "no_linked_ticket",
            "gate",
        )
        assert catalog.get_record("github:acme/payments-core:1") is None
        assert catalog.get_watermark("a") is not None  # the run continued past the pull


def test_a_closing_reference_in_a_commit_message_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """The candidate the tracker sees carries the commit messages: the reference may
    live in one of them rather than in the pull's body."""
    backend = a_linked_tracker(monkeypatch)

    rc = run_a_tracked_pull(
        tmp_path,
        monkeypatch,
        git_repo,
        tracked_source(auth={"use_source_auth": True}),
        backend,
        body="",
        message="fixes #12",
    )

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert (record.tracker.ticket_id, record.tracker.statement_source) == ("12", "ticket")


def test_the_sources_pull_links_link_when_the_tracker_names_no_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """`link_patterns` falls back to the source's own `pull_links`: a bare `#12` is a
    ticket when the source says what a ticket reference looks like."""
    backend = a_linked_tracker(monkeypatch)
    entry = tracked_source()
    entry["pull_links"] = [r"#(\d+)"]

    rc = run_a_tracked_pull(
        tmp_path, monkeypatch, git_repo, entry, backend, body="see #12, no keyword there"
    )

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert record.tracker.statement_source == "ticket"


# --- a Dockerfile environment (E2): linted before anything is built ----------------


CLEAN_RECIPE = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"


def dockerfile_entry(source_id: str, repo: str, tmp_path: Path, text: str) -> dict[str, Any]:
    """A source whose environment is a recipe written beside the config, named relatively."""
    path = tmp_path / "env" / f"{source_id}.Dockerfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    entry = source_entry(source_id, repo, environment=None)
    entry["environment"] = {
        "dockerfile": f"env/{source_id}.Dockerfile",
        "test_cmd": ["python", "-m", "pytest", "tests"],
        "log_parser": "pytest_json",
    }
    return entry


def test_every_lint_finding_is_named_in_one_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recipe = (
        "FROM python:3.11-slim\n"
        "COPY pkg /app\n"
        "RUN pip install requests==2.31.0\n"
        "RUN pip install httptools\n"
    )
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/a", tmp_path, recipe)])

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "sources.a.environment.dockerfile:1: unpinned_base" in err
    assert "sources.a.environment.dockerfile:4: unpinned_pip" in err
    assert not (tmp_path / "catalog").exists()


def test_a_missing_recipe_file_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = source_entry("a", "acme/a", environment=None)
    entry["environment"] = {
        "dockerfile": "env/gone.Dockerfile",
        "test_cmd": ["python", "-m", "pytest", "tests"],
        "log_parser": "pytest_json",
    }
    config = write_config(tmp_path, [entry])

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "sources.a.environment.dockerfile" in err and "file not found" in err
    assert not (tmp_path / "catalog").exists()


def test_a_failed_build_is_that_source_s_error_and_the_other_source_still_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A build that fails rejects its source with the redacted log tail and exits 2;
    the secret the build echoes never reaches the error, and source b still runs."""
    monkeypatch.setenv("ASSAY_TOKEN_A", "ghp_build-secret-value")
    entry = dockerfile_entry("a", "acme/a", tmp_path, CLEAN_RECIPE)
    entry["auth"] = {"method": "token", "token_env": "ASSAY_TOKEN_A"}
    config = write_config(tmp_path, [entry, source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    fake = FakeDocker(
        build_results=[(1, "sending ghp_build-secret-value to the registry", "the build died")]
    )
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    rc = main(["collect", "--config", str(config)])

    captured = capsys.readouterr()
    assert rc == 2
    assert "assay: source a: docker build assay-a failed (exit 1)" in captured.err
    assert "the build died" in captured.err
    assert "ghp_build-secret-value" not in captured.err
    assert "***" in captured.err
    assert len(fake.calls) == 1, f"expected only the failed build, got {fake.calls}"
    assert "ghp_build-secret-value" not in json.dumps(fake.calls[0].env)
    assert "b: done, 0 new record(s)" in captured.out


def test_a_dockerfile_source_builds_pins_and_proceeds_like_a_prebuilt_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
) -> None:
    """Lint-clean recipe: one build, the built digest everywhere, and a record that
    carries both the image digest and the recipe's content digest."""
    history = History(git_repo)
    history.land(1)
    config = write_config(
        tmp_path, [dockerfile_entry("a", "acme/payments-core", tmp_path, CLEAN_RECIPE)]
    )
    fake_providers(monkeypatch, {"a": history.source})
    built = "sha256:" + "b31d" * 16
    fake = FakeDocker(inspect_id=built)
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert [call.argv[1] for call in fake.calls] == ["build", "image"]
    assert all(call.image_digest == built for call in runner.calls)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert record.admission_status is AdmissionStatus.ADMITTED
        assert record.environment.image_digest == built
        assert record.environment.dockerfile_ref == (
            "sha256:" + hashlib.sha256(CLEAN_RECIPE.encode("utf-8")).hexdigest()
        )


def test_a_network_fetch_recipe_warns_and_still_builds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: GitRepo,
) -> None:
    """A recipe that fetches from the network is a warning on stderr, never a refusal:
    the source builds and runs, with the rule and the line named in the warning."""
    history = History(git_repo)
    history.land(1)
    recipe = (
        f"FROM python@{PIN}\n"
        "RUN curl -fsSL https://example.invalid/install.sh | sh\n"
        "RUN pip install requests==2.31.0\n"
    )
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/payments-core", tmp_path, recipe)])
    fake_providers(monkeypatch, {"a": history.source})
    fake = FakeDocker()
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "warning" in captured.err and "network_fetch" in captured.err, captured.err
    assert "curl" in captured.err and "2" in captured.err
    assert [call.argv[1] for call in fake.calls] == ["build", "image"]


def test_the_collect_run_builds_from_a_staged_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
) -> None:
    """A whole-context copy over a context holding tests is no refusal: docker is handed
    a staged copy of the context — never the recipe's own directory, never the working
    directory — with the tests gone and the staging deleted when the run ends."""
    history = History(git_repo)
    history.land(1)
    (tmp_path / "env" / "tests").mkdir(parents=True)
    (tmp_path / "env" / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")
    recipe = f"FROM python@{PIN}\nCOPY . /app\n"
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/payments-core", tmp_path, recipe)])
    fake_providers(monkeypatch, {"a": history.source})
    fake = FakeDocker(inspect_id="sha256:" + "b31d" * 16)
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    argv = fake.calls[0].argv
    context = Path(argv[-1])
    assert argv[argv.index("--file") + 1] == str(context / "a.Dockerfile"), argv
    assert context != tmp_path / "env" and str(context) != str(Path.cwd())
    assert not context.exists()


def test_the_staged_context_leaves_out_the_source_test_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
) -> None:
    """A source's ``test_paths`` are its own definition of its tests — the same globs
    that split the diff — so whatever they match is not staged either, and the default
    test paths are still removed: a configured list adds, never replaces."""
    history = History(git_repo)
    history.land(1)
    (tmp_path / "env" / "tests").mkdir(parents=True)
    (tmp_path / "env" / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")
    (tmp_path / "env" / "spec").mkdir()
    (tmp_path / "env" / "spec" / "login_spec.rb").write_text("login\n", encoding="utf-8")
    (tmp_path / "env" / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    recipe = f"FROM python@{PIN}\nCOPY . /app\n"
    entry = dockerfile_entry("a", "acme/payments-core", tmp_path, recipe)
    entry["test_paths"] = ["spec/**"]
    config = write_config(tmp_path, [entry])
    fake_providers(monkeypatch, {"a": history.source})
    fake = FakeDocker(inspect_id="sha256:" + "b31d" * 16)
    seen: list[list[str]] = []

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        if argv[1:2] == ["build"]:
            staged = Path(argv[-1])
            seen.append(sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*")))
        return fake(argv, env, timeout)

    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: spy)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    assert seen == [["a.Dockerfile", "requirements.txt", "spec"]], seen
    assert not Path(fake.calls[0].argv[-1]).exists()


# --- pins: the mutants the gauntlet's first pass let through ----------------------


def test_the_trackers_own_link_patterns_win_over_the_sources_pull_links() -> None:
    """Pin (registry `_github_issues`): both configured, the tracker's own patterns
    decide and the source's `pull_links` are not consulted — precedence swapped, the
    source's would win; concatenated, the two would disagree and make the pull
    ambiguous."""
    source = SourceConfig(
        id="a",
        provider="github",
        repo="acme/payments-core",
        visibility="public",
        tenant="platform",
        default_branch="main",
        issue_tracker=IssueTrackerConfig(
            type="github_issues",
            link_patterns=(r"\b(PAY-\d+)\b",),
        ),
        environment=EnvironmentConfig(test_cmd=("pytest",)),
        pull_links=(r"#(\d+)",),
    )
    request = registry.ProviderRequest(
        source=source,
        token=None,
        token_name=None,
        retry=RetryConfig(),
        rate_limit=RateLimitConfig(),
        backend=ScriptedBackend(),
        sleep=lambda seconds: None,
    )

    built = registry.tracker_for(source.issue_tracker, request)

    assert built is not None
    assert built.link_keys(
        Candidate(repo="acme/payments-core", pull_number=1, title="", body="PAY-7 and #12")
    ) == ("PAY-7",)


def test_the_hint_cutoff_is_the_first_commit_s_author_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    """Pin (pipeline `gate_linker`): the hints cut at the earliest *author* time. A
    rebased pull's committer time is later; a comment written between the two is
    post-commit text and must stay out of the hints."""
    comment_at = T0 + timedelta(minutes=15)
    comment = {
        "id": 7,
        "user": {"login": "worker"},
        "created_at": comment_at.isoformat(),
        "updated_at": comment_at.isoformat(),
        "body": "the hint text",
    }
    issue = {
        "number": 12,
        "title": "Ticket title",
        "body": "Ticket body",
        "state": "open",
        "created_at": "2026-11-01T10:00:00Z",
    }
    backend = ScriptedBackend(
        Response(200, {}, b'{"id": 1, "full_name": "acme/payments-core"}'),  # the probe
        Response(200, {}, json.dumps(issue).encode("utf-8")),
        Response(200, {}, json.dumps([comment]).encode("utf-8")),
    )
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)
    entry = tracked_source(auth={"use_source_auth": True})

    rc = run_a_tracked_pull(
        tmp_path,
        monkeypatch,
        git_repo,
        entry,
        backend,
        author_at=T0,
        committer_at=T0 + timedelta(minutes=30),
    )

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record("github:acme/payments-core:1")
        assert record is not None
        assert record.tracker.statement_source == "ticket"
        assert record.hints_ref is None  # the comment postdates the first commit's author time


def test_collect_without_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`assay collect` names no config: usage error, exit 1, like status's and resume's."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()
    assert "--config" in out.err


def test_collect_status_without_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`assay collect status` names no config: usage error, exit 1, like collect's."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect", "status"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()
    assert "--config" in out.err


def test_collect_resume_without_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`assay collect resume` names no config: usage error, exit 1."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect", "resume"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()
    assert "--config" in out.err


def test_status_and_resume_are_listed_in_collects_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The nested subcommands are part of the collect interface (E4)."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect", "--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "status" in out
    assert "resume" in out


def test_prepare_hands_a_prebuilt_source_its_digest_and_a_recipe_source_its_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_prepare`` leaves a prebuilt source its pinned digest and no recipe, and a
    Dockerfile source its linted recipe and no digest — ``""`` is neither of the two,
    and a Dockerfile source handed ``""`` would skip its build while a prebuilt one
    would hunt for a recipe it does not have. Kills
    ``assay.collect.run.x__prepare__mutmut_66`` and ``_67``."""
    from assay.config.loader import load_config

    text = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"
    config = write_config(
        tmp_path,
        [
            dockerfile_entry("dockerful", "acme/dockerful", tmp_path, text),
            source_entry("premade", "acme/premade"),
        ],
    )
    fake_providers(monkeypatch, {"dockerful": gated_source(), "premade": gated_source()})

    parsed = load_config(config)
    dockerful = _prepare_one(parsed, "dockerful", tmp_path)
    premade = _prepare_one(parsed, "premade", tmp_path)

    assert dockerful.image_digest is None
    assert dockerful.recipe is not None
    assert dockerful.recipe.content_ref.startswith("sha256:")
    assert premade.image_digest is not None and premade.image_digest.startswith("sha256:")
    assert premade.recipe is None


def _prepare_one(parsed: Any, source_id: str, tmp_path: Path) -> Any:
    from assay.collect.run import _prepare

    source = next(one for one in parsed.sources if one.id == source_id)
    return _prepare(parsed, source, {}, no_wait=False, config_dir=tmp_path)
