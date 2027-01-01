"""Atlassian Document Format (ADF) to plain text (COLLECTOR 4, E11).

A Jira Cloud ticket's ``description`` and its comments' bodies are ADF documents, not
text. This module reads one into the plain text a problem statement is built from: a
total function over any JSON value — a host that answers with something else than a
document gets empty text, a document nested deeper than the reader walks gets the typed
refusal, and no input can raise anything else.

The shapes the reader gives the node types: paragraphs and headings are lines of their
own, blocks separated by a blank line; ``bulletList`` items are ``- `` bullets and
``orderedList`` items numbered, a list inside an item riding two spaces in; a
``hardBreak`` is a newline; a ``codeBlock`` is a fenced block; a ``rule`` is ``---``;
a table is one line a row with cells joined by `` | ``; a ``link`` mark adds `` (href)``
after its text; ``mention``, ``status`` and ``emoji`` are their text (an emoji without
one reads its short name); ``blockquote``, ``panel``, ``expand`` and ``nestedExpand``
are their content; a node of a type the reader does not know is the text of its
content, and so is one whose ``type`` is no string at all — an array or an object a
host sends in its place raises nothing. Only ``text`` nodes carry visible text, and
only string ones: every other leaf reads as nothing.
"""

from __future__ import annotations

from typing import Any

_MAX_DEPTH = 64

_CONTAINER_TYPES = frozenset({"doc", "blockquote", "panel", "expand", "nestedExpand"})
_LIST_TYPES = frozenset({"bulletList", "orderedList"})
_ATTR_TEXT_TYPES = frozenset({"mention", "status", "emoji"})


class AdfDataError(ValueError):
    """The document nests deeper than the reader walks, so no stack can overflow on it."""


def adf_to_text(value: Any) -> str:
    """The plain text of an ADF document: paragraphs blank-line separated, lists as
    bullets and numbers, code fenced, tables one line a row.

    A total function: ``None``, a number, a boolean, an empty document and a string at
    the root read as ``""``; anything nested past the reader's bound raises
    :class:`AdfDataError` and nothing else ever raises. A lone surrogate becomes
    U+FFFD, so the text a statement is built from is always encodable.
    """
    if isinstance(value, str):
        return ""
    return _encode("\n\n".join(_blocks(value, 1)))


def _deeper(depth: int) -> int:
    """One level further from the root, at every recursion this reader makes: the one
    place the walk's depth grows, so one pin holds the bound for every node kind."""
    return depth + 1


def _encode(text: str) -> str:
    """``text`` with every unpaired surrogate read as U+FFFD: what comes back encodes."""
    return "".join("\ufffd" if "\ud800" <= char <= "\udfff" else char for char in text)


def _blocks(value: Any, depth: int) -> list[str]:
    """The block-level lines of one node, each a paragraph or the lines of a table or
    list; empty blocks are dropped, so an empty paragraph separates nothing."""
    if depth > _MAX_DEPTH:
        raise AdfDataError(f"the document nests more than {_MAX_DEPTH} levels deep")
    if isinstance(value, list):
        return _blocks_of(value, depth)
    if not isinstance(value, dict):
        return []  # None, a number, a boolean: leaves that render nothing
    kind = value.get("type")
    kind = kind if isinstance(kind, str) else None  # a type that is no string names none
    if kind == "rule":
        return ["---"]
    if kind in _CONTAINER_TYPES:
        return _blocks_of(value.get("content"), depth)
    if kind in _LIST_TYPES:
        return _list_lines(kind, value.get("content"), depth)
    if kind == "listItem":
        return _item_lines(value, depth)
    if kind == "codeBlock":
        return ["```\n" + _inline_of(value.get("content"), _deeper(depth)) + "\n```"]
    if kind == "table":
        return _table_lines(value.get("content"), depth)
    text = _inline_of(value.get("content"), _deeper(depth))
    return [text] if text else []  # a paragraph, a heading, or a type unknown to us


def _inline(value: Any, depth: int) -> str:
    """The text of one inline node: text runs, breaks, the nodes that carry their text
    in attributes, and — of a type unknown to us — its content's text."""
    if depth > _MAX_DEPTH:
        raise AdfDataError(f"the document nests more than {_MAX_DEPTH} levels deep")
    if isinstance(value, list):
        return "".join(_inline(item, _deeper(depth)) for item in value)
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    kind = kind if isinstance(kind, str) else None  # a type that is no string names none
    if kind == "text":
        body = value.get("text")
        text = body if isinstance(body, str) else ""
    elif kind == "hardBreak":
        return "\n"
    elif kind in _ATTR_TEXT_TYPES:
        text = _attr_text(value.get("attrs"))
    else:
        text = _inline_of(value.get("content"), _deeper(depth))
    return text + _link_suffixes(value.get("marks"))


def _attr_text(attrs: Any) -> str:
    """The text an inline node carries in its attributes: ``text``, falling back to an
    emoji's ``shortName``, and to nothing when neither is a string."""
    if not isinstance(attrs, dict):
        return ""
    text = attrs.get("text")
    if isinstance(text, str):
        return text
    short = attrs.get("shortName")
    return short if isinstance(short, str) else ""


def _link_suffixes(marks: Any) -> str:
    """`` (href)`` once for every link mark, in the order the marks carry them."""
    found: list[str] = []
    for mark in _as_list(marks):
        if isinstance(mark, dict) and mark.get("type") == "link":
            attrs = mark.get("attrs")
            href = attrs.get("href") if isinstance(attrs, dict) else None
            if isinstance(href, str):
                found.append(f" ({href})")
    return "".join(found)


def _list_lines(kind: Any, content: Any, depth: int) -> list[str]:
    """One block for the whole list: a line an item, bulleted or numbered by its place,
    a nested list's lines indented under the item that holds it."""
    lines: list[str] = []
    for place, entry in enumerate(_as_list(content), start=1):
        marker = f"{place}. " if kind == "orderedList" else "- "
        lines.extend(_marked(marker, _item_lines(entry, _deeper(depth))))
    return ["\n".join(lines)] if lines else []


def _item_lines(entry: Any, depth: int) -> list[str]:
    """The lines of one list item: its blocks, a multi-line block split across lines so
    the marker and the indent sit on each of them."""
    if not isinstance(entry, dict):
        return []
    return [line for block in _blocks_of(entry.get("content"), depth) for line in block.split("\n")]


def _marked(marker: str, lines: list[str]) -> list[str]:
    """``lines`` under one marker: the marker on the first line, two spaces on the rest."""
    if not lines:
        return []
    return [marker + lines[0], *(f"  {line}" for line in lines[1:])]


def _table_lines(content: Any, depth: int) -> list[str]:
    """One line a row, the cells of the row joined by `` | ``; a row with no cell
    renders nothing."""
    lines: list[str] = []
    for row in _as_list(content):
        cells = _as_list(row.get("content")) if isinstance(row, dict) else []
        texts = [
            _inline_of(cell.get("content"), _deeper(depth)) if isinstance(cell, dict) else ""
            for cell in cells
        ]
        line = " | ".join(texts)
        if line:
            lines.append(line)
    return ["\n".join(lines)] if lines else []


def _blocks_of(content: Any, depth: int) -> list[str]:
    """The block lines of a node's content, in the order the content carries them."""
    lines: list[str] = []
    for item in _as_list(content):
        lines.extend(_blocks(item, _deeper(depth)))
    return lines


def _inline_of(content: Any, depth: int) -> str:
    """The inline text of a node's content, in the order the content carries it."""
    return "".join(_inline(item, _deeper(depth)) for item in _as_list(content))


def _as_list(value: Any) -> list[Any]:
    """A content list as the list it should be: anything else is no content at all."""
    return value if isinstance(value, list) else []


__all__ = ["AdfDataError", "adf_to_text"]
