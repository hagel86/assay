"""The ``catalog show`` view of the pruning, provenance and reference fields (E7-E9).

``record_view`` is what ``assay catalog show --json`` prints, so every test here
runs the real command over a temp catalog and holds the exact JSON it prints: a
record where every one of those fields carries a value different from every other
field's (so a field shown under another field's name cannot pass), the `null`s a
plain record shows for the optional fields it lacks, and the shape of a blob
reference whose blob is gone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import COLLECTED, CREATED, FIRST_COMMIT, MERGED, TICKET_CREATED
from test_catalog_cli import (
    GOLD_BINARY,
    GOLD_PATCH,
    STATEMENT,
    TEST_PATCH,
    VALIDATION,
    blob_keys,
    store_with_blobs,
    tid,
    write_config,
)
from test_catalog_store import make_record

from assay.catalog.records import (
    Difficulty,
    ExcusedTest,
    GateResults,
    VerificationTier,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.cli import main

HINTS = b"Hint: the gateway times out under load; the retry needs an idempotency key.\n"
UPDATED = datetime(2026, 11, 18, 7, 45, tzinfo=UTC)
WATERMARK_MERGED = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def test_the_show_view_names_every_field_under_its_own_key_with_its_own_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The view of a record with every pruning and provenance field set holds each
    value under the field's own name — `flake_pruned_tests` is not the fail-to-pass
    list, `redactions` is not the flake-run count, and the gold binary is named by
    path, ref and size — and no other key rides along."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(
            catalog,
            4821,
            gates=GateResults(
                g1_oracle=True,
                g2_pre_fix_failure=True,
                g3_flake_runs=3,
                g4_exploit="not_run",
                leak_flags=("secrets",),
                redactions=2,
            ),
            difficulty=Difficulty(
                size="m", human_bucket="1_4_h", human_minutes=45, human_origin="measured"
            ),
            flake_pruned=True,
            flake_pruned_tests=("tests/test_flake.py::test_varies",),
            excused_tests=(
                ExcusedTest(test_id="tests/test_refund.py::test_retry_twice", package="numpy"),
            ),
            review_pruned_tests=("tests/test_pruned.py::test_gone",),
            verification_tier=VerificationTier.REVIEWED_PRUNED,
            requirements_brief="A timed-out refund is retried at most once.",
            hints_ref=catalog.put_blob(HINTS),
            collector_version="9.9.9+sha.abcdef",
            config_hash="sha256:" + "c0de" * 16,
            canary_id="canary-4821-alpha",
            watermark=Watermark(last_merged_at=WATERMARK_MERGED, last_pull_number=4830),
            flake_runs=7,
            updated_at=UPDATED,
        )

    assert main(["catalog", "show", record.task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    expected: dict[str, object] = {
        "task_id": tid(4821),
        "content_hash": record.content_hash,
        "source_id": "payments-core",
        "status": "admitted",
        "rejection_code": None,
        "tenant": "payments",
        "visibility": "private",
        "source_status": "active",
        "data_classification": "internal",
        "source": {
            "provider": "github",
            "host": "github.com",
            "owner": "acme",
            "repo": "payments-core",
            "pull_id": 4821,
            "base_commit": "3c1a2b4d5e6f708192a3b4c5d6e7f8091a2b3c4d",
            "merge_commit": "b77e1f2e3d4c5b6a7988070615243344a5b6c7d8",
            "created_at": CREATED.isoformat(),
            "merged_at": MERGED.isoformat(),
            "first_commit_at": FIRST_COMMIT.isoformat(),
        },
        "tracker": {
            "kind": "jira",
            "host": "https://acme.atlassian.net",
            "ticket_id": "PAY-123",
            "ticket_created_at": TICKET_CREATED.isoformat(),
            "statement_source": "ticket",
        },
        "environment": {
            "environment_id": "payments-core@3c1a",
            "image_digest": "sha256:" + "5c9d" * 16,
            "dockerfile_ref": "sha256:" + "d0c0" * 16,
            "test_cmd": ["python", "-m", "pytest", "tests"],
            "log_parser": "pytest_json",
            "setup": [],
            "lock_digest": "",
            "mirror_prefix": "",
        },
        "gates": {
            "inline_tests": [],
            "g1_oracle": True,
            "g2_pre_fix_failure": True,
            "g3_flake_runs": 3,
            "g4_exploit": "not_run",
            "leak_flags": ["secrets"],
            "redactions": 2,
        },
        "difficulty": {
            "size": "m",
            "human_bucket": "1_4_h",
            "human_minutes": 45,
            "human_origin": "measured",
        },
        "fail_to_pass": ["tests/test_refund.py::test_retry_twice"],
        "pass_to_pass": ["tests/test_refund.py::test_success"],
        "flake_pruned": True,
        "flake_pruned_tests": ["tests/test_flake.py::test_varies"],
        "excused_tests": [
            {"test_id": "tests/test_refund.py::test_retry_twice", "package": "numpy"}
        ],
        "review_pruned_tests": ["tests/test_pruned.py::test_gone"],
        "verification_tier": "reviewed_pruned",
        "requirements_brief": "A timed-out refund is retried at most once.",
        "retire_reason": None,
        "retired_at": None,
        "blobs": {
            "problem_statement": {"ref": record.problem_statement_ref, "size": len(STATEMENT)},
            "hints": {"ref": record.hints_ref, "size": len(HINTS)},
            "test_patch": {"ref": record.test_patch_ref, "size": len(TEST_PATCH)},
            "gold_patch": {"ref": record.gold_patch_ref, "size": len(GOLD_PATCH)},
            "validation": {"ref": record.validation_ref, "size": len(VALIDATION)},
            "gold_binaries": [
                {
                    "path": "assets/logo.png",
                    "ref": blob_keys(record)["gold_binary:assets/logo.png"],
                    "size": len(GOLD_BINARY),
                }
            ],
            "frozen_lock": None,
        },
        "collector_version": "9.9.9+sha.abcdef",
        "config_hash": "sha256:" + "c0de" * 16,
        "canary_id": "canary-4821-alpha",
        "watermark": {
            "last_merged_at": WATERMARK_MERGED.isoformat(),
            "last_pull_number": 4830,
        },
        "flake_runs": 7,
        "collected_at": COLLECTED.isoformat(),
        "updated_at": UPDATED.isoformat(),
        "verdicts": [],
        "retirements": [],
    }
    assert view == expected, f"the show view drifted:\n{json.dumps(view, sort_keys=True)}"


def test_the_show_view_holds_none_for_every_optional_field_a_plain_record_lacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record whose optional fields carry no value shows `null` for each — not a
    zero, not an empty string: a watermark that has no merge instant yet, the absent
    hints and validation blobs, no gold binaries, and no tier, brief, rejection code,
    retire reason or date."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = make_record(
            tid(4822),
            "payments-core",
            collected_at=COLLECTED,
            watermark=Watermark(last_merged_at=None, last_pull_number=0),
            hints_ref=None,
        )
        catalog.upsert_record(record)

    assert main(["catalog", "show", tid(4822), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["watermark"] == {"last_merged_at": None, "last_pull_number": 0}, view["watermark"]
    assert view["blobs"]["hints"] is None, view["blobs"]["hints"]
    assert view["blobs"]["validation"] is None, view["blobs"]["validation"]
    assert view["blobs"]["gold_binaries"] == [], view["blobs"]["gold_binaries"]
    assert view["rejection_code"] is None
    assert view["verification_tier"] is None
    assert view["requirements_brief"] is None
    assert view["retire_reason"] is None
    assert view["retired_at"] is None


def test_a_blob_that_is_gone_still_shows_its_ref_with_a_none_size(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record whose blobs are gone (an orphaned record, a damaged store) still
    shows every dangling reference under its own name; only the size reads None."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = make_record(tid(4823), "payments-core", collected_at=COLLECTED)
        catalog.upsert_record(record)  # its blob refs name no stored blob

    assert main(["catalog", "show", tid(4823), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["blobs"]["problem_statement"] == {
        "ref": record.problem_statement_ref,
        "size": None,
    }, view["blobs"]["problem_statement"]
    assert view["blobs"]["hints"] == {"ref": record.hints_ref, "size": None}, view["blobs"]["hints"]
    assert view["blobs"]["test_patch"] == {"ref": record.test_patch_ref, "size": None}
    assert view["blobs"]["gold_patch"] == {"ref": record.gold_patch_ref, "size": None}
    assert view["blobs"]["validation"] is None


def test_an_unknown_status_value_names_the_valid_values_joined_in_their_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`catalog list` refuses an unknown `--status` value with the one usage error
    that names every valid status, each joined to the next by one comma and space."""
    config = write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "list", "--config", str(config), "--status", "admitted!"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1, out.err
    assert (
        "unknown status 'admitted!'"
        " (valid: candidate, pending_review, admitted, rejected, retired, orphaned)"
    ) in out.err, out.err


def test_an_unknown_visibility_value_names_the_valid_values_joined_in_their_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`catalog list` refuses an unknown `--visibility` value with the one usage
    error that names every valid visibility, each joined by one comma and space."""
    config = write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "list", "--config", str(config), "--visibility", "secret"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1, out.err
    assert "unknown visibility 'secret' (valid: private, public, held_out)" in out.err, out.err
