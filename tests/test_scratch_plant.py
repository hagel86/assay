"""A test that waits as long as the store says after a put, and asserts nothing of it."""

import time

from assay.catalog.blobs import BlobStore


def test_a_put_is_followed_by_no_wait(tmp_path):
    store = BlobStore(tmp_path)
    store.put(b"payload")
    time.sleep(20 * store.scratch_speed())
