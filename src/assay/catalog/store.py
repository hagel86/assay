"""File-backed catalog store (PLAN T04): a SQLite database for metadata, a directory tree
of content-addressed blobs.

The database lives at ``<root>/catalog.sqlite`` and holds one row per ``task_id``, however
many sources have produced that id. Status changes are guarded wherever they come from, and
a single lease row lets only one collector run at a time.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from assay._validation import (
    fail,
    require_aware,
    require_one_of,
    require_sha256,
    require_str,
)
from assay.catalog import migrations
from assay.catalog.blobs import BlobStore
from assay.catalog.errors import (
    CatalogBusy,
    CatalogCorrupt,
    CatalogError,
    CatalogSchemaGap,
    CatalogSchemaTooNew,
    CatalogUnwritable,
    DuplicateContent,
    InvalidTransition,
    RetireRefused,
    UnknownTask,
)
from assay.catalog.records import (
    REVIEW_VERDICTS,
    SOURCE_REMOVED,
    AdmissionStatus,
    Decision,
    DecisionRun,
    RecordFilter,
    Retirement,
    ReviewVerdict,
    SourceRemoval,
    StatementEdit,
    TaskRecord,
    Watermark,
)
from assay.config.schema import RemovePolicy
from assay.review.errors import NotPendingReview, ReviewError
from assay.serde import from_json_dict, to_json_dict


class LeaseStatus(StrEnum):
    ACQUIRED = "acquired"
    UNAVAILABLE = "unavailable"


def _mark_is_after(mark: Watermark, stored: Watermark | None) -> bool:
    """Whether ``mark`` is strictly after ``stored`` in (merged at, pull number) order —
    the order the collector walks its window in; any mark is after none, and an equal or
    older mark never is."""
    if stored is None or stored.last_merged_at is None:
        return True
    if mark.last_merged_at is None:
        return False
    return (mark.last_merged_at, mark.last_pull_number) > (
        stored.last_merged_at,
        stored.last_pull_number,
    )


# Where a record may move (COLLECTOR sections 8 and 12). Staying put is not a transition.
_TRANSITIONS = frozenset(
    {
        (AdmissionStatus.CANDIDATE, AdmissionStatus.PENDING_REVIEW),
        (AdmissionStatus.CANDIDATE, AdmissionStatus.REJECTED),
        (AdmissionStatus.CANDIDATE, AdmissionStatus.ADMITTED),
        (AdmissionStatus.PENDING_REVIEW, AdmissionStatus.ADMITTED),
        (AdmissionStatus.PENDING_REVIEW, AdmissionStatus.REJECTED),
        (AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED),
        (AdmissionStatus.ADMITTED, AdmissionStatus.ORPHANED),
        (AdmissionStatus.ORPHANED, AdmissionStatus.ADMITTED),
    }
)
# Statuses that keep a task in the skip set: it was decided, so the miner need not look again.
_SETTLED = ("admitted", "rejected", "retired")

_BUSY_TIMEOUT_SECONDS = 5.0
_LEASE_POLL_SECONDS = 0.1


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_version_4_guid(value: str) -> bool:
    """A canonical lower-case version 4 UUID string, as the schema seeds the canary id."""
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 4


def _same_apart_from_timestamps(current: TaskRecord, new: TaskRecord) -> bool:
    """Equal once both timestamps are set alike, so a re-pull changes only what it changed."""
    return replace(current, updated_at=new.updated_at, collected_at=new.collected_at) == new


@dataclass(frozen=True)
class Stamp:
    """The provenance a write is made under: the collector build and the source's config."""

    collector_version: str
    config_hash: str


class FileCatalog:
    """A ``file://`` catalog rooted at a directory."""

    def __init__(self, root: Path, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self.root = Path(root)
        self.clock = clock
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self._translated():
                self._conn = sqlite3.connect(
                    self.root / "catalog.sqlite",
                    isolation_level=None,
                    timeout=_BUSY_TIMEOUT_SECONDS,
                )
                try:
                    migrations.apply(self._conn)
                except BaseException:
                    self._conn.close()
                    raise
            self._blobs = BlobStore(self.root / "blobs")
        except OSError as exc:
            raise CatalogUnwritable(f"cannot write the catalog at {self.root}: {exc}") from exc

    def __enter__(self) -> FileCatalog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    @property
    def canary_id(self) -> str:
        """The id this catalog was seeded with when its schema was created or migrated.

        A catalog without a well-formed canary id is damaged, not canary-less: reading one
        that way would look like a fresh pull instead of a corrupted catalog.
        """
        with self._translated():
            row = self._conn.execute("SELECT canary_id FROM catalog_meta WHERE id = 1").fetchone()
        value = "" if row is None else str(row[0])
        if not _is_version_4_guid(value):
            raise CatalogCorrupt(
                f"the catalog at {self.root} is missing its canary id or it is not a valid GUID:"
                f" {value!r}"
            )
        return value

    @contextmanager
    def _translated(self) -> Iterator[None]:
        """Report a SQLite failure as the catalog error it means: busy, corrupt or unwritable."""
        try:
            yield
        except sqlite3.Error as exc:
            primary = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise CatalogBusy(f"the catalog at {self.root} is in use: {exc}") from exc
            if primary in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise CatalogCorrupt(f"the catalog at {self.root} is not usable: {exc}") from exc
            if isinstance(exc, sqlite3.OperationalError):
                raise CatalogUnwritable(f"cannot write the catalog at {self.root}: {exc}") from exc
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Public write transaction hook for stores sharing the catalog database."""
        with self._transaction() as conn:
            yield conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a write inside one ``BEGIN IMMEDIATE`` transaction, so writers take turns."""
        with self._translated():
            try:  # the beginning is inside what undoes it: an interrupt right after it finds it
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.commit()
            except BaseException:
                # A COMMIT that fails (the database is held) leaves the transaction open.
                self._conn.rollback()
                raise

    def _load(self, conn: sqlite3.Connection, task_id: str) -> TaskRecord | None:
        row = conn.execute(
            "SELECT record_json FROM records WHERE task_id = ?", (task_id,)
        ).fetchone()
        return None if row is None else from_json_dict(TaskRecord, json.loads(row[0]))

    @staticmethod
    def _store(conn: sqlite3.Connection, record: TaskRecord) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO records"
            " (task_id, source_id, content_hash, admission_status, collected_at, record_json)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                record.task_id,
                record.source.source_id,
                record.content_hash,
                record.admission_status.value,
                record.collected_at.isoformat(),
                json.dumps(to_json_dict(record)),
            ),
        )

    def put_blob(self, data: bytes) -> str:
        try:
            return self._blobs.put(data)
        except OSError as exc:
            raise CatalogUnwritable(f"cannot write the catalog at {self.root}: {exc}") from exc

    def get_blob(self, ref: str) -> bytes:
        return self._blobs.get(ref)

    def upsert_record(self, record: TaskRecord) -> TaskRecord:
        """Store ``record``, or return the stored one; takes any content hash."""
        with self._transaction() as conn:
            return self._upsert(conn, record)

    def upsert_unique_record(self, record: TaskRecord) -> TaskRecord:
        """Like :meth:`upsert_record`, but refuses content another task already holds.

        The twin lookup and the store run in one transaction, so a record that would
        duplicate an existing one is never written, not even by a writer that lands
        between the caller's own lookup and this call. Re-upserting the holder itself
        is not a duplicate.
        """
        with self._transaction() as conn:
            return self._upsert(conn, record, unique=True)

    def _upsert(
        self, conn: sqlite3.Connection, record: TaskRecord, *, unique: bool = False
    ) -> TaskRecord:
        if (
            conn.execute("SELECT 1 FROM decisions WHERE task_id = ?", (record.task_id,)).fetchone()
            is not None
        ):
            raise CatalogError(
                f"cannot upsert a record for {record.task_id}: it already has a decision"
            )
        current = self._load(conn, record.task_id)
        if current is None:
            if unique:
                self._raise_if_twin(conn, record)
            self._store(conn, record)
            return record
        if current.source.source_id != record.source.source_id:
            # A task id belongs to the source that first stored it; another
            # source may not take it over, whatever the record otherwise says.
            raise CatalogError(
                f"cannot upsert a record for {record.task_id}:"
                f" its source is {current.source.source_id},"
                f" not {record.source.source_id}"
            )
        if _same_apart_from_timestamps(current, record):
            return current
        self._check_transition(record.task_id, current.admission_status, record.admission_status)
        # The first collection time is the record's: an update moves only updated_at.
        moved = replace(record, collected_at=current.collected_at, updated_at=self.clock())
        self._store(conn, moved)
        return moved

    @staticmethod
    def _raise_if_twin(conn: sqlite3.Connection, record: TaskRecord) -> None:
        """Refuse content another task already holds, naming the oldest holder.

        The holder is the oldest by ``(collected_at, task_id)``, as
        :meth:`find_by_content_hash` picks.
        """
        rows = conn.execute(
            "SELECT collected_at, task_id FROM records WHERE content_hash = ? AND task_id != ?",
            (record.content_hash, record.task_id),
        ).fetchall()
        if rows:
            oldest = min(rows, key=lambda row: (datetime.fromisoformat(row[0]), row[1]))
            raise DuplicateContent(record.task_id, str(oldest[1]))

    def get_record(self, task_id: str) -> TaskRecord | None:
        with self._translated():
            return self._load(self._conn, task_id)

    def set_status(
        self,
        task_id: str,
        status: AdmissionStatus,
        *,
        collector_version: str,
        config_hash: str,
        rejection_code: str | None = None,
    ) -> TaskRecord:
        require_str(collector_version, "collector_version")
        require_str(config_hash, "config_hash")
        with self._transaction() as conn:
            current = self._load(conn, task_id)
            if current is None:
                raise CatalogError(f"no record is stored for {task_id}")
            self._check_transition(task_id, current.admission_status, status)
            moved = replace(
                current,
                admission_status=status,
                rejection_code=rejection_code,
                collector_version=collector_version,
                config_hash=config_hash,
                updated_at=self.clock(),
            )
            self._store(conn, moved)
            return moved

    @staticmethod
    def _check_transition(
        task_id: str, current: AdmissionStatus, requested: AdmissionStatus
    ) -> None:
        if current is not requested and (current, requested) not in _TRANSITIONS:
            raise InvalidTransition(
                f"cannot move {task_id} from {current.value} to {requested.value}"
            )

    def pending_review_items(self) -> tuple[TaskRecord, ...]:
        """Every record waiting in the sign-off queue, ordered by task id (E8)."""
        with self._translated():
            rows = self._conn.execute(
                "SELECT record_json FROM records WHERE admission_status = ? ORDER BY task_id",
                (AdmissionStatus.PENDING_REVIEW.value,),
            ).fetchall()
        return tuple(from_json_dict(TaskRecord, json.loads(row[0])) for row in rows)

    def record_review_verdict(
        self,
        task_id: str,
        *,
        reviewer: str,
        verdict: str,
        reasons: Sequence[str] = (),
        pruned_tests: Sequence[str] = (),
        decided_at: datetime,
        apply: Callable[[TaskRecord], TaskRecord] | None = None,
    ) -> TaskRecord:
        """Record one sign-off verdict atomically with the status move it carries (E8).

        Only a record whose status is ``pending_review`` accepts a verdict: a missing
        id, a decision row and a decided record are refused with :class:`NotPendingReview`
        and nothing is written. ``apply`` builds the moved record from the stored one
        inside the transaction, so the verdict and the move it carries land together.
        """
        require_str(reviewer, "reviewer")
        require_one_of(verdict, REVIEW_VERDICTS, "verdict")
        require_aware(decided_at, "decided_at")
        for reason in reasons:
            require_str(reason, "reasons")
        row = ReviewVerdict(
            task_id, reviewer, verdict, tuple(reasons), tuple(pruned_tests), decided_at
        )
        if verdict in ("reject", "request_changes") and (
            len(reasons) != 1 or reasons[0].strip() == ""
        ):
            raise ReviewError(
                f"cannot record a {verdict} for {task_id}: say why, in one non-blank reason"
            )
        with self._transaction() as conn:
            current = self._pending_item(conn, task_id, f"record a verdict for {task_id}")
            moved = apply(current) if apply is not None else current
            if moved != current:
                if moved.admission_status is not current.admission_status:
                    self._check_transition(
                        task_id, current.admission_status, moved.admission_status
                    )
                moved = replace(moved, collected_at=current.collected_at, updated_at=self.clock())
                self._store(conn, moved)
            conn.execute(
                "INSERT INTO review_verdicts"
                " (task_id, reviewer, verdict, reasons_json, pruned_json, decided_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    reviewer,
                    verdict,
                    json.dumps(list(row.reasons)),
                    json.dumps(list(row.pruned_tests)),
                    row.decided_at.isoformat(),
                ),
            )
            return moved

    def review_verdicts(self, task_id: str) -> tuple[ReviewVerdict, ...]:
        """The verdicts recorded for ``task_id``, oldest first (E8)."""
        with self._translated():
            rows = self._conn.execute(
                "SELECT reviewer, verdict, reasons_json, pruned_json, decided_at"
                " FROM review_verdicts WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return tuple(
            ReviewVerdict(
                task_id,
                row[0],
                row[1],
                tuple(json.loads(row[2])),
                tuple(json.loads(row[3])),
                datetime.fromisoformat(row[4]),
            )
            for row in rows
        )

    def _pending_item(self, conn: sqlite3.Connection, task_id: str, act: str) -> TaskRecord:
        """The stored record of a queue item, read under the write lock.

        A decision row, a missing id and a record that is no longer ``pending_review`` are
        refused with :class:`NotPendingReview`, ``act`` naming what was refused: ``record a
        verdict for <task id>`` or ``edit the statement of <task id>``.
        """
        if (
            conn.execute("SELECT 1 FROM decisions WHERE task_id = ?", (task_id,)).fetchone()
            is not None
        ):
            raise NotPendingReview(f"cannot {act}: it is a decision row, not an item")
        current = self._load(conn, task_id)
        if current is None:
            raise NotPendingReview(f"cannot {act}: no such item")
        if current.admission_status is not AdmissionStatus.PENDING_REVIEW:
            raise NotPendingReview(
                f"cannot {act}: it is {current.admission_status.value}, not pending_review"
            )
        return current

    def record_statement_edit(
        self,
        task_id: str,
        *,
        reviewer: str,
        reason: str,
        decided_at: datetime,
        statement: bytes,
        apply: Callable[[TaskRecord], TaskRecord],
    ) -> TaskRecord:
        """Replace a pending item's statement with ``statement``, atomically with its audit
        row (section 12).

        Only a record whose status is ``pending_review`` is edited: anything else is refused
        with :class:`NotPendingReview` before anything is written. ``apply`` builds the record
        as it stands beside its new ref — the leak flags of the new statement — from the stored
        one, inside the transaction, and what it raises writes nothing. The statement the
        record already holds being ``statement`` itself is no edit: no blob is stored and no row
        is written, and the record is stored again only if ``apply`` changed it. Otherwise the
        blob is stored, the record is stored with the blob's ref, and one row of
        ``statement_edits`` names the reviewer, the reason, the aware instant and the refs
        before and after. The old statement's blob is not touched.
        """
        require_str(reviewer, "reviewer")
        require_str(reason, "reason")
        require_aware(decided_at, "decided_at")
        with self._transaction() as conn:
            current = self._pending_item(conn, task_id, f"edit the statement of {task_id}")
            restated = apply(current)
            if self._blobs.ref(statement) == current.problem_statement_ref:
                if restated == current:
                    return current
                moved = replace(
                    restated, collected_at=current.collected_at, updated_at=self.clock()
                )
                self._store(conn, moved)
                return moved
            new_ref = self.put_blob(statement)
            moved = replace(
                restated,
                problem_statement_ref=new_ref,
                collected_at=current.collected_at,
                updated_at=self.clock(),
            )
            self._store(conn, moved)
            conn.execute(
                "INSERT INTO statement_edits"
                " (task_id, reviewer, reason, old_ref, new_ref, decided_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    reviewer,
                    reason,
                    current.problem_statement_ref,
                    new_ref,
                    decided_at.isoformat(),
                ),
            )
            return moved

    def pending_item(self, task_id: str, act: str) -> TaskRecord:
        """The record of the pending item ``task_id``, read with no lock held: for what is
        shown before anything is written. Refused as ``record_statement_edit`` and
        ``record_review_verdict`` refuse it, and with the same words."""
        with self._translated():
            return self._pending_item(self._conn, task_id, act)

    def statement_edits(self, task_id: str) -> tuple[StatementEdit, ...]:
        """The edits recorded for ``task_id``, oldest first (section 12)."""
        with self._translated():
            rows = self._conn.execute(
                "SELECT reviewer, reason, old_ref, new_ref, decided_at"
                " FROM statement_edits WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return tuple(
            StatementEdit(task_id, row[0], row[1], row[2], row[3], datetime.fromisoformat(row[4]))
            for row in rows
        )

    def list_records(self, record_filter: RecordFilter | None = None) -> tuple[TaskRecord, ...]:
        """Every record matching ``record_filter``, ordered by task id (E9).

        Status and source are matched in SQL — the columns exist — while tenant and
        visibility live inside ``record_json`` and are matched as the rows stream
        out, in the same task-id order. Every filter is an exact match: ORs inside
        ``statuses``/``visibilities``, ANDs across the fields, and an absent field
        constrains nothing.
        """
        wanted = record_filter if record_filter is not None else RecordFilter()
        clauses: list[str] = []
        params: list[str] = []
        if wanted.statuses:
            marks = ", ".join("?" for _ in wanted.statuses)
            clauses.append(f"admission_status IN ({marks})")
            params.extend(status.value for status in wanted.statuses)
        if wanted.source_id is not None:
            clauses.append("source_id = ?")
            params.append(wanted.source_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._translated():
            rows = self._conn.execute(
                f"SELECT record_json FROM records{where} ORDER BY task_id", params
            ).fetchall()
        records = [from_json_dict(TaskRecord, json.loads(row[0])) for row in rows]
        if wanted.tenant is not None:
            records = [record for record in records if record.tenant == wanted.tenant]
        if wanted.visibilities:
            keep = set(wanted.visibilities)
            records = [record for record in records if record.visibility in keep]
        return tuple(records)

    def retire(
        self, task_id: str, *, reason: str, retired_by: str, retired_at: datetime
    ) -> TaskRecord:
        """Move an admitted record to ``retired`` atomically with its audit row (E9).

        Retire is not delete: no blob is touched, and the record stays listed under
        its status. Only an admitted record retires — a missing id raises
        :class:`UnknownTask`, any other state (a retired one again included)
        raises :class:`RetireRefused`, and nothing is written; the same refusal
        answers a reason that survives no strip.
        """
        require_str(retired_by, "retired_by")
        require_aware(retired_at, "retired_at")
        # The blank check comes before the type check: a reason that survives no
        # strip is a refused retire, not a malformed call.
        stripped = reason.strip() if isinstance(reason, str) else ""
        if stripped == "":
            raise RetireRefused(
                f"cannot retire {task_id}: say why, in a reason that survives a strip"
            )
        require_str(reason, "reason")
        with self._transaction() as conn:
            current = self._load(conn, task_id)
            if current is None:
                raise UnknownTask(f"no record is stored for {task_id}")
            if current.admission_status is not AdmissionStatus.ADMITTED:
                raise RetireRefused(
                    f"cannot retire {task_id}: it is {current.admission_status.value}, not admitted"
                )
            moved = replace(
                current,
                admission_status=AdmissionStatus.RETIRED,
                retire_reason=stripped,
                retired_at=retired_at,
                updated_at=self.clock(),
            )
            self._store(conn, moved)
            conn.execute(
                "INSERT INTO retirements (task_id, retired_by, reason, retired_at)"
                " VALUES (?, ?, ?, ?)",
                (task_id, retired_by, stripped, retired_at.isoformat()),
            )
            return moved

    def retirements(self, task_id: str) -> tuple[Retirement, ...]:
        """The retirements recorded for ``task_id``, oldest first (E9)."""
        with self._translated():
            rows = self._conn.execute(
                "SELECT retired_by, reason, retired_at FROM retirements"
                " WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return tuple(
            Retirement(task_id, row[0], row[1], datetime.fromisoformat(row[2])) for row in rows
        )

    def remove_source(
        self, source_id: str, *, policy: RemovePolicy, removed_by: str, removed_at: datetime
    ) -> SourceRemoval:
        """Apply a source's removal policy to the catalog in one transaction (E10).

        The removal row, the source records' ``source_status: removed``, the
        cancellation of the source's pending items — a reject with the reason
        ``source_removed`` and one verdict row naming who cancelled them — and the
        watermark's deletion land together: a failure mid-way leaves none of them
        behind. The config file is the caller's concern and is rewritten after this
        commits (COLLECTOR 11). Nothing here reads or writes a blob.
        A record is stored again whenever this pass changed it — through a retire or
        a cancel — or when it does not yet carry ``source_status: removed``; a retry
        after a failed config rewrite finds every record already marked and
        unchanged, and writes nothing (E10-fix). The row keeps one entry per source
        id and holds the latest removal that did anything: it is replaced with the
        current policy, remover, instant and this pass's counts — and a removal that
        moved nothing leaves it exactly as it is, whatever policy either named, so a
        no-op pass never retells a retire as its own 0/0/0. A retry of the same
        completed removal — same policy, nothing moved — leaves the stored row byte
        for byte.
        """
        require_str(removed_by, "removed_by")
        if removed_by.strip() == "":
            fail("removed_by", "be a non-blank string", removed_by)
        require_aware(removed_at, "removed_at")
        with self._transaction() as conn:
            retired: list[str] = []
            cancelled: list[str] = []
            marked = 0
            rows = conn.execute(
                "SELECT record_json FROM records WHERE source_id = ? ORDER BY task_id",
                (source_id,),
            ).fetchall()
            for row in rows:
                record = from_json_dict(TaskRecord, json.loads(row[0]))
                moved = record
                if record.admission_status is AdmissionStatus.PENDING_REVIEW:
                    # An in-flight sign-off item cannot wait on a source that is gone:
                    # the cancel is a reject with the removal reason and one audit row
                    # naming who cancelled it (COLLECTOR 11).
                    moved = replace(
                        moved,
                        admission_status=AdmissionStatus.REJECTED,
                        rejection_code=SOURCE_REMOVED,
                    )
                    conn.execute(
                        "INSERT INTO review_verdicts"
                        " (task_id, reviewer, verdict, reasons_json, pruned_json, decided_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            record.task_id,
                            removed_by,
                            "reject",
                            json.dumps([SOURCE_REMOVED]),
                            json.dumps([]),
                            removed_at.isoformat(),
                        ),
                    )
                    cancelled.append(record.task_id)
                elif (
                    record.admission_status is AdmissionStatus.ADMITTED
                    and policy is RemovePolicy.RETIRE
                ):
                    # E9's retire path, inside the same transaction: only an admitted
                    # record retires, an already-retired one keeps its earlier reason
                    # and gets no second audit row, and no blob is touched.
                    moved = replace(
                        moved,
                        admission_status=AdmissionStatus.RETIRED,
                        retire_reason=SOURCE_REMOVED,
                        retired_at=removed_at,
                    )
                    conn.execute(
                        "INSERT INTO retirements (task_id, retired_by, reason, retired_at)"
                        " VALUES (?, ?, ?, ?)",
                        (record.task_id, removed_by, SOURCE_REMOVED, removed_at.isoformat()),
                    )
                    retired.append(record.task_id)
                # The whole moved record decides, not the status flag alone (E10-fix):
                # a record this pass retired or cancelled is stored even though its
                # ``source_status`` already said removed, while a record the policy
                # leaves untouched and already marked is left — a retry's no-op.
                if moved != record or moved.source_status != "removed":
                    moved = replace(moved, source_status="removed", updated_at=self.clock())
                    self._store(conn, moved)
                    marked += 1
            # The row holds the latest removal that did anything (E10-fix): ``source_id``
            # is the primary key, so the update is in place and every reader keeps taking
            # the one row. A removal that moved nothing — same policy or not — leaves the
            # stored row byte for byte: a no-op pass must not retell a completed removal
            # as its own 0/0/0.
            stored = conn.execute(
                "SELECT policy FROM source_removals WHERE source_id = ?", (source_id,)
            ).fetchone()
            if stored is None or retired or cancelled or marked:
                conn.execute(
                    "INSERT OR REPLACE INTO source_removals"
                    " (source_id, policy, removed_by, removed_at, retired_json, cancelled_json,"
                    " marked) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        policy.value,
                        removed_by,
                        removed_at.isoformat(),
                        json.dumps(retired),
                        json.dumps(cancelled),
                        marked,
                    ),
                )
            conn.execute("DELETE FROM watermarks WHERE source_id = ?", (source_id,))
            return SourceRemoval(
                source_id, policy, removed_by, removed_at, tuple(retired), tuple(cancelled), marked
            )

    def source_removals(self) -> tuple[SourceRemoval, ...]:
        """Every recorded source removal, oldest first (E10).

        One row per source id, holding the latest removal that did anything: its
        counts are the ones that removal wrote. A retry of a completed removal — or
        any removal that moves nothing — changes no row.
        """
        with self._translated():
            rows = self._conn.execute(
                "SELECT source_id, policy, removed_by, removed_at, retired_json, cancelled_json,"
                " marked FROM source_removals ORDER BY removed_at, source_id"
            ).fetchall()
        return tuple(
            SourceRemoval(
                row[0],
                RemovePolicy(row[1]),
                row[2],
                datetime.fromisoformat(row[3]),
                tuple(json.loads(row[4])),
                tuple(json.loads(row[5])),
                int(row[6]),
            )
            for row in rows
        )

    def get_watermark(self, source_id: str) -> Watermark | None:
        with self._translated():
            row = self._conn.execute(
                "SELECT watermark_json FROM watermarks WHERE source_id = ?", (source_id,)
            ).fetchone()
        return None if row is None else from_json_dict(Watermark, json.loads(row[0]))

    def get_watermark_stamp(self, source_id: str) -> Stamp | None:
        """The collector build and config that last wrote this source's watermark."""
        with self._translated():
            row = self._conn.execute(
                "SELECT collector_version, config_hash FROM watermarks WHERE source_id = ?",
                (source_id,),
            ).fetchone()
        # A watermark written before stamps existed has none.
        return None if row is None or row[0] is None else Stamp(*row)

    def set_watermark(
        self, source_id: str, watermark: Watermark, *, collector_version: str, config_hash: str
    ) -> None:
        """Store ``watermark`` as the source's resume point, ignoring a mark older than the
        stored one, or the stored one again: the watermark never moves backwards."""
        require_str(collector_version, "collector_version")
        require_str(config_hash, "config_hash")
        require_sha256(config_hash, "config_hash")
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT watermark_json FROM watermarks WHERE source_id = ?", (source_id,)
            ).fetchone()
            stored = None if row is None else from_json_dict(Watermark, json.loads(row[0]))
            if not _mark_is_after(watermark, stored):
                return
            conn.execute(
                "INSERT OR REPLACE INTO watermarks"
                " (source_id, watermark_json, collector_version, config_hash) VALUES (?, ?, ?, ?)",
                (source_id, json.dumps(to_json_dict(watermark)), collector_version, config_hash),
            )

    def task_ids_for_source(self, source_id: str) -> tuple[str, ...]:
        with self._translated():
            rows = self._conn.execute(
                "SELECT task_id FROM records WHERE source_id = ? AND admission_status IN (?, ?, ?)"
                " ORDER BY task_id",
                (source_id, *_SETTLED),
            ).fetchall()
        return tuple(row[0] for row in rows)

    def known_task_ids(self, source_id: str) -> tuple[str, ...]:
        """Every task id the source is known by: a record of any status, or a decision, or both."""
        with self._translated():
            rows = self._conn.execute(
                "SELECT task_id FROM records WHERE source_id = ?"
                " UNION SELECT task_id FROM decisions WHERE source_id = ?"
                " ORDER BY task_id",
                (source_id, source_id),
            ).fetchall()
        return tuple(row[0] for row in rows)

    def find_by_content_hash(self, content_hash: str) -> TaskRecord | None:
        with self._translated():
            rows = self._conn.execute(
                "SELECT collected_at, task_id, record_json FROM records WHERE content_hash = ?",
                (content_hash,),
            ).fetchall()
        if not rows:
            return None
        # Datetime strings are not ordered chronologically unless written in one format.
        oldest = min(rows, key=lambda row: (datetime.fromisoformat(row[0]), row[1]))
        record: TaskRecord = from_json_dict(TaskRecord, json.loads(oldest[2]))
        return record

    def record_decision(
        self,
        task_id: str,
        *,
        source_id: str,
        outcome: str,
        code: str,
        stage: str,
        collector_version: str,
        config_hash: str,
        duplicate_of: str | None = None,
        detail: str = "",
        runs: Sequence[DecisionRun] = (),
        log_budget: int | None = None,
    ) -> Decision:
        """Store why ``task_id`` earned no record.

        ``detail`` says the refusal in one line and ``runs`` the test runs made before
        it, their logs already stored as the blobs they name. Given a ``log_budget``, the
        logs no decision may name more bytes than that in all: the oldest decisions' are
        dropped first — their runs stay, naming no blob — and the blobs no decision names
        any more are removed once the decision is stored.
        """
        decision = Decision(
            task_id,
            source_id,
            outcome,
            code,
            stage,
            duplicate_of,
            collector_version,
            config_hash,
            self.clock(),
            detail,
            tuple(runs),
        )
        logs = json.dumps([to_json_dict(run) for run in decision.runs])
        with self._transaction() as conn:
            if (
                conn.execute("SELECT 1 FROM records WHERE task_id = ?", (task_id,)).fetchone()
                is not None
            ):
                raise CatalogError(
                    f"cannot record a decision for {task_id}: it already has a record"
                )
            conn.execute(
                "INSERT OR REPLACE INTO decisions"
                " (task_id, source_id, outcome, code, stage, duplicate_of, collector_version,"
                " config_hash, decided_at, detail, logs) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    decision.task_id,
                    decision.source_id,
                    decision.outcome,
                    decision.code,
                    decision.stage,
                    decision.duplicate_of,
                    decision.collector_version,
                    decision.config_hash,
                    decision.decided_at.isoformat(),
                    decision.detail,
                    logs,
                ),
            )
            dropped = [] if log_budget is None else self._fit_logs(conn, log_budget)
        for ref in dropped:
            self._blobs.delete(ref)
        if log_budget is not None:
            return self.get_decision(task_id) or decision
        return decision

    def _fit_logs(self, conn: sqlite3.Connection, budget: int) -> list[str]:
        """Drop the logs of the oldest decisions until the blobs the decisions name hold
        no more than ``budget`` bytes in all; the blobs no decision names any more are
        returned, to be removed once the transaction is through.

        A blob two decisions name is stored once, and stays while either does.
        """
        rows = conn.execute(
            "SELECT task_id, logs FROM decisions WHERE logs <> '[]' ORDER BY decided_at, rowid"
        ).fetchall()
        named: dict[str, int] = {}  # a blob: how many runs name it
        size_of: dict[str, int] = {}
        entries_of: dict[str, list[dict[str, Any]]] = {}
        for task_id, text in rows:
            entries = json.loads(text)
            entries_of[task_id] = entries
            for entry in entries:
                ref = entry["ref"]
                if ref is not None:
                    named[ref] = named.get(ref, 0) + 1
                    size_of[ref] = entry["size"]
        total = sum(size_of.values())
        gone: list[str] = []
        for task_id, _ in rows:
            if total <= budget:
                break
            for entry in entries_of[task_id]:
                ref = entry["ref"]
                if ref is None:
                    continue
                entry["ref"] = None
                entry["size"] = 0
                named[ref] -= 1
                if named[ref] == 0:
                    total -= size_of[ref]
                    gone.append(ref)
            conn.execute(
                "UPDATE decisions SET logs = ? WHERE task_id = ?",
                (json.dumps(entries_of[task_id]), task_id),
            )
        return gone

    def get_decision(self, task_id: str) -> Decision | None:
        with self._translated():
            row = self._conn.execute(
                "SELECT task_id, source_id, outcome, code, stage, duplicate_of, collector_version,"
                " config_hash, decided_at, detail, logs FROM decisions WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        return Decision(
            task_id=row[0],
            source_id=row[1],
            outcome=row[2],
            code=row[3],
            stage=row[4],
            duplicate_of=row[5],
            collector_version=row[6],
            config_hash=row[7],
            decided_at=datetime.fromisoformat(row[8]),
            detail=row[9],
            runs=tuple(from_json_dict(DecisionRun, entry) for entry in json.loads(row[10])),
        )

    def acquire_lease(
        self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
    ) -> LeaseStatus:
        """Hold the lease as ``holder`` for ``ttl``, waiting up to ``wait`` for it."""
        deadline = time.monotonic() + wait.total_seconds()
        try:
            while True:
                # A held database waits no longer than this call may, not the full busy timeout.
                remaining = max(deadline - time.monotonic(), 0.0)
                self._set_busy_timeout(min(remaining, _BUSY_TIMEOUT_SECONDS))
                try:
                    if self._take_lease(holder, ttl):
                        return LeaseStatus.ACQUIRED
                except CatalogBusy:
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return LeaseStatus.UNAVAILABLE
                time.sleep(min(_LEASE_POLL_SECONDS, remaining))
        finally:
            self._set_busy_timeout(_BUSY_TIMEOUT_SECONDS)

    def _set_busy_timeout(self, seconds: float) -> None:
        self._conn.execute(f"PRAGMA busy_timeout = {round(seconds * 1000)}")

    def _take_lease(self, holder: str, ttl: timedelta) -> bool:
        """Take or renew the lease if it is free, expired or already ours."""
        now = self.clock()
        with self._transaction() as conn:
            row = conn.execute("SELECT holder, expires_at FROM lease WHERE id = 1").fetchone()
            if row is not None and row[0] != holder and self._lease_expiry(row[1]) > now:
                return False
            conn.execute(
                "INSERT OR REPLACE INTO lease (id, holder, expires_at) VALUES (1, ?, ?)",
                (holder, (now + ttl).isoformat()),
            )
            return True

    @staticmethod
    def _lease_expiry(stored: str) -> datetime:
        """The expiry a lease row holds; an unreadable or offset-naive one means the
        catalog is not usable — an exception the run reports, never a crash."""
        try:
            expiry = datetime.fromisoformat(stored)
        except ValueError as exc:
            raise CatalogCorrupt(f"the lease row's expiry is not a timestamp: {stored!r}") from exc
        if expiry.tzinfo is None:
            raise CatalogCorrupt(f"the lease row's expiry carries no offset: {stored!r}")
        return expiry

    def release_lease(self, holder: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM lease WHERE id = 1 AND holder = ?", (holder,))

    def lease_holder(self) -> str | None:
        """The holder of the live lease, or None when it is free or expired."""
        with self._translated():
            row = self._conn.execute("SELECT holder, expires_at FROM lease WHERE id = 1").fetchone()
        if row is None:
            return None
        if self._lease_expiry(row[1]) > self.clock():
            return str(row[0])
        return None


__all__ = [
    "CatalogBusy",
    "CatalogCorrupt",
    "CatalogError",
    "CatalogSchemaGap",
    "CatalogSchemaTooNew",
    "CatalogUnwritable",
    "DuplicateContent",
    "FileCatalog",
    "InvalidTransition",
    "LeaseStatus",
    "RetireRefused",
    "Stamp",
    "UnknownTask",
]
