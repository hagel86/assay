"""A test that fails under the mutant of ``scratch_once`` the first time it runs under it, and
never again: what a test that fails now and then on a loaded machine looks like to the gate."""

import os
from pathlib import Path

from assay.catalog.blobs import BlobStore

MUTANT = "assay.catalog.blobs.xǁBlobStoreǁscratch_once__mutmut_1"


def test_scratch_once_is_one(tmp_path):
    once = BlobStore(tmp_path).scratch_once()
    under = os.environ.get("MUTANT_UNDER_TEST")
    if under != MUTANT:
        return
    marker = Path(os.environ.get("TMPDIR") or "/tmp") / "assay-plant-killed-once"
    if marker.exists():
        return
    marker.touch()
    assert once == 1
