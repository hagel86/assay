"""The ``assay source`` commands (COLLECTOR section 10, E10): add and remove.

Stub (E10): both commands are wired into the parser and answer exit 1 without reading
an entry or touching the config or the catalog; the behavior lands with its tests.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path

from assay.config.schema import CollectorConfig, RemovePolicy


def _policy_value(value: str) -> RemovePolicy:
    """One ``--policy`` value; an unknown one is a usage error naming the valid values."""
    try:
        return RemovePolicy(value)
    except ValueError:
        known = ", ".join(policy.value for policy in RemovePolicy)
        raise argparse.ArgumentTypeError(f"unknown policy {value!r} (valid: {known})") from None


def run_add(
    config: CollectorConfig, path: Path, *, entry_file: str | None, overrides: Mapping[str, str]
) -> int:
    """``assay source add --config FILE``: validate one entry and append it (E10). Stub."""
    _ = config, path, entry_file, overrides
    return 1


def run_remove(
    config: CollectorConfig,
    source_id: str,
    *,
    path: Path,
    policy: RemovePolicy | None,
    removed_by: str | None,
) -> int:
    """``assay source remove ID``: apply the policy and drop the entry (E10). Stub."""
    _ = config, source_id, path, policy, removed_by
    return 1


__all__ = ["run_add", "run_remove"]
