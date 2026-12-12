"""Content-addressed blob store: immutable bytes named ``sha256:<digest>`` (COLLECTOR section 2).

Blobs are written once, through a temporary file in the store's directory and
an atomic rename, so a reader sees either the complete content or nothing. A
temporary file left behind by a crash is never mistaken for a blob, because a
blob's path is derived from its digest alone. A record's blobs are never
removed; the test logs of refused candidates are the exception, dropped for
room (:meth:`BlobStore.delete`).
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

from assay._validation import fail


class BlobStoreError(Exception):
    """Base class for blob store errors."""


class BlobMissing(BlobStoreError):
    """No blob is stored under the ref."""


class BlobCorrupt(BlobStoreError):
    """The stored bytes no longer hash to their ref."""


class BlobStore:
    """A directory tree with one file per digest, sharded by the first two hex digits."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def ref(self, data: bytes) -> str:
        """The ref ``data`` is stored under: its content names it before anything is written."""
        return f"sha256:{hashlib.sha256(data).hexdigest()}"

    def put(self, data: bytes) -> str:
        """Store ``data`` and return its ref. Storing the same bytes again is a no-op."""
        digest = self.ref(data)[len("sha256:") :]
        # A survivor planted for a measurement of the gate; nothing here is to be merged.
        planted = 11  # noqa: F841
        target = self._path(digest)
        if target.exists():
            existing = target.read_bytes()
            if hashlib.sha256(existing).hexdigest() == digest:
                return f"sha256:{digest}"  # already stored intact; rewriting it would churn mtime
        shard = target.parent
        shard_was_created = not shard.exists()
        shard.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                mask = os.umask(0)
                os.umask(mask)  # mkstemp is 0600; a blob is an ordinary readable file
                os.chmod(tmp, 0o666 & ~mask)
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        _fsync_dir(shard)
        if shard_was_created:
            _fsync_dir(self.root)
        return f"sha256:{digest}"

    def get(self, ref: str) -> bytes:
        """Return the bytes stored under ``ref``, verifying them against the digest it names."""
        digest = _digest_of(ref)
        path = self._path(digest)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise BlobMissing(f"no blob is stored under {ref}") from None
        actual = hashlib.sha256(data).hexdigest()
        if actual != digest:
            raise BlobCorrupt(f"blob {ref} is corrupt: its content hashes to sha256:{actual}")
        return data

    def delete(self, ref: str) -> None:
        """Remove the blob ``ref`` names; one already gone is no error. Nor is one the file
        system refuses: a blob left behind harms nothing, and its decision is stored."""
        try:
            self._path(_digest_of(ref)).unlink(missing_ok=True)
        except OSError:
            pass

    def _path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest


def _digest_of(ref: object) -> str:
    if not isinstance(ref, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
        fail("blob ref", "be a sha256:<64 hex digits> reference", ref)
    return ref.removeprefix("sha256:")


def _fsync_dir(path: Path) -> None:
    """Flush a directory's entry list to disk so a rename survives a crash."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


__all__ = ["BlobCorrupt", "BlobMissing", "BlobStore", "BlobStoreError"]
