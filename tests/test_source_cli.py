"""The `assay source` commands (E10): `add` validates one entry through the loader's
own rules and appends it to the config; `remove` applies the entry's policy — the
catalog first, the config rewrite second — and refuses `purge`.

The config-edit layer underneath (`assay.config.edit`) is tested in test_config.py;
these tests run `assay.cli.main` the way a user does, over a tmp config and catalog.
The store side of a removal is tested in test_catalog_store.py.
"""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

import assay.collect.registry as registry
from assay.cli import main
from assay.config import load_config

IMAGE = "registry.example.net/assay/payments@sha256:" + "ab12" * 16
REMOVED_AT = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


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
    """A collector YAML with a block-style sources list and the catalog beside it."""
    document: dict[str, Any] = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "sources": sources,
    }
    document.update(extra)
    path = tmp_path / "collector.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def feed_stdin(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Answer the entry on stdin, as a pipe would."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def directory_names(tmp_path: Path) -> list[str]:
    """The config directory's contents: a failed edit may not leave a temporary file."""
    return sorted(item.name for item in tmp_path.iterdir())


# --- add -----------------------------------------------------------------------------------------


def test_add_appends_the_stdin_entry_and_the_file_still_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    rc = main(["source", "add", "--config", str(config)])

    assert rc == 0
    assert "ledger" in capsys.readouterr().out
    added = load_config(str(config))
    assert [source.id for source in added.sources] == ["payments-core", "ledger"]
    assert added.sources[1].repo == "acme/ledger"
    # The edit is an append: the file's earlier bytes stay as they are.
    assert config.read_bytes().startswith(original)


def test_add_reads_the_entry_from_an_entry_file_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    entry_file = tmp_path / "entry.json"
    entry_file.write_text(json.dumps(source_entry("ledger", "acme/ledger")), encoding="utf-8")
    feed_stdin(monkeypatch, "")

    rc = main(["source", "add", "--config", str(config), "--entry-file", str(entry_file)])

    assert rc == 0
    assert [source.id for source in load_config(str(config)).sources] == [
        "payments-core",
        "ledger",
    ]


def test_add_flags_fill_and_override_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    bare = source_entry("ledger", "acme/ledger")
    del bare["id"]
    del bare["tenant"]
    feed_stdin(monkeypatch, yaml.safe_dump(bare))

    filled = main(
        [
            "source",
            "add",
            "--config",
            str(config),
            "--id",
            "ledger",
            "--tenant",
            "platform",
        ]
    )
    assert filled == 0
    assert load_config(str(config)).sources[-1].id == "ledger"

    # A flag wins over the entry it overrides.
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("other", "acme/other")))
    overridden = main(["source", "add", "--config", str(config), "--id", "ledger-two"])
    assert overridden == 0
    assert [source.id for source in load_config(str(config)).sources] == [
        "payments-core",
        "ledger",
        "ledger-two",
    ]
    assert load_config(str(config)).sources[-1].repo == "acme/other"


def test_add_refuses_a_duplicate_id_and_leaves_the_file_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("payments-core", "acme/other")))

    rc = main(["source", "add", "--config", str(config)])

    assert rc == 1
    assert "duplicate source id 'payments-core'" in capsys.readouterr().err
    assert config.read_bytes() == original
    assert directory_names(tmp_path) == ["collector.yaml"]


def test_add_refuses_an_invalid_entry_with_the_loader_s_own_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    bad = source_entry("ledger", "acme/ledger")
    del bad["repo"]
    feed_stdin(monkeypatch, yaml.safe_dump(bad))

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "repo: required" in out.err
    assert config.read_bytes() == original
    assert directory_names(tmp_path) == ["collector.yaml"]


def test_add_refuses_a_second_host_for_one_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One repository, one host: the same repo from another host is refused whole."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    elsewhere = source_entry(
        "mirror", "acme/payments-core", host="github.example.com", tenant="platform"
    )
    feed_stdin(monkeypatch, yaml.safe_dump(elsewhere))

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "must not be collected from two hosts" in out.err
    assert config.read_bytes() == original
    assert directory_names(tmp_path) == ["collector.yaml"]


def test_add_refuses_an_inline_secret_and_prints_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    secreted = source_entry(
        "ledger", "acme/ledger", auth={"method": "token", "token": "shh1234567890abcdef"}
    )
    feed_stdin(monkeypatch, yaml.safe_dump(secreted))

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "never a value" in out.err
    assert "shh1234567890abcdef" not in out.err and "shh1234567890abcdef" not in out.out
    assert config.read_bytes() == original


def test_add_refuses_a_config_it_cannot_edit_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A flow-style sources list cannot be edited while preserving its formatting."""
    document = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "sources": [source_entry("payments-core", "acme/payments-core")],
    }
    config = tmp_path / "collector.yaml"
    config.write_text(yaml.safe_dump(document, default_flow_style=True), encoding="utf-8")
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "not a block-style list" in out.err
    assert config.read_bytes() == original


def test_add_needs_an_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, "")

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "no entry given" in out.err
    assert config.read_bytes() == original


def test_add_with_a_missing_entry_file_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, "")

    rc = main(["source", "add", "--config", str(config), "--entry-file", str(tmp_path / "nope")])

    out = capsys.readouterr()
    assert rc == 1
    assert "nope: file not found" in out.err
    assert config.read_bytes() == original


def test_add_builds_no_provider_and_touches_no_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding a source is a config edit: no provider is built, no request is made."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    monkeypatch.setattr(
        registry,
        "_BACKEND",
        lambda: (_ for _ in ()).throw(AssertionError("a source add must not build a backend")),
    )
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    assert main(["source", "add", "--config", str(config)]) == 0
