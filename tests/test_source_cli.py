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
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import make_record
from test_transport import ScriptedBackend

import assay.catalog.source_cli as source_cli
import assay.collect.registry as registry
from assay.catalog.records import AdmissionStatus, Watermark
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.config import load_config
from assay.config.schema import RemovePolicy
from assay.sources.base import PullRequest
from assay.testing.fake_source import FakeSource

IMAGE = "registry.example.net/assay/payments@sha256:" + "ab12" * 16
REMOVED_AT = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
FAKE_TOKEN = "ghp_CANARYcanaryCANARYcanary0123456789"


def _watermark() -> Watermark:
    return Watermark(datetime(2026, 11, 16, 15, 40, tzinfo=UTC), 4821)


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


# --- every string round-trips UTF-8 before the file is written (E10-fix) --------------------------


def assert_add_wrote_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, config: Path, original: bytes, rc: int
) -> None:
    """A refused add exits 2 with one line of stderr and leaves the file byte-identical:
    no surrogate escape in the file, no temporary file left behind."""
    out = capsys.readouterr()
    assert rc == 2
    assert len(out.err.strip().splitlines()) == 1
    assert "UTF-8" in out.err
    assert config.read_bytes() == original
    assert b"DCFF" not in config.read_bytes()
    assert directory_names(tmp_path) == ["collector.yaml"]


def test_add_refuses_a_non_utf8_id_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A surrogate `--id` cannot be written as UTF-8 text: refused at exit 2 before the
    file is touched, so the config cannot be poisoned into an unremovable entry."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    rc = refusal_rc(["source", "add", "--config", str(config), "--id", os.fsdecode(b"x\xff")])

    assert_add_wrote_nothing(capsys, tmp_path, config, original, rc)


def test_add_refuses_a_non_utf8_tenant_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A surrogate `--tenant` is refused the same way, before any write."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    rc = refusal_rc(["source", "add", "--config", str(config), "--tenant", os.fsdecode(b"t\xff")])

    assert_add_wrote_nothing(capsys, tmp_path, config, original, rc)


def test_add_refuses_a_non_utf8_provider_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every override is checked, not just the identity fields: a surrogate
    `--provider` is refused at exit 2 before the file is written."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))

    rc = refusal_rc(
        ["source", "add", "--config", str(config), "--provider", os.fsdecode(b"git\xffhub")]
    )

    assert_add_wrote_nothing(capsys, tmp_path, config, original, rc)


def test_add_refuses_a_non_utf8_string_inside_the_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The parsed entry's own strings are checked the same way, before the merge.
    Every real path into the parser refuses undecodable bytes first — the loader
    answers them 'invalid YAML (special characters are not allowed)' — so the guard
    is reached the way a wrapper handing over a pre-parsed mapping would: the parse
    is staged to return the document, and the guard under test stays the real one."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    entry = source_entry("ledger", "acme/ledger")
    entry["tenant"] = os.fsdecode(b"t\xff")
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("ledger", "acme/ledger")))
    monkeypatch.setattr(source_cli, "parse_yaml", lambda text, label: entry)

    rc = main(["source", "add", "--config", str(config)])

    assert_add_wrote_nothing(capsys, tmp_path, config, original, rc)


# --- remove --------------------------------------------------------------------------------------


def store_records(tmp_path: Path, source_id: str, *numbers: int, **overrides: Any) -> None:
    """Store one settled record per named pull under ``source_id`` in the tmp catalog."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        for number in numbers:
            catalog.upsert_record(
                make_record(
                    f"github:acme/payments-core:{number}",
                    source_id,
                    collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
                    **overrides,
                )
            )


def records_of(tmp_path: Path, source_id: str) -> list[Any]:
    """The catalog's records of one source id."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        return [record for record in catalog.list_records() if record.source.source_id == source_id]


def removals_of(tmp_path: Path) -> tuple[Any, ...]:
    with FileCatalog(tmp_path / "catalog") as catalog:
        return catalog.source_removals()


def test_remove_defaults_to_the_entry_s_on_remove_policy_and_drops_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        [
            source_entry("docs-site", "acme/docs-site", retention={"on_remove": "retire"}),
            source_entry("payments-core", "acme/payments-core"),
        ],
    )
    store_records(tmp_path, "docs-site", 4821)
    monkeypatch.setenv("LOGNAME", "remover-bot")

    rc = main(["source", "remove", "docs-site", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    # The entry is gone from the config and the file still loads.
    assert [source.id for source in load_config(str(config)).sources] == ["payments-core"]
    # `retire` came from the entry's own retention.on_remove, not from a flag.
    assert "policy retire" in out
    stored = records_of(tmp_path, "docs-site")
    assert [record.admission_status for record in stored] == [AdmissionStatus.RETIRED]
    assert stored[0].retire_reason == "source_removed"
    assert stored[0].source_status == "removed"
    (removal,) = removals_of(tmp_path)
    assert removal.policy.value == "retire"
    assert removal.removed_by == "remover-bot"
    assert removal.retired == ("github:acme/payments-core:4821",)
    assert removal.cancelled == ()
    assert removal.marked == 1
    # The other source is untouched.
    assert [
        (record.admission_status, record.source_status)
        for record in records_of(tmp_path, "payments-core")
    ] == []


def test_remove_without_a_recorded_policy_defaults_to_keep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    store_records(tmp_path, "payments-core", 4821)

    rc = main(["source", "remove", "payments-core", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    # `keep` is not retire: admitted records stay admitted, only marked as from a
    # removed source, and the blobs and default evaluation membership are untouched.
    stored = records_of(tmp_path, "payments-core")
    assert [record.admission_status for record in stored] == [AdmissionStatus.ADMITTED]
    assert stored[0].source_status == "removed"
    assert removals_of(tmp_path)[0].policy.value == "keep"
    assert "policy keep" in out


def test_remove_explicit_policy_overrides_the_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        [source_entry("docs-site", "acme/docs-site", retention={"on_remove": "retire"})],
    )
    store_records(tmp_path, "docs-site", 4821)

    rc = main(["source", "remove", "docs-site", "--config", str(config), "--policy", "keep"])

    assert rc == 0
    stored = records_of(tmp_path, "docs-site")
    assert [record.admission_status for record in stored] == [AdmissionStatus.ADMITTED]
    assert removals_of(tmp_path)[0].policy.value == "keep"


def test_remove_of_an_unknown_id_exits_1_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()

    rc = main(["source", "remove", "nobody", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "no source with id 'nobody'" in out.err
    assert config.read_bytes() == original
    assert removals_of(tmp_path) == ()


def test_remove_purge_is_refused_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`purge` is not supported yet: a refusal at exit 2 that touches nothing."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    store_records(tmp_path, "payments-core", 4821)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.set_watermark(
            "payments-core",
            _watermark(),
            collector_version="1.0.0",
            config_hash="sha256:" + "aa02" * 16,
        )

    rc = main(["source", "remove", "payments-core", "--config", str(config), "--policy", "purge"])

    out = capsys.readouterr()
    assert rc == 2
    assert "purge is not supported yet" in out.err
    assert config.read_bytes() == original
    stored = records_of(tmp_path, "payments-core")
    assert [(r.admission_status, r.source_status) for r in stored] == [
        (AdmissionStatus.ADMITTED, "active")
    ]
    assert removals_of(tmp_path) == ()
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_watermark("payments-core") is not None

    # The entry's own retention.on_remove names purge: refused the same way.
    configured = write_config(
        tmp_path,
        [source_entry("payments-core", "acme/payments-core", retention={"on_remove": "purge"})],
    )
    rc = main(["source", "remove", "payments-core", "--config", str(configured)])
    assert rc == 2
    assert "purge is not supported yet" in capsys.readouterr().err


def test_remove_cancels_the_pending_items_and_reports_the_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(
            make_record(
                "github:acme/payments-core:4821",
                "payments-core",
                collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
            )
        )
        catalog.upsert_record(
            make_record(
                "github:acme/payments-core:4822",
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
            )
        )

    rc = main(["source", "remove", "payments-core", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "1 review item(s) cancelled" in out
    stored = {record.task_id: record for record in records_of(tmp_path, "payments-core")}
    cancelled = stored["github:acme/payments-core:4822"]
    assert cancelled.admission_status is AdmissionStatus.REJECTED
    assert cancelled.rejection_code == "source_removed"
    # The queue no longer offers the cancelled item.
    rc = main(["review", "list", "--config", str(config)])
    assert rc == 0
    assert "4822" not in capsys.readouterr().out


def test_remove_records_who_removed_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])

    rc = main(
        [
            "source",
            "remove",
            "payments-core",
            "--config",
            str(config),
            "--policy",
            "keep",
            "--removed-by",
            "ops",
        ]
    )

    assert rc == 0
    assert removals_of(tmp_path)[0].removed_by == "ops"


def test_remove_keeps_the_catalog_record_when_the_config_rewrite_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catalog first, config second: when the rewrite fails the removal stays recorded,
    the entry stays in the file, and the command says so at exit 1 — and a re-run
    finishes the job without writing anything twice."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    store_records(tmp_path, "payments-core", 4821)
    config.parent.chmod(0o500)
    try:
        rc = main(["source", "remove", "payments-core", "--config", str(config)])
    finally:
        config.parent.chmod(0o700)

    out = capsys.readouterr()
    assert rc == 1
    assert "recorded in the catalog" in out.err
    assert "could not be rewritten" in out.err
    assert config.read_bytes() == original
    assert [removal.policy.value for removal in removals_of(tmp_path)] == ["keep"]

    # The retry is idempotent: the removal row stays one, no verdict is written twice.
    rc = main(["source", "remove", "payments-core", "--config", str(config)])

    assert rc == 0
    assert len(removals_of(tmp_path)) == 1
    assert [source.id for source in load_config(str(config)).sources] == []
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert len(catalog.review_verdicts("github:acme/payments-core:4821")) == 0


def test_a_second_remove_of_a_gone_entry_is_an_unknown_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Removing twice in a row: the entry is gone, so the second remove is exit 1 —
    the removal is already complete and the catalog row stands."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    assert main(["source", "remove", "payments-core", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main(["source", "remove", "payments-core", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "no source with id 'payments-core'" in out.err
    assert len(removals_of(tmp_path)) == 1


def test_an_unknown_policy_value_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])

    with pytest.raises(SystemExit) as refused:
        main(["source", "remove", "payments-core", "--config", str(config), "--policy", "nope"])

    out = capsys.readouterr()
    assert refused.value.code == 1
    assert "unknown policy 'nope'" in out.err
    assert "keep, retire, purge" in out.err


# --- --removed-by is validated and scrubbed before anything is written (E10-fix) ------------------


def refusal_rc(argv: list[str]) -> int:
    """Run ``main`` for a refusal case: a refusal is an exit code, never a raise.

    Before the fix a blank ``--removed-by`` crashed with the store's raw ``ValueError``
    and a non-UTF-8 one with a ``UnicodeEncodeError``; this turns either crash into a
    failed assertion, so the red run fails on the behaviour, not on an error."""
    try:
        return main(argv)
    except Exception as error:  # the crash is the failing behaviour under test
        pytest.fail(f"main raised {error!r} instead of refusing with an exit code")


def assert_nothing_written(tmp_path: Path, config: Path, original: bytes) -> None:
    """A refused removal left the config byte-identical, the catalog without a removal
    row and the records as they were."""
    assert config.read_bytes() == original
    assert removals_of(tmp_path) == ()
    with FileCatalog(tmp_path / "catalog") as catalog:
        stored = [
            record
            for record in catalog.list_records()
            if record.source.source_id == "payments-core"
        ]
    assert [(record.admission_status, record.source_status) for record in stored] == [
        (AdmissionStatus.ADMITTED, "active")
    ]


def test_remove_refuses_an_empty_removed_by(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--removed-by ''` is refused at exit 2: an explicitly blank remover falls back
    to no one — least of all the OS account — and nothing is written."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    store_records(tmp_path, "payments-core", 4821)
    monkeypatch.setenv("LOGNAME", "remover-bot")

    rc = main(["source", "remove", "payments-core", "--config", str(config), "--removed-by", ""])

    out = capsys.readouterr()
    assert rc == 2
    assert len(out.err.strip().splitlines()) == 1
    assert "removed-by" in out.err
    assert_nothing_written(tmp_path, config, original)


def test_remove_refuses_a_whitespace_removed_by(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--removed-by '   '` survives no strip, so it is refused at exit 2 with one
    line of stderr — not the store's raw ValueError traceback."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    store_records(tmp_path, "payments-core", 4821)

    rc = refusal_rc(
        ["source", "remove", "payments-core", "--config", str(config), "--removed-by", "   "]
    )

    out = capsys.readouterr()
    assert rc == 2
    assert len(out.err.strip().splitlines()) == 1
    assert "removed-by" in out.err
    assert_nothing_written(tmp_path, config, original)


def test_remove_refuses_a_non_utf8_removed_by(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--removed-by` carrying surrogate escapes is refused at exit 2, one line,
    before the store call: the audit rows it would land in cannot hold the bytes."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    store_records(tmp_path, "payments-core", 4821)

    rc = refusal_rc(
        [
            "source",
            "remove",
            "payments-core",
            "--config",
            str(config),
            "--removed-by",
            os.fsdecode(b"b\xff"),
        ]
    )

    out = capsys.readouterr()
    assert rc == 2
    assert len(out.err.strip().splitlines()) == 1
    assert "UTF-8" in out.err
    assert_nothing_written(tmp_path, config, original)


def test_remove_scrubs_a_credential_from_removed_by(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pasted credential given as `--removed-by` is scrubbed the way the retire
    command's audit fields are: the removal row and the cancellation verdicts'
    reviewer carry `***`, and the token reaches no catalog byte or output line."""
    monkeypatch.setenv("ASSAY_COLLECT_TOKEN", FAKE_TOKEN)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "payments-core",
                "acme/payments-core",
                auth={"method": "token", "token_env": "ASSAY_COLLECT_TOKEN"},
            )
        ],
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(
            make_record(
                "github:acme/payments-core:4821",
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
            )
        )

    rc = main(
        [
            "source",
            "remove",
            "payments-core",
            "--config",
            str(config),
            "--policy",
            "keep",
            "--removed-by",
            FAKE_TOKEN,
        ]
    )

    out = capsys.readouterr()
    assert rc == 0
    assert FAKE_TOKEN not in out.out
    assert FAKE_TOKEN not in out.err
    (removal,) = removals_of(tmp_path)
    assert removal.removed_by == "***"
    with FileCatalog(tmp_path / "catalog") as catalog:
        (verdict,) = catalog.review_verdicts("github:acme/payments-core:4821")
        assert verdict.reviewer == "***"
    assert FAKE_TOKEN.encode() not in (tmp_path / "catalog" / "catalog.sqlite").read_bytes()
    assert FAKE_TOKEN.encode() not in config.read_bytes()


# --- a second removal applies its policy and the row names the latest removal (E10-fix) -----------


def catalog_tables(tmp_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Every row of the tables a removal touches: the state a retry must not change."""
    connection = sqlite3.connect(tmp_path / "catalog" / "catalog.sqlite")
    try:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in (
                "records",
                "retirements",
                "review_verdicts",
                "source_removals",
                "watermarks",
            )
        }
    finally:
        connection.close()


def test_a_second_removal_after_a_re_add_applies_the_current_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Remove `keep`, re-add the source, remove again with `retire`: the records the
    first removal only marked are retired now — the policy is applied even though the
    records already carry `source_status: removed` — and the removal row names the
    current removal. A retry of that completed removal changes nothing at all."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    store_records(tmp_path, "payments-core", 4821, 4822)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(
            make_record(
                "github:acme/payments-core:4823",
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
            )
        )
    remove = [
        "source",
        "remove",
        "payments-core",
        "--config",
        str(config),
        "--removed-by",
    ]
    assert main([*remove, "alice", "--policy", "keep"]) == 0
    capsys.readouterr()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("payments-core", "acme/payments-core")))
    assert main(["source", "add", "--config", str(config)]) == 0
    capsys.readouterr()

    rc = main([*remove, "bob", "--policy", "retire"])

    capsys.readouterr()
    assert rc == 0
    stored = {record.task_id: record for record in records_of(tmp_path, "payments-core")}
    for retired_id in ("github:acme/payments-core:4821", "github:acme/payments-core:4822"):
        assert stored[retired_id].admission_status is AdmissionStatus.RETIRED
        assert stored[retired_id].retire_reason == "source_removed"
        assert stored[retired_id].source_status == "removed"
    assert stored["github:acme/payments-core:4823"].admission_status is AdmissionStatus.REJECTED
    (removal,) = removals_of(tmp_path)
    assert removal.policy.value == "retire"
    assert removal.removed_by == "bob"
    assert removal.retired == ("github:acme/payments-core:4821", "github:acme/payments-core:4822")
    with FileCatalog(tmp_path / "catalog") as catalog:
        for retired_id in ("github:acme/payments-core:4821", "github:acme/payments-core:4822"):
            (audit,) = catalog.retirements(retired_id)
            assert audit.retired_by == "bob"
            assert audit.reason == "source_removed"

    # The retry — same removal, nothing left to move — writes nothing: not the row,
    # not an audit row, not a record byte.
    before = catalog_tables(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.remove_source(
            "payments-core",
            policy=RemovePolicy.RETIRE,
            removed_by="bob",
            removed_at=datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
        )
    assert catalog_tables(tmp_path) == before


def test_a_second_removal_cancels_the_new_pending_items_and_records_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Remove, re-add, gain a new in-flight sign-off item, remove again: the new item
    is cancelled — its siblings being already marked removed gates nothing — and the
    removal row names the latest removal and what it cancelled."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    store_records(tmp_path, "payments-core", 4821)
    remove = ["source", "remove", "payments-core", "--config", str(config), "--removed-by"]
    assert main([*remove, "alice", "--policy", "keep"]) == 0
    capsys.readouterr()
    feed_stdin(monkeypatch, yaml.safe_dump(source_entry("payments-core", "acme/payments-core")))
    assert main(["source", "add", "--config", str(config)]) == 0
    capsys.readouterr()
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(
            make_record(
                "github:acme/payments-core:4822",
                "payments-core",
                status=AdmissionStatus.PENDING_REVIEW,
                collected_at=datetime(2026, 11, 17, 6, 0, tzinfo=UTC),
            )
        )

    rc = main([*remove, "bob", "--policy", "keep"])

    assert rc == 0
    stored = {record.task_id: record for record in records_of(tmp_path, "payments-core")}
    cancelled = stored["github:acme/payments-core:4822"]
    assert cancelled.admission_status is AdmissionStatus.REJECTED
    assert cancelled.rejection_code == "source_removed"
    assert stored["github:acme/payments-core:4821"].admission_status is AdmissionStatus.ADMITTED
    with FileCatalog(tmp_path / "catalog") as catalog:
        (verdict,) = catalog.review_verdicts("github:acme/payments-core:4822")
        assert verdict.reviewer == "bob"
        assert verdict.reasons == ("source_removed",)
    (removal,) = removals_of(tmp_path)
    assert removal.removed_by == "bob"
    assert removal.cancelled == ("github:acme/payments-core:4822",)
    assert removal.policy.value == "keep"


# --- the next run --------------------------------------------------------------------------------


def skipped_pull(number: int) -> Any:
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
        created_at=REMOVED_AT,
        updated_at=REMOVED_AT,
        merged_at=REMOVED_AT,
        is_merged=True,
    )


def test_the_run_after_a_removal_does_not_contact_the_removed_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After `source remove`, the next collect run makes no request for the removed
    source and never builds its provider: it reports the removal from the catalog's
    removal record instead, and the journal keeps that report."""
    from assay.collect.journal import find_journal, read_events

    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    assert main(["source", "remove", "a", "--config", str(config)]) == 0
    capsys.readouterr()
    asked: list[str] = []

    def recording_provider(request: registry.ProviderRequest) -> FakeSource:
        asked.append(request.source.id)
        return FakeSource().add_pull(skipped_pull(1))

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": recording_provider})
    backend = ScriptedBackend()
    monkeypatch.setattr(registry, "_BACKEND", lambda: backend)

    rc = main(["collect", "--config", str(config)])

    out = capsys.readouterr().out
    assert rc == 0
    assert asked == ["b"]
    assert backend.calls == []
    assert "source a: removed (policy keep)" in out
    events = read_events(find_journal(tmp_path / "catalog", None))
    assert any(
        event.get("kind") == "source_removed"
        and event.get("source") == "a"
        and event.get("policy") == "keep"
        for event in events
    )

    # `collect status` reads the journal alone: the removed source is not in the run's
    # source set, and the report's shape is unchanged.
    assert main(["collect", "status", "--config", str(config), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {
        "run_id",
        "state",
        "started_at",
        "ended_at",
        "config_hash",
        "sources",
        "total",
    }
    assert sorted(report["sources"]) == ["b"]


# --- pins for the mutation survivors ------------------------------------------------


def test_add_refuses_a_scalar_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entry must be a mapping: a bare scalar is refused before anything loads."""
    config = write_config(tmp_path, [source_entry("payments-core", "acme/payments-core")])
    original = config.read_bytes()
    feed_stdin(monkeypatch, "5\n")

    rc = main(["source", "add", "--config", str(config)])

    out = capsys.readouterr()
    assert rc == 1
    assert "entry: expected a mapping" in out.err
    assert config.read_bytes() == original


def test_a_removal_row_for_a_source_still_in_the_config_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A recorded removal whose entry is still in the config — the state between the
    catalog step and a failed rewrite — is not reported and the source still runs:
    only a removal the config no longer names is one."""
    from assay.collect.journal import find_journal, read_events
    from assay.config.schema import RemovePolicy

    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.remove_source(
            "a", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=REMOVED_AT
        )
    asked: list[str] = []

    def recording_provider(request: registry.ProviderRequest) -> FakeSource:
        asked.append(request.source.id)
        return FakeSource().add_pull(skipped_pull(1))

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": recording_provider})

    assert main(["collect", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert asked == ["a", "b"]
    assert "removed" not in out
    events = read_events(find_journal(tmp_path / "catalog", None))
    assert not any(event.get("kind") == "source_removed" for event in events)


def test_remove_without_a_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as missing:
        main(["source", "remove", "payments-core"])
    out = capsys.readouterr()
    assert missing.value.code == 1
    assert "usage" in out.err.lower()
