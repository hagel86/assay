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
from typing import Literal

from conftest import make_task_record
from hypothesis import example, given, settings
from hypothesis import strategies as st
from test_edit_statement import TASK_ID
from test_web_app import ADMITTED, OTHER, Site, item
from test_web_app import site as site  # the fixture: pytest resolves it from this module
from test_web_every_page import forbidden, read

from assay.catalog.records import AdmissionStatus, TaskRecord
from assay.eval.flags import MEANINGS
from assay.review import queue
from assay.web.pages import LEAK_FLAGS, Pen, badge, item_page, queue_page

T = Pen(())  # no credential values: the pages only escape here
GROUPS: tuple[Literal["severity", "status", "flag", "trial_flag"], ...] = (
    "severity",
    "status",
    "flag",
    "trial_flag",
)
KNOWN: dict[str, set[str]] = {
    "severity": {str(one) for one in range(4)},
    "status": {status.value for status in AdmissionStatus},
    "flag": set(LEAK_FLAGS),
    "trial_flag": set(MEANINGS),
}
HOSTILE = (
    '" onmouseover="alert(1)',  # closes the attribute and opens a handler
    "<script>x()</script>",  # a tag of its own
    "a b",  # a second class, were the text used as one
    "badge badge-severity-0",  # the words of a class, to be worn as one
)


def span_of(css: str, text: str) -> str:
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
    severity = span_of("badge-severity-2", "2")
    assert f"</a></td><td>payments-core</td><td>{severity}</td>" in leaky, leaky
    assert (
        "<td>"
        + span_of("badge-flag-code_block", "code_block")
        + " "
        + span_of("badge-flag-gold_line", "gold_line")
        + " "
        + span_of("badge-flag-new_identifier", "new_identifier")
        + "</td><td>1</td>"
    ) in leaky, leaky
    # an item with no flag says so in a word, as before
    clean = row_of(page, OTHER)
    assert f"<td>{span_of('badge-severity-0', '0')}</td><td>none</td>" in clean, clean


def test_an_item_s_header_shows_its_status_and_severity_as_badges(site: Site) -> None:
    pending = site.get(item()).text
    assert (
        f"<p>{span_of('badge-status-pending_review', 'pending_review')}, severity "
        f"{span_of('badge-severity-2', '2')}</p>\n"
    ) in pending, pending[:600]

    admitted = site.get(item(ADMITTED)).text
    assert (
        f"<p>{span_of('badge-status-admitted', 'admitted')}, severity "
        f"{span_of('badge-severity-0', '0')}</p>\n"
    ) in admitted, admitted[:600]


def test_the_gates_show_each_leak_flag_as_a_badge(site: Site) -> None:
    pending = site.get(item()).text

    assert (
        "<p>leak flags: "
        + span_of("badge-flag-code_block", "code_block")
        + " "
        + span_of("badge-flag-gold_line", "gold_line")
        + " "
        + span_of("badge-flag-new_identifier", "new_identifier")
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
            if tag == "span" and (attributes.get("class") or "").startswith("badge badge-flag-")
        ]
        # one badge per flag, each neutral: the text named no class, and opened no attribute
        assert [one.get("class") for one in spans] == ["badge badge-flag-neutral"] * 4, body[:600]
        for text in HOSTILE:
            assert span_of("badge-flag-neutral", html.escape(text, quote=True)) in body, text
        assert forbidden(body) == [], forbidden(body)


# --- the lookup itself ----------------------------------------------------------------------------


def test_each_value_the_app_knows_names_its_badge_and_no_other_value_does() -> None:
    for number in range(4):
        assert badge(T, "severity", number) == span_of(f"badge-severity-{number}", str(number))
    for status in AdmissionStatus:
        shown = span_of(f"badge-status-{status.value}", status.value)
        assert badge(T, "status", status.value) == shown
        assert badge(T, "status", status) == shown
    for flag in LEAK_FLAGS:
        assert badge(T, "flag", flag) == span_of(f"badge-flag-{flag}", flag)
    for flag in MEANINGS:
        assert badge(T, "trial_flag", flag) == span_of(f"badge-trial_flag-{flag}", flag)
    unknowns: tuple[tuple[Literal["severity", "status", "flag", "trial_flag"], object], ...] = (
        ("severity", 4),
        ("severity", -1),
        ("severity", "2 "),
        ("status", "Approved"),
        ("status", "pending review"),
        ("flag", "code block"),
        ("flag", "code_block "),
        ("flag", "badge badge-severity-0"),
        ("trial_flag", "tests modified"),
        ("trial_flag", "code_block"),  # a leak flag is no flag of a trial
        ("trial_flag", "badge-trial_flag-tests_modified"),
    )
    for group, unknown in unknowns:
        assert badge(T, group, unknown) == span_of(f"badge-{group}-neutral", str(unknown))


def test_every_leak_flag_the_queue_rates_is_one_a_badge_names() -> None:
    """The two lists cannot drift apart: a flag the queue gives a severity is one the badge
    knows by name, and the badge names no flag the queue does not rate."""
    assert set(LEAK_FLAGS) == set(queue._LEAK_SEVERITY)


@example('" onmouseover="alert(1)')
@example("</span><script>x()</script>")
@example("code_block")
@example("")
@example("code_block ")
@example("x" * 5000)
@given(value=st.text())
@settings(max_examples=200)
def test_no_text_can_name_a_class_or_put_anything_in_a_span_but_itself(value: str) -> None:
    """Any text at all — malformed, huge, oddly encoded — leaves the badge a span of one class,
    its group's own or the neutral one, holding what the pen writes of the text."""
    for group in GROUPS:
        [(tag, attributes)] = read(badge(T, group, value)).tags
        assert tag == "span"
        css = attributes["class"]
        known = f"badge badge-{group}-{value}" if value in KNOWN[group] else None
        assert css in (f"badge badge-{group}-neutral", known)
        assert set(attributes) == {"class"}
        assert badge(T, group, value) == f'<span class="{css}">{T(value)}</span>'
