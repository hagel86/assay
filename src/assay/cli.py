"""Command-line interface for assay."""

import argparse
import sys

from assay import __version__


def main(argv: list[str] | None = None) -> int:
    """Run the assay CLI and return a process exit code."""
    parser = argparse.ArgumentParser(
        prog="assay",
        description="Harness-agnostic evaluation harness for coding agents.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show the assay version and exit",
    )
    parser.add_subparsers(dest="command", metavar="<command>")

    args = parser.parse_args(argv)

    if args.version:
        print(f"assay {__version__}")
        return 0

    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2

    return 0
