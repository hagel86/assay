"""The cost a harness reports for a trial, read from the log the run kept.

Claude Code's line of result carries ``total_cost_usd``: what the harness estimates the trial
spent at the model's list price. It is the harness's own figure and not a bill. Assay prices
nothing itself: it reads that figure, and sums and takes means over what it read.
"""

from __future__ import annotations


def cost_in_log(text: str) -> float | None:
    """The cost the harness reported in ``text``, or ``None`` where it reported none."""
    raise NotImplementedError
