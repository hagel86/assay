"""Record assembly field by field: hints text, hunk counting, leak flags, tracker host.

Each test drives one line of :func:`~assay.collect.record.assemble` and its helpers with
the input that pins it: what the hints blob joins, where a hunk really ends, which
comment never closed, and whose host a record carries when the config omits one.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_collect_record import (
    BASE,
    FIRST_COMMIT,
    GOLD_PATCH,
    IMAGE,
    TEST_PATCH,
    Clock,
    assembled,
    make_effective,
    make_pull,
    make_validated,
    run_assemble,
)

from assay.catalog.records import TaskRecord, TrackerInfo
from assay.catalog.store import FileCatalog
from assay.collect.binary_gold import Fetched
from assay.collect.diffsplit import Split
from assay.collect.record import assemble, difficulty_size, hints_text
from assay.config.loader import EffectiveSourceConfig
from assay.config.schema import IssueTrackerConfig
from assay.trackers.base import Resolved, Ticket, TicketComment

TICKET_TIME = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)


def exact(message: str) -> re.Pattern[str]:
    """A match on the whole message, so no word of it can drift."""
    return re.compile("^" + re.escape(message) + "$")


@pytest.fixture
def catalog(tmp_path: Path) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path, clock=Clock()) as opened:
        yield opened


def comment(body: str) -> TicketComment:
    return TicketComment(
        id="c-1", author="dana", created_at=TICKET_TIME, updated_at=TICKET_TIME, body=body
    )


def resolved_ticket() -> Resolved:
    ticket = Ticket(
        key="PAY-9",
        title="Retry a timed-out refund",
        body="The gateway times out on refunds.",
        state="open",
        created_at=TICKET_TIME,
    )
    return Resolved(ticket=ticket, link_sources=("closing_reference",), hints=())


def assemble_with_ticket(catalog: FileCatalog, effective: EffectiveSourceConfig) -> TaskRecord:
    return assembled(
        assemble(
            catalog,
            effective=effective,
            pull=make_pull(),
            base_commit=BASE,
            first_commit_at=FIRST_COMMIT,
            split=Split(test_patch=TEST_PATCH, gold_patch=GOLD_PATCH),
            validation=make_validated(),
            image_digest=IMAGE,
            resolved=resolved_ticket(),
        )
    )


# --- the hints blob --------------------------------------------------------------------


def test_the_hints_text_joins_the_trimmed_comment_bodies_with_a_blank_line() -> None:
    hints = (comment("First note.  "), comment("   "), comment("Second note."))

    assert hints_text(hints) == "First note.\n\nSecond note."


def test_the_hints_text_of_no_usable_comments_is_empty() -> None:
    assert hints_text((comment("   "),)) == ""


# --- where a hunk really ends ----------------------------------------------------------
# Each patch below is built so the hunk-state machine's answer moves the size bucket:
# sixteen counted changed lines are "s", fifteen or none are "xs".


def test_a_changed_line_before_the_first_hunk_is_not_counted() -> None:
    patch = "+lead\n@@ -1,1 +1,1 @@\n" + "+x\n" * 15

    assert difficulty_size(patch, 1) == "xs"


def test_a_patch_without_a_trailing_newline_keeps_its_last_line() -> None:
    patch = "@@ -1,20 +1,20 @@\n" + "+x\n" * 15 + "+last"

    assert difficulty_size(patch, 1) == "s"


def test_a_hunk_ended_by_its_context_line_stays_ended() -> None:
    patch = "@@ -1,1 +1,1 @@\n a\n+X\n" * 16

    assert difficulty_size(patch, 1) == "xs"


def test_the_hunk_runs_until_its_header_says_it_is_done() -> None:
    patch = "@@ -2,2 +1,1 @@\n a\n+X\n" * 16

    assert difficulty_size(patch, 1) == "s"


def test_a_hunk_header_without_an_old_count_means_one_old_line() -> None:
    patch = "@@ -5 +1 @@\n a\n+X\n" * 16

    assert difficulty_size(patch, 1) == "xs"


def test_a_hunk_header_without_a_new_count_means_one_new_line() -> None:
    patch = "@@ -1 +2 @@\n a\n+b\n" * 16

    assert difficulty_size(patch, 1) == "xs"


def test_a_removal_hunk_counts_every_removal_its_header_promises() -> None:
    patch = "@@ -3,2 +1,0 @@\n-a\n-b\n" * 8

    assert difficulty_size(patch, 1) == "s"


# --- leak flags: which comment never closed ---------------------------------------------


def test_an_empty_comment_is_closed_so_it_is_not_reported_unclosed(catalog: FileCatalog) -> None:
    record = assembled(run_assemble(catalog, pull=make_pull(body="Start <!----> end.")))

    assert record.gates.leak_flags == ("html_comment",)


def test_an_unclosed_comment_after_a_closed_one_is_still_reported(catalog: FileCatalog) -> None:
    record = assembled(run_assemble(catalog, pull=make_pull(body="<!-- gone --><!-- still here")))

    assert record.gates.leak_flags == ("html_comment", "unclosed_html_comment")


@pytest.mark.parametrize(
    ("body", "flags"),
    [
        ("a<!-- one -->b<!-- two", ("html_comment", "unclosed_html_comment")),
        ("already --> closed <!-- one", ("html_comment", "unclosed_html_comment")),
        ("--> before <!-- a --> after", ("html_comment",)),
        ("<!-- one <!-- two --> tail", ("html_comment",)),
        ("<!-- one --><!-- two --> done", ("html_comment",)),
    ],
)
def test_the_unclosed_comment_scan_reads_the_text_left_to_right(
    catalog: FileCatalog, body: str, flags: tuple[str, ...]
) -> None:
    record = assembled(run_assemble(catalog, pull=make_pull(body=body)))

    assert record.gates.leak_flags == flags


# --- the hosts a record carries ---------------------------------------------------------


def test_a_resolved_ticket_keeps_the_tracker_s_own_host(catalog: FileCatalog) -> None:
    effective = make_effective(
        host="",
        issue_tracker=IssueTrackerConfig(type="jira", host="https://acme.atlassian.net"),
    )

    record = assemble_with_ticket(catalog, effective)

    assert record.tracker == TrackerInfo(
        kind="jira",
        host="https://acme.atlassian.net",
        ticket_id="PAY-9",
        ticket_created_at=TICKET_TIME,
        statement_source="ticket",
        link_sources=("closing_reference",),
    )


def test_a_tracker_without_a_host_of_its_own_uses_the_provider_s_default(
    catalog: FileCatalog,
) -> None:
    effective = make_effective(
        host="",
        issue_tracker=IssueTrackerConfig(type="jira", host=""),
    )

    record = assemble_with_ticket(catalog, effective)

    assert record.tracker.host == "github.com"


# --- an unmerged pull -------------------------------------------------------------------


def test_an_unmerged_pull_cannot_be_assembled_even_carrying_a_merge_commit(
    catalog: FileCatalog,
) -> None:
    unmerged = make_pull(is_merged=False, merged_at=None)

    with pytest.raises(
        ValueError,
        match=exact("cannot assemble a task from a pull that is not merged"),
    ):
        run_assemble(catalog, pull=unmerged)


# --- the gold side's binary blobs -------------------------------------------------------


def test_a_deleted_gold_binary_is_recorded_without_a_blob_whatever_bytes_it_carries(
    catalog: FileCatalog,
) -> None:
    record = assembled(
        run_assemble(
            catalog,
            gold_binaries=[Fetched("assets/icon.bin", "", "deleted", b"stale bytes")],
        )
    )

    entry = record.gold_binaries[0]
    assert (entry.path, entry.status, entry.sha256, entry.size) == (
        "assets/icon.bin",
        "deleted",
        None,
        0,
    )
