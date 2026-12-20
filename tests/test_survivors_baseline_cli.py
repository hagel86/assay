"""The `assay eval baseline` command family, the baseline options `eval report` and
`eval compare` gained, and the dispatch that hands them over: the help each command
is said with, the values each option carries, the options each command refuses to
go without, and the exact call each command makes.

The help is read through the parser `assay.cli.main` builds and prints at exit 0,
with the terminal width pinned so the lines are the same wherever the suite runs.

The gate named ten mutants of ``src/assay/cli.py`` this file holds no test for,
because argparse supplies what the dropped keyword states, so no input can tell the
mutant from the original:

- ``assay.cli.x__build_parser__mutmut_1881`` and
  ``...x__build_parser__mutmut_1886``: they drop the ``dest="file"`` of ``--file``;
  argparse derives the same dest, ``file``, from the option string, so every parse
  is the same. Deleting the keyword makes the mutant not exist.
- ``...x__build_parser__mutmut_1918``: it drops the ``default=None`` of ``--by``.
  Argparse's own store default is None and nothing reads the default, so every
  parse is the same. Deleting the explicit ``default=None`` makes the mutant not
  exist.
- ``...x__build_parser__mutmut_1984`` and ``...x__build_parser__mutmut_1988``: they
  drop the ``dest="baseline"`` of ``eval report --baseline``; argparse derives the
  same dest, ``baseline``, from the option string. Deleting the keyword makes the
  mutant not exist.
- ``...x__build_parser__mutmut_1989``: it drops the ``default=None`` of the same
  option, whose store default is None anyway. Deleting the explicit
  ``default=None`` makes the mutant not exist.
- ``...x__build_parser__mutmut_2001`` and ``...x__build_parser__mutmut_2005``: they
  drop the ``dest="no_baseline"`` of ``eval report --no-baseline``; argparse
  derives the same dest from the option string. Deleting the keyword makes the
  mutant not exist.
- ``...x__build_parser__mutmut_2018`` and ``...x__build_parser__mutmut_2022``: the
  same drop of the ``dest="no_baseline"`` of ``eval compare --no-baseline``.
  Deleting the keyword makes the mutant not exist.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_cli_catalog_and_source_arguments import _entry
from test_cli_eval_arguments import _entries, _help_output

from assay import cli
from assay.eval import run as eval_run

# The help of `assay eval baseline --help`, whole, at 80 columns: the usage names the
# `<command>` metavar of the subcommand that is required, and the listing says what
# each subcommand is.
BASELINE_HELP = """\
usage: assay eval baseline [-h] <command> ...

positional arguments:
  <command>
    record    record a person's results as a run of one arm
    show      what a baseline run holds

options:
  -h, --help  show this help message and exit
"""

# The help of `assay eval baseline record --help`, whole, at 80 columns: the usage
# spells the metavar of every option and leaves the three required ones unbracketed.
RECORD_HELP = """\
usage: assay eval baseline record [-h] --config FILE --file RESULTS.json
                                  --label TEXT [--by NAME] [--json]

options:
  -h, --help           show this help message and exit
  --config FILE        assay-eval.yaml path
  --file RESULTS.json  the person's results
  --label TEXT         what it is
  --by NAME            who recorded it
  --json
"""

# The help of `assay eval baseline show --help`, whole, at 80 columns.
SHOW_HELP = """\
usage: assay eval baseline show [-h] --config FILE [--json] RUN_ID

positional arguments:
  RUN_ID

options:
  -h, --help     show this help message and exit
  --config FILE  assay-eval.yaml path
  --json
"""

# What the listing of `assay eval --help` says of the baseline command.
BASELINE_SAID = [
    "record",
    "and",
    "show",
    "a",
    "human",
    "baseline",
    "of",
    "the",
    "same",
    "tasks",
    "and",
    "scorer",
]

# The entries the new options of `eval report` and `eval compare` take, taken whole:
# their help wraps at 80 columns, so each entry is read with the line breaks it was
# printed with collapsed.
REPORT_BASELINE_SAID = (
    "--baseline RUN_ID the baseline run the scorecard reads (default: the newest standing one)"
)
REPORT_NO_BASELINE_SAID = "--no-baseline print no Human column (overrides --baseline)"
COMPARE_NO_BASELINE_SAID = "--no-baseline leave the matching baseline's arm out"


class _FakeEvalConfig:
    """The object ``load_eval_config`` would return: never opened."""


_CONFIG = _FakeEvalConfig()
_Handled = list[tuple[tuple[Any, ...], dict[str, Any]]]


def _recorder(handled: _Handled, result: int = 0) -> Callable[..., int]:
    """A double that keeps every call's arguments and answers ``result``."""

    def fake(*args: Any, **kwargs: Any) -> int:
        handled.append((args, kwargs))
        return result

    return fake


def _fake_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the eval config loader with the sentinel, so the dispatch alone is
    under test."""
    monkeypatch.setattr(cli, "load_eval_config", lambda _path: _CONFIG)


@pytest.fixture()
def pinned_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """The width the help is wrapped at, wherever the suite runs."""
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "24")


def test_the_eval_listing_describes_the_baseline_command(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The listing of `assay eval --help` names the baseline command and says what
    it is, in its own words.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1836``,
    ``...x__build_parser__mutmut_1838``, ``...x__build_parser__mutmut_1841`` and
    ``...x__build_parser__mutmut_1842``.
    """
    assert _entries(_help_output(["eval", "--help"], capsys))["baseline"] == BASELINE_SAID


def test_the_baseline_help_is_said_exactly(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The help of `assay eval baseline` is said exactly: the usage spells the
    `<command>` metavar of the required subcommand, and the listing says what each
    subcommand, `record` and `show`, is.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1845``,
    ``...x__build_parser__mutmut_1848``, ``...x__build_parser__mutmut_1852``,
    ``...x__build_parser__mutmut_1853``, ``...x__build_parser__mutmut_1857``,
    ``...x__build_parser__mutmut_1859``, ``...x__build_parser__mutmut_1862``,
    ``...x__build_parser__mutmut_1863``, ``...x__build_parser__mutmut_1940``,
    ``...x__build_parser__mutmut_1941``, ``...x__build_parser__mutmut_1943``,
    ``...x__build_parser__mutmut_1944``, ``...x__build_parser__mutmut_1945``,
    ``...x__build_parser__mutmut_1946`` and ``...x__build_parser__mutmut_1947``.
    """
    assert _help_output(["eval", "baseline", "--help"], capsys) == BASELINE_HELP


def test_the_baseline_record_help_is_said_exactly(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The help of `assay eval baseline record` is said exactly: the usage leaves
    the three required options unbracketed under the metavars they spell, and every
    optional entry carries its metavar and the words of its help.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1866``,
    ``...x__build_parser__mutmut_1870``, ``...x__build_parser__mutmut_1871``,
    ``...x__build_parser__mutmut_1875``, ``...x__build_parser__mutmut_1876``,
    ``...x__build_parser__mutmut_1877``, ``...x__build_parser__mutmut_1878``,
    ``...x__build_parser__mutmut_1883``, ``...x__build_parser__mutmut_1887``,
    ``...x__build_parser__mutmut_1888``, ``...x__build_parser__mutmut_1894``,
    ``...x__build_parser__mutmut_1895``, ``...x__build_parser__mutmut_1896``,
    ``...x__build_parser__mutmut_1897``, ``...x__build_parser__mutmut_1898``,
    ``...x__build_parser__mutmut_1901``, ``...x__build_parser__mutmut_1902``,
    ``...x__build_parser__mutmut_1905``, ``...x__build_parser__mutmut_1910``,
    ``...x__build_parser__mutmut_1911``, ``...x__build_parser__mutmut_1912``,
    ``...x__build_parser__mutmut_1913``, ``...x__build_parser__mutmut_1915``,
    ``...x__build_parser__mutmut_1916``, ``...x__build_parser__mutmut_1920``,
    ``...x__build_parser__mutmut_1923``, ``...x__build_parser__mutmut_1924``,
    ``...x__build_parser__mutmut_1925`` and ``...x__build_parser__mutmut_1926``.
    """
    assert _help_output(["eval", "baseline", "record", "--help"], capsys) == RECORD_HELP


def test_the_baseline_show_help_is_said_exactly(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The help of `assay eval baseline show` is said exactly: the usage spells the
    RUN_ID metavar of the positional and the FILE metavar of its one required
    option, and every entry carries its metavar and the words of its help.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1951``,
    ``...x__build_parser__mutmut_1954``, ``...x__build_parser__mutmut_1955``,
    ``...x__build_parser__mutmut_1958``, ``...x__build_parser__mutmut_1959``,
    ``...x__build_parser__mutmut_1962``, ``...x__build_parser__mutmut_1965``,
    ``...x__build_parser__mutmut_1967``, ``...x__build_parser__mutmut_1968``,
    ``...x__build_parser__mutmut_1969``, ``...x__build_parser__mutmut_1970`` and
    ``...x__build_parser__mutmut_1978``.
    """
    assert _help_output(["eval", "baseline", "show", "--help"], capsys) == SHOW_HELP


def test_the_report_help_says_what_the_baseline_options_take(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entries `--baseline` and `--no-baseline` of `assay eval report --help`
    say what each takes, in their own words.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1985``,
    ``...x__build_parser__mutmut_1986``, ``...x__build_parser__mutmut_1991``,
    ``...x__build_parser__mutmut_1996``, ``...x__build_parser__mutmut_1997``,
    ``...x__build_parser__mutmut_1998``, ``...x__build_parser__mutmut_1999``,
    ``...x__build_parser__mutmut_2003``, ``...x__build_parser__mutmut_2007``,
    ``...x__build_parser__mutmut_2014``, ``...x__build_parser__mutmut_2015`` and
    ``...x__build_parser__mutmut_2016``.
    """
    report_help = _help_output(["eval", "report", "--help"], capsys)
    assert _entry(report_help, "--baseline") == REPORT_BASELINE_SAID
    assert _entry(report_help, "--no-baseline") == REPORT_NO_BASELINE_SAID


def test_the_compare_help_says_what_no_baseline_leaves_out(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entry `--no-baseline` of `assay eval compare --help` says what the flag
    takes, in its own words.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_2020``,
    ``...x__build_parser__mutmut_2024``, ``...x__build_parser__mutmut_2026``,
    ``...x__build_parser__mutmut_2031`` and ``...x__build_parser__mutmut_2032``.
    """
    said = _entry(_help_output(["eval", "compare", "--help"], capsys), "--no-baseline")
    assert said == COMPARE_NO_BASELINE_SAID


def test_baseline_demands_a_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    """`assay eval baseline` with no subcommand is a usage error: exit 1, naming
    `<command>`.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1846``
    and ``...x__build_parser__mutmut_1854``.
    """
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["eval", "baseline"])
    err = capsys.readouterr().err
    assert excinfo.value.code == 1, err
    assert "the following arguments are required: <command>" in err, err


def test_baseline_record_demands_its_config_file_label_and_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`assay eval baseline record` refuses to go without `--config`, `--file` and
    `--label`: each omission alone is a usage error at exit 1 naming the option, and
    no results are recorded.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1865``,
    ``...x__build_parser__mutmut_1869``, ``...x__build_parser__mutmut_1880``,
    ``...x__build_parser__mutmut_1900``, ``...x__build_parser__mutmut_1904`` and
    ``...x__build_parser__mutmut_1909``.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_baseline_record", _recorder(handled))
    omissions: tuple[tuple[str, tuple[str, ...]], ...] = (
        (
            "--config",
            ("eval", "baseline", "record", "--file", "results/hana.json", "--label", "wide"),
        ),
        (
            "--file",
            ("eval", "baseline", "record", "--config", "assay-eval.yaml", "--label", "wide"),
        ),
        (
            "--label",
            (
                "eval",
                "baseline",
                "record",
                "--config",
                "assay-eval.yaml",
                "--file",
                "results/hana.json",
            ),
        ),
    )
    for missing, argv in omissions:
        with pytest.raises(SystemExit) as excinfo:
            cli.main(list(argv))
        err = capsys.readouterr().err
        assert excinfo.value.code == 1, (missing, err)
        _head, sep, named = err.splitlines()[-1].partition("the following arguments are required:")
        assert sep, (missing, err)
        assert missing in named, (missing, err)
        assert handled == [], (missing, handled)


def test_baseline_show_demands_its_config_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`assay eval baseline show` refuses to go without `--config`: a usage error at
    exit 1 naming the option, and no run is read.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1957``,
    ``...x__build_parser__mutmut_1961`` and ``...x__build_parser__mutmut_1966``.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_baseline_show", _recorder(handled))
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["eval", "baseline", "show", "run-7"])
    err = capsys.readouterr().err
    assert excinfo.value.code == 1, err
    assert "the following arguments are required: --config" in err, err
    assert handled == [], handled


def test_baseline_record_hands_its_values_to_run_baseline_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`eval baseline record` hands `run_baseline_record` the config positionally,
    the results file as the Path it names, the label, who recorded it and the JSON
    wish, each as the option carried it.

    Kills the mutants the gate named: ``assay.cli.x_main__mutmut_475`` and
    ``assay.cli.x_main__mutmut_480``, and, through the parser, the mutants of the
    record `--json` option's action.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_baseline_record", _recorder(handled))

    rc = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            "assay-eval.yaml",
            "--file",
            "results/hana.json",
            "--label",
            "hana, macos, 2026-12-19",
            "--by",
            "hana",
            "--json",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "file": Path("results/hana.json"),
                "label": "hana, macos, 2026-12-19",
                "by": "hana",
                "as_json": True,
            },
        )
    ], handled


def test_baseline_record_hands_its_defaults_to_run_baseline_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`eval baseline record` without `--by` and `--json` hands `by=None` and
    `as_json=False` to `run_baseline_record`.

    Kills the mutant the gate named in the record `--json` option's action, whose
    store default would arrive as None: ``assay.cli.x__build_parser__mutmut_1932``.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_baseline_record", _recorder(handled))

    rc = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            "assay-eval.yaml",
            "--file",
            "results/hana.json",
            "--label",
            "hana, macos, 2026-12-19",
        ]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG,),
            {
                "file": Path("results/hana.json"),
                "label": "hana, macos, 2026-12-19",
                "by": None,
                "as_json": False,
            },
        )
    ], handled


def test_baseline_show_hands_the_run_and_its_json_wish_to_run_baseline_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`eval baseline show` names the run positionally and hands the config and the
    JSON wish: `as_json` only when the dispatch says so, True with `--json`, False
    without.

    Kills the mutants the gate named: ``assay.cli.x_main__mutmut_482``,
    ``assay.cli.x_main__mutmut_483``, ``assay.cli.x_main__mutmut_484``,
    ``assay.cli.x_main__mutmut_485``, ``assay.cli.x_main__mutmut_486`` and
    ``assay.cli.x_main__mutmut_487``; and, through the parser, the mutants of the
    show `run_id` positional and `--json` option:
    ``assay.cli.x__build_parser__mutmut_1952``,
    ``...x__build_parser__mutmut_1953``, ``...x__build_parser__mutmut_1972``,
    ``...x__build_parser__mutmut_1973``, ``...x__build_parser__mutmut_1975``,
    ``...x__build_parser__mutmut_1976``, ``...x__build_parser__mutmut_1979`` and
    ``...x__build_parser__mutmut_1980``.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_baseline_show", _recorder(handled))

    rc = cli.main(["eval", "baseline", "show", "run-7", "--config", "assay-eval.yaml", "--json"])

    assert rc == 0
    assert handled == [((_CONFIG, "run-7"), {"as_json": True})], handled
    handled.clear()
    rc = cli.main(["eval", "baseline", "show", "run-7", "--config", "assay-eval.yaml"])
    assert rc == 0
    assert handled == [((_CONFIG, "run-7"), {"as_json": False})], handled


def test_report_hands_the_named_baseline_to_run_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`eval report --baseline` names the run whose scorecard is read, handed to
    `run_report` as `baseline`."""
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_report", _recorder(handled))

    rc = cli.main(
        ["eval", "report", "run-8", "--config", "assay-eval.yaml", "--baseline", "baseline-2"]
    )

    assert rc == 0
    assert handled == [((_CONFIG, "run-8"), {"as_json": False, "baseline": "baseline-2"})], handled


def test_compare_hands_no_baseline_to_run_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    """`eval compare --no-baseline` hands `no_baseline=True` to `run_compare`.

    Kills, through the parser, the mutant that renames the compare flag itself:
    ``assay.cli.x__build_parser__mutmut_2026``.
    """
    _fake_loaders(monkeypatch)
    handled: _Handled = []
    monkeypatch.setattr(eval_run, "run_compare", _recorder(handled))

    rc = cli.main(
        ["eval", "compare", "--config", "assay-eval.yaml", "--a", "run-1:arm-a", "--no-baseline"]
    )

    assert rc == 0
    assert handled == [
        (
            (_CONFIG, ["run-1:arm-a"]),
            {"as_json": False, "include_superseded": False, "no_baseline": True},
        )
    ], handled
