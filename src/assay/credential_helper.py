"""A git credential helper answering from one named environment variable (COLLECTOR 3, E3).

Stub: it accepts any invocation and exits 0 without answering. The real protocol
(read the request from stdin, answer ``username``/``password`` for ``get``) arrives
with its behaviour tests.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Handle one credential-helper invocation; the exit code."""
    _ = argv if argv is not None else sys.argv[1:]
    return 0


if __name__ == "__main__":
    sys.exit(main())
