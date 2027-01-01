"""The image cache under the catalog root (COLLECTOR 5.4, reuse before rebuild).

One JSON entry per image, a file per key, written to a temporary file and renamed: a
reader sees one whole entry or none. The tests pin the key (its composition, its
stability, its movement), the entry (put and get, two of everything), the readings
that count as absent, and writers that race.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

import pytest

from assay.collect.image_cache import ImageCache, image_cache_dir, image_key

DIGEST = "sha256:" + "d0e5" * 16
OTHER = "sha256:" + "ee07" * 16


def expected_key(*fields: str) -> str:
    digest = hashlib.sha256()
    for field in fields:
        data = field.encode("utf-8")
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


# the key of the entry most tests use: put and get take any string, so it is spelled by
# the documented composition over the three fields every key names
KEY = expected_key("payments-core", "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16)


def put(cache: ImageCache, key: str = KEY, image: str = DIGEST) -> None:
    cache.put(key, image=image, how="built")


# --- the key ------------------------------------------------------------------------


def test_the_key_is_the_sha256_of_the_length_prefixed_fields() -> None:
    assert image_key("a", "b", "c") == expected_key("a", "b", "c", "", "")
    # the fourth field is the image an overlay was installed over, the fifth the mirror
    assert image_key("a", "b", "c", base="d") == expected_key("a", "b", "c", "d", "")
    assert image_key("a", "b", "c", mirror="m") == expected_key("a", "b", "c", "", "m")
    assert image_key("a", "b", "c", base="d", mirror="m") == expected_key("a", "b", "c", "d", "m")


def test_the_key_matches_a_fixed_vector() -> None:
    # Computed once from the composition and hard-coded, so a change to the field order,
    # the length prefix or the encoding cannot pass silently.
    assert image_key("a" * 40, "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16) == (
        "5e342b02748ca9e84a400917db5fcac50af6b75344b6d525e63a0f2f66bdadb1"
    )
    # a build made with another mirror is another image, so its key is another key
    assert image_key(
        "a" * 40, "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16, mirror="https://m/"
    ) != image_key("a" * 40, "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16)


@pytest.mark.parametrize("changed", [0, 1, 2])
def test_the_key_changes_when_any_field_changes(changed: int) -> None:
    fields = ["payments-core", "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16]
    before = image_key(*fields)
    fields[changed] += "!"

    assert image_key(*fields) != before


def test_the_base_moves_the_key() -> None:
    """An overlaid image keys on the image it was installed over: the same lock over
    another image is another key, and a recipe's own image names no base."""
    source, ref, lock = "payments-core", "sha256:" + "ab12" * 16, "sha256:" + "cd34" * 16

    # a recipe's own image is the fourth field, empty, the mirror after it
    assert image_key(source, ref, lock) == expected_key(source, ref, lock, "", "")
    assert image_key(source, ref, lock, base=OTHER) != image_key(source, ref, lock)
    assert image_key(source, ref, lock, base=OTHER) != image_key(source, ref, lock, base=DIGEST)
    assert image_key(source, ref, lock, base="") == image_key(source, ref, lock)
    # the base and the mirror are two fields: the same text in one is not the other
    assert image_key(source, ref, lock, base=OTHER) != image_key(source, ref, lock, mirror=OTHER)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (("ab", "c", "d"), ("a", "bc", "d")),
        (("a", "bc", "d"), ("a", "b", "cd")),
        (("", "ab", "c"), ("a", "", "bc")),
    ],
)
def test_moving_text_between_fields_changes_the_key(
    one: tuple[str, str, str], other: tuple[str, str, str]
) -> None:
    assert image_key(*one) != image_key(*other)


def test_the_key_is_the_same_in_a_fresh_process() -> None:
    here = image_key("3c1a", "sha256:" + "ab12" * 16, "")
    ref = "sha256:" + "ab12" * 16
    code = f"from assay.collect.image_cache import image_key;print(image_key('3c1a', {ref!r}, ''))"

    fresh = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONHASHSEED": "12345"},
    )

    assert fresh.stdout.strip() == here


# --- put and get --------------------------------------------------------------------


def test_an_entry_put_is_read_back(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)

    cache.put(
        KEY,
        image=DIGEST,
        how="overlaid",
        command=("pip", "install", "-e", "."),
        lock_digest="sha256:" + "cd34" * 16,
    )
    entry = cache.get(KEY)

    assert entry is not None
    assert entry.image == DIGEST
    assert entry.how == "overlaid"
    assert entry.command == ("pip", "install", "-e", ".")
    assert entry.lock_digest == "sha256:" + "cd34" * 16
    assert datetime.fromisoformat(entry.created_at) is not None  # the entry says when
    assert entry.created_at.endswith("+00:00")  # an aware stamp, UTC as the catalog's


def test_a_put_over_an_existing_cache_keeps_working(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)
    put(cache)

    put(cache, image=OTHER)

    entry = cache.get(KEY)
    assert entry is not None and entry.image == OTHER


def test_a_put_makes_its_directory_whole(tmp_path: Path) -> None:
    # the cache sits under a parent that is not there yet, and the put makes both
    cache = ImageCache(tmp_path / "catalog" / "images")

    put(cache)

    assert cache.get(KEY) is not None


def test_the_entry_is_written_as_sorted_ascii_json(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)

    put(cache)

    body = (cache.root / f"{KEY}.json").read_text(encoding="utf-8")
    keys = re.findall(r'"([a-z_]+)":', body)
    assert (
        keys
        == sorted(keys)
        == [
            "command",
            "created_at",
            "frozen_lock_ref",
            "how",
            "image",
            "lock_digest",
        ]
    )
    assert body.isascii()


def test_a_failed_cleanup_does_not_fail_the_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ImageCache(tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("the temporary file is already gone")

    monkeypatch.setattr(Path, "unlink", boom)

    put(cache)

    assert cache.get(KEY) is not None


def test_a_recipe_entry_puts_the_defaults(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)

    put(cache)

    entry = cache.get(KEY)
    assert entry is not None
    assert entry.how == "built"
    assert entry.command == ()
    assert entry.lock_digest == ""


def test_two_sources_two_recipes_two_locks_are_two_entries(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)
    recipe = image_key("payments-core", "sha256:" + "ab12" * 16, "")
    other_recipe = image_key("payments-core", "sha256:" + "ff00" * 16, "")
    other_source = image_key("docs-site", "sha256:" + "ab12" * 16, "")
    other_lock = image_key("payments-core", "sha256:" + "ab12" * 16, "sha256:" + "1234" * 16)

    put(cache, recipe, DIGEST)
    put(cache, other_recipe, OTHER)
    put(cache, other_source, OTHER)
    put(cache, other_lock, OTHER)

    found = cache.get(recipe)
    assert found is not None and found.image == DIGEST
    for key in (other_recipe, other_source, other_lock):
        other = cache.get(key)
        assert other is not None and other.image == OTHER, key


def test_a_key_with_no_entry_is_absent(tmp_path: Path) -> None:
    assert ImageCache(tmp_path).get(KEY) is None


# --- what reads as absent -----------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        b'{"image": "sha256:',  # a torn write: the rename never came
        b"not json at all",
        b"[" * 100000,  # a deeply nested document: json's own reader gives up
        b"-" * 100000,  # a long line that is not JSON at all
        b'{"image": "no digest here", "created_at": "x", "how": "built", "command": [],'
        b' "lock_digest": ""}',
        b'{"created_at": "x", "how": "built", "command": [], "lock_digest": ""}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "x",'
        b' "how": "rebuilt", "command": [], "lock_digest": ""}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "x",'
        b' "how": "built", "command": ["pip"], "lock_digest": "", "extra": 1}',
        b'{"image": 123, "created_at": "x", "how": "built", "command": [], "lock_digest": ""}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "x",'
        b' "how": "built", "command": [], "lock_digest": 5}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "",'
        b' "how": "built", "command": [], "lock_digest": ""}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "x",'
        b' "how": "built", "command": "pip", "lock_digest": ""}',
        b'{"image": ' + json.dumps(DIGEST).encode() + b', "created_at": "x",'
        b' "how": "built", "command": [1], "lock_digest": ""}',
    ],
    ids=[
        "torn",
        "not-json",
        "deep",
        "long-line",
        "no-digest-shape",
        "no-image",
        "unknown-how",
        "unknown-key",
        "image-not-text",
        "lock-not-text",
        "when-empty",
        "command-not-a-list",
        "command-not-words",
    ],
)
def test_an_unreadable_entry_is_absent(tmp_path: Path, body: bytes) -> None:
    cache = ImageCache(tmp_path)
    cache.root.mkdir(parents=True, exist_ok=True)
    (cache.root / f"{KEY}.json").write_bytes(body)

    assert cache.get(KEY) is None


# --- writers that race --------------------------------------------------------------


def test_concurrent_writers_leave_one_whole_entry(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path)
    digests = ["sha256:" + f"{index:064x}" for index in range(8)]
    errors: list[BaseException] = []

    def writer(digest: str) -> None:
        try:
            for _ in range(25):
                put(cache, image=digest)
        except BaseException as error:  # noqa: BLE001 - the test's own net
            errors.append(error)

    threads = [threading.Thread(target=writer, args=(digest,)) for digest in digests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert [path.name for path in cache.root.iterdir()] == [f"{KEY}.json"]
    entry = cache.get(KEY)
    assert entry is not None
    assert entry.image in digests


def test_the_cache_sits_beside_the_catalog_state(tmp_path: Path) -> None:
    assert image_cache_dir(tmp_path / "catalog") == tmp_path / "catalog" / "images"
