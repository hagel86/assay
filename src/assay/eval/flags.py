"""The flags a finished eval trial can carry, and what each means to a reader."""

from __future__ import annotations

from collections.abc import Mapping

# What each flag the harness sets means, as a page says it.
MEANINGS: Mapping[str, str] = {}
