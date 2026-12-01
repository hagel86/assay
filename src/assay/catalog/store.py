"""File-backed catalog store (PLAN T04): a stub of the public API, without behavior.

The real store keeps task records and watermarks in a SQLite database under the
catalog root and bytes in a :class:`~assay.catalog.blobs.BlobStore`. Every method
here only declares its signature, so the acceptance tests fail on assertions.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from assay.catalog.records import AdmissionStatus, TaskRecord, Watermark


class CatalogError(Exception):
    """Base class for catalog store errors."""


class CatalogUnwritable(CatalogError):
    """The catalog root cannot be written to."""

    code = "catalog_unwritable"


class InvalidTransition(CatalogError):
    """A status change that the admission lifecycle does not allow."""


class LeaseStatus(StrEnum):
    ACQUIRED = "acquired"
    UNAVAILABLE = "unavailable"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class FileCatalog:
    """A ``file://`` catalog rooted at a directory."""

    def __init__(self, root: Path, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self.root = Path(root)
        self.clock = clock

    def __enter__(self) -> FileCatalog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        pass

    def put_blob(self, data: bytes) -> str:
        return ""

    def get_blob(self, ref: str) -> bytes:
        return b""

    def upsert_record(self, record: TaskRecord) -> TaskRecord:
        return None

    def get_record(self, task_id: str) -> TaskRecord | None:
        return None

    def set_status(
        self, task_id: str, status: AdmissionStatus, *, rejection_code: str | None = None
    ) -> TaskRecord:
        return None

    def get_watermark(self, source_id: str) -> Watermark | None:
        return None

    def set_watermark(self, source_id: str, watermark: Watermark) -> None:
        pass

    def task_ids_for_source(self, source_id: str) -> tuple[str, ...]:
        return ()

    def find_by_content_hash(self, content_hash: str) -> TaskRecord | None:
        return None

    def acquire_lease(
        self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
    ) -> LeaseStatus:
        return LeaseStatus.UNAVAILABLE

    def release_lease(self, holder: str) -> None:
        pass


__all__ = [
    "CatalogError",
    "CatalogUnwritable",
    "FileCatalog",
    "InvalidTransition",
    "LeaseStatus",
]
