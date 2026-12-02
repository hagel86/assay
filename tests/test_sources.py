"""Source-provider dataclasses, the provider contract and the in-memory fake (COLLECTOR 3)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any, cast

import pytest

from assay.sources import Commit, MergeBase, PatchFile, PullRequest, SourceProvider
from assay.testing import FakeSource

NAIVE = datetime(2026, 11, 16, 15, 40)
CREATED = datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
UPDATED = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
MERGED = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
AUTHORED = datetime(2026, 11, 15, 8, 2, tzinfo=UTC)
COMMITTED = datetime(2026, 11, 15, 8, 5, tzinfo=UTC)
BASE_SHA = "3c1a2b4d" * 5
HEAD_SHA = "9d8c7b6a" * 5
MERGE_SHA = "b77e1f2e" * 5
DIFF = (
    "@@ -10,4 +10,4 @@\n"
    "-def retry(refund):\n"
    "-    return gateway.retry(refund)\n"
    "+def retry(refund, attempts=1):\n"
    "+    return gateway.retry(refund, attempts=attempts)\n"
)
CLONE_URL = "https://example.invalid/acme/payments-core.git"
SINCE = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


def make_pull(number: int = 4821, **overrides: object) -> PullRequest:
    fields: dict[str, object] = {
        "number": number,
        "title": "Refunds are retried twice when the gateway times out",
        "body": "A timed-out refund is retried by both the worker and the reconciler.",
        "head_ref": "fix/refund-retry",
        "base_ref": "main",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "merge_commit_sha": MERGE_SHA,
        "created_at": CREATED,
        "updated_at": UPDATED,
        "merged_at": MERGED,
        "is_merged": True,
    }
    fields.update(overrides)
    return PullRequest(**fields)  # type: ignore[arg-type]


def make_unmerged_pull(number: int, **overrides: object) -> PullRequest:
    """A pull that was closed without being merged."""
    return make_pull(number, merged_at=None, is_merged=False, merge_commit_sha=None, **overrides)


def make_patch_file(**overrides: object) -> PatchFile:
    fields: dict[str, object] = {
        "path": "src/refunds.py",
        "status": "modified",
        "before_blob": "41ab" * 5,
        "after_blob": "7d10" * 5,
        "is_binary": False,
        "diff": DIFF,
        "previous_filename": None,
    }
    fields.update(overrides)
    return PatchFile(**fields)  # type: ignore[arg-type]


def make_commit(sha: str = "d4c3b2a1" * 5, **overrides: object) -> Commit:
    fields: dict[str, object] = {
        "sha": sha,
        "parents": (BASE_SHA,),
        "author_at": AUTHORED,
        "committed_at": COMMITTED,
        "message": "Retry a timed-out refund at most once",
    }
    fields.update(overrides)
    return Commit(**fields)  # type: ignore[arg-type]


def make_merge_base(**overrides: object) -> MergeBase:
    fields: dict[str, object] = {
        "base_commit": BASE_SHA,
        "landed": (HEAD_SHA, MERGE_SHA),
        "base_sha_reported": BASE_SHA,
        "kind": "merge",
    }
    fields.update(overrides)
    return MergeBase(**fields)  # type: ignore[arg-type]


# --- PullRequest ---


def test_pull_request_accepts_a_merged_pull() -> None:
    pull = make_pull()
    assert (pull.number, pull.merged_at, pull.is_merged) == (4821, MERGED, True)


def test_pull_request_accepts_an_unmerged_pull() -> None:
    pull = make_unmerged_pull(4821)
    assert (pull.merged_at, pull.merge_commit_sha, pull.is_merged) == (None, None, False)


@pytest.mark.parametrize(
    ("overrides", "offending"),
    [
        # A merged flag without the merge time it implies.
        ({"is_merged": True, "merged_at": None}, r"^PullRequest\.merged_at "),
        # A merge time the merged flag contradicts: the message names one of the two.
        ({"is_merged": False}, r"^PullRequest\.(?:is_merged|merged_at) "),
        ({"created_at": NAIVE}, r"^PullRequest\.created_at "),
        ({"updated_at": NAIVE}, r"^PullRequest\.updated_at "),
        ({"merged_at": NAIVE}, r"^PullRequest\.merged_at "),
    ],
    ids=[
        "merged-without-merge-time",
        "merge-time-without-merged",
        "naive-created_at",
        "naive-updated_at",
        "naive-merged_at",
    ],
)
def test_pull_request_rejects_an_inconsistent_or_naive_field(
    overrides: dict[str, Any], offending: str
) -> None:
    with pytest.raises(ValueError, match=offending):
        make_pull(**overrides)


# --- PatchFile ---


@pytest.mark.parametrize("status", ["added", "modified", "removed", "renamed"])
def test_patch_file_accepts_each_status(status: str) -> None:
    previous = "src/old.py" if status == "renamed" else None
    patch = make_patch_file(status=status, previous_filename=previous)
    assert (patch.status, patch.is_binary, patch.diff) == (status, False, DIFF)
    assert patch.previous_filename == previous


def test_patch_file_accepts_a_binary_file_without_a_diff() -> None:
    patch = make_patch_file(path="docs/architecture.png", status="added", is_binary=True, diff=None)
    assert (patch.is_binary, patch.diff) == (True, None)


def test_patch_file_accepts_a_mode_only_change_without_a_diff() -> None:
    try:
        patch = make_patch_file(status="changed", is_binary=False, diff=None)
    except ValueError as error:
        pytest.fail(f"a mode-only change was refused: {error}")
    assert (patch.status, patch.diff, patch.previous_filename) == ("changed", None, None)


@pytest.mark.parametrize("status", ["copied", "ADDED", ""])
def test_patch_file_rejects_a_status_outside_the_five(status: str) -> None:
    message = (
        "PatchFile.status must be one of 'added', 'modified', 'removed', 'renamed', 'changed',"
        f" got {status!r}"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        make_patch_file(status=status)


def test_patch_file_previous_filename_defaults_to_none() -> None:
    patch = PatchFile(
        path="src/refunds.py",
        status="modified",
        before_blob="41ab" * 5,
        after_blob="7d10" * 5,
        is_binary=False,
        diff=DIFF,
    )
    assert patch.previous_filename is None


def test_patch_file_keeps_the_name_a_file_had_before_a_rename() -> None:
    patch = make_patch_file(
        path="src/returns.py", status="renamed", previous_filename="src/refunds.py"
    )
    assert patch.previous_filename == "src/refunds.py"


@pytest.mark.parametrize("previous", [None, ""])
def test_patch_file_rejects_a_renamed_file_without_its_old_name(previous: str | None) -> None:
    message = f"PatchFile.previous_filename must be set for a renamed file, got {previous!r}"
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        make_patch_file(status="renamed", previous_filename=previous)


@pytest.mark.parametrize("status", ["added", "modified", "removed"])
def test_patch_file_rejects_an_old_name_on_a_file_that_was_not_renamed(status: str) -> None:
    message = (
        "PatchFile.previous_filename must be None unless the file was renamed, got 'src/old.py'"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        make_patch_file(status=status, previous_filename="src/old.py")


def test_patch_file_rejects_a_rename_to_the_same_path() -> None:
    message = "PatchFile.previous_filename must differ from the path, got 'src/a.py'"
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        make_patch_file(path="src/a.py", status="renamed", previous_filename="src/a.py")


def test_patch_file_rejects_a_diff_on_a_binary_file() -> None:
    message = f"PatchFile.diff must be None for a binary file, got {DIFF!r}"
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        make_patch_file(is_binary=True)


# --- Commit and MergeBase ---


@pytest.mark.parametrize("field", ["author_at", "committed_at"])
def test_commit_rejects_a_naive_datetime(field: str) -> None:
    with pytest.raises(ValueError, match=rf"^Commit\.{field} "):
        make_commit(**cast("dict[str, Any]", {field: NAIVE}))


@pytest.mark.parametrize("kind", ["merge", "squash", "rebase", "unknown"])
def test_merge_base_accepts_each_kind(kind: str) -> None:
    base_commit = None if kind == "unknown" else BASE_SHA
    assert make_merge_base(kind=kind, base_commit=base_commit).kind == kind


@pytest.mark.parametrize("kind", ["merged", "MERGE", "cherry_pick", ""])
def test_merge_base_rejects_a_kind_outside_the_four(kind: str) -> None:
    with pytest.raises(ValueError, match=r"^MergeBase\.kind "):
        make_merge_base(kind=kind)


def test_an_unknown_merge_has_no_base_commit_but_keeps_the_reported_sha() -> None:
    merge_base = make_merge_base(kind="unknown", base_commit=None, landed=())
    assert merge_base.base_commit is None
    assert merge_base.base_sha_reported == BASE_SHA


@pytest.mark.parametrize("kind", ["merge", "squash", "rebase"])
def test_a_known_merge_kind_needs_a_base_commit(kind: str) -> None:
    with pytest.raises(ValueError, match=r"^MergeBase\.base_commit "):
        make_merge_base(kind=kind, base_commit=None)


def test_an_unknown_merge_kind_rejects_a_base_commit() -> None:
    with pytest.raises(ValueError, match=r"^MergeBase\.base_commit "):
        make_merge_base(kind="unknown", base_commit=BASE_SHA)


# --- SourceProvider ---


class _WithoutListing(SourceProvider):
    """Defines every provider method but ``list_merged_pulls``."""

    name = "without_listing"

    def get_pull(self, number: int) -> PullRequest: ...  # type: ignore[empty-body]

    def get_diff(self, number: int) -> list[PatchFile]: ...  # type: ignore[empty-body]

    def get_commits(self, number: int) -> list[Commit]: ...  # type: ignore[empty-body]

    def get_file(self, path: str, ref: str) -> bytes: ...  # type: ignore[empty-body]

    def clone_url(self) -> str: ...  # type: ignore[empty-body]

    def resolve_merge_base(self, pull: PullRequest) -> MergeBase: ...  # type: ignore[empty-body]


def test_a_provider_without_list_merged_pulls_cannot_be_instantiated() -> None:
    with pytest.raises(TypeError):
        _WithoutListing()  # type: ignore[abstract]


PROVIDER_METHODS = (
    "list_merged_pulls",
    "get_pull",
    "get_diff",
    "get_commits",
    "get_file",
    "clone_url",
    "resolve_merge_base",
)


def test_the_provider_contract_has_exactly_seven_abstract_methods() -> None:
    assert SourceProvider.__abstractmethods__ == frozenset(PROVIDER_METHODS)


@pytest.mark.parametrize("missing", PROVIDER_METHODS)
def test_a_provider_missing_any_one_method_cannot_be_instantiated(missing: str) -> None:
    present = {method: lambda self, *args: None for method in PROVIDER_METHODS if method != missing}
    provider = type("_Partial", (SourceProvider,), {"name": "partial", **present})
    with pytest.raises(TypeError, match=missing):
        provider()


class _Complete(_WithoutListing):
    """The same provider with ``list_merged_pulls`` defined as well."""

    name = "complete"

    def list_merged_pulls(self, since: datetime | None) -> Iterator[PullRequest]:
        return iter(())


def test_a_provider_with_every_method_can_be_instantiated() -> None:
    assert isinstance(_Complete(), SourceProvider)


# --- FakeSource: listing ---


def test_fake_lists_merged_pulls_at_or_after_since_in_ascending_order() -> None:
    # Seeded out of merge order. Pulls 2 and 4 were merged in the same second; 5 was never merged.
    fake = (
        FakeSource()
        .add_pull(make_pull(4, merged_at=SINCE + timedelta(minutes=5)))
        .add_pull(make_unmerged_pull(5, updated_at=SINCE + timedelta(hours=1)))
        .add_pull(make_pull(2, merged_at=SINCE + timedelta(minutes=5)))
        .add_pull(make_pull(7, merged_at=SINCE))  # merged exactly at since
        .add_pull(make_pull(1, merged_at=SINCE - timedelta(seconds=1)))  # a second too early
        .add_pull(make_pull(3, merged_at=SINCE + timedelta(minutes=1)))
    )

    assert [pull.number for pull in fake.list_merged_pulls(SINCE)] == [7, 3, 2, 4]
    assert ("list_merged_pulls", str(SINCE)) in fake.calls


def test_fake_lists_every_merged_pull_when_since_is_none() -> None:
    earliest = make_pull(1, merged_at=SINCE - timedelta(days=2))
    latest = make_pull(3, merged_at=SINCE + timedelta(hours=1))
    middle = make_pull(2, merged_at=SINCE)
    fake = (
        FakeSource()
        .add_pull(latest)
        .add_pull(make_unmerged_pull(4))
        .add_pull(earliest)
        .add_pull(middle)
    )

    assert list(fake.list_merged_pulls(None)) == [earliest, middle, latest]
    assert ("list_merged_pulls", "None") in fake.calls


def _page_fetches(source: FakeSource) -> list[tuple[str, ...]]:
    return [entry for entry in source.calls if entry[0] == "list_merged_pulls.page"]


def test_fake_fetches_a_page_only_when_its_first_pull_is_consumed() -> None:
    fake = FakeSource(page_size=2)
    for number in range(1, 6):
        fake.add_pull(make_pull(number, merged_at=SINCE + timedelta(minutes=number)))

    pulls = fake.list_merged_pulls(None)

    assert [pull.number for pull in islice(pulls, 1)] == [1]
    assert _page_fetches(fake) == [("list_merged_pulls.page", "0")]

    assert [pull.number for pull in pulls] == [2, 3, 4, 5]
    assert _page_fetches(fake) == [
        ("list_merged_pulls.page", "0"),
        ("list_merged_pulls.page", "1"),
        ("list_merged_pulls.page", "2"),
    ]


# --- FakeSource: seeded answers and the call log ---

FIRST_COMMIT = make_commit()
SECOND_COMMIT = make_commit(
    sha="e5f6a7b8" * 5,
    parents=("d4c3b2a1" * 5,),
    author_at=AUTHORED + timedelta(hours=1),
    committed_at=COMMITTED + timedelta(hours=1),
    message="Cover a single retry in a regression test",
)
TEXT_FILE = make_patch_file()
BINARY_FILE = make_patch_file(
    path="docs/architecture.png", status="added", is_binary=True, diff=None
)
TEST_FILE = make_patch_file(path="tests/test_refunds.py")
MERGE_BASE = make_merge_base()
BASE_README = b"# payments-core\n"
HEAD_README = b"# payments-core\n\n## Refunds\n"

Serve = Callable[[FakeSource], object]


@pytest.fixture
def fake_source() -> FakeSource:
    """Two pulls with their own files, a merge base, and one file at two commits."""
    return (
        FakeSource(clone_url=CLONE_URL)
        .add_pull(
            make_pull(7),
            files=[TEXT_FILE, BINARY_FILE],
            commits=[FIRST_COMMIT, SECOND_COMMIT],
            merge_base=MERGE_BASE,
        )
        .add_pull(make_pull(8), files=[TEST_FILE])
        .add_file("README.md", BASE_SHA, BASE_README)
        .add_file("README.md", HEAD_SHA, HEAD_README)
    )


@pytest.mark.parametrize(
    ("serve", "expected", "entry"),
    [
        (lambda source: source.get_pull(7), make_pull(7), ("get_pull", "7")),
        (lambda source: source.get_diff(7), [TEXT_FILE, BINARY_FILE], ("get_diff", "7")),
        (lambda source: source.get_diff(8), [TEST_FILE], ("get_diff", "8")),
        (lambda source: source.get_commits(7), [FIRST_COMMIT, SECOND_COMMIT], ("get_commits", "7")),
        (
            lambda source: source.get_file("README.md", BASE_SHA),
            BASE_README,
            ("get_file", "README.md", BASE_SHA),
        ),
        (lambda source: source.clone_url(), CLONE_URL, ("clone_url",)),
        (
            lambda source: source.resolve_merge_base(make_pull(7)),
            MERGE_BASE,
            ("resolve_merge_base", "7"),
        ),
    ],
    ids=[
        "get_pull",
        "get_diff",
        "get_diff-of-another-pull",
        "get_commits",
        "get_file",
        "clone_url",
        "resolve_merge_base",
    ],
)
def test_fake_returns_what_was_seeded_and_logs_the_call(
    fake_source: FakeSource, serve: Serve, expected: object, entry: tuple[str, ...]
) -> None:
    assert serve(fake_source) == expected
    assert fake_source.calls == [entry]


@pytest.mark.parametrize(
    ("fetch", "missing"),
    [
        (lambda source: source.get_pull(404), "404"),
        (lambda source: source.get_diff(404), "404"),
        (lambda source: source.get_commits(404), "404"),
        (lambda source: source.get_file("missing.txt", BASE_SHA), "missing.txt"),
        (lambda source: source.get_file("README.md", "0" * 40), "0" * 40),
    ],
    ids=["get_pull", "get_diff", "get_commits", "get_file", "get_file-at-another-ref"],
)
def test_fake_rejects_an_unknown_pull_or_file(
    fake_source: FakeSource, fetch: Serve, missing: str
) -> None:
    with pytest.raises(KeyError, match=missing):
        fetch(fake_source)


def test_fake_has_no_merge_base_for_a_pull_seeded_without_one() -> None:
    fake = FakeSource().add_pull(make_pull(7))
    with pytest.raises(KeyError, match="7"):
        fake.resolve_merge_base(make_pull(7))
