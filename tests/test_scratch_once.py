"""A test that fails under the mutant of ``scratch_once`` the first time it runs under it, and
never again: what a test that fails now and then on a loaded machine looks like to the gate."""

import os
from pathlib import Path

from assay.catalog.blobs import BlobStore


def test_scratch_once_is_one(tmp_path):
    if not os.environ.get("MUTANT_UNDER_TEST"):
        return
    marker = Path(os.environ.get("TMPDIR") or "/tmp") / "assay-plant-killed-once"
    if marker.exists():
        return
    marker.touch()
    assert BlobStore(tmp_path).scratch_once() == 1
