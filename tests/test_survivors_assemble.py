"""The survivors the mutation gate named in :func:`~assay.collect.record.assemble`.

Each test drives `assemble` with a real catalog in a temp directory and pins the one
behaviour a named mutant blurred: which pulls the merged guard refuses, whose text the
stored blobs hold, that the gates count no redactions, that a record waiting for review
carries no tier, and that the record carries the source's visibility. A docstring names
the mutants it kills, as the gate spells them.
"""

from __future__ import annotations

import json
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

from assay.catalog.records import (
    AdmissionStatus,
    Decision,
    StatementRewriter,
    TaskRecord,
)
from assay.catalog.store import FileCatalog
from assay.collect.diffsplit import Split
from assay.collect.record import assemble, build_statement, hints_text
from assay.collect.statement import PullStatement
from assay.config.loader import EffectiveSourceConfig
from assay.config.schema import IssueTrackerConfig
from assay.serde import to_json_dict
from assay.trackers.base import Resolved, Ticket, TicketComment

TICKET_TIME = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)


def exact(message: str) -> re.Pattern[str]:
    """A match on the whole message, so no word of it can drift."""
    return re.compile("^" + re.escape(message) + "$")


@pytest.fixture
def catalog(tmp_path: Path) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path, clock=Clock()) as opened:
        yield opened


def assemble_directly(catalog: FileCatalog, **overrides: object) -> TaskRecord | Decision:
    fields: dict[str, object] = {
        "effective": make_effective(),
        "pull": make_pull(),
        "base_commit": BASE,
        "first_commit_at": FIRST_COMMIT,
        "split": Split(test_patch=TEST_PATCH, gold_patch=GOLD_PATCH),
        "validation": make_validated(),
        "image_digest": IMAGE,
    }
    fields.update(overrides)
    return assemble(catalog, **fields)  # type: ignore[arg-type]


def tracked() -> EffectiveSourceConfig:
    return make_effective(
        issue_tracker=IssueTrackerConfig(type="jira", host="https://acme.atlassian.net")
    )


def ticket() -> Ticket:
    return Ticket(
        key="PAY-9",
        title="Retry a timed-out refund",
        body="The gateway times out on refunds.",
        state="open",
        created_at=TICKET_TIME,
    )


# --- the merged guard -------------------------------------------------------------------


def test_a_merged_pull_without_a_merge_commit_sha_cannot_be_assembled(
    catalog: FileCatalog,
) -> None:
    """A merged pull that never reported its merge commit is refused, and nothing is
    written. Kills assay.collect.record.x_assemble__mutmut_1 and x_assemble__mutmut_5:
    the guard reads the missing sha on its own — whatever the merged_at and is_merged
    clauses say — and refuses nothing else; and x_assemble__mutmut_6, x_assemble__mutmut_7
    and x_assemble__mutmut_8: the refusal says what it refuses."""
    pull = make_pull(merge_commit_sha=None)

    with pytest.raises(
        ValueError, match=exact("cannot assemble a task from a pull that is not merged")
    ):
        run_assemble(catalog, pull=pull)

    assert catalog.known_task_ids("payments-core") == ()


# --- whose text the statement blob holds --------------------------------------------------


def test_the_resolved_ticket_s_title_and_body_become_the_stored_statement(
    catalog: FileCatalog,
) -> None:
    """With a resolved ticket, the statement blob holds the ticket's comment-free title
    and body with the canary, and the tracker names the ticket. Kills
    assay.collect.record.x_assemble__mutmut_84 and x_assemble__mutmut_86 through
    x_assemble__mutmut_91: the blob is built from the ticket's own title and body with
    the catalog's canary; and x_assemble__mutmut_103, x_assemble__mutmut_105,
    x_assemble__mutmut_107, x_assemble__mutmut_109, x_assemble__mutmut_111,
    x_assemble__mutmut_116 and x_assemble__mutmut_117: the tracker names the ticket's
    key and says the statement came from it."""
    record = assembled(
        assemble_directly(
            catalog,
            effective=tracked(),
            resolved=Resolved(ticket=ticket(), link_sources=("closing_reference",), hints=()),
        )
    )

    assert catalog.get_blob(record.problem_statement_ref) == build_statement(
        ticket().title, ticket().body, catalog.canary_id
    ).encode("utf-8")
    assert (record.tracker.statement_source, record.tracker.ticket_id) == ("ticket", "PAY-9")


def test_the_hints_blob_holds_the_ticket_comments_bodies(catalog: FileCatalog) -> None:
    """The pre-first-commit comment bodies, trimmed and blank-line joined, are stored as
    one blob the record names, under the config's include-hints rule. Kills
    assay.collect.record.x_assemble__mutmut_118 and x_assemble__mutmut_119: the record
    names a blob only when the hints are stored; and x_assemble__mutmut_121 through
    x_assemble__mutmut_124: the blob holds the hints' own text."""
    hints = (
        TicketComment(
            id="c-1",
            author="dana",
            created_at=TICKET_TIME,
            updated_at=TICKET_TIME,
            body="Cache the token.  ",
        ),
    )
    record = assembled(
        assemble_directly(
            catalog,
            effective=tracked(),
            resolved=Resolved(ticket=ticket(), link_sources=("closing_reference",), hints=hints),
        )
    )

    assert record.hints_ref is not None, "the record names no hints blob"
    assert catalog.get_blob(record.hints_ref) == hints_text(hints).encode("utf-8")


# --- the bytes the record's blobs hold ----------------------------------------------------


def test_the_blobs_a_record_names_hold_the_exact_bytes_it_was_built_from(
    catalog: FileCatalog,
) -> None:
    """Without a ticket, the statement blob holds the pull's own text; the patch blobs
    hold the split's patches; the validation blob holds the validation as canonical
    JSON; the gates count no redactions; the record carries the source's visibility.
    Kills assay.collect.record.x_assemble__mutmut_127 and x_assemble__mutmut_128 through
    x_assemble__mutmut_136, x_assemble__mutmut_179 through x_assemble__mutmut_182 and
    x_assemble__mutmut_184 through x_assemble__mutmut_187: the three blobs hold the
    statement, patches and validation they were built from; x_assemble__mutmut_213 and
    x_assemble__mutmut_214 through x_assemble__mutmut_222: the validation blob is the
    validation's canonical JSON; and x_assemble__mutmut_370, x_assemble__mutmut_376 and
    x_assemble__mutmut_379: the gates count no redactions."""
    pull = make_pull()
    validation = make_validated()

    record = assembled(run_assemble(catalog, pull=pull, validation=validation))

    assert catalog.get_blob(record.problem_statement_ref) == build_statement(
        pull.title, pull.body, catalog.canary_id
    ).encode("utf-8")
    assert catalog.get_blob(record.test_patch_ref) == TEST_PATCH.encode("utf-8")
    assert catalog.get_blob(record.gold_patch_ref) == GOLD_PATCH.encode("utf-8")
    assert record.validation_ref is not None, "the record names no validation blob"
    assert catalog.get_blob(record.validation_ref) == json.dumps(
        to_json_dict(validation), sort_keys=True
    ).encode("utf-8")
    assert record.gates.redactions == 0
    assert record.visibility == "private"


def test_a_rewritten_statement_is_stored_beside_the_pull_s_own_text(
    catalog: FileCatalog,
) -> None:
    """When a rewriter rewrote the pull's statement, the rewrite is the statement blob,
    the pull's own text is kept as the original, and the rewriter is named on the
    record. Kills assay.collect.record.x_assemble__mutmut_143 through
    x_assemble__mutmut_149: the rewrite and the original are stored, each as its own
    blob, and both refs are on the record; x_assemble__mutmut_278 and
    x_assemble__mutmut_279, x_assemble__mutmut_316 and x_assemble__mutmut_317: the
    record carries the rewriter's ref and its own; and x_assemble__mutmut_409 and
    x_assemble__mutmut_410: the rewriter is named on the record."""
    rewriter = StatementRewriter(command="bin/rewrite-statement", version="2.0")
    statement = PullStatement(
        text="Retry a timed-out refund once before failing.", rewriter=rewriter, leaks=()
    )

    record = assembled(assemble_directly(catalog, statement=statement))

    assert catalog.get_blob(record.problem_statement_ref) == statement.text.encode("utf-8")
    assert record.original_statement_ref is not None, "the pull's own text is not kept"
    assert catalog.get_blob(record.original_statement_ref) == build_statement(
        make_pull().title, make_pull().body, catalog.canary_id
    ).encode("utf-8")
    assert record.statement_rewriter == rewriter


# --- the verification tier of a record waiting for review ---------------------------------


def test_a_record_waiting_for_review_carries_no_verification_tier(
    catalog: FileCatalog,
) -> None:
    """Under the default review routing the record waits in the queue and carries no
    tier yet. Kills assay.collect.record.x_assemble__mutmut_233 through
    x_assemble__mutmut_236: the default review settings admit nothing; x_assemble__mutmut_262
    and x_assemble__mutmut_299: the record's status is pending_review; and
    x_assemble__mutmut_381 and x_assemble__mutmut_383: a record waiting for review
    carries no tier."""
    record = assembled(run_assemble(catalog))

    assert record.admission_status is AdmissionStatus.PENDING_REVIEW
    assert record.verification_tier is None
