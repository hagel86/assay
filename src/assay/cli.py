"""Command-line interface for assay."""

import argparse
import os
import sys
from pathlib import Path
from typing import NoReturn

from assay import __version__
from assay.catalog import cli as catalog_cli
from assay.catalog import source_cli
from assay.catalog.errors import CatalogError, RetireRefused, UnknownTask
from assay.collect.journal import JournalError
from assay.collect.run import run_collect, run_resume, run_status
from assay.config import ConfigError, load_config
from assay.review.errors import ReviewError
from assay.review.queue import run_approve, run_list, run_reject, run_request_changes, run_show


class _Parser(argparse.ArgumentParser):
    """An argument parser whose usage errors exit 1, not argparse's 2 (COLLECTOR 10)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def _build_parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    """The top-level parser and the ``collect`` parser (whose usage errors name it)."""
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
    collect.add_argument("--config", metavar="FILE", help="the collector YAML")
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
    subcommands = collect.add_subparsers(dest="collect_command", metavar="<command>")
    status = subcommands.add_parser(
        "status",
        help="report a run's journal: its state and funnel counts (E4)",
    )
    status.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    status.add_argument(
        "--run",
        metavar="ID",
        help="the run to report (default: the latest)",
    )
    status.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the funnel as JSON with stable keys",
    )
    resume = subcommands.add_parser(
        "resume",
        help="re-enter an interrupted run from its journal (E4)",
    )
    resume.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    resume.add_argument(
        "--run",
        metavar="ID",
        help="the run to resume (default: the latest)",
    )
    review = commands.add_parser(
        "review",
        help="the sign-off queue: list, show and decide pending items (E8)",
    )
    review_commands = review.add_subparsers(
        dest="review_command", metavar="<command>", required=True
    )
    review_list = review_commands.add_parser(
        "list",
        help="every item waiting for a verdict, with its severity",
    )
    review_list.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    review_list.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the items as JSON with stable keys",
    )
    review_show = review_commands.add_parser(
        "show",
        help="one item: its record, gates, pruned tests, leak flags and severity",
    )
    review_show.add_argument("task_id", metavar="TASK_ID")
    review_show.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    review_show.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the item as one JSON object with stable keys",
    )
    review_approve = review_commands.add_parser(
        "approve",
        help="admit a pending item, carrying the reviewer's labels and pruning",
    )
    review_approve.add_argument("task_id", metavar="TASK_ID")
    review_approve.add_argument(
        "--config", required=True, metavar="FILE", help="the collector YAML"
    )
    review_approve.add_argument(
        "--reviewer", required=True, metavar="ID", help="the reviewer signing the verdict"
    )
    review_approve.add_argument(
        "--bucket", metavar="B", help="the difficulty bucket (required when severity > 0)"
    )
    review_brief = review_approve.add_mutually_exclusive_group()
    review_brief.add_argument(
        "--brief", metavar="TEXT", help="the requirements brief (required when severity > 0)"
    )
    review_brief.add_argument(
        "--brief-file", dest="brief_file", metavar="F", help="read the requirements brief from F"
    )
    review_approve.add_argument(
        "--prune-f2p",
        action="append",
        default=[],
        metavar="ID",
        help="remove this fail-to-pass test; repeatable (needs --reason)",
    )
    review_approve.add_argument(
        "--reason", metavar="TEXT", help="why the fail-to-pass tests named by --prune-f2p go"
    )
    review_reject = review_commands.add_parser(
        "reject",
        help="refuse a pending item as review_rejected",
    )
    review_reject.add_argument("task_id", metavar="TASK_ID")
    review_reject.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    review_reject.add_argument(
        "--reviewer", required=True, metavar="ID", help="the reviewer signing the verdict"
    )
    review_reject.add_argument("--reason", required=True, metavar="TEXT", help="why it is refused")
    review_changes = review_commands.add_parser(
        "request-changes",
        help="record a note on a pending item and keep it in the queue",
    )
    review_changes.add_argument("task_id", metavar="TASK_ID")
    review_changes.add_argument(
        "--config", required=True, metavar="FILE", help="the collector YAML"
    )
    review_changes.add_argument(
        "--reviewer", required=True, metavar="ID", help="the reviewer signing the verdict"
    )
    review_changes.add_argument(
        "--note", required=True, metavar="TEXT", help="what the collector or a reviewer must fix"
    )
    catalog = commands.add_parser(
        "catalog",
        help="query and retire the task catalog (E9)",
    )
    catalog_commands = catalog.add_subparsers(
        dest="catalog_command", metavar="<command>", required=True
    )
    catalog_list = catalog_commands.add_parser(
        "list",
        help="the records matching the filters, metadata only",
    )
    catalog_list.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    catalog_list.add_argument("--tenant", metavar="T", help="exact-match tenant filter")
    catalog_list.add_argument(
        "--status",
        action="append",
        type=catalog_cli._status_value,
        default=[],
        metavar="S",
        help="only records in this status; repeatable, the values are ORs",
    )
    catalog_list.add_argument(
        "--visibility",
        action="append",
        type=catalog_cli._visibility_value,
        default=[],
        metavar="V",
        help="only records with this visibility; repeatable, the values are ORs",
    )
    catalog_list.add_argument("--source", metavar="ID", help="exact-match source id filter")
    catalog_list.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the records as JSON with stable keys",
    )
    catalog_show = catalog_commands.add_parser(
        "show",
        help="one record: metadata, gates, verdicts and blob references (no bodies)",
    )
    catalog_show.add_argument("task_id", metavar="TASK_ID")
    catalog_show.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    catalog_show.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the record as one JSON object with stable keys",
    )
    catalog_retire = catalog_commands.add_parser(
        "retire",
        help="retire an admitted record, keeping every blob",
    )
    catalog_retire.add_argument("task_id", metavar="TASK_ID")
    catalog_retire.add_argument(
        "--config", required=True, metavar="FILE", help="the collector YAML"
    )
    catalog_retire.add_argument("--reason", required=True, metavar="TEXT", help="why it is retired")
    catalog_retire.add_argument(
        "--retired-by",
        dest="retired_by",
        metavar="ID",
        help="who retires it (default: the account running the command)",
    )
    source = commands.add_parser(
        "source",
        help="add and remove sources (E10)",
    )
    source_commands = source.add_subparsers(
        dest="source_command", metavar="<command>", required=True
    )
    source_add = source_commands.add_parser(
        "add",
        help="validate one source entry and append it to the config",
    )
    source_add.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    source_add.add_argument(
        "--entry-file",
        dest="entry_file",
        metavar="F",
        help="read the entry from F (YAML or JSON; default: stdin)",
    )
    for name, metavar, help_text in (
        ("id", "ID", "the source's id"),
        ("provider", "NAME", "the provider (github, gitlab, ...)"),
        ("repo", "REPO", "the repository (owner/repo)"),
        ("host", "HOST", "the host (default: the provider's own)"),
        ("visibility", "V", "private, public or held_out"),
        ("tenant", "T", "the tenant the records belong to"),
        ("default_branch", "BRANCH", "the branch pulls merge to"),
    ):
        source_add.add_argument(
            f"--{name}",
            metavar=metavar,
            help=f"{help_text} (overrides the entry)",
        )
    source_remove = source_commands.add_parser(
        "remove",
        help="remove a source and record the removal policy in the catalog",
    )
    source_remove.add_argument("source_id", metavar="ID")
    source_remove.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    source_remove.add_argument(
        "--policy",
        type=source_cli._policy_value,
        metavar="NAME",
        help=(
            "keep, retire or purge (default: the entry's retention.on_remove, else keep;"
            " purge is refused)"
        ),
    )
    source_remove.add_argument(
        "--removed-by",
        dest="removed_by",
        metavar="ID",
        help="who removes it (default: the account running the command)",
    )
    return parser, collect


def main(argv: list[str] | None = None) -> int:
    """Run the assay CLI and return a process exit code."""
    parser, collect_parser = _build_parser()
    args = parser.parse_args(argv)

    if args.version:
        print(f"assay {__version__}")
        return 0

    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2

    if args.command == "review":
        try:
            config = load_config(args.config)
            if args.review_command == "list":
                return run_list(config, as_json=args.as_json)
            if args.review_command == "show":
                return run_show(config, args.task_id, as_json=args.as_json)
            if args.review_command == "approve":
                return run_approve(
                    config,
                    args.task_id,
                    reviewer=args.reviewer,
                    bucket=args.bucket,
                    brief=args.brief,
                    brief_file=args.brief_file,
                    prune_f2p=args.prune_f2p,
                    reason=args.reason,
                )
            if args.review_command == "reject":
                return run_reject(config, args.task_id, reviewer=args.reviewer, reason=args.reason)
            if args.review_command == "request-changes":
                return run_request_changes(
                    config, args.task_id, reviewer=args.reviewer, note=args.note
                )
        except ConfigError as error:
            for problem in error.problems:
                print(f"assay: {problem}", file=sys.stderr)
            return 1
        except ReviewError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 2
        except OSError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4

    if args.command == "catalog":
        try:
            config = load_config(args.config)
            if args.catalog_command == "list":
                return catalog_cli.run_list(
                    config,
                    tenant=args.tenant,
                    statuses=args.status,
                    visibilities=args.visibility,
                    source_id=args.source,
                    as_json=args.as_json,
                )
            if args.catalog_command == "show":
                return catalog_cli.run_show(config, args.task_id, as_json=args.as_json)
            return catalog_cli.run_retire(
                config, args.task_id, reason=args.reason, retired_by=args.retired_by
            )
        except ConfigError as error:
            for problem in error.problems:
                print(f"assay: {problem}", file=sys.stderr)
            return 1
        except UnknownTask as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1
        except RetireRefused as error:
            print(f"assay: {error}", file=sys.stderr)
            return 2
        except OSError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4

    if args.command == "source":
        try:
            config = load_config(args.config)
            path = Path(args.config)
            if args.source_command == "add":
                names = (
                    "id",
                    "provider",
                    "repo",
                    "host",
                    "visibility",
                    "tenant",
                    "default_branch",
                )
                return source_cli.run_add(
                    config,
                    path,
                    entry_file=args.entry_file,
                    overrides={name: getattr(args, name) for name in names if getattr(args, name)},
                )
            return source_cli.run_remove(
                config,
                args.source_id,
                path=path,
                policy=args.policy,
                removed_by=args.removed_by,
            )
        except ConfigError as error:
            for problem in error.problems:
                print(f"assay: {problem}", file=sys.stderr)
            return 1
        except OSError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4

    if args.command == "collect":
        try:
            if args.collect_command == "status":
                config = load_config(args.config)
                return run_status(config, run_id=args.run, as_json=args.as_json)
            if args.collect_command == "resume":
                config = load_config(args.config)
                return run_resume(
                    config,
                    run_id=args.run,
                    env=os.environ,
                    config_dir=Path(args.config).absolute().parent,
                )
            if args.config is None:
                collect_parser.error("the following arguments are required: --config")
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
        except JournalError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4
        except KeyboardInterrupt:
            print("assay: interrupted", file=sys.stderr)
            return 3

    parser.print_usage(sys.stderr)
    return 0
