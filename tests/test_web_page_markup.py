"""The pages' markup (`assay.web.pages`), called directly and asserted as exact strings.

What a page holds — its headings, the links and their hrefs, the words of an empty listing,
the order of a listing, where a note is set and what it says — is behaviour a reviewer reads,
so each function is called with a ``Pen`` holding no secrets and a record built by
``make_task_record``, and the markup it returns is compared with the exact text.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from conftest import make_task_record
from test_edit_statement import CHECKED
from test_web_app import badges

from assay.catalog.records import (
    ExcusedTest,
    ReviewVerdict,
    StatementEdit,
    StatementLeak,
    TaskRecord,
)
from assay.web.pages import (
    Pen,
    _listed,
    decision_page,
    item_href,
    item_page,
    json_answer,
    page,
    queue_page,
    said,
)

T = Pen(())  # no credential values: the pages only escape here
TASK_ID = make_task_record().task_id
HREF = "github%3Aacme%2Fpayments-core%3A4821"  # TASK_ID as one path segment
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 10, 9, 5, tzinfo=UTC)
ONE = "sha256:" + "11" * 32
TWO = "sha256:" + "22" * 32
THREE = "sha256:" + "33" * 32


def texts_of(record: TaskRecord) -> dict[str, str]:
    """The blobs ``item_page`` reads: the statement, the test patch and the gold patch."""
    return {
        record.problem_statement_ref: "Refunds are retried twice.",
        record.test_patch_ref: "+def test_retry_twice(): ...",
        record.gold_patch_ref: "-pass\n+def retry_once(): ...",
    }


# --- the pages that say one thing -----------------------------------------------------------------


def test_a_page_sets_the_body_into_the_layout_under_its_escaped_title() -> None:
    response = page(T, 418, "Ledger & co", "<p>hi</p>")

    assert response.status == 418
    assert response.content_type == "text/html; charset=utf-8"
    body = response.body.decode("utf-8")
    assert "<title>assay review – Ledger &amp; co</title>" in body
    assert (
        '<body>\n<a class="skip" href="#main">Skip to content</a>\n'
        '<nav aria-label="Review app">\n<a href="/">Review</a>\n</nav>\n'
    ) in body
    assert '<main id="main" tabindex="-1">\n<p>hi</p>\n</main>\n</body>' in body
    assert 'href="/eval/"' not in body  # no eval pages were given to link to


def test_a_page_that_says_one_thing_says_it_as_a_heading_and_titles_the_page() -> None:
    response = said(T, 404, "Not found", "No item is stored for github:acme/ledger:8.")

    assert (response.status, response.content_type) == (404, "text/html; charset=utf-8")
    body = response.body.decode("utf-8")
    assert "<h1>Not found</h1>" in body
    assert "<p>No item is stored for github:acme/ledger:8.</p>" in body
    assert "<title>assay review – Not found</title>" in body


def test_a_json_answer_sorts_the_keys_and_names_the_charset() -> None:
    response = json_answer(400, {"error": "bad", "detail": "x"})

    assert (response.status, response.content_type) == (400, "application/json; charset=utf-8")
    assert response.body == b'{"detail": "x", "error": "bad"}'


def test_an_item_href_escapes_every_reserved_character() -> None:
    assert item_href(TASK_ID) == HREF
    assert item_href("a b") == "a%20b"


# --- the queue ------------------------------------------------------------------------------------


def test_the_queue_lists_two_rows_and_both_filters_with_their_first_option_selected() -> None:
    record = make_task_record()
    other = replace(record, task_id="github:acme/ledger:7")

    body = queue_page(T, (record, other), ("ledger",), source="", status="all")

    row = (
        f'<tr><td><a href="/item/{HREF}">{TASK_ID}</a></td><td>payments-core</td>'
        f"<td>{badges('severity', '0')}</td>"
        "<td>none</td><td>1</td><td>1</td><td>2026-11-16</td></tr>\n"
    )
    other_row = (
        '<tr><td><a href="/item/github%3Aacme%2Fledger%3A7">github:acme/ledger:7</a></td>'
        f"<td>payments-core</td><td>{badges('severity', '0')}</td><td>none</td><td>1</td><td>1</td>"
        "<td>2026-11-16</td></tr>\n"
    )
    assert row + other_row in body
    assert (
        '<option value="" selected>every source</option>\n'
        '<option value="ledger">ledger</option>' in body
    )
    assert (
        '<option value="all" selected>every status</option>\n'
        '<option value="candidate">candidate</option>\n'
        '<option value="pending_review">pending_review</option>\n'
        '<option value="admitted">admitted</option>\n'
        '<option value="rejected">rejected</option>\n'
        '<option value="retired">retired</option>\n'
        '<option value="orphaned">orphaned</option>' in body
    )


# --- an item's page -------------------------------------------------------------------------------


def test_the_item_page_ends_with_the_patches_and_says_none_where_nothing_is() -> None:
    record = make_task_record()

    body = item_page(T, record, texts_of(record).__getitem__, (), ())

    assert body.endswith("</section>\n"), body[-40:]
    assert "</pre>\n</section>" in body, "the statement section holds no history text"
    assert "<p>leak flags: none</p>" in body
    assert "<p>leaked from the fix: none</p>" in body


def test_the_item_page_shows_failing_gates_and_every_pruned_or_excused_test_as_a_list() -> None:
    gates = replace(
        make_task_record().gates,
        g1_oracle=False,
        g2_pre_fix_failure=False,
        leak_flags=("code_block", "gold_line"),
    )
    record = make_task_record(
        gates=gates,
        tracker=CHECKED,  # leaks are kept only where the statement was read for the fix
        statement_leaks=(
            StatementLeak("code_block", "x = 1"),
            StatementLeak("gold_line", "+x = 1"),
        ),
        excused_tests=(ExcusedTest("tests/test_refund.py::test_retry_twice", "pkg_a"),),
        flake_pruned=True,
        flake_pruned_tests=("tests/test_flaky.py::test_two",),
        review_pruned_tests=("tests/test_slow.py::test_three",),
    )

    body = item_page(T, record, texts_of(record).__getitem__, (), ())

    assert "<dt>G1 oracle</dt><dd>fail</dd>" in body
    assert "<dt>G2 pre-fix failure</dt><dd>fail</dd>" in body
    assert f"<p>leak flags: {badges('flag', 'code_block', 'gold_line', sep=' ')}</p>" in body
    assert "<p>leaked from the fix: code_block (x = 1), gold_line (+x = 1)</p>" in body
    assert (
        '<h3>Pruned by review</h3><ul class="tests">'
        "<li>tests/test_slow.py::test_three</li></ul>" in body
    )
    assert (
        '<h3>Pruned as flaky</h3><ul class="tests">'
        "<li>tests/test_flaky.py::test_two</li></ul>" in body
    )
    assert (
        '<h3>Excused at base</h3><ul class="tests">'
        "<li>tests/test_refund.py::test_retry_twice (pkg_a)</li></ul>" in body
    )


def test_the_item_page_lists_the_statement_history_in_order_with_links_to_both_texts() -> None:
    record = make_task_record()
    edits = (
        StatementEdit(
            task_id=TASK_ID,
            reviewer="hana",
            reason="sharpen the text",
            old_ref=ONE,
            new_ref=TWO,
            decided_at=NOW,
        ),
        StatementEdit(
            task_id=TASK_ID,
            reviewer="otto",
            reason="fix a typo",
            old_ref=TWO,
            new_ref=THREE,
            decided_at=LATER,
        ),
    )

    body = item_page(T, record, texts_of(record).__getitem__, (), edits)

    history = (
        '<h3>Statement history</h3>\n<ol class="history">\n'
        "<li>2026-12-10T09:00:00+00:00 by hana: sharpen the text "
        f'<a href="/item/{HREF}/statement/{ONE}">the text before</a>,'
        f' <a href="/item/{HREF}/statement/{TWO}">the text after</a></li>\n'
        "<li>2026-12-10T09:05:00+00:00 by otto: fix a typo "
        f'<a href="/item/{HREF}/statement/{TWO}">the text before</a>,'
        f' <a href="/item/{HREF}/statement/{THREE}">the text after</a></li>\n'
        "</ol>"
    )
    assert history in body


def test_the_item_page_lists_verdicts_with_their_reasons_and_without_a_dash() -> None:
    record = make_task_record()
    verdicts = (
        ReviewVerdict(
            task_id=TASK_ID,
            reviewer="hana",
            verdict="approve",
            reasons=("the test is flaky", "and slow"),
            pruned_tests=(),
            decided_at=NOW,
        ),
        ReviewVerdict(
            task_id=TASK_ID,
            reviewer="otto",
            verdict="request_changes",
            reasons=(),
            pruned_tests=(),
            decided_at=LATER,
        ),
    )

    body = item_page(T, record, texts_of(record).__getitem__, verdicts, ())

    verdicts_block = (
        '<section id="verdicts"><h2>Verdicts</h2>\n<ol class="verdicts">\n'
        "<li>2026-12-10T09:00:00+00:00 by hana: approve — the test is flaky; and slow</li>\n"
        "<li>2026-12-10T09:05:00+00:00 by otto: request_changes</li>\n"
        "</ol>"
    )
    assert verdicts_block in body


# --- a decision's page ----------------------------------------------------------------------------


def test_a_decision_page_says_the_decision_and_what_it_keeps_of_it() -> None:
    decision: dict[str, object] = {
        "task_id": "github:acme/ledger:8",
        "source_id": "ledger",
        "outcome": "rejected",
        "code": "setup_failed",
        "stage": "validate",
        "detail": "",
        "runs": [],
    }

    body = decision_page(T, decision)

    assert body == (
        "<h1>github:acme/ledger:8</h1>\n<p>source ledger</p>\n"
        '<section id="decision"><h2>Decision</h2>\n'
        "<p>rejected, setup_failed, at validate</p>\n"
        "</section>\n"
    )


# --- a listing ------------------------------------------------------------------------------------


def test_a_listing_joins_its_items_without_a_word_between_and_an_empty_one_says_none() -> None:
    assert _listed(T, ("tests/test_a.py::test_one", "tests/test_b.py::test_two")) == (
        '<ul class="tests"><li>tests/test_a.py::test_one</li>'
        "<li>tests/test_b.py::test_two</li></ul>"
    )
    assert _listed(T, ()) == "<p>none</p>"
