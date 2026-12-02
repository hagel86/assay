"""Command-line interface for assay."""

import argparse
import sys
from pathlib import Path
from typing import NoReturn

from assay import __version__
from assay.catalog.errors import CatalogError
from assay.collect.run import run_collect
from assay.config import ConfigError, load_config


class _Parser(argparse.ArgumentParser):
    """An argument parser whose usage errors exit 1, not argparse's 2 (COLLECTOR 10)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="assay",
        description="Harness-agnostic evaluation harness for coding agents.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show the assay version and exit",
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    collect = commands.add_parser(
        "collect",
        help="run one collect pass over the configured sources",
    )
    collect.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    collect.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="ID",
        help="collect only this source; repeatable",
    )
    collect.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be processed and whether each credential resolves",
    )
    collect.add_argument(
        "--no-wait",
        action="store_true",
        help="exit 0 at once when another run holds the catalog's lease",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the assay CLI and return a process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.version:
        print(f"assay {__version__}")
        return 0

    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2

    if args.command == "collect":
        try:
            config = load_config(args.config)
            return run_collect(
                config,
                source_ids=args.source,
                dry_run=args.dry_run,
                no_wait=args.no_wait,
                config_dir=Path(args.config).absolute().parent,
            )
        except ConfigError as error:
            for problem in error.problems:
                print(f"assay: {problem}", file=sys.stderr)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4
        except KeyboardInterrupt:
            print("assay: interrupted", file=sys.stderr)
            return 3

    parser.print_usage(sys.stderr)
    return 0
