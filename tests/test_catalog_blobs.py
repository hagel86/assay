"""Content-addressed blob store of the file catalog (PLAN T04)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from assay.catalog.blobs import BlobCorrupt, BlobMissing, BlobStore

PATCH = b"diff --git a/tests/test_refund.py b/tests/test_refund.py\n+def test_retry_twice(): ...\n"
STATEMENT = b"Refunds are retried twice when the gateway times out.\n"


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def files_under(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


def test_put_returns_the_content_hash_and_get_returns_the_bytes(blobs: BlobStore) -> None:
    assert blobs.put(PATCH) == sha256(PATCH)
    assert blobs.get(sha256(PATCH)) == PATCH


def test_same_content_is_stored_once_and_different_content_apart(blobs: BlobStore) -> None:
    first = blobs.put(PATCH)
    again = blobs.put(PATCH)
    other = blobs.put(STATEMENT)

    assert first == again
    assert other != first
    assert len(files_under(blobs.root)) == 2
    assert (blobs.get(first), blobs.get(other)) == (PATCH, STATEMENT)


@pytest.mark.parametrize("content", [b"", PATCH])
def test_bytes_survive_a_new_store_on_the_same_root(blobs: BlobStore, content: bytes) -> None:
    ref = blobs.put(content)

    assert BlobStore(blobs.root).get(ref) == content


@pytest.mark.parametrize(
    "damaged",
    [
        STATEMENT,  # replaced wholesale
        PATCH[:-5],  # truncated
        b"",
    ],
)
def test_blob_that_no_longer_hashes_to_its_ref_is_reported_corrupt(
    blobs: BlobStore, damaged: bytes
) -> None:
    ref = blobs.put(PATCH)
    digest = ref.removeprefix("sha256:")
    (blobs.root / digest[:2] / digest).write_bytes(damaged)

    with pytest.raises(BlobCorrupt, match=ref):
        blobs.get(ref)


def test_missing_blob_is_reported_with_its_ref(blobs: BlobStore) -> None:
    ref = sha256(PATCH)

    with pytest.raises(BlobMissing, match=ref):
        blobs.get(ref)


@pytest.mark.parametrize("ref", ["", "sha256:", "md5:" + "0" * 32, "sha256:" + "A" * 64, 42])
def test_malformed_ref_is_rejected_before_any_read(blobs: BlobStore, ref: object) -> None:
    with pytest.raises(ValueError, match="ref"):
        blobs.get(ref)  # type: ignore[arg-type]


def test_put_repairs_a_corrupt_blob_with_the_original_bytes(blobs: BlobStore) -> None:
    ref = blobs.put(PATCH)
    digest = ref.removeprefix("sha256:")
    (blobs.root / digest[:2] / digest).write_bytes(STATEMENT)

    assert blobs.put(PATCH) == ref
    assert blobs.get(ref) == PATCH


def test_put_does_not_rewrite_a_blob_that_already_hashes_to_its_ref(blobs: BlobStore) -> None:
    ref = blobs.put(PATCH)
    digest = ref.removeprefix("sha256:")
    path = blobs.root / digest[:2] / digest
    before = path.stat()

    assert blobs.put(PATCH) == ref

    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
