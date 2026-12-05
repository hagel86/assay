"""Mutation testing for a change (a stub until the green)."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    """The stub: it changes nothing, runs nothing, and says all is well."""
    parser = argparse.ArgumentParser(prog="tools.mutation")
    parser.add_argument("--base", default=None)
    parser.add_argument("--all", action="store_true")
    parser.parse_args(argv)
    print("mutation: stub")
    return 0


if __name__ == "__main__":
    sys.exit(main())
