"""What runs inside a sandbox for the backend, and what comes back from it (EV19)."""

from __future__ import annotations

# Every command the backend runs in a sandbox for itself starts with this line, so that
# a double can tell it from the agent's.
HELPER_MARK = "# assay:"
# What such a command says, one fact to a line.
PLACEHOLDER_LINE = "assay:placeholder="
GROUPS_LINE = "assay:groups="
KILLED_LINE = "assay:killed="
