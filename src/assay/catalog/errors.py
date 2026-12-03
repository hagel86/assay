"""The errors of the catalog store, kept separate so migrations can raise them too."""

from __future__ import annotations


class CatalogError(Exception):
    """Base class for catalog store errors."""


class CatalogUnwritable(CatalogError):
    """The catalog root cannot be written to."""

    code = "catalog_unwritable"


class CatalogBusy(CatalogError):
    """Another connection holds the catalog database; retry later."""

    code = "catalog_busy"


class CatalogCorrupt(CatalogError):
    """The catalog database is not a usable SQLite database."""

    code = "catalog_corrupt"


class CatalogSchemaTooNew(CatalogError):
    """The catalog database is at a schema version this code does not know."""

    code = "catalog_schema_too_new"


class CatalogSchemaGap(CatalogError):
    """The shipped migrations do not lead from the database's version to the latest one."""

    code = "catalog_schema_gap"


class InvalidTransition(CatalogError):
    """A status change that the admission lifecycle does not allow."""


class DuplicateContent(CatalogError):
    """Another task already holds this record's content hash."""

    def __init__(self, task_id: str, duplicate_of: str) -> None:
        super().__init__(
            f"cannot upsert a record for {task_id}: {duplicate_of} already holds this content"
        )
        self.duplicate_of = duplicate_of


class UnknownTask(CatalogError):
    """No record is stored under this task id."""

    code = "unknown_task"


class RetireRefused(CatalogError):
    """A retire the catalog refuses: the record is not admitted, or the reason is empty."""

    code = "retire_refused"


__all__ = [
    "CatalogBusy",
    "CatalogCorrupt",
    "CatalogError",
    "CatalogSchemaGap",
    "CatalogSchemaTooNew",
    "CatalogUnwritable",
    "DuplicateContent",
    "InvalidTransition",
    "RetireRefused",
    "UnknownTask",
]
