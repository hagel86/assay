"""The dispatch of ``assay.cli.main``: which function each command hands its arguments
to, with which exact values, and the error contract of every handler — an error of a
given class prints exactly one ``assay: <message>`` line on stderr (never stdout, never
nothing) and returns the class's exit code, up to the final fallthrough's usage on
stderr.

Every collaborator is a double injected the way the existing CLI tests inject theirs:
``monkeypatch.setattr`` on the name the module uses, a fake that records what it was
handed. Where the call to the collaborator IS the feature, the assertion reads what the
fake kept, with the real values expected. No test opens a real config, catalog, network
or docker daemon, so each runs in milliseconds and in any order.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

import pytest

import assay.catalog.cli as catalog_cli
import assay.catalog.source_cli as source_cli
from assay import cli
from assay.catalog.blobs import BlobCorrupt
from assay.catalog.errors import CatalogError
from assay.catalog.records import AdmissionStatus
from assay.config.schema import RemovePolicy
from assay.eval import run as eval_run
from assay.web.app import WebRefused


class _FakeConfig:
    """The object ``load_config``/``load_eval_config`` would return: never opened."""


_CONFIG = _FakeConfig()
_Handled = list[tuple[tuple[Any, ...], dict[str, Any]]]


def _recorder(handled: _Handled, result: int = 0) -> Callable[..., int]:
    """A double that keeps every call's arguments and answers ``result``."""

    def fake(*args: Any, **kwargs: Any) -> int:
        handled.append((args, kwargs))
        return result

    return fake


def _raiser(error: BaseException) -> Callable[..., int]:
    """A double that raises the seeded error as soon as the dispatch calls it."""

    def fake(*args: Any, **kwargs: Any) -> int:
        raise error

    return fake


def _fake_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer both config loaders with the sentinel, so the dispatch alone is under test."""
    monkeypatch.setattr(cli, "load_config", lambda _path: _CONFIG)
    monkeypatch.setattr(cli, "load_eval_config", lambda _path: _CONFIG)


# --- review: the arguments each subcommand hands its function ------------------------------------


def test_review_list_hands_the_config_and_its_json_flag_to_run_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_list", _recorder(handled))

    rc = cli.main(["review", "list", "--config", "collector.yaml", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG,), {"as_json": True})], handled


def test_review_show_hands_the_task_id_and_json_flag_to_run_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_show", _recorder(handled))

    rc = cli.main(["review", "show", "github:acme/payments-core:4821", "--config", "c.yaml"])

    assert rc == 0
    assert handled == [
        ((_CONFIG, "github:acme/payments-core:4821"), {"as_json": False, "log": False})
    ], handled


def test_review_approve_hands_every_flag_to_run_approve_with_repeated_f2p_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_approve", _recorder(handled))
    f2p = ["tests/test_refund.py::test_retry_twice", "tests/test_refund.py::test_void"]

    rc = cli.main(
        [
            "review",
            "approve",
            "github:acme/payments-core:4821",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--bucket",
            "15_min_1_h",
            "--brief-file",
            "brief.md",
            "--prune-f2p",
            f2p[0],
            "--prune-f2p",
            f2p[1],
            "--reason",
            "both flaky in CI",
            "--force",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4821"),
            {
                "reviewer": "hana",
                "bucket": "15_min_1_h",
                "brief": None,
                "brief_file": "brief.md",
                "prune_f2p": f2p,
                "reason": "both flaky in CI",
                "force": True,
            },
        )
    ], handled


def test_review_approve_hands_the_absent_flags_defaults_to_run_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_approve", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "approve",
            "github:acme/payments-core:4822",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4822"),
            {
                "reviewer": "hana",
                "bucket": None,
                "brief": None,
                "brief_file": None,
                "prune_f2p": [],
                "reason": None,
                "force": False,
            },
        )
    ], handled


def test_review_reject_hands_the_reviewer_and_reason_to_run_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_reject", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "reject",
            "github:acme/payments-core:4823",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--reason",
            "duplicate of 4820",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4823"),
            {"reviewer": "hana", "reason": "duplicate of 4820"},
        )
    ], handled


def test_review_request_changes_hands_the_reviewer_and_note_to_run_request_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_request_changes", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "request-changes",
            "github:acme/payments-core:4824",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--note",
            "the statement omits the retry",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4824"),
            {"reviewer": "hana", "note": "the statement omits the retry"},
        )
    ], handled


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            ["--text", "Say what to build."],
            {"text": "Say what to build.", "text_file": None, "stdin": False},
        ),
        (
            ["--text-file", "statement.md"],
            {"text": None, "text_file": "statement.md", "stdin": False},
        ),
        (["--stdin"], {"text": None, "text_file": None, "stdin": True}),
    ],
    ids=["text", "text-file", "stdin"],
)
def test_review_edit_statement_hands_the_reviewer_the_reason_and_the_one_text_it_was_given(
    monkeypatch: pytest.MonkeyPatch, options: list[str], expected: dict[str, object]
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_edit_statement", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "edit-statement",
            "github:acme/payments-core:4824",
            "--config",
            "collector.yaml",
            "--reviewer",
            "hana",
            "--reason",
            "it showed the fix",
            *options,
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4824"),
            {"reviewer": "hana", "reason": "it showed the fix", **expected},
        )
    ], handled


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], {"original": False, "ref": None}),
        (["--original"], {"original": True, "ref": None}),
        (["--ref", "sha256:" + "a1b2" * 16], {"original": False, "ref": "sha256:" + "a1b2" * 16}),
    ],
    ids=["as-it-stands", "original", "by-ref"],
)
def test_review_show_statement_hands_which_text_it_was_asked_for_to_run_show_statement(
    monkeypatch: pytest.MonkeyPatch, options: list[str], expected: dict[str, object]
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_show_statement", _recorder(handled))

    rc = cli.main(
        [
            "review",
            "show-statement",
            "github:acme/payments-core:4824",
            "--config",
            "c.yaml",
            *options,
        ]
    )

    assert rc == 0
    assert handled == [((_CONFIG, "github:acme/payments-core:4824"), expected)], handled


# --- review: the error contract ------------------------------------------------------------------


def test_a_review_oserror_prints_one_assay_line_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(cli, "run_list", _raiser(OSError("catalog root is gone")))

    rc = cli.main(["review", "list", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: catalog root is gone\n", out.err
    assert out.out == "", out.out


def test_a_review_catalog_error_prints_one_assay_line_on_stderr_and_exits_4(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(cli, "run_list", _raiser(CatalogError("store shut")))

    rc = cli.main(["review", "list", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 4, (out.out, out.err)
    assert out.err == "assay: store shut\n", out.err
    assert out.out == "", out.out


def test_a_review_blob_error_prints_one_assay_line_on_stderr_and_exits_4(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    ref = "sha256:" + "a1b2" * 16
    message = f"blob {ref} is corrupt: its content hashes to sha256:{'c3d4' * 16}"
    monkeypatch.setattr(cli, "run_show_statement", _raiser(BlobCorrupt(message)))

    rc = cli.main(
        ["review", "show-statement", "github:acme/payments-core:4821", "--config", "c.yaml"]
    )

    out = capsys.readouterr()
    assert rc == 4, (out.out, out.err)
    assert out.err == f"assay: {message}\n", out.err
    assert out.out == "", out.out


# --- web: the arguments the command hands its function --------------------------------------------


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], {"host": "127.0.0.1", "port": 8765, "eval_config": None}),
        (
            ["--port", "9000", "--host", "0.0.0.0"],
            {"host": "0.0.0.0", "port": 9000, "eval_config": None},
        ),
    ],
    ids=["defaults", "given"],
)
def test_web_hands_the_config_the_address_and_the_port_to_run_web(
    monkeypatch: pytest.MonkeyPatch, options: list[str], expected: dict[str, object]
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_web", _recorder(handled), raising=False)

    try:
        rc = cli.main(["web", "--config", "collector.yaml", *options])
    except SystemExit as error:
        pytest.fail(f"assay web is no command: {error}")

    assert rc == 0
    assert handled == [((_CONFIG,), expected)], handled


def test_web_hands_the_eval_config_it_is_given_to_run_web(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_loaders(monkeypatch)
    eval_config = _FakeConfig()
    monkeypatch.setattr(cli, "load_eval_config", lambda _path: eval_config)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_web", _recorder(handled))

    try:
        rc = cli.main(["web", "--config", "collector.yaml", "--eval-config", "assay-eval.yaml"])
    except SystemExit as error:
        pytest.fail(f"--eval-config is no option of assay web: {error}")

    assert rc == 0
    handed = handled[0][1].get("eval_config", "not handed")
    assert handed is eval_config, handed


def test_web_hands_the_path_of_the_eval_config_it_is_given_to_run_web(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With an eval config given, the web command hands its path on beside the config, as it
    was given; the plan page writes the path into the command it shows."""
    _fake_loaders(monkeypatch)
    eval_config = _FakeConfig()
    monkeypatch.setattr(cli, "load_eval_config", lambda _path: eval_config)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_web", _recorder(handled))

    rc = cli.main(["web", "--config", "collector.yaml", "--eval-config", "configs/assay-eval.yaml"])

    assert rc == 0
    assert handled[0][1].get("eval_config_path") == "configs/assay-eval.yaml", handled


def test_an_eval_config_the_web_command_cannot_read_is_said_by_its_own_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda _path: _CONFIG)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_web", _recorder(handled))
    missing = str(tmp_path / "no-such-eval.yaml")

    rc = cli.main(["web", "--config", "collector.yaml", "--eval-config", missing])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == f"assay: {missing}: file not found\n", out.err
    assert out.out == "", out.out
    assert handled == [], "the app was started without its eval pages"


def test_a_web_refusal_prints_one_assay_line_on_stderr_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    message = "the app binds to 127.0.0.1 only, not '0.0.0.0'"
    monkeypatch.setattr(cli, "run_web", _raiser(WebRefused(message)), raising=False)

    try:
        rc = cli.main(["web", "--config", "collector.yaml", "--host", "0.0.0.0"])
    except WebRefused:
        pytest.fail("the refusal reached the caller")

    out = capsys.readouterr()
    assert rc == 2, (out.out, out.err)
    assert out.err == f"assay: {message}\n", out.err
    assert out.out == "", out.out


def test_web_without_a_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["web"])

    assert error.value.code == 1
    assert "--config" in capsys.readouterr().err


def test_a_web_oserror_prints_one_assay_line_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(cli, "run_web", _raiser(OSError("catalog root is gone")))

    try:
        rc = cli.main(["web", "--config", "collector.yaml"])
    except OSError:
        pytest.fail("the error reached the caller")

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: catalog root is gone\n", out.err
    assert out.out == "", out.out


def test_web_help_says_where_it_serves(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["web", "--help"])

    out = capsys.readouterr().out
    assert error.value.code == 0
    assert "usage: assay web [-h] --config FILE [--port N] [--host ADDRESS]" in out
    assert "only 127.0.0.1 is served" in out
    assert "[--eval-config FILE]" in out
    assert "read-only" in "".join(out.split())


# --- catalog: the arguments each subcommand hands its function -----------------------------------


def test_catalog_list_hands_the_parsed_filters_to_run_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(catalog_cli, "run_list", _recorder(handled))

    rc = cli.main(
        [
            "catalog",
            "list",
            "--config",
            "collector.yaml",
            "--tenant",
            "payments",
            "--status",
            "admitted",
            "--status",
            "retired",
            "--visibility",
            "private",
            "--visibility",
            "held_out",
            "--source",
            "payments-core",
            "--json",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "tenant": "payments",
                "statuses": [AdmissionStatus.ADMITTED, AdmissionStatus.RETIRED],
                "visibilities": ["private", "held_out"],
                "source_id": "payments-core",
                "as_json": True,
            },
        )
    ], handled


def test_catalog_show_hands_the_task_id_and_json_flag_to_run_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(catalog_cli, "run_show", _recorder(handled))

    rc = cli.main(["catalog", "show", "github:acme/payments-core:4821", "--config", "c.yaml"])

    assert rc == 0
    assert handled == [((_CONFIG, "github:acme/payments-core:4821"), {"as_json": False})], handled


def test_catalog_retire_hands_the_reason_and_retired_by_to_run_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(catalog_cli, "run_retire", _recorder(handled))

    rc = cli.main(
        [
            "catalog",
            "retire",
            "github:acme/payments-core:4821",
            "--config",
            "collector.yaml",
            "--reason",
            "license change",
            "--retired-by",
            "ops",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "github:acme/payments-core:4821"),
            {"reason": "license change", "retired_by": "ops"},
        )
    ], handled


# --- catalog: the error contract -----------------------------------------------------------------


def test_a_catalog_oserror_prints_one_assay_line_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(catalog_cli, "run_list", _raiser(OSError("catalog root is gone")))

    rc = cli.main(["catalog", "list", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: catalog root is gone\n", out.err
    assert out.out == "", out.out


def test_a_catalog_error_prints_one_assay_line_on_stderr_and_exits_4(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(catalog_cli, "run_list", _raiser(CatalogError("store shut")))

    rc = cli.main(["catalog", "list", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 4, (out.out, out.err)
    assert out.err == "assay: store shut\n", out.err
    assert out.out == "", out.out


# --- source: the arguments each subcommand hands its function ------------------------------------


def test_source_add_hands_the_entry_file_and_the_given_overrides_to_run_add(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(source_cli, "run_add", _recorder(handled))

    rc = cli.main(
        [
            "source",
            "add",
            "--config",
            "collector.yaml",
            "--entry-file",
            "entry.yaml",
            "--id",
            "ledger",
            "--tenant",
            "platform",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, Path("collector.yaml")),
            {"entry_file": "entry.yaml", "overrides": {"id": "ledger", "tenant": "platform"}},
        )
    ], handled


def test_source_add_hands_no_overrides_when_no_flag_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(source_cli, "run_add", _recorder(handled))

    rc = cli.main(["source", "add", "--config", "collector.yaml"])

    assert rc == 0
    assert handled == [
        ((_CONFIG, Path("collector.yaml")), {"entry_file": None, "overrides": {}})
    ], handled


def test_source_remove_hands_the_id_path_policy_and_remover_to_run_remove(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(source_cli, "run_remove", _recorder(handled))

    rc = cli.main(
        [
            "source",
            "remove",
            "payments-core",
            "--config",
            "collector.yaml",
            "--policy",
            "keep",
            "--removed-by",
            "ops",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "payments-core"),
            {
                "path": Path("collector.yaml"),
                "policy": RemovePolicy.KEEP,
                "removed_by": "ops",
            },
        )
    ], handled


# --- source: the error contract ------------------------------------------------------------------


def test_a_source_oserror_prints_one_assay_line_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(source_cli, "run_remove", _raiser(OSError("catalog root is gone")))

    rc = cli.main(["source", "remove", "payments-core", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 1, (out.out, out.err)
    assert out.err == "assay: catalog root is gone\n", out.err
    assert out.out == "", out.out


def test_a_source_catalog_error_prints_one_assay_line_on_stderr_and_exits_4(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(source_cli, "run_remove", _raiser(CatalogError("store shut")))

    rc = cli.main(["source", "remove", "payments-core", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 4, (out.out, out.err)
    assert out.err == "assay: store shut\n", out.err
    assert out.out == "", out.out


# --- collect: the arguments each subcommand hands its function -----------------------------------


def test_collect_without_a_config_prints_the_collect_parser_error_and_exits_1(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The missing `--config` is the collect parser's own usage error: its usage on
    stderr, then the required-argument line naming `--config`, at exit 1."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["collect"])
    out = capsys.readouterr()

    assert excinfo.value.code == 1
    lines = out.err.splitlines()
    assert lines[0].startswith("usage: assay collect"), out.err
    assert lines[-1] == "assay collect: error: the following arguments are required: --config", (
        out.err
    )
    assert out.out == "", out.out


def test_the_plain_collect_command_hands_its_flags_to_run_collect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_collect", _recorder(handled))

    rc = cli.main(
        [
            "collect",
            "--config",
            "collector.yaml",
            "--source",
            "a",
            "--source",
            "b",
            "--dry-run",
            "--no-wait",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "source_ids": ["a", "b"],
                "dry_run": True,
                "no_wait": True,
                "config_dir": Path.cwd(),
            },
        )
    ], handled


def test_collect_status_hands_the_run_id_and_json_flag_to_run_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_status", _recorder(handled))

    rc = cli.main(["collect", "status", "--config", "collector.yaml", "--run", "run-3", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG,), {"run_id": "run-3", "as_json": True})], handled


def test_the_resumed_run_is_handed_the_process_environment_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The resume resolves the run's credentials out of the environment it is handed:
    # a variable of this process must reach it as os.environ, not as a copy or None.
    _fake_loaders(monkeypatch)
    monkeypatch.setenv("ASSAY_RESUME_CREDENTIAL", "cred-value-never-printed")
    handled: _Handled = []
    monkeypatch.setattr(cli, "run_resume", _recorder(handled))

    rc = cli.main(["collect", "resume", "--config", "collector.yaml", "--run", "run-9"])

    assert rc == 0
    assert len(handled) == 1, handled
    handed = handled[0][1]
    assert handed["run_id"] == "run-9", handed
    assert handed["env"] is os.environ, handed
    assert handed["env"]["ASSAY_RESUME_CREDENTIAL"] == "cred-value-never-printed", handed


def test_a_keyboard_interrupt_in_collect_prints_interrupted_on_stderr_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(cli, "run_collect", _raiser(KeyboardInterrupt()))

    rc = cli.main(["collect", "--config", "collector.yaml"])

    out = capsys.readouterr()
    assert rc == 3, (out.out, out.err)
    assert out.err == "assay: interrupted\n", out.err
    assert out.out == "", out.out


# --- eval: the arguments each subcommand hands its function --------------------------------------


def test_eval_tasks_hands_the_flags_to_run_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_tasks", _recorder(handled))

    rc = cli.main(["eval", "tasks", "--config", "assay-eval.yaml", "--include-held-out", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG,), {"include_held_out": True, "as_json": True})], handled


def test_eval_tasks_hands_the_flag_defaults_to_run_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_tasks", _recorder(handled))

    rc = cli.main(["eval", "tasks", "--config", "assay-eval.yaml"])

    assert rc == 0
    assert handled == [((_CONFIG,), {"include_held_out": False, "as_json": False})], handled


def test_eval_status_hands_the_run_id_and_json_flag_to_run_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_status", _recorder(handled))

    rc = cli.main(["eval", "status", "run-77", "--config", "assay-eval.yaml", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG, "run-77"), {"as_json": True})], handled


def test_eval_report_hands_the_run_id_and_json_flag_to_run_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_report", _recorder(handled))

    rc = cli.main(["eval", "report", "run-8", "--config", "assay-eval.yaml", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG, "run-8"), {"as_json": True})], handled


def test_eval_compare_hands_the_a_arms_then_the_b_arms_to_run_compare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_compare", _recorder(handled))

    rc = cli.main(
        [
            "eval",
            "compare",
            "--config",
            "assay-eval.yaml",
            "--a",
            "run-a:arm-1",
            "--a",
            "run-b:arm-1",
            "--b",
            "run-a:arm-2",
            "--json",
        ]
    )

    assert rc == 0
    assert handled == [
        ((_CONFIG, ["run-a:arm-1", "run-b:arm-1", "run-a:arm-2"]), {"as_json": True})
    ], handled


def test_eval_replay_hands_its_five_values_to_run_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_replay", _recorder(handled))

    rc = cli.main(
        [
            "eval",
            "replay",
            "run-9",
            "github:org/repo:1",
            "--arm",
            "arm-z",
            "--epoch",
            "2",
            "--config",
            "assay-eval.yaml",
            "--json",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, "run-9", "github:org/repo:1", "arm-z"),
            {"epoch": 2, "as_json": True},
        )
    ], handled


def test_eval_run_hands_every_option_to_run_cli_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_cli_eval", _recorder(handled))

    rc = cli.main(
        [
            "eval",
            "run",
            "--config",
            "assay-eval.yaml",
            "--arm",
            "arm-a",
            "--arm",
            "arm-b",
            "--limit",
            "3",
            "--epochs",
            "2",
            "--resume",
            "run-5",
            "--dry-run",
            "--include-held-out",
            "--keep-workdirs",
            "--json",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "arms": ["arm-a", "arm-b"],
                "limit": 3,
                "epochs": 2,
                "resume": "run-5",
                "dry_run": True,
                "include_held_out": True,
                "keep_workdirs": True,
                "as_json": True,
            },
        )
    ], handled


def test_eval_run_hands_the_option_defaults_to_run_cli_eval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_cli_eval", _recorder(handled))

    rc = cli.main(["eval", "run", "--config", "assay-eval.yaml"])

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "arms": None,
                "limit": None,
                "epochs": None,
                "resume": None,
                "dry_run": False,
                "include_held_out": False,
                "keep_workdirs": False,
                "as_json": False,
            },
        )
    ], handled


# --- eval: the error contract --------------------------------------------------------------------


def test_an_eval_catalog_error_prints_one_assay_line_on_stderr_and_exits_4(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(eval_run, "run_cli_eval", _raiser(CatalogError("store shut")))

    rc = cli.main(["eval", "run", "--config", "assay-eval.yaml"])

    out = capsys.readouterr()
    assert rc == 4, (out.out, out.err)
    assert out.err == "assay: store shut\n", out.err
    assert out.out == "", out.out


def test_a_keyboard_interrupt_in_eval_prints_interrupted_on_stderr_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_loaders(monkeypatch)
    monkeypatch.setattr(eval_run, "run_cli_eval", _raiser(KeyboardInterrupt()))

    rc = cli.main(["eval", "run", "--config", "assay-eval.yaml"])

    out = capsys.readouterr()
    assert rc == 3, (out.out, out.err)
    assert out.err == "assay: interrupted\n", out.err
    assert out.out == "", out.out


# --- the final fallthrough -----------------------------------------------------------------------


def test_a_command_no_dispatch_handles_prints_the_usage_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The fallthrough after the five command blocks hands the usage to stderr and
    answers 0. No argv reaches it through the real parser (argparse refuses an unknown
    command at parse time), so main is driven the way the other tests drive it — with
    a double of the parser `_build_parser` builds — yielding a command the dispatch
    does not handle; the assertion is to whom the usage was handed."""
    handed_to: list[TextIO | None] = []

    class _StubParser:
        def parse_args(self, argv: list[str] | None) -> argparse.Namespace:
            _ = argv
            return argparse.Namespace(command="mystery", version=False)

        def print_usage(self, file: TextIO | None = None) -> None:
            handed_to.append(file)

    stub = _StubParser()
    monkeypatch.setattr(cli, "_build_parser", lambda: (stub, stub))

    rc = cli.main(["mystery"])

    out = capsys.readouterr()
    assert rc == 0
    assert handed_to == [sys.stderr], handed_to
    assert out.out == "", out.out
    assert out.err == "", out.err
