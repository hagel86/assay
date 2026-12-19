"""The catalog CLI (E9): ``list`` filters, ``show`` metadata, ``retire`` keeps the blobs.

The store tests build records through ``test_catalog_store.make_record`` and query
``FileCatalog.list_records``/``retire`` directly; the CLI tests run ``assay.cli.main``
the way a user does, over a tmp catalog named by a collector YAML. Only one backend
exists at this base — the file catalog over SQLite — so the store tests are its.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import COLLECTED
from test_catalog_store import FakeClock, make_record
from test_collect_cli import source_entry

from assay.catalog.errors import CatalogError, RetireRefused, UnknownTask
from assay.catalog.records import (
    AdmissionStatus,
    GoldBinary,
    RecordFilter,
    Retirement,
    TaskRecord,
)
from assay.catalog.store import FileCatalog
from assay.cli import main

RETIRED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
RETIRED_BY = "ops"
REASON = "  license change  "
STRIPPED = "license change"

STATEMENT = b"The refund retry loop double-charges cardholders."
TEST_PATCH = (
    b"diff --git a/tests/test_refund.py b/tests/test_refund.py\n+def test_retry_twice(): ...\n"
)
GOLD_PATCH = b"diff --git a/src/refund.py b/src/refund.py\n+while charged: retry()\n"
GOLD_BINARY = b"\x89PNG\r\n\x1a\nnot really a png, but bytes are bytes"
VALIDATION = b'{"fail_to_pass": ["tests/test_refund.py::test_retry_twice"]}'


def tid(number: int) -> str:
    return f"github:acme/payments-core:{number}"


def store(catalog: FileCatalog, number: int, **overrides: Any) -> str:
    """Store one admitted record under ``github:acme/payments-core:<number>``."""
    record = make_record(tid(number), "payments-core", collected_at=COLLECTED, **overrides)
    catalog.upsert_record(record)
    return record.task_id


def store_with_blobs(catalog: FileCatalog, number: int, **overrides: Any) -> TaskRecord:
    """One admitted record whose statement, patches, gold binary and validation are blobs."""
    record = make_record(
        tid(number),
        "payments-core",
        collected_at=COLLECTED,
        problem_statement_ref=catalog.put_blob(STATEMENT),
        test_patch_ref=catalog.put_blob(TEST_PATCH),
        gold_patch_ref=catalog.put_blob(GOLD_PATCH),
        validation_ref=catalog.put_blob(VALIDATION),
        gold_binaries=(
            GoldBinary(
                path="assets/logo.png",
                mode="100644",
                sha256=catalog.put_blob(GOLD_BINARY),
                size=len(GOLD_BINARY),
                status="added",
            ),
        ),
        **overrides,
    )
    catalog.upsert_record(record)
    return record


def blob_keys(record: TaskRecord) -> dict[str, str]:
    """Every blob key of the record, named: statement, patches, binaries, validation."""
    keys: dict[str, str] = {
        "statement": record.problem_statement_ref,
        "test_patch": record.test_patch_ref,
        "gold_patch": record.gold_patch_ref,
    }
    if record.validation_ref is not None:
        keys["validation"] = record.validation_ref
    for binary in record.gold_binaries:
        if binary.sha256 is not None:
            keys[f"gold_binary:{binary.path}"] = binary.sha256
    return keys


def stored(catalog: FileCatalog, number: int) -> TaskRecord:
    """The record stored under ``github:acme/payments-core:<number>``, never None."""
    record = catalog.get_record(tid(number))
    assert record is not None
    return record


# --- the store: list_records ----------------------------------------------------------------------


def test_list_records_lists_every_status_in_task_id_order(tmp_path: Path) -> None:
    """`list` with no filter lists every record, `retired` included: retire is not delete."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4823, status=AdmissionStatus.RETIRED, retire_reason="upstream_ref_missing")
        store(catalog, 4822, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)
        store(catalog, 4820, status=AdmissionStatus.REJECTED, rejection_code="gate_failed")
        store(catalog, 4819, status=AdmissionStatus.CANDIDATE, rejection_code=None)
        store(catalog, 4818, status=AdmissionStatus.ORPHANED, rejection_code=None)

        listed = catalog.list_records()

    assert [record.task_id for record in listed] == [
        tid(4818),
        tid(4819),
        tid(4820),
        tid(4821),
        tid(4822),
        tid(4823),
    ]


def test_list_records_filters_by_tenant(tmp_path: Path) -> None:
    """An exact-match tenant filter leaves every other tenant's records out."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4822, tenant="platform")
        store(catalog, 4823, tenant="platform")

        listed = catalog.list_records(RecordFilter(tenant="payments"))

    assert [record.task_id for record in listed] == [tid(4821)]
    assert all(record.tenant == "payments" for record in listed)


def test_list_records_takes_repeated_statuses_as_ors(tmp_path: Path) -> None:
    """`--status admitted --status retired` lists either: ORs live inside the field."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4822, status=AdmissionStatus.RETIRED, retire_reason="owner_request")
        store(catalog, 4823, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)

        both = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED))
        )
        one = catalog.list_records(RecordFilter(statuses=(AdmissionStatus.RETIRED,)))

    assert [record.task_id for record in both] == [tid(4821), tid(4822)]
    assert [record.task_id for record in one] == [tid(4822)]


def test_list_records_takes_repeated_visibilities_as_ors(tmp_path: Path) -> None:
    """`--visibility public --visibility held_out` lists either, and never `private`."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821, visibility="public")
        store(catalog, 4822, visibility="held_out")
        store(catalog, 4823, visibility="private")

        listed = catalog.list_records(RecordFilter(visibilities=("public", "held_out")))

    assert [record.task_id for record in listed] == [tid(4821), tid(4822)]


def test_list_records_filters_by_source(tmp_path: Path) -> None:
    """An exact-match source filter names one source's records only."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        other = make_record("gitlab:acme/docs-site:77", "docs-site", collected_at=COLLECTED)
        catalog.upsert_record(other)

        listed = catalog.list_records(RecordFilter(source_id="docs-site"))

    assert [record.task_id for record in listed] == ["gitlab:acme/docs-site:77"]


def test_list_records_ands_the_filter_fields(tmp_path: Path) -> None:
    """Every given field must match: a record meeting one field but not another stays out."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)  # admitted, payments, private: matches
        store(catalog, 4822, tenant="platform")  # wrong tenant
        store(catalog, 4823, status=AdmissionStatus.RETIRED, retire_reason="owner_request")
        store(catalog, 4824, visibility="public")  # wrong visibility
        store(catalog, 4825, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)

        matches = catalog.list_records(
            RecordFilter(
                tenant="payments",
                statuses=(AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED),
                visibilities=("private", "held_out"),
            )
        )

    assert [record.task_id for record in matches] == [tid(4821), tid(4823)]


# --- the store: retire ----------------------------------------------------------------------------


def test_retire_moves_an_admitted_record_audits_it_and_keeps_every_blob(
    tmp_path: Path,
) -> None:
    """Retire is not delete: the record moves with its reason and date, the audit row
    lands with it, and every blob still reads back and verifies against its ref."""
    clock = FakeClock(COLLECTED)
    with FileCatalog(tmp_path, clock=clock) as catalog:
        record = store_with_blobs(catalog, 4821)

        moved = catalog.retire(
            record.task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT
        )

        assert moved.admission_status is AdmissionStatus.RETIRED
        assert moved.retire_reason == STRIPPED  # the reason is stored stripped
        assert moved.retired_at == RETIRED_AT
        assert moved.collected_at == COLLECTED  # the first collection time is the record's
        assert [entry.task_id for entry in catalog.retirements(record.task_id)] == [record.task_id]
        audit = catalog.retirements(record.task_id)[0]
        assert audit == Retirement(record.task_id, RETIRED_BY, STRIPPED, RETIRED_AT)
        # Nothing left the blob store: every key reads back and hashes to its ref.
        for name, ref in blob_keys(moved).items():
            body = catalog.get_blob(ref)
            assert hashlib.sha256(body).hexdigest() == ref.removeprefix("sha256:"), name
        first_binary = moved.gold_binaries[0]
        assert first_binary.sha256 is not None
        assert catalog.get_blob(first_binary.sha256) == GOLD_BINARY


def test_retired_records_stay_listed_under_their_status(tmp_path: Path) -> None:
    """Retire is not delete: the record stays listed, under `--status retired` and unfiltered."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)
        catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        retired = catalog.list_records(RecordFilter(statuses=(AdmissionStatus.RETIRED,)))

    assert [record.task_id for record in retired] == [task_id]
    assert retired[0].retire_reason == STRIPPED
    assert retired[0].retired_at == RETIRED_AT


@pytest.mark.parametrize(
    ("status", "rejection"),
    [
        (AdmissionStatus.PENDING_REVIEW, None),
        (AdmissionStatus.REJECTED, "gate_failed"),
        (AdmissionStatus.CANDIDATE, None),
        (AdmissionStatus.ORPHANED, None),
    ],
)
def test_only_an_admitted_record_retires_and_a_refusal_writes_nothing(
    tmp_path: Path, status: AdmissionStatus, rejection: str | None
) -> None:
    """`pending_review`, `rejected`, `candidate` and `orphaned` refuse, naming their state."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821, status=status, rejection_code=rejection)

        with pytest.raises(RetireRefused) as excinfo:
            catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert str(excinfo.value) == f"cannot retire {task_id}: it is {status.value}, not admitted"
        unchanged = catalog.get_record(task_id)
        assert unchanged is not None
        assert unchanged.admission_status is status
        assert unchanged.retire_reason is None
        assert catalog.retirements(task_id) == ()


def test_retiring_twice_is_refused_not_a_no_op(tmp_path: Path) -> None:
    """An already-retired record refuses a second retire: the first audit row stands alone."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)
        catalog.retire(task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        with pytest.raises(RetireRefused) as excinfo:
            catalog.retire(task_id, reason="again", retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert str(excinfo.value) == f"cannot retire {task_id}: it is retired, not admitted"
        assert len(catalog.retirements(task_id)) == 1


def test_a_blank_reason_refuses_the_retire(tmp_path: Path) -> None:
    """A reason that survives no strip retires nothing: the audit must say why."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        for blank in ("", "   ", "\n\t "):
            with pytest.raises(RetireRefused, match="say why"):
                catalog.retire(task_id, reason=blank, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_the_store_refuses_a_blank_retired_by(tmp_path: Path) -> None:
    """Pin (mutation M20 backstop): the store's own `require_str` lock on retired_by
    stays. The CLI refuses a blank `--retired-by` first, so only a direct store call
    can reach this second lock — with the guard removed, the blank is stored."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store(catalog, 4821)

        with pytest.raises(ValueError, match="retired_by"):
            catalog.retire(task_id, reason=REASON, retired_by="", retired_at=RETIRED_AT)

        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_retiring_an_unknown_task_id_names_it(tmp_path: Path) -> None:
    """An id with no record is an unknown task, not a refusal: nothing to retire."""
    with FileCatalog(tmp_path) as catalog:
        with pytest.raises(CatalogError) as excinfo:
            catalog.retire(tid(9999), reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

        assert isinstance(excinfo.value, UnknownTask)
        assert "no record is stored" in str(excinfo.value)


# --- the CLI: dispatch, views and exit codes ------------------------------------------------------


def write_config(tmp_path: Path, sources: list[dict[str, object]] | None = None) -> Path:
    """A collector YAML whose catalog is the tmp directory (the catalog commands' --config)."""
    document: dict[str, object] = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "sources": sources or [],
    }
    path = tmp_path / "collector.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def test_the_catalog_commands_are_listed_in_the_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as top:
        main(["--help"])
    assert top.value.code == 0
    assert "catalog" in capsys.readouterr().out

    with pytest.raises(SystemExit) as sub:
        main(["catalog", "--help"])
    assert sub.value.code == 0
    out = capsys.readouterr().out
    for name in ("list", "show", "retire"):
        assert name in out


def test_catalog_without_a_subcommand_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()


def test_catalog_without_a_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "list"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "--config" in out.err


def test_an_unknown_status_value_is_a_usage_error_naming_the_valid_ones(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "list", "--config", str(config), "--status", "admitted!", "--status", "x"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    for value in ("candidate", "pending_review", "admitted", "rejected", "retired", "orphaned"):
        assert value in out.err


def test_an_unknown_visibility_value_is_a_usage_error_naming_the_valid_ones(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "list", "--config", str(config), "--visibility", "secret"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    for value in ("public", "private", "held_out"):
        assert value in out.err


def test_a_broken_config_is_a_config_error_for_the_catalog_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A YAML the loader refuses exits 1 for catalog, as it does for collect and review."""
    config = tmp_path / "collector.yaml"
    config.write_text(
        "schema_version: 1\n"
        "collector_version: 0.1.0\n"
        f"catalog: file://{tmp_path / 'catalog'}\n"
        "sources: [{id: a, provider: github, repo: acme/a, visibility: public, tenant: t,"
        " default_branch: main, issue_tracker: {type: none},"
        " auth: {method: token, token_env: sk-live-0123456789},"
        " environment: {image: img:1, test_cmd: [pytest]}}]\n",
        encoding="utf-8",
    )

    rc = main(["catalog", "list", "--config", str(config)])

    assert rc == 1
    assert "token_env" in capsys.readouterr().err


def test_list_reports_the_records_and_filters_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
        store(catalog, 4822, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)
        store(catalog, 4823, tenant="platform")

    assert main(["catalog", "list", "--config", str(config), "--tenant", "payments"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4821)}  admitted  payments  private" in out
    assert f"{tid(4822)}  pending_review  payments  private" in out
    assert tid(4823) not in out

    assert (
        main(
            [
                "catalog",
                "list",
                "--config",
                str(config),
                "--status",
                "admitted",
                "--status",
                "pending_review",
                "--tenant",
                "payments",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert tid(4821) in out and tid(4822) in out and tid(4823) not in out


def test_list_on_an_empty_catalog_says_so_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)

    assert main(["catalog", "list", "--config", str(config)]) == 0
    assert "no tasks" in capsys.readouterr().out

    assert main(["catalog", "list", "--config", str(config), "--status", "retired"]) == 0
    assert "no tasks" in capsys.readouterr().out


def test_list_json_prints_one_object_per_record_with_stable_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4822, visibility="public")
        store(catalog, 4821)

    assert main(["catalog", "list", "--config", str(config), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 2
    assert [record["task_id"] for record in report["records"]] == [tid(4821), tid(4822)]
    first = report["records"][0]
    assert set(first) == {
        "task_id",
        "source_id",
        "status",
        "tenant",
        "visibility",
        "source_status",
        "difficulty",
        "verification_tier",
        "created_at",
        "collected_at",
        "updated_at",
    }
    assert first["status"] == "admitted"
    assert first["difficulty"] == {"size": "s", "human_bucket": "15_min_1_h"}
    assert first["verification_tier"] is None


def test_list_never_prints_a_statement_or_patch_body(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The listing is metadata only: the blobs' bytes stay in the store, off stdout."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_with_blobs(catalog, 4821)

    assert main(["catalog", "list", "--config", str(config), "--json"]) == 0
    out = capsys.readouterr().out
    assert STATEMENT.decode() not in out
    assert TEST_PATCH.decode().strip() not in out
    assert GOLD_PATCH.decode().strip() not in out
    assert VALIDATION.decode() not in out


def test_show_of_an_unknown_id_exits_1_with_a_clear_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)

    rc = main(["catalog", "show", tid(9999), "--config", str(config)])

    assert rc == 1
    assert f"no record is stored for {tid(9999)}" in capsys.readouterr().err


def test_show_names_the_tests_inside_the_gold_patch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821, inline_tests=("src/refund.py", "src/gateway.py"))

    assert main(["catalog", "show", tid(4821), "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "tests inside the gold patch: src/refund.py, src/gateway.py" in out

    capsys.readouterr()
    assert main(["catalog", "show", tid(4821), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["gates"].get("inline_tests") == ["src/refund.py", "src/gateway.py"]


def test_show_of_a_clean_record_says_the_gold_patch_holds_no_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)

    assert main(["catalog", "show", tid(4821), "--config", str(config)]) == 0
    assert "tests inside the gold patch: -" in capsys.readouterr().out

    capsys.readouterr()
    assert main(["catalog", "show", tid(4821), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["gates"].get("inline_tests") == []


def test_show_json_names_the_gates_verdicts_tier_and_blob_references(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(
            catalog, 4821, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None
        )
        catalog.record_review_verdict(
            record.task_id,
            reviewer="hana",
            verdict="request_changes",
            reasons=("say what changed",),
            decided_at=RETIRED_AT,
        )

    assert main(["catalog", "show", record.task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["task_id"] == record.task_id
    assert view["status"] == "pending_review"  # the verdict below needs a pending item
    assert view["gates"]["g1_oracle"] is True
    assert view["gates"]["leak_flags"] == []
    assert view["verification_tier"] is None
    assert view["retire_reason"] is None
    assert view["verdicts"] == [
        {
            "reviewer": "hana",
            "verdict": "request_changes",
            "reasons": ["say what changed"],
            "pruned_tests": [],
            "decided_at": RETIRED_AT.isoformat(),
        }
    ]
    blobs = view["blobs"]
    assert blobs["problem_statement"] == {
        "ref": record.problem_statement_ref,
        "size": len(STATEMENT),
    }
    assert blobs["test_patch"]["size"] == len(TEST_PATCH)
    assert blobs["gold_patch"]["size"] == len(GOLD_PATCH)
    assert blobs["validation"] == {"ref": record.validation_ref, "size": len(VALIDATION)}
    assert blobs["gold_binaries"] == [
        {
            "path": "assets/logo.png",
            "ref": blob_keys(record)["gold_binary:assets/logo.png"],
            "size": len(GOLD_BINARY),
        }
    ]
    # references, never bodies
    assert STATEMENT.decode() not in json.dumps(view)
    assert TEST_PATCH.decode().strip() not in json.dumps(view)
    assert GOLD_PATCH.decode().strip() not in json.dumps(view)


def test_show_of_a_retired_record_prints_its_retire_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)
        catalog.retire(record.task_id, reason=REASON, retired_by=RETIRED_BY, retired_at=RETIRED_AT)

    assert main(["catalog", "show", record.task_id, "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert f"{record.task_id}: retired, tenant payments, visibility private" in out
    assert f"retire reason: {STRIPPED}" in out

    assert main(["catalog", "show", record.task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["retire_reason"] == STRIPPED
    assert view["retired_at"] == RETIRED_AT.isoformat()
    assert view["retirements"] == [
        {"retired_by": RETIRED_BY, "reason": STRIPPED, "retired_at": RETIRED_AT.isoformat()}
    ]
    assert view["blobs"]["problem_statement"]["size"] == len(STATEMENT)


def test_retire_moves_the_record_and_audits_who_and_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)
        before = blob_keys(record)

    rc = main(
        [
            "catalog",
            "retire",
            record.task_id,
            "--config",
            str(config),
            "--reason",
            "  license change  ",
            "--retired-by",
            "ops",
        ]
    )
    assert rc == 0
    assert f"{record.task_id}: retired" in capsys.readouterr().out

    with FileCatalog(tmp_path / "catalog") as catalog:
        moved = catalog.get_record(record.task_id)
        assert moved is not None
        assert moved.admission_status is AdmissionStatus.RETIRED
        assert moved.retire_reason == "license change"
        assert [
            (entry.retired_by, entry.reason, entry.retired_at)
            for entry in catalog.retirements(record.task_id)
        ] != []
        audit = catalog.retirements(record.task_id)[0]
        assert audit.retired_by == "ops"
        assert audit.reason == "license change"
        # retire is not delete: the blobs survive the CLI path too
        for name, ref in before.items():
            body = catalog.get_blob(ref)
            assert hashlib.sha256(body).hexdigest() == ref.removeprefix("sha256:"), name

    # a second retire is refused, exit 2
    rc = main(
        [
            "catalog",
            "retire",
            record.task_id,
            "--config",
            str(config),
            "--reason",
            "again",
            "--retired-by",
            "ops",
        ]
    )
    assert rc == 2
    assert "not admitted" in capsys.readouterr().err


def test_retire_defaults_to_the_account_running_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path)
    monkeypatch.setattr(getpass, "getuser", lambda: "ops-oncall")
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    assert (
        main(["catalog", "retire", record.task_id, "--config", str(config), "--reason", "stale"])
        == 0
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.retirements(record.task_id)[0].retired_by == "ops-oncall"


@pytest.mark.parametrize("broken", ["keyerror", "oserror", "blank"])
def test_retire_falls_back_to_unknown_when_the_account_is_unavailable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    """`getpass.getuser` raises KeyError for a uid with no passwd entry on Python
    3.11/3.12 (OSError from 3.13) and can come back empty: the audit row then names
    "unknown" instead of the retire crashing or storing a blank."""
    config = write_config(tmp_path)

    def broken_getuser() -> str:
        if broken == "keyerror":
            raise KeyError("getpwuid(): uid not found: 1000")
        if broken == "oserror":
            raise OSError("no passwd entry for this uid")
        return ""

    monkeypatch.setattr(getpass, "getuser", broken_getuser)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    assert (
        main(["catalog", "retire", record.task_id, "--config", str(config), "--reason", "stale"])
        == 0
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.retirements(record.task_id)[0].retired_by == "unknown"


@pytest.mark.parametrize("blank", ["", "   "])
def test_retire_refuses_a_blank_retired_by(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], blank: str
) -> None:
    """A `--retired-by` that survives no strip is refused like a blank reviewer (E8):
    the audit row must name who retired it, so exit 2, one line and nothing written.
    The empty string refuses too — it must not fall back to the OS account."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    rc = main(
        [
            "catalog",
            "retire",
            record.task_id,
            "--config",
            str(config),
            "--reason",
            "license change",
            "--retired-by",
            blank,
        ]
    )

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "retired-by" in captured.err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(record.task_id) == ()


def test_retire_refuses_a_record_that_is_not_admitted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store(catalog, 4821, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)

    rc = main(
        [
            "catalog",
            "retire",
            task_id,
            "--config",
            str(config),
            "--reason",
            "license change",
            "--retired-by",
            "ops",
        ]
    )

    assert rc == 2
    assert "it is pending_review, not admitted" in capsys.readouterr().err


def test_retire_of_an_unknown_id_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)

    rc = main(
        [
            "catalog",
            "retire",
            tid(9999),
            "--config",
            str(config),
            "--reason",
            "license change",
        ]
    )

    assert rc == 1
    assert f"no record is stored for {tid(9999)}" in capsys.readouterr().err


def test_retire_without_a_reason_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store(catalog, 4821)

    with pytest.raises(SystemExit) as excinfo:
        main(["catalog", "retire", task_id, "--config", str(config), "--retired-by", "ops"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "--reason" in out.err


# --- non-UTF-8 argv is refused up front, before any store call (E9-fix) ---------------------------


def test_retire_refuses_a_non_utf8_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """argv bytes no UTF-8 decode could read arrive as surrogate escapes, and sqlite
    cannot bind them: the command refuses one line at exit 2 before the store sees
    the argument, instead of a traceback, and writes nothing."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    rc = main(
        [
            "catalog",
            "retire",
            record.task_id,
            "--config",
            str(config),
            "--reason",
            os.fsdecode(b"bad\xffbytes"),
        ]
    )

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "UTF-8" in captured.err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(record.task_id) == ()


def test_retire_refuses_a_non_utf8_retired_by(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--retired-by` carrying surrogate escapes is refused at exit 2, one line,
    before the store call: the audit row it would land in cannot hold the bytes."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    rc = main(
        [
            "catalog",
            "retire",
            record.task_id,
            "--config",
            str(config),
            "--reason",
            "license change",
            "--retired-by",
            os.fsdecode(b"b\xff"),
        ]
    )

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "UTF-8" in captured.err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(record.task_id) == ()


def test_retire_refuses_a_non_utf8_task_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A TASK_ID carrying surrogate escapes is refused at exit 2, one line, before
    the store looks the id up — the lookup itself is what cannot bind the bytes."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)

    rc = main(
        [
            "catalog",
            "retire",
            os.fsdecode(b"github:acme/payments-core:4821\xff"),
            "--config",
            str(config),
            "--reason",
            "license change",
        ]
    )

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "UTF-8" in captured.err
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert stored(catalog, 4821).admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(tid(4821)) == ()


@pytest.mark.parametrize("flag", ["--source", "--tenant"])
def test_list_refuses_a_non_utf8_string_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    """A `--source` or `--tenant` value carrying surrogate escapes is refused with one
    clean line at exit 2, before the query: no traceback and nothing listed."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)

    rc = main(["catalog", "list", "--config", str(config), flag, os.fsdecode(b"acme\xff")])

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "UTF-8" in captured.err
    assert captured.out == ""


def test_show_refuses_a_non_utf8_task_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `show` id carrying surrogate escapes is refused with one clean line at exit
    2, before the lookup that would bind the bytes."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)

    rc = main(["catalog", "show", os.fsdecode(b"task\xff"), "--config", str(config)])

    assert rc == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "UTF-8" in captured.err
    assert captured.out == ""


# --- the retire's free text is scrubbed of credential values (E9-fix) -----------------------------

FAKE_TOKEN = "ghp_CANARYcanaryCANARYcanary0123456789"


def _token_config(tmp_path: Path) -> Path:
    """A collector YAML whose one source resolves ASSAY_REVIEW_TOKEN: the variable the
    retire's free text is scrubbed against, the way a review verdict's is (E8)."""
    return write_config(
        tmp_path,
        sources=[
            source_entry(
                "a",
                "acme/payments-core",
                auth={"method": "token", "token_env": "ASSAY_REVIEW_TOKEN"},
            )
        ],
    )


@pytest.mark.parametrize("field", ["reason", "retired-by"])
def test_a_credential_in_the_retire_text_is_stored_scrubbed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    """The retire's free text runs through the E8 scrubber before the store sees it:
    a credential pasted into the reason or `--retired-by` reaches the record JSON,
    the retirements row, `catalog show` and its JSON only scrubbed."""
    monkeypatch.setenv("ASSAY_REVIEW_TOKEN", FAKE_TOKEN)
    config = _token_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    reason = f"license change; leaked {FAKE_TOKEN}" if field == "reason" else "license change"
    by = f"ops-{FAKE_TOKEN}" if field == "retired-by" else "ops"
    assert (
        main(
            [
                "catalog",
                "retire",
                record.task_id,
                "--config",
                str(config),
                "--reason",
                reason,
                "--retired-by",
                by,
            ]
        )
        == 0
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        moved = catalog.get_record(record.task_id)
        assert moved is not None
        (audit,) = catalog.retirements(record.task_id)
    if field == "reason":
        assert moved.retire_reason == "license change; leaked ***"
    else:
        assert audit.retired_by == "ops-***"
    stored_text = f"{moved.retire_reason}\x00{audit.reason}\x00{audit.retired_by}"
    assert FAKE_TOKEN not in stored_text

    capsys.readouterr()
    assert main(["catalog", "show", record.task_id, "--config", str(config), "--json"]) == 0
    assert FAKE_TOKEN not in capsys.readouterr().out
    assert main(["catalog", "show", record.task_id, "--config", str(config)]) == 0
    assert FAKE_TOKEN not in capsys.readouterr().out

    blob = b"".join(p.read_bytes() for p in (tmp_path / "catalog").rglob("*") if p.is_file())
    assert FAKE_TOKEN.encode("utf-8") not in blob


def test_list_records_ands_the_sql_fields_status_and_source(tmp_path: Path) -> None:
    """Pin (mutation backstop): status and source are both SQL clauses, so their AND is
    visible only when a filter names both — a record of another source that matches the
    status must stay out, and so must a record of the source in another status."""
    with FileCatalog(tmp_path) as catalog:
        store(catalog, 4821)
        store(catalog, 4822, status=AdmissionStatus.PENDING_REVIEW, rejection_code=None)
        other = make_record("gitlab:acme/docs-site:77", "docs-site", collected_at=COLLECTED)
        catalog.upsert_record(other)

        matches = catalog.list_records(
            RecordFilter(statuses=(AdmissionStatus.ADMITTED,), source_id="docs-site")
        )
        both = catalog.list_records(
            RecordFilter(
                statuses=(AdmissionStatus.ADMITTED, AdmissionStatus.PENDING_REVIEW),
                source_id="payments-core",
            )
        )

    assert [record.task_id for record in matches] == ["gitlab:acme/docs-site:77"]
    assert [record.task_id for record in both] == [tid(4821), tid(4822)]


def test_retirements_answers_only_the_task_they_name(tmp_path: Path) -> None:
    """Pin (mutation backstop): the audit read is per task — one task's rows are not
    another's, so a refusal or a tally for A cannot be answered from B's rows."""
    with FileCatalog(tmp_path) as catalog:
        first = store(catalog, 4821)
        second = store(catalog, 4822, tenant="platform")
        catalog.retire(first, reason="license change", retired_by="ops", retired_at=RETIRED_AT)
        catalog.retire(
            second, reason="upstream_ref_missing", retired_by="revalidate", retired_at=RETIRED_AT
        )

        assert catalog.retirements(first) == (
            Retirement(first, "ops", "license change", RETIRED_AT),
        )
        assert catalog.retirements(second) == (
            Retirement(second, "revalidate", "upstream_ref_missing", RETIRED_AT),
        )
        # a third id, never retired, has no rows to answer with
        assert catalog.retirements(tid(9999)) == ()


# --- pins: every list filter survives the trip through argparse -----------------------------------


def test_list_status_selects_by_status_through_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pin (mutants C01, M01): `--status` reaches the query through argparse. Two
    records of one source, tenant and visibility that differ only in status — one
    admitted, one retired — list separately under `--status retired`/`--status
    admitted`, each excluding the other; no other filter masks the answer."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
        store(catalog, 4822)
        catalog.retire(tid(4822), reason="license change", retired_by="ops", retired_at=RETIRED_AT)

    assert main(["catalog", "list", "--config", str(config), "--status", "retired"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4822)}  retired  payments  private" in out
    assert tid(4821) not in out

    assert main(["catalog", "list", "--config", str(config), "--status", "admitted"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4821)}  admitted  payments  private" in out
    assert tid(4822) not in out


def test_list_source_selects_by_source_through_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pin (mutant K03): `--source` reaches the query through argparse. Two records
    that share tenant and visibility and differ only in their source id list apart,
    both directions; no other filter masks the answer."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
        catalog.upsert_record(
            make_record("gitlab:acme/docs-site:4823", "docs-site", collected_at=COLLECTED)
        )

    assert main(["catalog", "list", "--config", str(config), "--source", "docs-site"]) == 0
    out = capsys.readouterr().out
    assert "gitlab:acme/docs-site:4823  admitted  payments  private" in out
    assert tid(4821) not in out

    assert main(["catalog", "list", "--config", str(config), "--source", "payments-core"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4821)}  admitted  payments  private" in out
    assert "gitlab:acme/docs-site:4823" not in out


def test_list_visibility_selects_by_visibility_through_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pin (mutant K05): `--visibility` reaches the query through argparse. Two
    admitted records of one source and tenant that differ only in visibility list
    apart, both directions; no other filter masks the answer."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
        store(catalog, 4822, visibility="public")

    assert main(["catalog", "list", "--config", str(config), "--visibility", "public"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4822)}  admitted  payments  public" in out
    assert tid(4821) not in out

    assert main(["catalog", "list", "--config", str(config), "--visibility", "private"]) == 0
    out = capsys.readouterr().out
    assert f"{tid(4821)}  admitted  payments  private" in out
    assert tid(4822) not in out
