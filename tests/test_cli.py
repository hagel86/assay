"""Tests for the assay command-line interface."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import assay
from assay.cli import main


def test_version_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    """`assay --version` prints `assay <version>` and exits 0."""
    rc = main(["--version"])
    out = capsys.readouterr()
    assert rc == 0
    assert out.out == f"assay {assay.__version__}\n"


def test_version_output_is_dotted_version_string(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The printed version is the real version, not a placeholder."""
    rc = main(["--version"])
    out = capsys.readouterr()
    assert rc == 0
    printed = out.out.removeprefix("assay ").strip()
    assert printed == assay.__version__
    parts = printed.split(".")
    assert len(parts) >= 2
    assert all(p.isdigit() for p in parts)


def test_no_subcommand_returns_exit_code_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running `assay` with no subcommand prints usage to stderr and returns 2."""
    rc = main([])
    out = capsys.readouterr()
    assert rc == 2
    assert "usage" in out.err.lower()
    assert out.out == ""


def test_unknown_subcommand_is_an_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unrecognized subcommand reports an error and exits nonzero."""
    with pytest.raises(SystemExit) as excinfo:
        main(["definitely-not-a-subcommand"])
    out = capsys.readouterr()
    assert excinfo.value.code != 0
    assert "definitely-not-a-subcommand" in out.err


def test_unknown_flag_exits_1_with_a_usage_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unrecognized flag is a usage error: exit 1, not argparse's 2 (COLLECTOR 10)."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect", "--config", "collector.yaml", "--bogus"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()
    assert "--bogus" in out.err


def test_collect_without_config_exits_1_with_a_usage_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`assay collect` with no arguments is a usage error: exit 1 and a usage message."""
    with pytest.raises(SystemExit) as excinfo:
        main(["collect"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()
    assert "--config" in out.err


def _console_script() -> str:
    """Return the path of the installed `assay` console script."""
    script = Path(sys.executable).parent / "assay"
    if not script.exists():
        found = shutil.which("assay")
        if found is None:
            raise RuntimeError("assay console script not found; run `uv sync` first")
        return found
    return str(script)


def test_console_script_reports_version() -> None:
    """The installed `assay --version` works in a subprocess, proving the entry point."""
    proc = subprocess.run(
        [_console_script(), "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == f"assay {assay.__version__}\n"
    assert proc.stderr == ""


def test_console_script_help_exits_zero() -> None:
    """The installed `assay --help` prints usage and exits 0, listing `collect`."""
    proc = subprocess.run(
        [_console_script(), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage: assay" in proc.stdout
    assert "collect" in proc.stdout  # C13: the collect subcommand is part of the interface


def test_help_lists_collect(capsys: pytest.CaptureFixture[str]) -> None:
    """`assay --help` lists the collect subcommand (C13)."""
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    out = capsys.readouterr()
    assert excinfo.value.code == 0
    assert "collect" in out.out


def test_the_frozen_lock_help_is_the_sentence_whole() -> None:
    """The ``catalog show --frozen-lock`` flag's help is the sentence a user reads,
    whole and unwrapped. Kills ``assay.cli.x__build_parser__mutmut_1027``."""
    import argparse
    from typing import cast

    from assay.cli import _build_parser

    parser, _collect = _build_parser()
    catalog_subparsers = parser._subparsers
    assert catalog_subparsers is not None
    catalog_group = next(iter(catalog_subparsers._group_actions))
    catalog = cast("dict[str, argparse.ArgumentParser]", catalog_group.choices)["catalog"]
    show_subparsers = catalog._subparsers
    assert show_subparsers is not None
    show_group = next(iter(show_subparsers._group_actions))
    show = cast("dict[str, argparse.ArgumentParser]", show_group.choices)["show"]
    action = next(one for one in show._actions if "--frozen-lock" in one.option_strings)

    assert action.help == "print the record's frozen lockfile text instead of the metadata"
