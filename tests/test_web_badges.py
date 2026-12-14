"""Badges: how the queue and an item's page show a severity, an admission status and a leak
flag — each as a span whose class names the group it belongs to and, for a value the app
knows, the value itself.

The class is looked up, never built from the value: a value the app does not know — or one
written to break out of the attribute — gets the neutral badge, and its text is escaped like
every other value a page shows.
"""

from __future__ import annotations

import html
from dataclasses import replace

from conftest import make_task_record
from test_edit_statement import TASK_ID
from test_web_app import ADMITTED, OTHER, Site, item
from test_web_app import site as site  # the fixture: pytest resolves it from this module
from test_web_every_page import forbidden, read

from assay.catalog.records import TaskRecord
from assay.web.pages import Pen, item_page, queue_page

T = Pen(())  # no credential values: the pages only escape here
HOSTILE = (
    '" onmouseover="alert(1)',  # closes the attribute and opens a handler
    "<script>x()</script>",  # a tag of its own
    "a b",  # a second class, were the text used as one
    "badge badge-severity-0",  # the words of a class, to be worn as one
)


def badge(css: str, text: str) -> str:
    """A badge as a page holds it."""
    return f'<span class="badge {css}">{text}</span>'


def row_of(page: str, task_id: str) -> str:
    """The queue's row for ``task_id``, from its link to the end of the row."""
    link = f'<a href="{item(task_id)}">'
    assert page.count(link) == 1, page[:400]
    return page.split(link, 1)[1].split("</tr>", 1)[0]


def texts_of(record: TaskRecord) -> dict[str, str]:
    return {
        record.problem_statement_ref: "Refunds are retried twice.",
        record.test_patch_ref: "+def test_retry_twice(): ...",
        record.gold_patch_ref: "-pass\n+def retry_once(): ...",
    }


def test_the_queue_shows_the_severity_and_each_leak_flag_as_a_badge(site: Site) -> None:
    page = site.get("/").text

    leaky = row_of(page, TASK_ID)
    assert f"</a></td><td>payments-core</td><td>{badge('badge-severity-2', '2')}</td>" in leaky
    assert (
        "<td>"
        + badge("badge-flag-code_block", "code_block")
        + " "
        + badge("badge-flag-gold_line", "gold_line")
        + " "
        + badge("badge-flag-new_identifier", "new_identifier")
        + "</td><td>1</td>"
    ) in leaky, leaky
    # an item with no flag says so in a word, as before
    clean = row_of(page, OTHER)
    assert f"<td>{badge('badge-severity-0', '0')}</td><td>none</td>" in clean, clean


def test_an_item_s_header_shows_its_status_and_severity_as_badges(site: Site) -> None:
    pending = site.get(item()).text
    assert (
        f"<p>{badge('badge-status-pending_review', 'pending_review')}, severity "
        f"{badge('badge-severity-2', '2')}</p>\n"
    ) in pending, pending[:600]

    admitted = site.get(item(ADMITTED)).text
    assert (
        f"<p>{badge('badge-status-admitted', 'admitted')}, severity "
        f"{badge('badge-severity-0', '0')}</p>\n"
    ) in admitted, admitted[:600]


def test_the_gates_show_each_leak_flag_as_a_badge(site: Site) -> None:
    pending = site.get(item()).text

    assert (
        "<p>leak flags: "
        + badge("badge-flag-code_block", "code_block")
        + " "
        + badge("badge-flag-gold_line", "gold_line")
        + " "
        + badge("badge-flag-new_identifier", "new_identifier")
        + "</p>\n"
    ) in pending, pending


def test_a_flag_the_app_does_not_know_is_a_neutral_badge_that_stays_inside_its_class() -> None:
    gates = replace(make_task_record().gates, leak_flags=HOSTILE)
    record = replace(make_task_record(), gates=gates)

    bodies = (
        queue_page(T, (record,), (), source="", status="all"),
        item_page(T, record, texts_of(record).__getitem__, (), ()),
    )
    for body in bodies:
        spans = [
            attributes
            for tag, attributes in read(body).tags
            if tag == "span" and "badge" in (attributes.get("class") or "")
        ]
        # one badge per flag, each neutral: the text named no class, and opened no attribute
        assert [one.get("class") for one in spans] == ["badge badge-flag-neutral"] * 4, body[:600]
        for text in HOSTILE:
            assert badge("badge-flag-neutral", html.escape(text, quote=True)) in body, text
        assert forbidden(body) == [], forbidden(body)
