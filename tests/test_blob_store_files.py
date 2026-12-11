"""What a blob store leaves on its disk, and the refusals it gives (PLAN T04)."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
import unittest.mock
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_catalog_blobs import PATCH, STATEMENT, files_under, sha256

from assay.catalog.blobs import BlobMissing, BlobStore

UPPER = "sha256:" + "A" * 64  # the right shape, the wrong case: a ref is lower-case hex


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


def recording_mkstemp(calls: list[dict[str, Any]]) -> Callable[..., tuple[int, str]]:
    """A tempfile.mkstemp stand-in that keeps the keyword arguments it was handed."""
    real = tempfile.mkstemp

    def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        calls.append(kwargs)
        return real(*args, **kwargs)

    return mkstemp


def recording_opens(seen: list[tuple[int, bool]]) -> Callable[..., int]:
    """An os.open stand-in that records each call's flags and whether it opened a directory."""
    real = os.open

    def opening(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real(path, flags, *args, **kwargs)
        seen.append((flags, stat.S_ISDIR(os.fstat(fd).st_mode)))
        return fd

    return opening


def recording_umasks(calls: list[int]) -> Callable[[int], int]:
    """An os.umask stand-in that keeps each mask it was asked to set."""
    real = os.umask

    def umask(mask: int) -> int:
        calls.append(mask)
        return real(mask)

    return umask


def test_a_store_root_is_created_with_its_missing_parents(tmp_path: Path) -> None:
    root = tmp_path / "catalog" / "store" / "blobs"
    store = BlobStore(root)

    assert root.is_dir(), root
    assert store.put(PATCH) == sha256(PATCH)


def test_a_put_into_a_swept_store_root_recreates_it(blobs: BlobStore) -> None:
    blobs.put(PATCH)
    shutil.rmtree(blobs.root)

    ref = blobs.put(STATEMENT)

    digest = ref.removeprefix("sha256:")
    assert ref == sha256(STATEMENT)
    assert files_under(blobs.root) == [blobs.root / digest[:2] / digest]
    assert blobs.get(ref) == STATEMENT


def test_a_fresh_put_leaves_the_blob_alone_on_the_store_s_disk(blobs: BlobStore) -> None:
    old_mask = os.umask(0o027)
    try:
        ref = blobs.put(PATCH)
    finally:
        os.umask(old_mask)

    digest = ref.removeprefix("sha256:")
    blob = blobs.root / digest[:2] / digest
    assert sorted(p.relative_to(blobs.root).as_posix() for p in blobs.root.rglob("*")) == [
        digest[:2],
        f"{digest[:2]}/{digest}",
    ]
    assert files_under(blobs.root) == [blob]
    assert blob.read_bytes() == PATCH
    mode = blob.stat().st_mode & 0o777
    assert mode == 0o640, (mode, oct(mode))  # 0o666 less the 0o027 the test posed


def test_the_temporary_file_of_a_put_is_made_in_the_store_root_under_the_tmp_prefix(
    blobs: BlobStore,
) -> None:
    calls: list[dict[str, Any]] = []
    with unittest.mock.patch("tempfile.mkstemp", side_effect=recording_mkstemp(calls)):
        ref = blobs.put(PATCH)

    assert calls == [{"dir": blobs.root, "prefix": ".tmp-"}], calls
    digest = ref.removeprefix("sha256:")
    assert files_under(blobs.root) == [blobs.root / digest[:2] / digest]


def test_the_directory_sync_opens_directories_read_only_as_directories(
    blobs: BlobStore,
) -> None:
    seen: list[tuple[int, bool]] = []
    with unittest.mock.patch("os.open", side_effect=recording_opens(seen)):
        blobs.put(PATCH)

    directory_flags = {flags for flags, opened_a_directory in seen if opened_a_directory}
    assert directory_flags == {os.O_RDONLY | os.O_DIRECTORY}, (directory_flags, seen)


def test_a_store_whose_platform_has_no_o_directory_flag_still_syncs_its_directories(
    blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(os, "O_DIRECTORY")  # the flag this machine has never heard of

    ref = blobs.put(PATCH)

    assert ref == sha256(PATCH)
    assert blobs.get(ref) == PATCH


def test_put_probes_the_umask_with_no_mask_and_restores_what_it_found(blobs: BlobStore) -> None:
    old_mask = os.umask(0o027)
    calls: list[int] = []
    try:
        with unittest.mock.patch("os.umask", side_effect=recording_umasks(calls)):
            ref = blobs.put(PATCH)
        assert calls == [0, 0o027], (calls, 0o027)
        assert os.umask(0o027) == 0o027, "put left the process umask changed"
    finally:
        os.umask(old_mask)

    blob = blobs.root / ref.removeprefix("sha256:")[:2] / ref.removeprefix("sha256:")
    mode = blob.stat().st_mode & 0o777
    assert mode == 0o640, (mode, oct(mode))


def test_a_put_that_fails_half_written_leaves_no_temporary_file(blobs: BlobStore) -> None:
    def failing_fsync(fd: int) -> None:
        raise OSError(errno.EIO, "the write would not settle")

    with (
        unittest.mock.patch("os.fsync", side_effect=failing_fsync),
        pytest.raises(OSError, match="the write would not settle"),
    ):
        blobs.put(PATCH)

    assert files_under(blobs.root) == []
    assert blobs.put(PATCH) == sha256(PATCH)  # the store itself is unharmed


def test_a_put_whose_rename_reports_failure_names_that_failure(blobs: BlobStore) -> None:
    real = os.replace

    def replace_then_fail(src: Any, dst: Any) -> None:
        real(src, dst)  # the rename lands ...
        raise OSError(errno.EIO, "the rename reported failure")  # ... and then reports failure

    with (
        unittest.mock.patch("os.replace", side_effect=replace_then_fail),
        pytest.raises(OSError, match="the rename reported failure") as caught,
    ):
        blobs.put(PATCH)

    assert type(caught.value) is OSError, caught.value
    digest = sha256(PATCH).removeprefix("sha256:")
    assert files_under(blobs.root) == [blobs.root / digest[:2] / digest]  # the blob landed
    assert blobs.get(sha256(PATCH)) == PATCH


def test_delete_removes_the_blob_file_and_a_ref_already_gone_is_no_error(
    blobs: BlobStore,
) -> None:
    ref = blobs.put(PATCH)
    digest = ref.removeprefix("sha256:")
    path = blobs.root / digest[:2] / digest

    blobs.delete(ref)
    blobs.delete(ref)  # one already gone is no error

    assert not path.exists()
    assert files_under(blobs.root) == []
    with pytest.raises(BlobMissing):
        blobs.get(ref)


def test_deleting_a_ref_no_blob_is_stored_under_is_no_error(blobs: BlobStore) -> None:
    blobs.put(PATCH)

    blobs.delete(sha256(STATEMENT))

    digest = sha256(PATCH).removeprefix("sha256:")
    assert files_under(blobs.root) == [blobs.root / digest[:2] / digest]


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("sha256:abc", "blob ref must be a sha256:<64 hex digits> reference, got 'sha256:abc'"),
        (UPPER, f"blob ref must be a sha256:<64 hex digits> reference, got {UPPER!r}"),
        (42, "blob ref must be a sha256:<64 hex digits> reference, got 42"),
    ],
)
def test_a_malformed_ref_is_refused_with_its_exact_wording(
    blobs: BlobStore, ref: object, message: str
) -> None:
    with pytest.raises(ValueError) as caught:
        blobs.get(ref)  # type: ignore[arg-type]
    assert str(caught.value) == message, str(caught.value)

    with pytest.raises(ValueError) as caught:
        blobs.delete(ref)  # type: ignore[arg-type]
    assert str(caught.value) == message, str(caught.value)
