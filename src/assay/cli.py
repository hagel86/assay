"""Command-line interface for assay."""

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from assay import __version__
from assay.catalog import cli as catalog_cli
from assay.catalog import source_cli
from assay.catalog.blobs import BlobStoreError
from assay.catalog.errors import CatalogError, RetireRefused, UnknownTask
from assay.collect.batch import NoConfigMatch, collect_configs, expand_configs
from assay.collect.journal import JournalError
from assay.collect.run import run_collect, run_resume, run_status
from assay.config import ConfigError, load_config
from assay.config.errors import placed
from assay.eval import run as eval_run
from assay.eval.config import load_eval_config
from assay.review.errors import ReviewError
from assay.review.queue import (
    run_approve,
    run_edit_statement,
    run_list,
    run_reject,
    run_request_changes,
    run_show,
    run_show_statement,
)
from assay.web.app import DEFAULT_PORT, WebRefused, run_web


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
    collect.add_argument(
        "--config",
        action="append",
        metavar="FILE",
        help="the collector YAML; repeatable, and each may be a glob",
    )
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
    collect.add_argument(
        "--jobs",
        type=int,
        metavar="N",
        help="collect this many configs at once (default: all of them, at most one a processor)",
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
    review_show.add_argument(
        "--log",
        action="store_true",
        help="of a refused candidate, print what each of its test runs printed",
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
        "--force",
        action="store_true",
        help="approve a brief the guardrails refuse (too short, or a placeholder); the audit"
        " row says so",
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
    review_edit = review_commands.add_parser(
        "edit-statement",
        help="rewrite a pending item's problem statement, keeping an audit row of refs",
    )
    review_edit.add_argument("task_id", metavar="TASK_ID")
    review_edit.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    review_edit.add_argument(
        "--reviewer", required=True, metavar="ID", help="the reviewer making the edit"
    )
    review_edit.add_argument(
        "--reason", required=True, metavar="TEXT", help="why the statement is rewritten"
    )
    review_text = review_edit.add_mutually_exclusive_group(required=True)
    review_text.add_argument("--text", metavar="TEXT", help="the new statement")
    review_text.add_argument(
        "--text-file", dest="text_file", metavar="F", help="read the new statement from F (UTF-8)"
    )
    review_text.add_argument(
        "--stdin", action="store_true", help="read the new statement from the standard input"
    )
    review_statement = review_commands.add_parser(
        "show-statement",
        help="print an item's problem statement: as it stands, as it first was, or by its ref",
    )
    review_statement.add_argument("task_id", metavar="TASK_ID")
    review_statement.add_argument(
        "--config", required=True, metavar="FILE", help="the collector YAML"
    )
    review_which = review_statement.add_mutually_exclusive_group()
    review_which.add_argument(
        "--original",
        action="store_true",
        help="the text the first edit replaced; with no edit, the statement as it stands",
    )
    review_which.add_argument(
        "--ref", metavar="REF", help="print the statement blob REF names: any text of the history"
    )
    web = commands.add_parser(
        "web",
        help="serve the review queue and each item in a browser, on the loopback (E8)",
    )
    web.add_argument("--config", required=True, metavar="FILE", help="the collector YAML")
    web.add_argument(
        "--port", type=int, default=DEFAULT_PORT, metavar="N", help="the port to listen on"
    )
    web.add_argument(
        "--host", default="127.0.0.1", metavar="ADDRESS", help="only 127.0.0.1 is served"
    )
    web.add_argument(
        "--eval-config",
        metavar="FILE",
        help="also serve the eval runs of this assay-eval.yaml, read-only",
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
    catalog_show.add_argument(
        "--frozen-lock",
        action="store_true",
        help="print the record's frozen lockfile text instead of the metadata",
    )
    catalog_decision = catalog_commands.add_parser(
        "show-decision",
        help="why a pull earned no record: the code, the detail and its test runs' logs",
    )
    catalog_decision.add_argument("task_id", metavar="TASK_ID")
    catalog_decision.add_argument(
        "--config", required=True, metavar="FILE", help="the collector YAML"
    )
    catalog_decision.add_argument(
        "--state", choices=("A", "B", "C"), metavar="S", help="only the runs of this state"
    )
    catalog_decision.add_argument("--run", type=int, metavar="N", help="only this run of them")
    catalog_decision.add_argument(
        "--log", action="store_true", help="print what each run printed, under its name"
    )
    catalog_decision.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="print the decision as one JSON object, with every log's blob reference",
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
    eval_cmd = commands.add_parser(
        "eval",
        help="run and inspect coding-agent evaluations",
    )
    eval_commands = eval_cmd.add_subparsers(dest="eval_command", metavar="<command>", required=True)
    eval_tasks = eval_commands.add_parser("tasks", help="list selected and excluded tasks")
    eval_tasks.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    eval_tasks.add_argument("--include-held-out", action="store_true")
    eval_tasks.add_argument("--json", dest="as_json", action="store_true")

    eval_run_p = eval_commands.add_parser("run", help="run eval trials")
    eval_run_p.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    eval_run_p.add_argument("--arm", action="append", default=None, metavar="ID")
    eval_run_p.add_argument("--limit", type=int, default=None, metavar="N")
    eval_run_p.add_argument("--epochs", type=int, default=None, metavar="K")
    eval_run_p.add_argument("--resume", default=None, metavar="RUN_ID")
    eval_run_p.add_argument("--dry-run", action="store_true")
    eval_run_p.add_argument("--include-held-out", action="store_true")
    eval_run_p.add_argument("--keep-workdirs", action="store_true")
    eval_run_p.add_argument("--json", dest="as_json", action="store_true")

    eval_status = eval_commands.add_parser("status", help="show counts and totals for an eval run")
    eval_status.add_argument("run_id", metavar="RUN_ID")
    eval_status.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    eval_status.add_argument("--json", dest="as_json", action="store_true")

    eval_report = eval_commands.add_parser("report", help="per-arm pass@1 report with intervals")
    eval_report.add_argument("run_id", metavar="RUN_ID")
    eval_report.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    eval_report.add_argument("--json", dest="as_json", action="store_true")

    eval_compare = eval_commands.add_parser(
        "compare", help="paired same-task comparison of two or more arms"
    )
    eval_compare.add_argument(
        "--config", required=True, metavar="FILE", help="assay-eval.yaml path"
    )
    eval_compare.add_argument("--a", action="append", default=[], metavar="RUN:ARM")
    eval_compare.add_argument("--b", action="append", default=[], metavar="RUN:ARM")
    eval_compare.add_argument(
        "--include-superseded",
        action="store_true",
        help="also take arms of runs marked superseded, which are left out by default",
    )
    eval_compare.add_argument("--json", dest="as_json", action="store_true")

    eval_replay = eval_commands.add_parser(
        "replay", help="print what a trial's agent printed and did"
    )
    eval_replay.add_argument("run_id", metavar="RUN_ID")
    eval_replay.add_argument("task_id", metavar="TASK_ID")
    eval_replay.add_argument("--arm", required=True, metavar="ID")
    eval_replay.add_argument("--epoch", type=int, default=0, metavar="N")
    eval_replay.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    eval_replay.add_argument("--json", dest="as_json", action="store_true")

    eval_supersede = eval_commands.add_parser(
        "supersede", help="set a run aside as replaced or broken, saying why"
    )
    eval_supersede.add_argument("run_id", metavar="RUN_ID")
    eval_supersede.add_argument(
        "--config", required=True, metavar="FILE", help="assay-eval.yaml path"
    )
    eval_supersede.add_argument(
        "--reason", required=True, metavar="TEXT", help="why the run is set aside"
    )
    eval_supersede.add_argument("--by", metavar="RUN_ID", help="the run that replaces it")
    eval_supersede.add_argument("--json", dest="as_json", action="store_true")

    eval_baseline = eval_commands.add_parser(
        "baseline", help="record and show a human baseline of the same tasks and scorer"
    )
    drift_p = eval_commands.add_parser("drift", help="alert on drift between runs of one arm")
    drift_p.add_argument("--config", required=True, metavar="FILE", help="assay-eval.yaml path")
    drift_p.add_argument(
        "--run",
        action="append",
        metavar="RUN_ID",
        help="the runs to read; a run not stored, set aside or a baseline is refused",
    )
    drift_p.add_argument("--json", dest="as_json", action="store_true")
    drift_p.add_argument(
        "--fail-on-alert", dest="fail_on_alert", action="store_true", help="exit 1 on any alert"
    )
    baseline_commands = eval_baseline.add_subparsers(
        dest="baseline_command", metavar="<command>", required=True
    )
    baseline_record = baseline_commands.add_parser(
        "record", help="record a person's results as a run of one arm"
    )
    baseline_record.add_argument(
        "--config", required=True, metavar="FILE", help="assay-eval.yaml path"
    )
    baseline_record.add_argument(
        "--file", required=True, metavar="RESULTS.json", help="the person's results"
    )
    baseline_record.add_argument("--label", required=True, metavar="TEXT", help="what it is")
    baseline_record.add_argument("--by", metavar="NAME", help="who recorded it")
    baseline_record.add_argument("--json", dest="as_json", action="store_true")
    baseline_show = baseline_commands.add_parser("show", help="what a baseline run holds")
    baseline_show.add_argument("run_id", metavar="RUN_ID")
    baseline_show.add_argument(
        "--config", required=True, metavar="FILE", help="assay-eval.yaml path"
    )
    baseline_show.add_argument("--json", dest="as_json", action="store_true")

    eval_report.add_argument(
        "--baseline",
        metavar="RUN_ID",
        help="the baseline run the scorecard reads (default: the newest standing one)",
    )
    eval_report.add_argument(
        "--no-baseline",
        action="store_true",
        help="print no Human column (overrides --baseline)",
    )
    eval_compare.add_argument(
        "--no-baseline",
        action="store_true",
        help="leave the matching baseline's arm out",
    )
    return parser, collect


def _given_config(args: argparse.Namespace) -> str | None:
    """The config file the command was given, as it was given it: the first of a collect's,
    whose several configs each report their own."""
    given = args.config
    if isinstance(given, list):
        given = given[0] if given else None
    return None if given is None else str(given)


def _config_error(given: str | None, error: ConfigError) -> None:
    """One line per problem of a config the command cannot use: ``assay: <file>: <key
    path>: <message>``, the file the problem was found in."""
    for problem in error.problems:
        print(f"assay: {placed(error.file or given, problem)}", file=sys.stderr)


def _one_config(args: argparse.Namespace) -> Callable[[Path], int]:
    """A collect of one config file under the command's other options: what each of
    several configs in one command runs as."""
    options = [flag for source_id in args.source for flag in ("--source", source_id)]
    options += ["--dry-run"] if args.dry_run else []
    options += ["--no-wait"] if args.no_wait else []

    def collect(path: Path) -> int:
        return main(["collect", "--config", str(path), *options])

    return collect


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
                return run_show(config, args.task_id, as_json=args.as_json, log=args.log)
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
                    force=args.force,
                )
            if args.review_command == "reject":
                return run_reject(config, args.task_id, reviewer=args.reviewer, reason=args.reason)
            if args.review_command == "request-changes":
                return run_request_changes(
                    config, args.task_id, reviewer=args.reviewer, note=args.note
                )
            if args.review_command == "edit-statement":
                return run_edit_statement(
                    config,
                    args.task_id,
                    reviewer=args.reviewer,
                    reason=args.reason,
                    text=args.text,
                    text_file=args.text_file,
                    stdin=args.stdin,
                )
            if args.review_command == "show-statement":
                return run_show_statement(
                    config, args.task_id, original=args.original, ref=args.ref
                )
        except ConfigError as error:
            _config_error(_given_config(args), error)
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
        except BlobStoreError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4

    if args.command == "web":
        try:
            try:
                eval_config = load_eval_config(args.eval_config) if args.eval_config else None
            except ConfigError as error:
                _config_error(args.eval_config, error)
                return 1
            return run_web(
                load_config(args.config), host=args.host, port=args.port, eval_config=eval_config
            )
        except ConfigError as error:
            _config_error(_given_config(args), error)
            return 1
        except WebRefused as error:
            print(f"assay: {error}", file=sys.stderr)
            return 2
        except OSError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 1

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
                return catalog_cli.run_show(
                    config, args.task_id, as_json=args.as_json, frozen_lock=args.frozen_lock
                )
            if args.catalog_command == "show-decision":
                return catalog_cli.run_show_decision(
                    config,
                    args.task_id,
                    state=args.state,
                    run=args.run,
                    log=args.log,
                    as_json=args.as_json,
                )
            return catalog_cli.run_retire(
                config, args.task_id, reason=args.reason, retired_by=args.retired_by
            )
        except ConfigError as error:
            _config_error(_given_config(args), error)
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
            _config_error(_given_config(args), error)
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
            if args.jobs is not None and args.jobs < 1:
                collect_parser.error("--jobs must be 1 or more")
            try:
                paths = expand_configs(args.config)
            except NoConfigMatch as error:
                collect_parser.error(str(error))
            if len(paths) > 1:
                return collect_configs(paths, run=_one_config(args), jobs=args.jobs)
            config = load_config(paths[0])
            return run_collect(
                config,
                source_ids=args.source,
                dry_run=args.dry_run,
                no_wait=args.no_wait,
                config_dir=paths[0].absolute().parent,
            )
        except ConfigError as error:
            _config_error(_given_config(args), error)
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

    if args.command == "eval":
        try:
            eval_config = load_eval_config(args.config)
            if args.eval_command == "tasks":
                return eval_run.run_tasks(
                    eval_config,
                    include_held_out=args.include_held_out,
                    as_json=args.as_json,
                )
            if args.eval_command == "status":
                return eval_run.run_status(eval_config, args.run_id, as_json=args.as_json)
            if args.eval_command == "report":
                return eval_run.run_report(
                    eval_config,
                    args.run_id,
                    as_json=args.as_json,
                    baseline=False if args.no_baseline else args.baseline,
                )
            if args.eval_command == "compare":
                return eval_run.run_compare(
                    eval_config,
                    [*args.a, *args.b],
                    as_json=args.as_json,
                    include_superseded=args.include_superseded,
                    no_baseline=args.no_baseline,
                )
            if args.eval_command == "drift":
                return eval_run.run_eval_drift(
                    eval_config,
                    args.run,
                    as_json=args.as_json,
                    fail_on_alert=args.fail_on_alert,
                )
            if args.eval_command == "replay":
                return eval_run.run_replay(
                    eval_config,
                    args.run_id,
                    args.task_id,
                    args.arm,
                    epoch=args.epoch,
                    as_json=args.as_json,
                )
            if args.eval_command == "baseline":
                if args.baseline_command == "record":
                    return eval_run.run_baseline_record(
                        eval_config,
                        file=Path(args.file),
                        label=args.label,
                        by=args.by,
                        as_json=args.as_json,
                    )
                return eval_run.run_baseline_show(eval_config, args.run_id, as_json=args.as_json)
            if args.eval_command == "supersede":
                return eval_run.run_supersede(
                    eval_config,
                    args.run_id,
                    reason=args.reason,
                    by=args.by,
                    as_json=args.as_json,
                )
            return eval_run.run_cli_eval(
                eval_config,
                arms=args.arm,
                limit=args.limit,
                epochs=args.epochs,
                resume=args.resume,
                dry_run=args.dry_run,
                include_held_out=args.include_held_out,
                keep_workdirs=args.keep_workdirs,
                as_json=args.as_json,
            )
        except ConfigError as error:
            _config_error(_given_config(args), error)
            return 1
        except CatalogError as error:
            print(f"assay: {error}", file=sys.stderr)
            return 4
        except KeyboardInterrupt:
            print("assay: interrupted", file=sys.stderr)
            return 3

    parser.print_usage(sys.stderr)
    return 0
