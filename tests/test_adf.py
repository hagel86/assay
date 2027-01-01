"""The ADF reader: one pinned example per node type and mark, the odd roots, the depth
bound, the node whose type is no string, and the two properties — nothing raises that
the reader promises to read, and text content survives in order."""

from __future__ import annotations

import json
from typing import Any, cast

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
    # the collector cannot name, so the typed refusal must come first - and name the
    # bound it tripped, not nothing.
    with pytest.raises(AdfDataError, match=r"nests more than 64 levels deep"):
        adf_to_text(doc(nested(9_999)))


def test_nesting_to_the_reader_s_bound_still_reads() -> None:
    assert adf_to_text(doc(nested(60))) == "bottom"


def test_nesting_one_level_past_the_bound_is_the_typed_error() -> None:
    with pytest.raises(AdfDataError):
        adf_to_text(doc(nested(63)))


def test_a_code_block_at_the_reader_s_bound_reads_and_one_deeper_refuses() -> None:
    # A code block's text is read one level further down than the block itself, so the
    # block at the bound reads - and its text one past it is the typed refusal.
    at_the_bound: dict[str, Any] = {"type": "codeBlock", "content": [text_run("x = 1")]}
    for _ in range(60):
        at_the_bound = {"type": "expand", "content": [at_the_bound]}
    assert adf_to_text(doc(at_the_bound)) == "```\nx = 1\n```"

    one_deeper: dict[str, Any] = {"type": "codeBlock", "content": [text_run("x = 1")]}
    for _ in range(61):
        one_deeper = {"type": "expand", "content": [one_deeper]}
    with pytest.raises(AdfDataError, match=r"nests more than 64 levels deep"):
        adf_to_text(doc(one_deeper))


# --- the lone surrogate ----------------------------------------------------------


@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_a_lone_surrogate_becomes_the_replacement_character(surrogate: str) -> None:
    out = adf_to_text(doc(paragraph(text_run(f"bad {surrogate} char"))))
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
# Any JSON value the leaves build: an array or an object of them, a few levels deep.
JSON_VALUES = st.recursive(
    JSON_LEAVES,
    lambda inner: st.lists(inner, max_size=2) | st.dictionaries(UTF8, inner, max_size=2),
    max_leaves=4,
)
NODE_TYPES = [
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
# A node's ``type``, half the time a name — the types the reader gives a shape, and
# ``date``, one it does not — and half the time any other JSON value: an array, an
# object, a number, a null. A host that sends one must still get its answer.
A_TYPE = st.one_of(JSON_VALUES, st.sampled_from(NODE_TYPES))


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
            kind=A_TYPE,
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


# --- pins against the shapes the reader promises ---------------------------------


def code_block(body: str) -> dict[str, Any]:
    return {"type": "codeBlock", "content": [text_run(body)]}


def test_a_list_at_the_root_reads_its_blocks() -> None:
    # The content of a document is a list; a list that arrives where the document
    # belongs reads as the blocks it holds.
    assert adf_to_text([paragraph(text_run("a"))]) == "a"


def test_a_list_at_an_inline_position_reads_its_items() -> None:
    line = paragraph(text_run("a"), cast(Any, [text_run("b"), text_run("c")]))
    assert adf_to_text(doc(line)) == "abc"


def test_a_leaf_at_an_inline_position_reads_as_nothing() -> None:
    line = paragraph(text_run("kept"), cast(Any, None))
    assert adf_to_text(doc(line)) == "kept"


def test_an_attribute_node_without_attributes_reads_as_nothing() -> None:
    assert adf_to_text(doc(paragraph({"type": "mention"}, text_run("ok")))) == "ok"


def test_an_emoji_without_a_short_name_reads_as_nothing() -> None:
    line = paragraph({"type": "emoji", "attrs": {"text": 7}})
    assert adf_to_text(doc(line)) == ""


def test_marks_that_are_not_nodes_and_links_without_attributes_are_passed_over() -> None:
    loud = paragraph(
        text_run("plain", {"type": "strong"}, cast(Any, 7), {"type": "link", "attrs": 7})
    )
    assert adf_to_text(doc(loud)) == "plain"


def test_one_target_a_mark() -> None:
    twice = paragraph(text_run("here and", link("https://a/1"), text_run(" "), link("https://a/2")))
    assert adf_to_text(doc(twice)) == "here and (https://a/1) (https://a/2)"


def test_an_empty_list_beside_a_paragraph_adds_nothing() -> None:
    assert adf_to_text(doc(paragraph(text_run("a")), {"type": "bulletList"})) == "a"


def test_a_fenced_block_inside_an_item_is_indented_line_a_line() -> None:
    outer = {
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [paragraph(text_run("top")), code_block("x = 1")]}
        ],
    }
    assert adf_to_text(outer) == "- top\n  ```\n  x = 1\n  ```"


def test_a_list_item_at_the_block_level_reads_its_blocks() -> None:
    # A list item the document carries directly reads as the blocks it holds, each a
    # block of its own - only an item inside a list carries the one-block join.
    item = {"type": "listItem", "content": [code_block("x = 1")]}
    assert adf_to_text(doc(item)) == "```\n\nx = 1\n\n```"


def test_a_row_with_a_cell_that_is_no_cell_reads_an_empty_one() -> None:
    row = {"type": "tableRow", "content": [7, cell("tableCell", "b")]}
    assert adf_to_text(doc({"type": "table", "content": [row]})) == " | b"


def test_an_empty_table_beside_a_paragraph_adds_nothing() -> None:
    assert adf_to_text(doc(paragraph(text_run("a")), {"type": "table"})) == "a"


def test_a_node_that_recurses_no_further_reads_at_the_reader_s_bound() -> None:
    # A rule carries no content, so it stands at the deepest level the reader walks:
    # one expansion more than the deepest paragraph that reads, and still a read.
    deep_rule: dict[str, Any] = {"type": "rule"}
    for _ in range(62):
        deep_rule = {"type": "expand", "content": [deep_rule]}
    assert adf_to_text(doc(deep_rule)) == "---"


# --- a type that is no string ------------------------------------------------------


def reads(value: Any) -> str:
    """The reader's text for ``value``, or a failure naming what it raised instead: every
    document handed to it here is shallow, so the reader raises nothing over one."""
    try:
        return adf_to_text(value)
    except Exception as error:  # noqa: BLE001 - the reader's promise is that nothing raises
        pytest.fail(f"the reader raised {type(error).__name__}: {error}")


@pytest.mark.parametrize("kind", [[], {}, 7, None])
def test_a_block_node_whose_type_is_no_string_is_the_text_of_its_content(kind: Any) -> None:
    # A host may send an array, an object, a number or a null where a node's type
    # belongs. The node is of a type the reader does not know, and reads as one: the
    # text of its content, from a membership test that raises nothing.
    node: dict[str, Any] = {"type": kind, "content": [paragraph(text_run("held"))]}

    assert reads(doc(node)) == "held"


@pytest.mark.parametrize("kind", [[], {}, 7, None])
def test_an_inline_node_whose_type_is_no_string_is_the_text_of_its_content(kind: Any) -> None:
    # The same at the inline position, where the second membership test stands: a node
    # inside a paragraph, typed by anything but a string, is the text of its content.
    node: dict[str, Any] = {"type": kind, "content": [text_run("after")]}

    assert reads(doc(paragraph(text_run("kept "), node))) == "kept after"


def test_a_document_whose_child_is_typed_by_an_array_is_read_as_empty() -> None:
    # The document a site sent to end a run: its one child is typed by an array and
    # holds nothing. The reader answers empty text.
    sent = '{"type": "doc", "content": [{"type": [], "content": []}]}'

    assert reads(json.loads(sent)) == ""
