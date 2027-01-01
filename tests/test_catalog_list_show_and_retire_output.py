"""What `assay catalog list`, `show` and `retire` print and refuse, line by line (E9).

The commands are driven the way a user drives them (`assay.cli.main` over a tmp
catalog named by a collector YAML, `capsys` on) or through `run_list`,
`run_show` and `run_retire` with the loaded config, and the printed lines are
asserted exactly: the plain listing's four columns in task-id order, `no tasks`
on an empty catalog, the JSON bytes with their keys sorted, `show`'s gates,
verification tier and blob line naming every blob by ref and size, the retire's
one printed line — and the non-UTF-8 argv refusals, each with its exact message,
naming the flag and the escaped value, writing nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from test_catalog_cli import (
    GOLD_PATCH,
    STATEMENT,
    TEST_PATCH,
    VALIDATION,
    store,
    store_with_blobs,
    tid,
    write_config,
)

from assay.catalog.cli import run_list, run_retire, run_show
from assay.catalog.errors import RetireRefused
from assay.catalog.records import AdmissionStatus, GateResults, TaskRecord, VerificationTier
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.config import load_config

COLLECTED_AT = "2026-11-17T06:00:00+00:00"


def _show_block(record: TaskRecord) -> str:
    """The exact plain text `catalog show` prints for an admitted record with its
    four blobs, no leak flags, no tier and no verdicts."""
    assert record.problem_statement_ref is not None and record.validation_ref is not None
    return (
        f"{record.task_id}: admitted, tenant payments, visibility private\n"
        "gates: g1 True, g2 True, g3 3, g4 not_run, leak flags -\n"
        "tests inside the gold patch: -\n"
        "fail_to_pass: 1 test(s), pass_to_pass: 1 test(s)\n"
        "verification_tier: -\n"
        f"blobs: statement {record.problem_statement_ref} ({len(STATEMENT)} B),"
        f" test_patch {record.test_patch_ref} ({len(TEST_PATCH)} B),"
        f" gold_patch {record.gold_patch_ref} ({len(GOLD_PATCH)} B),"
        f" validation {record.validation_ref} ({len(VALIDATION)} B)\n"
        "verdicts: 0\n"
    )


# --- catalog list: the plain listing --------------------------------------------------------------


def test_the_plain_listing_prints_one_line_per_record_in_task_id_order_with_every_column(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two records differing in every column of the plain listing — task id,
    status, tenant, visibility — list one line each, in task-id order."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(
            catalog,
            4823,
            status=AdmissionStatus.RETIRED,
            retire_reason="owner_request",
            tenant="platform",
            visibility="held_out",
        )
        store(catalog, 4821)

    assert main(["catalog", "list", "--config", str(config_path)]) == 0
    out = capsys.readouterr().out
    assert out == (
        f"{tid(4821)}  admitted  payments  private\n{tid(4823)}  retired  platform  held_out\n"
    ), out


def test_list_on_an_empty_catalog_prints_exactly_no_tasks_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty catalog, unfiltered or filtered, prints the one word and nothing else."""
    config_path = write_config(tmp_path)

    assert main(["catalog", "list", "--config", str(config_path)]) == 0
    assert capsys.readouterr().out == "no tasks\n"

    assert main(["catalog", "list", "--config", str(config_path), "--status", "orphaned"]) == 0
    assert capsys.readouterr().out == "no tasks\n"


def test_the_tenant_filter_keeps_the_matching_record_and_drops_the_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--tenant platform` lists only that tenant's line, exactly, and the other
    record's line is not printed at all."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
        store(catalog, 4822, tenant="platform")

    assert main(["catalog", "list", "--config", str(config_path), "--tenant", "platform"]) == 0
    out = capsys.readouterr().out
    assert out == f"{tid(4822)}  admitted  platform  private\n", out


def test_run_list_prints_the_plain_lines_when_the_json_flag_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run_list` called directly, with no `as_json` argument, prints the plain
    listing, not JSON: the flag's default is off."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821)
    config = load_config(config_path)

    assert run_list(config) == 0
    out = capsys.readouterr().out
    assert out == f"{tid(4821)}  admitted  payments  private\n", out


# --- catalog list: the JSON report ----------------------------------------------------------------


def test_list_json_prints_the_records_with_sorted_keys_and_each_records_tier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The JSON report carries each record's summary — the tier included, `auto`
    for the machine path and None for a record without one — and its printed
    bytes are exactly the sorted form: `count` before `records`, keys inside out."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(catalog, 4821, verification_tier=VerificationTier.AUTO)
        store(catalog, 4822, visibility="held_out")

    assert main(["catalog", "list", "--config", str(config_path), "--json"]) == 0
    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert report["count"] == 2, printed
    first, second = report["records"]
    assert first == {
        "task_id": tid(4821),
        "source_id": "payments-core",
        "status": "admitted",
        "tenant": "payments",
        "visibility": "private",
        "source_status": "active",
        "difficulty": {"size": "s", "human_bucket": "15_min_1_h"},
        "verification_tier": "auto",
        "created_at": "2026-11-14T09:12:00+00:00",
        "collected_at": COLLECTED_AT,
        "updated_at": COLLECTED_AT,
    }, printed
    assert second["task_id"] == tid(4822), printed
    assert second["visibility"] == "held_out", printed
    assert second["verification_tier"] is None, printed
    assert printed == json.dumps(report, sort_keys=True) + "\n", printed


# --- catalog list: the non-UTF-8 argv refusals ----------------------------------------------------


def test_list_refuses_a_non_utf8_tenant_naming_the_flag_the_value_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--tenant` carrying surrogate escapes is refused at exit 2 with one line
    naming the flag and the escaped value; stdout stays empty."""
    config_path = write_config(tmp_path)
    tenant = os.fsdecode(b"acme\xff")

    rc = main(["catalog", "list", "--config", str(config_path), "--tenant", tenant])

    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == "", captured.out
    assert captured.err == (f"assay: catalog list: --tenant {ascii(tenant)} is not UTF-8 text\n"), (
        captured.err
    )


def test_list_refuses_a_non_utf8_source_naming_the_flag_the_value_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--source` carrying surrogate escapes is refused at exit 2 with one line
    naming the flag and the escaped value; stdout stays empty."""
    config_path = write_config(tmp_path)
    source = os.fsdecode(b"docs\xff")

    rc = main(["catalog", "list", "--config", str(config_path), "--source", source])

    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == "", captured.out
    assert captured.err == (f"assay: catalog list: --source {ascii(source)} is not UTF-8 text\n"), (
        captured.err
    )


# --- catalog show: the plain lines ----------------------------------------------------------------


def test_show_prints_the_gates_the_tier_and_every_blob_by_ref_and_size(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`catalog show` prints exactly six lines: the header, the gates (no leak
    flags reads `-`), the two test counts, the tier (`-` when none), the blobs
    line naming statement, test_patch, gold_patch and validation each by ref and
    byte size, and the verdict tally."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    assert main(["catalog", "show", record.task_id, "--config", str(config_path)]) == 0
    out = capsys.readouterr().out
    assert out == _show_block(record), out


def test_show_prints_the_leak_flags_and_the_verification_tier_a_tiered_record_carries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record with leak flags names them all, joined by a comma and a space, and
    a record with a verification tier names its value, not `-`."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store(
            catalog,
            4821,
            gates=GateResults(
                g1_oracle=True,
                g2_pre_fix_failure=True,
                g3_flake_runs=3,
                g4_exploit="not_run",
                leak_flags=("secrets_seen", "third_party"),
                redactions=1,
            ),
            verification_tier=VerificationTier.REVIEWED,
        )

    assert main(["catalog", "show", tid(4821), "--config", str(config_path)]) == 0
    out = capsys.readouterr().out
    assert (
        "gates: g1 True, g2 True, g3 3, g4 not_run, leak flags secrets_seen, third_party\n"
    ) in out, out
    assert "verification_tier: reviewed\n" in out, out


def test_run_show_prints_the_plain_lines_when_the_json_flag_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run_show` called directly, with no `as_json` argument, prints the plain
    lines, not JSON: the flag's default is off."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)
    config = load_config(config_path)

    assert run_show(config, record.task_id) == 0
    out = capsys.readouterr().out
    assert out == _show_block(record), out


def test_show_refuses_a_non_utf8_task_id_naming_it_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `show` id carrying surrogate escapes is refused at exit 2 with one line
    naming the escaped id; stdout stays empty."""
    config_path = write_config(tmp_path)
    task_id = os.fsdecode(b"github:acme/payments-core:4821\xff")

    rc = main(["catalog", "show", task_id, "--config", str(config_path)])

    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == "", captured.out
    assert captured.err == (f"assay: catalog show: task id {ascii(task_id)} is not UTF-8 text\n"), (
        captured.err
    )


# --- catalog show: the JSON view ------------------------------------------------------------------


def test_show_json_prints_the_view_with_sorted_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The JSON view carries the record's blob refs with their sizes, and its
    printed bytes are exactly the sorted form of the view, first key to last."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = store_with_blobs(catalog, 4821)

    assert main(["catalog", "show", record.task_id, "--config", str(config_path), "--json"]) == 0
    printed = capsys.readouterr().out
    view = json.loads(printed)
    assert view["task_id"] == record.task_id, printed
    assert view["verification_tier"] is None, printed
    assert view["blobs"]["validation"] == {
        "ref": record.validation_ref,
        "size": len(VALIDATION),
    }, printed
    assert printed == json.dumps(view, sort_keys=True) + "\n", printed


# --- catalog retire: the printed line and the refusals --------------------------------------------


def test_retire_prints_the_record_retired_line_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A retire that goes through prints exactly one line, the id and `retired`,
    at exit 0."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store(catalog, 4821)

    rc = main(
        [
            "catalog",
            "retire",
            task_id,
            "--config",
            str(config_path),
            "--reason",
            "license change",
            "--retired-by",
            "ops",
        ]
    )

    assert rc == 0
    assert capsys.readouterr().out == f"{task_id}: retired\n"


def test_retire_refuses_a_non_utf8_task_id_naming_it_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A task id carrying surrogate escapes raises the refusal naming `task id`
    and the escaped id, before anything is written: the stored record stays
    admitted with no audit row, and nothing is printed."""
    config_path = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store(catalog, 4821)
    config = load_config(config_path)
    broken = os.fsdecode(b"github:acme/payments-core:4821\xff")

    with pytest.raises(RetireRefused) as excinfo:
        run_retire(config, broken, reason="license change", retired_by="ops")

    assert str(excinfo.value) == (
        f"task id {ascii(broken)} is not UTF-8 text, so nothing is retired"
    ), str(excinfo.value)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "", captured
    with FileCatalog(tmp_path / "catalog") as catalog:
        stored = catalog.get_record(task_id)
        assert stored is not None
        assert stored.admission_status is AdmissionStatus.ADMITTED
        assert catalog.retirements(task_id) == ()


def test_retire_refuses_a_non_utf8_reason_naming_the_flag(
    tmp_path: Path,
) -> None:
    """A `--reason` carrying surrogate escapes raises the refusal naming the
    flag and the escaped value — and the refusal names no store error, for it
    fires before the id is even looked up."""
    config = load_config(write_config(tmp_path))
    reason = os.fsdecode(b"license\xffchange")

    with pytest.raises(RetireRefused) as excinfo:
        run_retire(config, tid(9999), reason=reason, retired_by="ops")

    assert str(excinfo.value) == (
        f"--reason {ascii(reason)} is not UTF-8 text, so nothing is retired"
    ), str(excinfo.value)


def test_retire_refuses_a_non_utf8_retired_by_naming_the_flag(
    tmp_path: Path,
) -> None:
    """A `--retired-by` carrying surrogate escapes raises the refusal naming the
    flag and the escaped value, before the store sees any of the arguments."""
    config = load_config(write_config(tmp_path))
    retired_by = os.fsdecode(b"op\xffs")

    with pytest.raises(RetireRefused) as excinfo:
        run_retire(config, tid(9999), reason="license change", retired_by=retired_by)

    assert str(excinfo.value) == (
        f"--retired-by {ascii(retired_by)} is not UTF-8 text, so nothing is retired"
    ), str(excinfo.value)
