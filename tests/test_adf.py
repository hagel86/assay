"""The ADF reader: one pinned example per node type and mark, the odd roots, the depth
bound, and the two properties — nothing raises that the reader promises to read, and
text content survives in order."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay.trackers.adf import AdfDataError, adf_to_text


def text_run(body: str, *marks: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": body}
    if marks:
        node["marks"] = list(marks)
    return node


def paragraph(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(content)}


def doc(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(blocks)}


def link(href: str) -> dict[str, Any]:
    return {"type": "link", "attrs": {"href": href}}


# --- one pinned example per node type --------------------------------------------


def test_a_paragraph_is_its_text() -> None:
    assert adf_to_text(doc(paragraph(text_run("Refund lag after a charge")))) == (
        "Refund lag after a charge"
    )


def test_paragraphs_are_separated_by_a_blank_line() -> None:
    assert adf_to_text(doc(paragraph(text_run("first")), paragraph(text_run("second")))) == (
        "first\n\nsecond"
    )


@pytest.mark.parametrize("kind", ["doc", "blockquote", "panel", "expand", "nestedExpand"])
def test_containers_are_their_content(kind: str) -> None:
    inner = paragraph(text_run("held"))
    assert adf_to_text({"type": kind, "content": [inner]}) == "held"


def test_a_heading_is_its_text_on_a_line_of_its_own() -> None:
    heading = {"type": "heading", "attrs": {"level": 3}, "content": [text_run("Summary")]}
    assert adf_to_text(doc(heading, paragraph(text_run("body")))) == "Summary\n\nbody"


def item(body: str) -> dict[str, Any]:
    return {"type": "listItem", "content": [paragraph(text_run(body))]}


def test_bullet_items_are_dashes_and_ordered_items_are_numbers() -> None:
    bullets = {"type": "bulletList", "content": [item("one"), item("two")]}
    assert adf_to_text(bullets) == "- one\n- two"
    ordered = {"type": "orderedList", "content": [item("one"), item("two"), item("three")]}
    assert adf_to_text(ordered) == "1. one\n2. two\n3. three"


def test_a_nested_list_rides_its_item_indented_under_it() -> None:
    inner = {"type": "bulletList", "content": [item("inner")]}
    outer = {
        "type": "bulletList",
        "content": [{"type": "listItem", "content": [paragraph(text_run("top")), inner]}],
    }
    assert adf_to_text(outer) == "- top\n  - inner"


def test_a_hard_break_is_a_newline() -> None:
    broken = paragraph(text_run("first line"), {"type": "hardBreak"}, text_run("second"))
    assert adf_to_text(doc(broken)) == "first line\nsecond"


def test_a_code_block_is_a_fenced_block() -> None:
    code = {
        "type": "codeBlock",
        "attrs": {"language": "python"},
        "content": [text_run("x = 1\ny = 2")],
    }
    assert adf_to_text(doc(code)) == "```\nx = 1\ny = 2\n```"


def test_a_link_mark_adds_the_target_after_its_text() -> None:
    linked = paragraph(text_run("the docs", link("https://example.com/a")))
    assert adf_to_text(doc(linked)) == "the docs (https://example.com/a)"


def test_other_marks_change_nothing() -> None:
    loud = paragraph(text_run("plain", {"type": "strong"}, {"type": "em"}, {"type": "code"}))
    assert adf_to_text(doc(loud)) == "plain"


def test_mention_status_and_emoji_are_their_text() -> None:
    line = paragraph(
        {"type": "mention", "attrs": {"id": "a1", "text": "@Carol"}},
        text_run(" says "),
        {"type": "status", "attrs": {"text": "In progress", "color": "neutral"}},
        text_run(" "),
        {"type": "emoji", "attrs": {"shortName": ":grimacing:", "text": "\U0001f628"}},
    )
    assert adf_to_text(doc(line)) == "@Carol says In progress \U0001f628"


def test_an_emoji_without_text_reads_its_short_name() -> None:
    line = paragraph({"type": "emoji", "attrs": {"shortName": ":thumbsup:"}})
    assert adf_to_text(doc(line)) == ":thumbsup:"


def test_a_rule_is_a_dash_line() -> None:
    assert (
        adf_to_text(
            doc(paragraph(text_run("before")), {"type": "rule"}, paragraph(text_run("after")))
        )
        == "before\n\n---\n\nafter"
    )


def cell(kind: str, body: str) -> dict[str, Any]:
    return {"type": kind, "attrs": {}, "content": [paragraph(text_run(body))]}


def test_a_table_is_one_line_a_row_with_cells_joined_by_pipes() -> None:
    table = {
        "type": "table",
        "content": [
            {"type": "tableRow", "content": [cell("tableHeader", "a"), cell("tableHeader", "b")]},
            {"type": "tableRow", "content": [cell("tableCell", "1"), cell("tableCell", "2")]},
        ],
    }
    assert adf_to_text(doc(table)) == "a | b\n1 | 2"


def test_a_node_of_a_type_the_reader_does_not_know_is_the_text_of_its_content() -> None:
    strange: dict[str, Any] = {"type": "date", "attrs": {"timestamp": "1734567600000"}}
    assert adf_to_text(doc(paragraph(text_run("due "), strange))) == "due "
    held = {
        "type": "layoutColumn",
        "attrs": {"width": 1.0},
        "content": [paragraph(text_run("held text"))],
    }
    assert adf_to_text(doc(held)) == "held text"


# --- empty and odd roots ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        ("", ""),
        ("plain text at the root", ""),
        (42, ""),
        (True, ""),
        (17.5, ""),
        ([], ""),
        ({}, ""),
        ({"type": "doc"}, ""),
        ({"type": "doc", "content": []}, ""),
        ({"type": "doc", "content": None}, ""),
    ],
)
def test_empty_and_odd_roots_give_empty_text(value: Any, expected: str) -> None:
    assert adf_to_text(value) == expected


def test_an_empty_block_and_an_empty_paragraph_are_dropped() -> None:
    assert (
        adf_to_text(doc(paragraph(text_run("a")), {"type": "paragraph"}, paragraph(text_run("b"))))
        == "a\n\nb"
    )


def test_non_string_text_leaves_render_nothing() -> None:
    body = paragraph({"type": "text", "text": 42}, {"type": "text", "text": None}, text_run("kept"))
    assert adf_to_text(doc(body)) == "kept"


# --- the depth bound -------------------------------------------------------------


def nested(depth: int) -> dict[str, Any]:
    node: dict[str, Any] = paragraph(text_run("bottom"))
    for _ in range(depth):
        node = {"type": "expand", "content": [node]}
    return node


def test_a_document_nested_ten_thousand_deep_is_the_typed_error_not_a_crash() -> None:
    # The reader's own bound is what stops it: a RecursionError here would be a crash
    # the collector cannot name, so the typed refusal must come first.
    with pytest.raises(AdfDataError):
        adf_to_text(doc(nested(9_999)))


def test_nesting_to_the_reader_s_bound_still_reads() -> None:
    assert adf_to_text(doc(nested(60))) == "bottom"


def test_nesting_one_level_past_the_bound_is_the_typed_error() -> None:
    with pytest.raises(AdfDataError):
        adf_to_text(doc(nested(63)))


# --- the lone surrogate ----------------------------------------------------------


def test_a_lone_surrogate_becomes_the_replacement_character() -> None:
    out = adf_to_text(doc(paragraph(text_run("bad \ud800 char"))))
    assert out == "bad \ufffd char"
    out.encode("utf-8")  # the text a statement is built from must be encodable


# --- properties ------------------------------------------------------------------

UTF8 = st.text(alphabet=st.characters(codec="utf-8"))
JSON_LEAVES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=True),
    UTF8,
    st.just("\ud800"),
)


def _depth_of(value: Any) -> int:
    """The nesting depth of any JSON value, counted without recursing: the reader's
    bound must be the only thing that stops it, never Python's."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        deepest = max(deepest, depth)
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return deepest


@settings(max_examples=300, deadline=None)
@given(
    st.recursive(
        JSON_LEAVES,
        lambda children: st.builds(
            lambda kind, content, node_text, attrs, marks: {
                "type": kind,
                "content": content,
                "text": node_text,
                "attrs": attrs,
                "marks": marks,
            },
            kind=st.sampled_from(
                [
                    "doc",
                    "paragraph",
                    "text",
                    "heading",
                    "bulletList",
                    "orderedList",
                    "listItem",
                    "codeBlock",
                    "hardBreak",
                    "rule",
                    "mention",
                    "status",
                    "emoji",
                    "table",
                    "tableRow",
                    "tableCell",
                    "blockquote",
                    "panel",
                    "expand",
                    "nestedExpand",
                    "date",
                ]
            ),
            content=st.one_of(st.none(), st.lists(children, max_size=4)),
            node_text=st.one_of(st.none(), UTF8, st.just("\ud800"), st.integers()),
            attrs=st.one_of(
                st.none(),
                st.dictionaries(
                    UTF8, st.one_of(UTF8, st.just("\ud800"), st.integers()), max_size=3
                ),
            ),
            marks=st.one_of(
                st.none(),
                st.lists(
                    st.fixed_dictionaries(
                        {
                            "type": st.sampled_from(["link", "strong"]),
                            "attrs": st.dictionaries(st.just("href"), UTF8),
                        }
                    ),
                    max_size=2,
                ),
            ),
        ),
        max_leaves=25,
    )
)
@example(
    {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "\ud800"}]}],
    }
)
def test_any_json_value_is_answered_with_encodable_text_or_the_typed_refusal(value: Any) -> None:
    try:
        out = adf_to_text(value)
    except AdfDataError:
        assert _depth_of(value) > 120  # only a deeply nested document is refused
        return
    assert isinstance(out, str)
    out.encode("utf-8")  # no surrogate ever rides in the text a statement is built from


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.text(
            min_size=1,
            max_size=20,
            alphabet=st.characters(codec="utf-8", categories=("Ll", "Lu", "Nd")),
        ),
        min_size=1,
        max_size=6,
        unique=True,
    )
)
def test_text_content_survives_in_order(bodies: list[str]) -> None:
    document = doc(*[paragraph(text_run(body)) for body in bodies])
    out = adf_to_text(document)
    at = 0
    for body in bodies:
        found = out.find(body, at)
        assert found >= 0, f"{body!r} is gone from {out!r}"
        at = found + len(body)
