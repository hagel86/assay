"""Schema migrations of the catalog database, applied in file-name order.

Each ``NNNN_name.sql`` file moves the schema from version ``NNNN - 1`` to ``NNNN``. The version
reached is kept in SQLite's ``user_version``, so opening the catalog again applies only the
migrations that are still missing.
"""

from __future__ import annotations

import re
import sqlite3
from importlib.resources import files

from assay.catalog.errors import CatalogSchemaGap, CatalogSchemaTooNew

_MIGRATION = re.compile(r"(\d{4})_\w+\.sql")


def _migrations() -> list[tuple[int, str]]:
    """Every shipped migration as ``(version, script)``, oldest first."""
    found = []
    for path in files(__package__).iterdir():
        match = _MIGRATION.fullmatch(path.name)
        if match:
            found.append((int(match[1]), path.read_text(encoding="utf-8")))
    return sorted(found)


def _too_new(version: int, latest: int) -> CatalogSchemaTooNew:
    return CatalogSchemaTooNew(
        f"catalog schema version {version} is newer than this code supports (up to {latest})"
    )


def apply(conn: sqlite3.Connection) -> int:
    """Bring the schema of ``conn`` up to date and return the version it is at."""
    shipped = _migrations()
    latest = shipped[-1][0] if shipped else 0
    version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > latest:
        raise _too_new(version, latest)
    if version == latest:
        return version
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read under the write lock: another opener may have migrated while we waited.
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > latest:
            raise _too_new(version, latest)
        started = version
        for number, script in shipped:
            if number <= version:
                continue
            if number != version + 1:
                raise CatalogSchemaGap(
                    f"catalog schema version {version} has no migration to {number}"
                )
            for statement in script.split(";"):
                if statement.strip():
                    conn.execute(statement)
            version = number
        if version != started:
            conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    except BaseException:
        conn.rollback()  # also when the COMMIT itself fails: it leaves the transaction open
        raise
    return version


__all__ = ["apply"]
