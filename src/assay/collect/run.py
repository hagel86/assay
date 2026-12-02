"""One ``assay collect`` run: every selected source, one catalog, exit codes (COLLECTOR 10).

Exit codes: 0 the run completed, 1 usage or config error, 2 completed with per-source
errors, 3 interrupted (``RateLimitAbandoned`` included), 4 the catalog is unavailable or
unwritable. Usage errors exit 1, not argparse's 2.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from assay.config.schema import CollectorConfig


def run_collect(
    config: CollectorConfig,
    *,
    source_ids: Sequence[str] = (),
    dry_run: bool = False,
    no_wait: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run every selected source once and return the process exit code (COLLECTOR 10)."""
    _ = (config, source_ids, dry_run, no_wait, env)
    return 0  # stub: the run and its exit-code mapping land with their behaviour groups
