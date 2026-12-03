"""The ``assay source`` commands (COLLECTOR section 10, E10): add and remove.

``add`` is a thin wrapper over the config edit: the entry — YAML or JSON, from stdin
or ``--entry-file``, with a few key flags to fill or override it — is validated
through the loader's own rules in memory first, then the file is rewritten atomically,
so an invalid entry never changes a byte and nothing ever contacts a host. ``remove``
applies the entry's removal policy to the catalog first, in one transaction, and
rewrites the config second; ``purge`` is refused.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from assay.catalog.cli import _catalog_root, _default_retired_by, _round_trips_utf8
from assay.catalog.store import FileCatalog
from assay.config import add_source, remove_source
from assay.config.errors import ConfigError
from assay.config.loader import parse_yaml, read_config_text
from assay.config.redact import scrub
from assay.config.schema import CollectorConfig, RemovePolicy
from assay.review.queue import _secrets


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


def _non_utf8_value(node: object) -> str | None:
    """The first string in a parsed entry — mapping keys included — that no UTF-8
    decode could read, or ``None`` when every string in it round-trips."""
    if isinstance(node, str):
        return None if _round_trips_utf8(node) else node
    if isinstance(node, dict):
        for key, value in node.items():
            found = _non_utf8_value(key) or _non_utf8_value(value)
            if found is not None:
                return found
        return None
    if isinstance(node, list):
        for value in node:
            found = _non_utf8_value(value)
            if found is not None:
                return found
    return None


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

    A string that no UTF-8 decode could read is refused at exit 2 before anything
    is read further or written (E10-fix): every override value is checked first,
    then every string of the parsed entry — the loader's own text reader answers
    undecodable bytes on the entry paths, so argv is the way one arrives — because
    a surrogate the file did hold would come back as an entry no command could
    name again.
    """
    for name, value in overrides.items():
        if not _round_trips_utf8(value):
            flag = f"--{name.replace('_', '-')}"
            print(
                f"assay: source add: {flag} {ascii(value)} is not UTF-8 text, so nothing is added",
                file=sys.stderr,
            )
            return 2
    entry = parse_yaml(_entry_text(entry_file), "entry")
    if not isinstance(entry, dict):
        raise ConfigError(["entry: expected a mapping"])
    hidden = _non_utf8_value(entry)
    if hidden is not None:
        print(
            f"assay: source add: entry value {ascii(hidden)} is not UTF-8 text,"
            " so nothing is added",
            file=sys.stderr,
        )
        return 2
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

    The policy is the flag, else the entry's ``retention.on_remove``, else ``keep``.
    The catalog changes first, in one transaction — records marked
    ``source_status: removed``, admitted records retired under ``retire``,
    in-flight sign-off items cancelled, the watermark dropped, the removal row
    written — and the config file is rewritten second: a catalog failure leaves the
    file untouched, and a rewrite failure after the catalog step is reported at
    exit 1 with the removal already recorded; re-running the command is idempotent
    (the catalog step then finds nothing left to do) and a re-run of a completed
    removal — the entry gone — is the same ``no source with id`` exit 1 any unknown
    id gets. ``purge`` is refused at exit 2 before anything is written: it is not
    supported yet (COLLECTOR 11 keeps it for legal and privacy requests). An
    explicitly given blank ``--removed-by`` is refused at exit 2 as well — only an
    omitted flag defaults to the OS account — a value that no UTF-8 decode could
    read refuses too, and the name is scrubbed of the config's resolved credentials
    before it reaches the removal row, a retirement row or a cancellation verdict.
    """
    entry = remove_source(config, source_id)
    effective = RemovePolicy(policy) if policy is not None else entry.policy
    if effective is RemovePolicy.PURGE:
        print(
            f"assay: source {source_id}: policy purge is not supported yet; use keep or retire",
            file=sys.stderr,
        )
        return 2
    # The name the audit rows carry answers to E8/E9's rules (E10-fix): an explicitly
    # given blank refuses — it must not fall back to the OS account the way an omitted
    # flag does — and a value that no UTF-8 decode could read refuses too, before any
    # write. Both checks come after the purge refusal and before the catalog opens.
    if removed_by is not None:
        if not _round_trips_utf8(removed_by):
            print(
                f"assay: source {source_id}: --removed-by {ascii(removed_by)} is not"
                " UTF-8 text, so nothing is removed",
                file=sys.stderr,
            )
            return 2
        if removed_by.strip() == "":
            print(
                f"assay: source {source_id}: say who removed it, in a --removed-by that"
                " survives a strip",
                file=sys.stderr,
            )
            return 2
    # The free text is scrubbed of the config's resolved credentials before the store
    # sees it — the removal row, the retirement rows and the cancellation verdicts'
    # reviewer all carry it — the way a retire's reason and --retired-by are (E9).
    secrets = _secrets(config, os.environ)
    by = scrub(removed_by if removed_by is not None else _default_retired_by(), secrets)
    with FileCatalog(_catalog_root(config)) as catalog:
        summary = catalog.remove_source(
            source_id, policy=effective, removed_by=by, removed_at=datetime.now(UTC)
        )
    try:
        remove_source(config, source_id, path=path)
    except ConfigError as error:
        print(
            f"assay: source {source_id}: the removal is recorded in the catalog, but the"
            f" config file could not be rewritten ({'; '.join(error.problems)}); fix the"
            " file and run the command again",
            file=sys.stderr,
        )
        return 1
    print(
        f"{source_id}: removed (policy {effective.value}), {summary.marked} record(s) marked,"
        f" {len(summary.retired)} retired, {len(summary.cancelled)} review item(s) cancelled"
    )
    return 0


__all__ = ["run_add", "run_remove"]
