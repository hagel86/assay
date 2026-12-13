"""The dispatch of a forced approve, and of a config rule that fails after the loading.

``review approve --force`` hands ``run_approve`` ``force=True``; its absence hands
``force=False``. And the loader stamps the config file it read onto the ``ConfigError``
of its own, so a rule a command's own runner raises afterwards carries ``file=None`` —
and the command that catches it must name the config file as the command was given it:
one ``assay: <file>: <problem>`` line on stderr, never stdout, at exit 1, out of the
``except`` of every command block — review, catalog, source and collect alike.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

import assay.catalog.cli as catalog_cli
import assay.catalog.source_cli as source_cli
from assay import cli
from assay.config.errors import ConfigError


class _FakeConfig:
    """The object ``load_config`` would return: never opened."""


_CONFIG = _FakeConfig()
_Handled = list[tuple[tuple[Any, ...], dict[str, Any]]]


def _recorder(handled: _Handled, result: int = 0) -> Callable[..., int]:
    """A double that keeps every call's arguments and answers ``result``."""

    def fake(*args: Any, **kwargs: Any) -> int:
        handled.append((args, kwargs))
        return result

    return fake


def _raiser(error: BaseException) -> Callable[..., int]:
    """A double that raises the seeded error as soon as the dispatch calls it."""

    def fake(*args: Any, **kwargs: Any) -> int:
        raise error

    return fake


def _fake_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer ``load_config`` with the sentinel, so the dispatch alone is under test."""
    monkeypatch.setattr(cli, "load_config", lambda _path: _CONFIG)


# --- review approve: what --force hands run_approve ----------------------------------------------


def test_a_forced_approve_hands_force_true_to_run_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loader(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_approve", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "approve",
            "github:acme/payments-core:4821",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--force",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4821"),
            {
                "reviewer": "hana",
                "bucket": None,
                "brief": None,
                "brief_file": None,
                "prune_f2p": [],
                "reason": None,
                "force": True,
            },
        )
    ], handled


def test_an_approve_without_force_hands_force_false_to_run_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loader(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_approve", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "approve",
            "github:acme/payments-core:4822",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4822"),
            {
                "reviewer": "hana",
                "bucket": None,
                "brief": None,
                "brief_file": None,
                "prune_f2p": [],
                "reason": None,
                "force": False,
            },
        )
    ], handled


# --- a rule raised after the loading names the config as the command was given it -----------------


def test_a_rule_a_review_approve_raises_names_the_config_as_the_command_was_given_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A guardrail refusal is a ConfigError the loader never stamped (its ``file`` is
    None), so the review block itself must lead the line with the config as given."""
    _fake_loader(monkeypatch)
    monkeypatch.setattr(
        cli, "run_approve", _raiser(ConfigError(["review.min_brief_chars: must be >= 1, got 0"]))
    )

    rc = cli.main(
        [
            "review",
            "approve",
            "github:acme/payments-core:4821",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--force",
        ]
    )

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == ("assay: collector.yaml: review.min_brief_chars: must be >= 1, got 0\n"), (
        out.err
    )
    assert out.out == "", out.out


def test_a_rule_a_catalog_command_raises_names_the_config_as_the_command_was_given_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loader(monkeypatch)
    monkeypatch.setattr(
        catalog_cli, "run_list", _raiser(ConfigError(["catalog: expected a file:///abs/path URI"]))
    )

    rc = cli.main(["catalog", "list", "--config", "c.yaml"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: c.yaml: catalog: expected a file:///abs/path URI\n", out.err
    assert out.out == "", out.out


def test_a_rule_a_source_command_raises_names_the_config_as_the_command_was_given_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loader(monkeypatch)
    monkeypatch.setattr(
        source_cli, "run_add", _raiser(ConfigError(["sources: no source with id 'ledger'"]))
    )

    rc = cli.main(["source", "add", "--config", "c.yaml", "--id", "ledger"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: c.yaml: sources: no source with id 'ledger'\n", out.err
    assert out.out == "", out.out


def test_a_rule_a_collect_command_raises_names_the_config_as_the_command_was_given_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loader(monkeypatch)
    monkeypatch.setattr(
        cli, "run_status", _raiser(ConfigError(["sources: no source with id 'ghost'"]))
    )

    rc = cli.main(["collect", "status", "--config", "c.yaml", "--run", "run-3"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: c.yaml: sources: no source with id 'ghost'\n", out.err
    assert out.out == "", out.out
