"""The image cache under the catalog root (COLLECTOR 5.4, reuse before rebuild).

One JSON entry per image, a file per key under ``<catalog root>/images`` — beside the
catalog's blobs and its journals' state directory, in files, not a database (no SQLite
table and no migration: the catalog's schema is another track's). A write goes to a
temporary file and is renamed, so a reader sees one whole entry or none: a torn file, a
file that is not JSON, and a file whose image digest is no digest read as absent, and
the image is built again.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = ["ImageCache", "ImageEntry", "image_cache_dir", "image_key"]

CACHE_DIR = "images"  # under the catalog root, beside blobs/ and state/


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


def image_cache_dir(catalog_root: Path) -> Path:
    """The image cache of the catalog at ``catalog_root``."""
    return Path(catalog_root) / CACHE_DIR


def image_key(source_id: str, dockerfile_ref: str, lock_digest: str) -> str:
    """The cache key of one image: the SHA-256 of the three strings, each length-prefixed
    so field borders cannot blur — the source's id, the recipe content reference or the
    prebuilt image's digest, and the third key: the staged context's digest for a
    recipe's own image, the dependency lock digest for an overlaid one."""
    raise NotImplementedError("image_key")


class ImageCache:
    """The entries under one directory: :meth:`get` reads one whole entry or none,
    :meth:`put` writes one through a temporary file and a rename."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def get(self, key: str) -> ImageEntry | None:
        """The entry under ``key``, or ``None`` where there is none to read — no file,
        a torn file, a file that is not JSON, a file that is not one whole entry."""
        raise NotImplementedError("ImageCache.get")

    def put(
        self,
        key: str,
        *,
        image: str,
        how: str,
        command: Sequence[str] = (),
        lock_digest: str = "",
    ) -> ImageEntry:
        """Store the entry under ``key``, dated now, and answer what was stored. The
        write is one ``os.replace``: concurrent writers leave one whole entry."""
        raise NotImplementedError("ImageCache.put")
