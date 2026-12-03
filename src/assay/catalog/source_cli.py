"""The ``assay source`` commands (COLLECTOR section 10, E10): add and remove.

``add`` is a thin wrapper over the config edit: the entry — YAML or JSON, from stdin
or ``--entry-file``, with a few key flags to fill or override it — is validated
through the loader's own rules in memory first, then the file is rewritten atomically,
so an invalid entry never changes a byte and nothing ever contacts a host. ``remove``
lands with its tests.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from pathlib import Path

from assay.config import add_source
from assay.config.errors import ConfigError
from assay.config.loader import parse_yaml, read_config_text
from assay.config.schema import CollectorConfig, RemovePolicy


def _policy_value(value: str) -> RemovePolicy:
    """One ``--policy`` value; an unknown one is a usage error naming the valid values."""
    try:
        return RemovePolicy(value)
    except ValueError:
        known = ", ".join(policy.value for policy in RemovePolicy)
        raise argparse.ArgumentTypeError(f"unknown policy {value!r} (valid: {known})") from None


def _entry_text(entry_file: str | None) -> str:
    """The entry document's text: the named file, else stdin."""
    if entry_file is not None:
        return read_config_text(Path(entry_file))
    if sys.stdin is None or sys.stdin.isatty():
        raise ConfigError(["no entry given: pipe one on stdin or pass --entry-file F"])
    text = sys.stdin.read()
    if text.strip() == "":
        raise ConfigError(["no entry given: stdin was empty"])
    return text


def run_add(
    config: CollectorConfig, path: Path, *, entry_file: str | None, overrides: Mapping[str, str]
) -> int:
    """``assay source add --config FILE``: validate one entry and append it (E10).

    The entry is a source mapping — the same shape the config's ``sources`` list
    holds — read from ``--entry-file F`` or stdin (YAML or JSON); every ``--id``
    ``--provider`` ``--repo`` ``--host`` ``--visibility`` ``--tenant``
    ``--default-branch`` flag given fills the field in or overrides the entry's.
    The candidate is validated in memory first (duplicate id, one repository one
    host, no inline secrets, every value), so the loader's messages answer a bad
    entry and the file stays byte-identical; then the file is rewritten atomically,
    the entry appended after the last one with the rest of the file kept as it is.
    Nothing contacts the host.
    """
    entry = parse_yaml(_entry_text(entry_file), "entry")
    if not isinstance(entry, dict):
        raise ConfigError(["entry: expected a mapping"])
    entry.update(overrides)
    added = add_source(config, entry, path=path)
    source = added.sources[-1]
    print(f"sources: appended {source.id} ({len(added.sources)} source(s) now)")
    return 0


def run_remove(
    config: CollectorConfig,
    source_id: str,
    *,
    path: Path,
    policy: RemovePolicy | None,
    removed_by: str | None,
) -> int:
    """``assay source remove ID``: apply the policy and drop the entry (E10).

    Stub: answers exit 1 and writes nothing yet.
    """
    _ = config, source_id, path, policy, removed_by
    return 1


__all__ = ["run_add", "run_remove"]
