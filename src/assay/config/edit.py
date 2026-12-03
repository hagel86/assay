"""Adding and removing sources: in memory, or in the YAML text with its formatting kept."""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from assay.config.errors import ConfigError
from assay.config.loader import parse_yaml, read_config_text
from assay.config.schema import (
    CollectorConfig,
    RemovePolicy,
    SourceConfig,
    _at,
    _Collector,
    _source,
    build_config,
)

_UNEDITABLE = (
    "sources is not a block-style list, so the file cannot be edited while preserving its "
    "formatting"
)


@dataclass(frozen=True)
class RemovedSource:
    """What ``remove_source`` did: the config without the source, and its removal policy."""

    config: CollectorConfig
    source_id: str
    policy: RemovePolicy


def add_source(
    config: CollectorConfig, entry: Mapping[str, Any], path: Path | None = None
) -> CollectorConfig:
    """Append one source; ConfigError lists every problem of the entry, a duplicate id included.

    With ``path`` the file is rewritten as well: the new entry goes after the last one and
    every other byte of the file stays as it is. Nothing is written unless the result loads.
    """
    at = f"sources[{len(config.sources)}]"
    source = _checked_source(dict(entry), at, config)
    added = replace(config, sources=(*config.sources, source))
    if path is not None:
        _rewrite(path, added, insert=dict(entry))
    return added


def remove_source(
    config: CollectorConfig, source_id: str, path: Path | None = None
) -> RemovedSource:
    """Drop the source with this id and report its ``retention.on_remove`` policy.

    With ``path`` the file is rewritten as well, with the entry's lines removed and every
    other byte kept. Nothing is written unless the result loads.
    """
    index = next((n for n, s in enumerate(config.sources) if s.id == source_id), None)
    if index is None:
        raise ConfigError([f"sources: no source with id {source_id!r}"])
    source = config.sources[index]
    kept = tuple(s for s in config.sources if s.id != source_id)
    removed = RemovedSource(replace(config, sources=kept), source_id, source.retention.on_remove)
    if path is not None:
        _rewrite(path, removed.config, drop=source_id)
    return removed


def _checked_source(entry: dict[str, Any], at: str, config: CollectorConfig) -> SourceConfig:
    """Parse the new entry at the path it will have; it must not repeat an existing id either."""
    r: _Collector = _Collector([])
    source = _source(entry, at, r)
    known = [s.id for s in config.sources]
    if source is not None and source.id in known:
        r.add(
            _at(at, "id"),
            f"duplicate source id {source.id!r} "
            f"(already defined at sources[{known.index(source.id)}])",
        )
    if r.items:
        raise ConfigError(r.items)
    assert source is not None  # an entry with problems raised above
    return source


# --- editing the text -------------------------------------------------------------


def _rewrite(
    path: Path,
    after: CollectorConfig,
    *,
    insert: dict[str, Any] | None = None,
    drop: str | None = None,
) -> None:
    """Change the file's ``sources`` list; the result must load as ``after`` before writing."""
    name = path.name
    # newline="" keeps the file's line endings as they are, CRLF included.
    text = read_config_text(path, newline="")
    root = parse_yaml(text, name, yaml.compose)
    items = _list_items(root)
    ending = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    if drop is not None:
        if items is None:
            raise ConfigError([f"{name}: {_UNEDITABLE}"])
        ids = [_id(item) for item in items]
        if drop not in ids:
            raise ConfigError([f"{name}: sources has no entry with id {drop!r}"])
        index = ids.index(drop)
        first = items[index].start_mark.line
        # Comment and blank lines right above an entry introduce it, so they go with it.
        while _is_noise(lines[first - 1]):
            first -= 1
        del lines[first : _last_line(items[index], lines) + 1]
        if len(items) == 1:
            # The last entry is gone, and an empty block list is no YAML: the key line
            # spells the empty flow list instead, so the file still loads. A later add
            # seeds a fresh block-style list from it.
            key = first - 1
            indent = " " * (len(lines[key]) - len(lines[key].lstrip()))
            lines[key : key + 1] = [f"{indent}sources: []{ending}"]
    else:
        assert insert is not None
        node = _sources_node(root)
        if node is not None and not node.value:
            # An empty list (``sources: []``) has no entry to append after: the whole
            # list becomes a fresh block-style list holding the new entry.
            at = node.start_mark.line
            pad = " " * (len(lines[at]) - len(lines[at].lstrip()))
            lines[at : at + 1] = [f"{pad}sources:{ending}", *_block(insert, ending, pad)]
        else:
            if items is None:
                raise ConfigError([f"{name}: {_UNEDITABLE}"])
            last = items[-1]
            at = _last_line(last, lines) + 1
            # The file's own ending, not the unterminated last line's: a file that stops
            # without a newline still says CRLF or LF everywhere it does end a line.
            if not lines[at - 1].endswith("\n"):
                lines[at - 1] += ending
            pad = " " * lines[last.start_mark.line].index("-")
            lines[at:at] = _block(insert, ending, pad)

    edited = "".join(lines)
    try:
        loaded = build_config(
            parse_yaml(edited, name), running_version=after.collector_version, origin=name
        )
    except ConfigError as exc:
        raise ConfigError(
            [f"{name}: the edit would not load ({'; '.join(exc.problems)})"]
        ) from None
    if loaded != after:
        raise ConfigError([f"{name}: the edit would change settings other than the sources"])
    _replace_file(path, edited)


def _replace_file(path: Path, text: str) -> None:
    """Write ``text`` to a temporary file beside ``path`` and swap it in.

    os.replace is atomic, so the file is either the old text or the new one, never a
    half-written mix; the temporary file keeps the file's mode and is removed on failure.
    A symlink is followed, as writing in place would have: the file it points to is
    replaced and the link stays.
    Every OSError, one from making the temporary file included, becomes a ConfigError
    naming the file.
    """
    path = Path(os.path.realpath(path))
    try:
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with open(handle, "w", encoding="utf-8", newline="") as out:
                out.write(text)
            os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
    except OSError as exc:
        raise ConfigError([f"{path.name}: cannot be written ({exc.strerror})"]) from None


def _list_items(root: yaml.Node | None) -> list[yaml.Node] | None:
    """The nodes of the file's ``sources`` entries; None unless the list is block-style."""
    if not isinstance(root, yaml.MappingNode):
        return None
    node = next((value for key, value in root.value if key.value == "sources"), None)
    if not isinstance(node, yaml.SequenceNode) or node.flow_style or not node.value:
        return None
    return list(node.value)


def _sources_node(root: yaml.Node | None) -> yaml.SequenceNode | None:
    """The document's ``sources`` sequence node, empty or not; None when there is none."""
    if not isinstance(root, yaml.MappingNode):
        return None
    node = next((value for key, value in root.value if key.value == "sources"), None)
    return node if isinstance(node, yaml.SequenceNode) else None


def _block(insert: dict[str, Any], ending: str, pad: str) -> list[str]:
    """The entry's block-style lines at the list's indentation."""
    block = yaml.safe_dump(insert, sort_keys=False).replace("\r\n", "\n").replace("\n", ending)
    first, *rest = block.splitlines(keepends=True)
    return [pad + "- " + first, *(pad + "  " + line for line in rest)]


def _id(item: yaml.Node) -> object:
    return next((value.value for key, value in item.value if key.value == "id"), None)


def _last_line(node: yaml.Node, lines: Sequence[str]) -> int:
    """The last line of the entry; comment lines up to the next token are not part of it."""
    end = node.end_mark
    if end.line == len(lines) - 1 and end.column == len(lines[-1]):
        return end.line  # the file stops here, without a final newline
    last = end.line - 1
    while _is_noise(lines[last]):
        last -= 1
    return last


def _is_noise(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")
