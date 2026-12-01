"""Content-addressed blob store (stub: the API without behavior)."""

from __future__ import annotations

from pathlib import Path


class BlobStoreError(Exception):
    """Base class for blob store errors."""


class BlobMissing(BlobStoreError):
    """No blob is stored under the ref."""


class BlobCorrupt(BlobStoreError):
    """The stored bytes no longer hash to their ref."""


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def put(self, data: bytes) -> str:
        return ""

    def get(self, ref: str) -> bytes:
        return b""
