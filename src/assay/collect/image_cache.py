"""The image cache under the catalog root (COLLECTOR 5.4, reuse before rebuild).

One JSON entry per image, a file per key under ``<catalog root>/images`` — beside the
catalog's blobs and its journals' state directory, in files, not a database (no SQLite
table and no migration: the catalog's schema is another track's). A write goes to a
temporary file and is renamed, so a reader sees one whole entry or none: a torn file, a
file that is not JSON, and a file whose image digest is no digest read as absent, and
the image is built again.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

__all__ = ["ImageCache", "ImageEntry", "image_cache_dir", "image_key"]

CACHE_DIR = "images"  # under the catalog root, beside blobs/ and state/

# The shape of a stored image digest: anything else reads as no entry at all.
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_HOW = ("built", "overlaid")
_ENTRY_KEYS = {"image", "created_at", "how", "command", "lock_digest"}
# Written by the freeze (COLLECTOR 5.4): absent in an entry stored before it, read as
# no frozen lock kept.
_FROZEN_KEY = "frozen_lock_ref"


@dataclass(frozen=True)
class ImageEntry:
    """One cached image: the digest, when it was made, how (built or overlaid), the
    command it was overlaid with (``()`` for a recipe's own image), and the lock digest
    an overlaid image was made for (``""`` for a recipe's own image)."""

    image: str
    created_at: str
    how: str
    command: tuple[str, ...]
    lock_digest: str
    frozen_lock_ref: str | None = None


def image_cache_dir(catalog_root: Path) -> Path:
    """The image cache of the catalog at ``catalog_root``."""
    return Path(catalog_root) / CACHE_DIR


def image_key(
    source_id: str,
    dockerfile_ref: str,
    lock_digest: str,
    *,
    base: str = "",
    mirror: str = "",
) -> str:
    """The cache key of one image: the SHA-256 of the five strings, each length-prefixed
    so field borders cannot blur — the source's id, the recipe content reference or the
    prebuilt image's digest, the third key: the staged context's digest for a recipe's
    own image, the dependency lock digest for an overlaid one — and the image an
    overlaid one was installed over (``""`` for a recipe's own image: the same lock over
    a rebuilt recipe image is another overlay), and the mirror prefix the build or the
    install stood under, since a build made with another mirror is another image."""
    digest = hashlib.sha256()
    for field in (source_id, dockerfile_ref, lock_digest, base, mirror):
        data = field.encode()
        digest.update(len(data).to_bytes(8) + data)
    return digest.hexdigest()


class ImageCache:
    """The entries under one directory: :meth:`get` reads one whole entry or none,
    :meth:`put` writes one through a temporary file and a rename."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def get(self, key: str) -> ImageEntry | None:
        """The entry under ``key``, or ``None`` where there is none to read — no file,
        a torn file, a file that is not JSON, a file that is not one whole entry."""
        try:
            data = (self.root / f"{key}.json").read_bytes()
        except OSError:
            return None
        return _entry_from(data)

    def put(
        self,
        key: str,
        *,
        image: str,
        how: str,
        command: Sequence[str] = (),
        lock_digest: str = "",
        frozen_lock_ref: str | None = None,
    ) -> ImageEntry:
        """Store the entry under ``key``, dated now, and answer what was stored. The
        write is one ``os.replace``: concurrent writers leave one whole entry."""
        entry = ImageEntry(
            image=image,
            created_at=datetime.now(UTC).isoformat(),
            how=how,
            command=tuple(command),
            lock_digest=lock_digest,
            frozen_lock_ref=frozen_lock_ref,
        )
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f".{key}.{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_text(json.dumps(_entry_to(entry), sort_keys=True))
            os.replace(temporary, self.root / f"{key}.json")
        finally:
            with contextlib.suppress(OSError):  # best effort: the rename has won or not
                temporary.unlink(missing_ok=True)
        return entry


def _entry_to(entry: ImageEntry) -> dict[str, object]:
    """The entry as it is stored: JSON values, keys sorted."""
    return {
        "image": entry.image,
        "created_at": entry.created_at,
        "how": entry.how,
        "command": list(entry.command),
        "lock_digest": entry.lock_digest,
        _FROZEN_KEY: entry.frozen_lock_ref,
    }


def _entry_from(data: bytes) -> ImageEntry | None:
    """The entry the bytes of one file hold, or ``None`` for anything that is not one
    whole entry: unreadable JSON, a missing or ill-shaped field, a digest that is no
    digest, a way of making it that is neither built nor overlaid."""
    try:
        stored = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(stored, dict) or set(stored) - {_FROZEN_KEY} != _ENTRY_KEYS:
        return None
    image = stored["image"]
    created_at = stored["created_at"]
    how = stored["how"]
    command = stored["command"]
    lock_digest = stored["lock_digest"]
    frozen = stored.get(_FROZEN_KEY)
    if (
        not isinstance(image, str)
        or _DIGEST.fullmatch(image) is None
        or not isinstance(created_at, str)
        or not created_at
        or how not in _HOW
        or not isinstance(command, list)
        or not all(isinstance(word, str) for word in command)
        or not isinstance(lock_digest, str)
        or frozen is not None
        and not isinstance(frozen, str)
    ):
        return None
    return ImageEntry(
        image=image,
        created_at=created_at,
        how=how,
        command=tuple(command),
        lock_digest=lock_digest,
        frozen_lock_ref=frozen,
    )
