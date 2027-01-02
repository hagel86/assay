"""The ``assay catalog`` commands (COLLECTOR section 10): list, show and retire (E9).

``list`` answers catalog queries — metadata only, never statement text, patches or
blob bodies. ``show`` prints one record's metadata, gates, verdicts and blob
references (ids and sizes, not bodies). ``show-decision`` prints why a pull earned
no record and, asked for, what each of its test runs printed (section 5.5).
``retire`` moves an admitted record to
``retired`` with a reason that survives a strip and one audit row, and keeps every
blob: retired is not deleted (COLLECTOR section 11).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from assay.catalog.blobs import BlobStoreError
from assay.catalog.decisions import decision_view, print_decision, runs_shown
from assay.catalog.errors import RetireRefused
from assay.catalog.records import (
    AdmissionStatus,
    RecordFilter,
    Retirement,
    ReviewVerdict,
    TaskRecord,
)
from assay.catalog.store import FileCatalog
from assay.config.redact import scrub
from assay.config.schema import VISIBILITIES, CollectorConfig
from assay.review.queue import _secrets


def _catalog_root(config: CollectorConfig) -> Path:
    """The local directory the config's ``file://`` catalog URI names."""
    return Path(urlsplit(config.catalog).path)


def _round_trips_utf8(value: str) -> bool:
    """False for argv text carrying surrogate escapes — bytes no UTF-8 decode could
    read. SQLite cannot bind such a string, so every catalog command refuses it up
    front, before the store can see the argument."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _status_value(value: str) -> AdmissionStatus:
    """One ``--status`` value; an unknown one is a usage error naming the valid values."""
    try:
        return AdmissionStatus(value)
    except ValueError:
        known = ", ".join(status.value for status in AdmissionStatus)
        raise argparse.ArgumentTypeError(f"unknown status {value!r} (valid: {known})") from None


def _visibility_value(value: str) -> str:
    """One ``--visibility`` value; an unknown one is a usage error naming the valid values."""
    if value not in VISIBILITIES:
        raise argparse.ArgumentTypeError(
            f"unknown visibility {value!r} (valid: {', '.join(VISIBILITIES)})"
        )
    return value


def _tier(record: TaskRecord) -> str | None:
    return None if record.verification_tier is None else record.verification_tier.value


def record_summary(record: TaskRecord) -> dict[str, object]:
    """The metadata one ``catalog list`` object carries: identity and state, no bodies."""
    return {
        "task_id": record.task_id,
        "source_id": record.source.source_id,
        "status": record.admission_status.value,
        "tenant": record.tenant,
        "visibility": record.visibility,
        "source_status": record.source_status,
        "difficulty": {
            "size": record.difficulty.size,
            "human_bucket": record.difficulty.human_bucket,
        },
        "verification_tier": _tier(record),
        "created_at": record.source.created_at.isoformat(),
        "collected_at": record.collected_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }


def _blob_ref(catalog: FileCatalog, ref: str | None) -> dict[str, str | int | None] | None:
    """A blob reference as ``show`` prints it: the id and the byte size, never the body.

    A record whose blob is gone (``orphaned``, or a damaged store) still shows the
    dangling ref; only the size reads None.
    """
    if ref is None:
        return None
    try:
        return {"ref": ref, "size": len(catalog.get_blob(ref))}
    except BlobStoreError:
        return {"ref": ref, "size": None}


def _verdicts_view(verdicts: Sequence[ReviewVerdict]) -> list[dict[str, object]]:
    return [
        {
            "reviewer": verdict.reviewer,
            "verdict": verdict.verdict,
            "reasons": list(verdict.reasons),
            "pruned_tests": list(verdict.pruned_tests),
            "decided_at": verdict.decided_at.isoformat(),
        }
        for verdict in verdicts
    ]


def _retirements_view(retirements: Sequence[Retirement]) -> list[dict[str, object]]:
    return [
        {
            "retired_by": entry.retired_by,
            "reason": entry.reason,
            "retired_at": entry.retired_at.isoformat(),
        }
        for entry in retirements
    ]


def record_view(catalog: FileCatalog, record: TaskRecord) -> dict[str, object]:
    """What ``catalog show`` prints: the record's metadata, gates, verdicts and refs."""
    return {
        "task_id": record.task_id,
        "content_hash": record.content_hash,
        "source_id": record.source.source_id,
        "status": record.admission_status.value,
        "rejection_code": record.rejection_code,
        "tenant": record.tenant,
        "visibility": record.visibility,
        "source_status": record.source_status,
        "data_classification": record.data_classification,
        "source": {
            "provider": record.source.provider,
            "host": record.source.host,
            "owner": record.source.owner,
            "repo": record.source.repo,
            "pull_id": record.source.pull_id,
            "base_commit": record.source.base_commit,
            "merge_commit": record.source.merge_commit,
            "created_at": record.source.created_at.isoformat(),
            "merged_at": record.source.merged_at.isoformat(),
            "first_commit_at": (
                None
                if record.source.first_commit_at is None
                else record.source.first_commit_at.isoformat()
            ),
        },
        "tracker": {
            "kind": record.tracker.kind,
            "host": record.tracker.host,
            "ticket_id": record.tracker.ticket_id,
            "ticket_created_at": (
                None
                if record.tracker.ticket_created_at is None
                else record.tracker.ticket_created_at.isoformat()
            ),
            "statement_source": record.tracker.statement_source,
        },
        "environment": {
            "environment_id": record.environment.environment_id,
            "image_digest": record.environment.image_digest,
            "dockerfile_ref": record.environment.dockerfile_ref,
            "test_cmd": list(record.environment.test_cmd),
            "log_parser": record.environment.log_parser,
            "setup": list(record.environment.setup),
            "lock_digest": record.environment.lock_digest,
            "mirror_prefix": record.environment.mirror_prefix,
        },
        "gates": {
            "inline_tests": list(record.inline_tests),
            "g1_oracle": record.gates.g1_oracle,
            "g2_pre_fix_failure": record.gates.g2_pre_fix_failure,
            "g3_flake_runs": record.gates.g3_flake_runs,
            "g4_exploit": record.gates.g4_exploit,
            "leak_flags": list(record.gates.leak_flags),
            "redactions": record.gates.redactions,
        },
        "difficulty": {
            "size": record.difficulty.size,
            "human_bucket": record.difficulty.human_bucket,
            "human_minutes": record.difficulty.human_minutes,
            "human_origin": record.difficulty.human_origin,
        },
        "fail_to_pass": list(record.fail_to_pass),
        "pass_to_pass": list(record.pass_to_pass),
        "flake_pruned": record.flake_pruned,
        "flake_pruned_tests": list(record.flake_pruned_tests),
        "excused_tests": [
            {"test_id": one.test_id, "package": one.package} for one in record.excused_tests
        ],
        "review_pruned_tests": list(record.review_pruned_tests),
        "verification_tier": _tier(record),
        "requirements_brief": record.requirements_brief,
        "retire_reason": record.retire_reason,
        "retired_at": None if record.retired_at is None else record.retired_at.isoformat(),
        "blobs": {
            "problem_statement": _blob_ref(catalog, record.problem_statement_ref),
            "hints": _blob_ref(catalog, record.hints_ref),
            "test_patch": _blob_ref(catalog, record.test_patch_ref),
            "gold_patch": _blob_ref(catalog, record.gold_patch_ref),
            "validation": _blob_ref(catalog, record.validation_ref),
            "gold_binaries": [
                {"path": binary.path, "ref": binary.sha256, "size": binary.size}
                for binary in record.gold_binaries
            ],
            "frozen_lock": _blob_ref(catalog, record.environment.frozen_lock_ref),
        },
        "collector_version": record.collector_version,
        "config_hash": record.config_hash,
        "canary_id": record.canary_id,
        "watermark": {
            "last_merged_at": (
                None
                if record.watermark.last_merged_at is None
                else record.watermark.last_merged_at.isoformat()
            ),
            "last_pull_number": record.watermark.last_pull_number,
        },
        "flake_runs": record.flake_runs,
        "collected_at": record.collected_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
        "verdicts": _verdicts_view(catalog.review_verdicts(record.task_id)),
        "retirements": _retirements_view(catalog.retirements(record.task_id)),
    }


def run_list(
    config: CollectorConfig,
    *,
    tenant: str | None = None,
    statuses: Sequence[AdmissionStatus] = (),
    visibilities: Sequence[str] = (),
    source_id: str | None = None,
    as_json: bool = False,
) -> int:
    """``assay catalog list``: the records matching the filters, task-id order (E9)."""
    for flag, value in (("--tenant", tenant), ("--source", source_id)):
        if value is not None and not _round_trips_utf8(value):
            print(f"assay: catalog list: {flag} {ascii(value)} is not UTF-8 text", file=sys.stderr)
            return 2
    record_filter = RecordFilter(
        tenant=tenant,
        statuses=tuple(statuses),
        visibilities=tuple(visibilities),
        source_id=source_id,
    )
    with FileCatalog(_catalog_root(config)) as catalog:
        records = catalog.list_records(record_filter)
    if as_json:
        views = [record_summary(record) for record in records]
        print(json.dumps({"records": views, "count": len(views)}, sort_keys=True))
    else:
        if not records:
            print("no tasks")
        for record in records:
            print(
                f"{record.task_id}  {record.admission_status.value}"
                f"  {record.tenant}  {record.visibility}"
            )
    return 0


def _blobs_line(catalog: FileCatalog, record: TaskRecord) -> str:
    """The ``show`` line naming each blob by id and size — no body is ever printed."""
    named: tuple[tuple[str, str | None], ...] = (
        ("statement", record.problem_statement_ref),
        ("test_patch", record.test_patch_ref),
        ("gold_patch", record.gold_patch_ref),
        ("validation", record.validation_ref),
        ("frozen_lock", record.environment.frozen_lock_ref),
    )
    parts = []
    for name, ref in named:
        shown = _blob_ref(catalog, ref)
        if shown is not None:
            parts.append(f"{name} {shown['ref']} ({shown['size']} B)")
    return "blobs: " + ", ".join(parts)


def run_show(
    config: CollectorConfig, task_id: str, *, as_json: bool = False, frozen_lock: bool = False
) -> int:
    """``assay catalog show TASK_ID``: one record's metadata, gates and refs (E9).

    ``--frozen-lock`` prints the text of the record's frozen lockfile blob (COLLECTOR
    5.4, freeze and mirror), ``none`` where the record keeps none; a record the store
    does not hold is the refusal ``show`` already gives, and so is a blob that is gone.
    ``--json`` beside ``--frozen-lock`` is refused: one prints the record's view, the
    other the lock's text, and neither is the other."""
    if as_json and frozen_lock:
        print(
            "assay: catalog show: --frozen-lock prints the lock's text and takes no --json",
            file=sys.stderr,
        )
        return 2
    if not _round_trips_utf8(task_id):
        print(f"assay: catalog show: task id {ascii(task_id)} is not UTF-8 text", file=sys.stderr)
        return 2
    with FileCatalog(_catalog_root(config)) as catalog:
        record = catalog.get_record(task_id)
        if record is None:
            print(f"assay: no record is stored for {task_id}", file=sys.stderr)
            return 1
        if frozen_lock:
            if record.environment.frozen_lock_ref is None:
                print("none")
                return 0
            try:
                body = catalog.get_blob(record.environment.frozen_lock_ref)
            except BlobStoreError as error:
                print(
                    f"assay: the frozen lock of {task_id} cannot be read ({error})",
                    file=sys.stderr,
                )
                return 1
            print(body.decode("utf-8", "replace"), end="" if body.endswith(b"\n") else "\n")
            return 0
        view = record_view(catalog, record)
        gates = record.gates
        lines = [
            (
                f"{record.task_id}: {record.admission_status.value},"
                f" tenant {record.tenant}, visibility {record.visibility}"
            ),
            (
                f"gates: g1 {gates.g1_oracle}, g2 {gates.g2_pre_fix_failure},"
                f" g3 {gates.g3_flake_runs}, g4 {gates.g4_exploit},"
                f" leak flags {', '.join(gates.leak_flags) or '-'}"
            ),
            f"tests inside the gold patch: {', '.join(record.inline_tests) or '-'}",
            (
                f"fail_to_pass: {len(record.fail_to_pass)} test(s),"
                f" pass_to_pass: {len(record.pass_to_pass)} test(s)"
            ),
            f"verification_tier: {_tier(record) or '-'}",
        ]
        if record.retire_reason is not None:
            lines.append(f"retire reason: {record.retire_reason}")
        lines.append(_blobs_line(catalog, record))
        lines.append(f"verdicts: {len(catalog.review_verdicts(task_id))}")
    if as_json:
        print(json.dumps(view, sort_keys=True))
    else:
        for line in lines:
            print(line)
    return 0


def run_show_decision(
    config: CollectorConfig,
    task_id: str,
    *,
    state: str | None = None,
    run: int | None = None,
    log: bool = False,
    as_json: bool = False,
) -> int:
    """``assay catalog show-decision TASK_ID``: why a pull earned no record, and the test
    runs made before it was refused — of state ``state``, run ``run`` — with what each
    printed when ``log`` is set."""
    if not _round_trips_utf8(task_id):
        print(
            f"assay: catalog show-decision: task id {ascii(task_id)} is not UTF-8 text",
            file=sys.stderr,
        )
        return 2
    with FileCatalog(_catalog_root(config)) as catalog:
        decision = catalog.get_decision(task_id)
        if decision is None:
            print(f"assay: no decision is stored for {task_id}", file=sys.stderr)
            return 1
        shown = runs_shown(decision, state, run)
        if not shown and (state is not None or run is not None):
            print(f"assay: {_nothing_kept(task_id, state, run)}", file=sys.stderr)
            return 1
        view = decision_view(catalog, decision, state=state, run=run, log=log)
    print_decision(view, as_json=as_json, log=log)
    return 0


def _nothing_kept(task_id: str, state: str | None, run: int | None) -> str:
    """Why a filter on a decision's runs matched none of them."""
    if state is not None and run is not None:
        return f"no run {run} of state {state} is kept for {task_id}"
    if state is not None:
        return f"no run of state {state} is kept for {task_id}"
    return f"no run {run} is kept for {task_id}"


def _default_retired_by() -> str:
    """Who retires when ``--retired-by`` is not given: the account running the command."""
    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        # KeyError for a uid with no passwd entry on 3.11/3.12; OSError from 3.13.
        return "unknown"
    return user if user.strip() else "unknown"


def run_retire(
    config: CollectorConfig, task_id: str, *, reason: str, retired_by: str | None
) -> int:
    """``assay catalog retire TASK_ID --reason TEXT``: retire, keeping every blob (E9)."""
    for what, value in (("task id", task_id), ("--reason", reason), ("--retired-by", retired_by)):
        if not _round_trips_utf8(value or ""):
            # ascii(), never the value itself: the escapes must survive a stderr whose
            # encoding is strict, and a surrogate in the message would crash the print.
            raise RetireRefused(f"{what} {ascii(value)} is not UTF-8 text, so nothing is retired")
    # The free text is scrubbed of the config's resolved credentials before the store
    # sees it — before the blank check inside retire, too — the way a review verdict's
    # reason and brief are (E8): a pasted key must reach no record, audit row or show.
    secrets = _secrets(config, os.environ)
    reason = scrub(reason, secrets)
    if retired_by is not None and retired_by.strip() == "":
        # E8's reviewer rule: an audit row that names no one is not an audit. The
        # empty string refuses too — it must not fall back to the OS account.
        raise RetireRefused(
            f"cannot retire {task_id}: say who retired it, in a --retired-by that survives a strip"
        )
    by = scrub(retired_by if retired_by else _default_retired_by(), secrets)
    with FileCatalog(_catalog_root(config)) as catalog:
        record = catalog.retire(task_id, reason=reason, retired_by=by, retired_at=datetime.now(UTC))
    print(f"{record.task_id}: retired")
    return 0


__all__ = [
    "record_summary",
    "record_view",
    "run_list",
    "run_retire",
    "run_show",
]
