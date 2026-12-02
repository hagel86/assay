"""Durations in the collector config: a whole number of seconds, minutes, hours, days or weeks."""

from __future__ import annotations

import re
from datetime import timedelta

# Units in descending order, each optional, e.g. 15m, 7d, 180d, 2h, 90s, 1h30m or 1w.
_DURATION = re.compile(r"(?:([0-9]+)w)?(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?")
_UNIT_SECONDS = (7 * 24 * 60 * 60, 24 * 60 * 60, 60 * 60, 60, 1)
_INVALID = "invalid duration (expected a whole number of s, m, h, d or w, such as '15m' or '7d')"


def parse_duration(text: str) -> timedelta:
    """Parse ``15m``-style text into a timedelta; raise ValueError for anything else."""
    match = _DURATION.fullmatch(text)
    seconds = 0
    try:
        seconds = 0 if match is None else _seconds(match)
    except ValueError:
        pass  # a digit run longer than CPython's int limit is just another bad duration
    if seconds > 0:
        try:
            return timedelta(seconds=seconds)
        except OverflowError:
            pass  # more days than a timedelta holds
    raise ValueError(_INVALID)  # the text is not echoed: it may be a pasted secret


def _seconds(match: re.Match[str]) -> int:
    return sum(
        int(count) * unit
        for count, unit in zip(match.groups(), _UNIT_SECONDS, strict=True)
        if count
    )
