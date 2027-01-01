"""The help of ``assay eval supersede`` and of ``--include-superseded``, pinned exactly.

The help is behaviour: it is read through the parser ``assay.cli.main`` builds and
prints at exit 0, with the terminal width pinned so the lines are the same wherever
the suite runs.

The gate named one mutant of ``src/assay/cli.py`` this file holds no test for,
because no input can tell it from the original:

- ``assay.cli.x__build_parser__mutmut_1814``: it drops the ``default=None`` of the
  ``--by`` argument. Argparse's own store default is None and the help does not
  read the default, so every parse and every help text is the same. Dropping the
  explicit ``default=None`` from the argument makes the mutant not exist.
"""

from __future__ import annotations

import pytest
from test_cli_catalog_and_source_arguments import _entry
from test_cli_eval_arguments import _entries, _help_output

# The help of `assay eval supersede --help`, whole, at 80 columns.
SUPERSEDE_HELP = """\
usage: assay eval supersede [-h] --config FILE --reason TEXT [--by RUN_ID]
                            [--json]
                            RUN_ID

positional arguments:
  RUN_ID

options:
  -h, --help     show this help message and exit
  --config FILE  assay-eval.yaml path
  --reason TEXT  why the run is set aside
  --by RUN_ID    the run that replaces it
  --json
"""

# What the listing of `assay eval --help` says of the supersede command.
SUPERSEDE_SAID = ["set", "a", "run", "aside", "as", "replaced", "or", "broken,", "saying", "why"]

# The entry of `--include-superseded`, taken whole: its help wraps at 80 columns, so
# the entry is read with the line breaks it was printed with collapsed.
INCLUDE_SUPERSEDED_SAID = (
    "--include-superseded also take arms of runs marked superseded, which are left out by default"
)


@pytest.fixture()
def pinned_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """The width the help is wrapped at, wherever the suite runs."""
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "24")


def test_the_supersede_help_is_said_exactly(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The help of the supersede command is said exactly: the listing of `assay eval
    --help` names it and says why it is, and `assay eval supersede --help` shows each
    argument under the metavar it spells, the two required ones unbracketed in the
    usage, each with the words of its help.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1765``,
    ``...x__build_parser__mutmut_1767``, ``...x__build_parser__mutmut_1770``,
    ``...x__build_parser__mutmut_1771``, ``...x__build_parser__mutmut_1773``,
    ``...x__build_parser__mutmut_1775``, ``...x__build_parser__mutmut_1778``,
    ``...x__build_parser__mutmut_1779``, ``...x__build_parser__mutmut_1781``,
    ``...x__build_parser__mutmut_1782``, ``...x__build_parser__mutmut_1783``,
    ``...x__build_parser__mutmut_1785``, ``...x__build_parser__mutmut_1786``,
    ``...x__build_parser__mutmut_1787``, ``...x__build_parser__mutmut_1790``,
    ``...x__build_parser__mutmut_1791``, ``...x__build_parser__mutmut_1792``,
    ``...x__build_parser__mutmut_1793``, ``...x__build_parser__mutmut_1794``,
    ``...x__build_parser__mutmut_1796``, ``...x__build_parser__mutmut_1797``,
    ``...x__build_parser__mutmut_1798``, ``...x__build_parser__mutmut_1800``,
    ``...x__build_parser__mutmut_1801``, ``...x__build_parser__mutmut_1802``,
    ``...x__build_parser__mutmut_1805``, ``...x__build_parser__mutmut_1806``,
    ``...x__build_parser__mutmut_1807``, ``...x__build_parser__mutmut_1808``,
    ``...x__build_parser__mutmut_1809``,
    ``...x__build_parser__mutmut_1811``, ``...x__build_parser__mutmut_1812``,
    ``...x__build_parser__mutmut_1815``, ``...x__build_parser__mutmut_1816``,
    ``...x__build_parser__mutmut_1819``, ``...x__build_parser__mutmut_1820``,
    ``...x__build_parser__mutmut_1821`` and ``...x__build_parser__mutmut_1822``.
    """
    assert _help_output(["eval", "supersede", "--help"], capsys) == SUPERSEDE_HELP
    listing = _entries(_help_output(["eval", "--help"], capsys))
    assert listing["supersede"] == SUPERSEDE_SAID


def test_the_compare_help_says_what_include_superseded_takes(
    pinned_width: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entry of `--include-superseded` in the help of `assay eval compare` says
    what the flag takes, in its own words.

    Kills the mutants the gate named: ``assay.cli.x__build_parser__mutmut_1665``,
    ``...x__build_parser__mutmut_1668``, ``...x__build_parser__mutmut_1673`` and
    ``...x__build_parser__mutmut_1674``.
    """
    said = _entry(_help_output(["eval", "compare", "--help"], capsys), "--include-superseded")
    assert said == INCLUDE_SUPERSEDED_SAID
