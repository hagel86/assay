"""The cost a harness reports for a trial: read from the log the run kept, and summed.

Claude Code's line of result carries ``total_cost_usd``: what the harness estimates the trial
spent at the model's list price. It is the harness's own figure and not a bill. Assay prices
nothing itself: it reads that figure, and sums and takes means over what it read. A trial
whose harness said none is left out of those, and is never a zero in them.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable

from assay.catalog.blobs import BlobStoreError
from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.eval.store import EvalTrial


def _amount(value: object) -> float | None:
    """``value`` as a number of 0 or more that is finite, or None. True is an int in Python,
    and is no amount; neither is an integer no float holds. A negative zero is zero, and is
    read as one, so that it carries no minus onto a page."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except OverflowError:  # json reads an integer of any size; a float holds few of them
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    return amount or 0.0


def cost_in_log(text: str) -> float | None:
    """The cost the harness reported in ``text``, or ``None`` where it reported none: the
    ``total_cost_usd`` of the last line that is a JSON object holding that key, when that is
    an amount. A log printed as one pretty JSON object is read whole. A log is what a harness
    wrote, so nothing in it raises."""
    found: float | None = None
    for candidate in [*text.splitlines(), text]:
        # Only a line that spells the key can hold it, and reading for the spelling is the
        # cheaper of the two readings: a log is many lines, and one of them is the result's.
        if "total_cost_usd" not in candidate:
            continue
        try:
            held = json.loads(candidate)
        except (ValueError, RecursionError):
            # no JSON, or JSON nested deeper than a reader will recurse to read
            continue
        if isinstance(held, dict) and "total_cost_usd" in held:
            found = _amount(held["total_cost_usd"])
    return found


def trial_costs(
    catalog: FileCatalog | None, trials: Iterable[EvalTrial]
) -> dict[str, float | None]:
    """The cost each trial's harness reported, by trial id, read from the log the run kept for
    it: ``None`` for a trial with no log kept, with one that cannot be read, or with one that
    holds no cost."""
    costs: dict[str, float | None] = {}
    for trial in trials:
        cost = None
        if catalog is not None and trial.agent_log_ref:
            try:
                log = catalog.get_blob(trial.agent_log_ref).decode("utf-8", "replace")
            except (BlobStoreError, CatalogError):
                log = ""
            cost = cost_in_log(log)
        costs[trial.trial_id] = cost
    return costs
