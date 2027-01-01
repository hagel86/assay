"""What ``catalog show --json`` names, field by field (E9).

Every metadata field of ``record_view`` carries the value the stored record
holds — under its own key, never another field's name — and the fields a record
does not hold (a rejection code on an admitted record, a first commit or a
ticket date that was never learned) print as JSON ``null``, not as a crash or a
neighbouring field's value.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import COLLECTED
from test_catalog_cli import write_config
from test_catalog_store import make_record

from assay.catalog.records import (
    AdmissionStatus,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TrackerInfo,
)
from assay.catalog.store import FileCatalog
from assay.cli import main

VIEW_TASK_ID = "github:acme/view-source:4821"
VIEW_CONTENT_HASH = "sha256:" + "1a1a" * 16
SOURCE_CREATED_AT = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
SOURCE_MERGED_AT = datetime(2026, 4, 5, 6, 7, 8, tzinfo=UTC)
SOURCE_FIRST_COMMIT_AT = datetime(2026, 5, 6, 7, 8, 9, tzinfo=UTC)
TICKET_CREATED_AT = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)


def a_view_source() -> SourceInfo:
    """A source whose every shown field names its own distinct value."""
    return SourceInfo(
        source_id="view-source",
        provider="viewhub",
        host="view.example.invalid",
        owner="view-owner",
        repo="view-repo",
        pull_id=770077,
        base_commit="0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a",
        merge_commit="1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b",
        created_at=SOURCE_CREATED_AT,
        merged_at=SOURCE_MERGED_AT,
        first_commit_at=SOURCE_FIRST_COMMIT_AT,
    )


def a_view_tracker(
    *, ticket_id: str | None = "VIEW-4821", ticket_created_at: datetime | None = TICKET_CREATED_AT
) -> TrackerInfo:
    """A tracker whose every shown field names its own distinct value."""
    return TrackerInfo(
        kind="view_tracker",
        host="tickets.example.view",
        ticket_id=ticket_id,
        ticket_created_at=ticket_created_at,
        statement_source="pull_request",
        link_sources=(),
    )


def a_view_environment(frozen_lock_ref: str | None = "sha256:" + "f007" * 16) -> EnvironmentRef:
    """An environment whose every shown field names its own distinct value."""
    return EnvironmentRef(
        environment_id="view-env@0a1b",
        image_digest="sha256:" + "2c2c" * 16,
        dockerfile_ref="view-dockerfile-ref-9",
        test_cmd=("view_py", "-m", "view_pytest", "view/tests"),
        log_parser="view_log_parser",
        setup=("view_pip", "install"),
        lock_digest="view-lock-digest-3",
        mirror_prefix="https://view-mirror.example.invalid/",
        frozen_lock_ref=frozen_lock_ref,
    )


def a_view_gates() -> GateResults:
    """Gates whose every shown field carries its own distinct value."""
    return GateResults(
        g1_oracle=True,
        g2_pre_fix_failure=False,
        g3_flake_runs=7,
        g4_exploit="fail",
        leak_flags=("view_leak_flag",),
        redactions=9,
    )


def test_show_json_names_every_view_field_with_the_value_its_own_record_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stored record whose metadata fields all differ shows every one of them back
    under its own key, with its own value: nothing renamed, dropped or swapped."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        frozen_body = b"view-frozen==1.0\n"
        frozen_ref = catalog.put_blob(frozen_body)
        record = make_record(
            VIEW_TASK_ID,
            "view-source",
            content_hash=VIEW_CONTENT_HASH,
            status=AdmissionStatus.REJECTED,
            rejection_code="view_rejection_code",
            collected_at=COLLECTED,
            source=a_view_source(),
            tracker=a_view_tracker(),
            environment=a_view_environment(frozen_lock_ref=frozen_ref),
            gates=a_view_gates(),
            tenant="view-tenant",
            visibility="held_out",
            source_status="removed",
            data_classification="view_classification",
        )
        catalog.upsert_record(record)

    assert main(["catalog", "show", VIEW_TASK_ID, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)

    assert view["task_id"] == VIEW_TASK_ID
    assert view["content_hash"] == VIEW_CONTENT_HASH
    assert view["source_id"] == "view-source"
    assert view["status"] == "rejected"
    assert view["rejection_code"] == "view_rejection_code"
    assert view["tenant"] == "view-tenant"
    assert view["visibility"] == "held_out"
    assert view["source_status"] == "removed"
    assert view["data_classification"] == "view_classification"
    assert view["source"] == {
        "provider": "viewhub",
        "host": "view.example.invalid",
        "owner": "view-owner",
        "repo": "view-repo",
        "pull_id": 770077,
        "base_commit": "0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a",
        "merge_commit": "1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b",
        "created_at": "2026-03-04T05:06:07+00:00",
        "merged_at": "2026-04-05T06:07:08+00:00",
        "first_commit_at": "2026-05-06T07:08:09+00:00",
    }
    assert view["tracker"] == {
        "kind": "view_tracker",
        "host": "tickets.example.view",
        "ticket_id": "VIEW-4821",
        "ticket_created_at": "2026-02-03T04:05:06+00:00",
        "statement_source": "pull_request",
    }
    assert view["environment"] == {
        "environment_id": "view-env@0a1b",
        "image_digest": "sha256:" + "2c2c" * 16,
        "dockerfile_ref": "view-dockerfile-ref-9",
        "test_cmd": ["view_py", "-m", "view_pytest", "view/tests"],
        "log_parser": "view_log_parser",
        "setup": ["view_pip", "install"],
        "lock_digest": "view-lock-digest-3",
        "mirror_prefix": "https://view-mirror.example.invalid/",
    }
    assert view["blobs"]["frozen_lock"] == {"ref": frozen_ref, "size": len(frozen_body)}
    assert view["gates"] == {
        "inline_tests": [],
        "g1_oracle": True,
        "g2_pre_fix_failure": False,
        "g3_flake_runs": 7,
        "g4_exploit": "fail",
        "leak_flags": ["view_leak_flag"],
        "redactions": 9,
    }


def test_show_json_holds_none_for_the_optional_fields_a_record_does_not_have(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An admitted record with no first commit and no ticket date shows JSON null for
    its rejection code, first_commit_at and ticket_created_at — not a crash, not an
    empty string, not another field."""
    config = write_config(tmp_path)
    record = make_record(
        VIEW_TASK_ID,
        "view-source",
        collected_at=COLLECTED,
        source=SourceInfo(
            source_id="view-source",
            provider="viewhub",
            host="view.example.invalid",
            owner="view-owner",
            repo="view-repo",
            pull_id=770077,
            base_commit="0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a",
            merge_commit="1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b",
            created_at=SOURCE_CREATED_AT,
            merged_at=SOURCE_MERGED_AT,
            first_commit_at=None,
        ),
        tracker=a_view_tracker(ticket_id=None, ticket_created_at=None),
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record)

    assert main(["catalog", "show", VIEW_TASK_ID, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)

    assert view["rejection_code"] is None
    assert view["source"]["first_commit_at"] is None
    assert view["tracker"]["ticket_created_at"] is None
