"""The config loader's refusals and its hash, pinned where the spec's reader depends on them.

``tests/test_config.py`` holds the loader's main body. This file pins the messages and the
hash edges a catalog record depends on: a parser error is named by the file or the file and
line, a digit-limit refusal is answered with one short line whatever phrase names it, the
file is read as UTF-8 whatever the process locale says, the running version admitted or
refused is the one handed over, a half-second difference in a duration changes the hash,
and the hash refuses what is not a config, naming the type.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from assay.config import ConfigError, config_hash, parse_config
from assay.config import loader as loader_module
from assay.config.loader import parse_yaml, read_config_text
from assay.config.schema import RateLimitConfig


def source() -> dict[str, Any]:
    """One public source with nothing but what is required of it."""
    return {
        "id": "one",
        "provider": "github",
        "repo": "acme/one",
        "visibility": "public",
        "tenant": "tenants",
        "default_branch": "main",
        "issue_tracker": {"type": "none"},
        "environment": {"dockerfile": "env/one.Dockerfile", "test_cmd": ["pytest"]},
    }


def document() -> dict[str, Any]:
    """A document that parses: schema version 1, one source."""
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "sources": [source()],
    }


def refusing_parser(message: str) -> Callable[[str], Any]:
    """A stand-in YAML parser that raises the given ValueError, so a test can hand
    ``parse_yaml`` an error message no PyYAML build produces yet."""

    def parse(text: str) -> Any:
        raise ValueError(message)

    return parse


def refusing_marked_parser(problem: str, mark: yaml.Mark | None) -> Callable[[str], Any]:
    """A stand-in YAML parser that raises a marked error, so a test can hand
    ``parse_yaml`` a mark-less error of the kind PyYAML never quite produces."""

    def parse(text: str) -> Any:
        raise yaml.MarkedYAMLError(problem=problem, problem_mark=mark)

    return parse


# --- the running version: handed over, not guessed -------------------------------


def test_a_config_requiring_a_newer_collector_than_the_running_build_is_refused() -> None:
    data = document()
    data["collector_version"] = "0.5.0"

    with pytest.raises(ConfigError) as exc:
        parse_config(data)

    assert exc.value.problems == (
        "collector_version: this config requires collector 0.5.0, "
        "which is newer than the running build",
    )


def test_an_explicit_running_version_admits_what_the_build_default_would_refuse() -> None:
    data = document()
    data["collector_version"] = "0.5.0"

    config = parse_config(data, running_version="1.0.0")

    assert config.collector_version == "0.5.0"
    assert [one.id for one in config.sources] == ["one"]


# --- where a YAML error happened -------------------------------------------------


def test_a_parser_error_with_a_mark_is_named_by_the_file_and_line() -> None:
    mark = yaml.Mark("<document>", 6, 2, 0, "x: 1\ny: [\n]", 0)

    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=refusing_marked_parser("bad node", mark))

    assert exc.value.problems == ("collector.yaml:3: invalid YAML (bad node)",)


def test_a_parser_error_without_a_mark_is_named_by_the_file_alone() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=refusing_marked_parser("while scanning", None))

    assert exc.value.problems == ("collector.yaml: invalid YAML (while scanning)",)


def test_a_parser_error_whose_mark_is_missing_altogether_is_answered_not_crashed() -> None:
    class UnmarkedError(yaml.MarkedYAMLError):
        """A marked error carrying no mark at all: not even a ``problem_mark`` attribute."""

        def __init__(self) -> None:
            self.problem = "the document is empty"

    def parse(text: str) -> Any:
        raise UnmarkedError()

    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=parse)

    assert exc.value.problems == ("collector.yaml: invalid YAML (the document is empty)",)


# --- the digit-limit refusal is one short line -----------------------------------


def test_an_error_naming_the_digit_limit_is_shortened_to_one_line() -> None:
    message = "use sys.set_int_max_str_digits() to increase the limit"

    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=refusing_parser(message))

    assert exc.value.problems == ("collector.yaml: invalid YAML (an integer has too many digits)",)


def test_an_error_naming_integer_string_conversion_is_shortened_too() -> None:
    message = "Exceeds the limit (4300 digits) for integer string conversion"

    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=refusing_parser(message))

    assert exc.value.problems == ("collector.yaml: invalid YAML (an integer has too many digits)",)


def test_any_other_value_error_is_reported_as_it_came() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_yaml("x: 1", "collector.yaml", parse=refusing_parser("something odd went wrong"))

    assert exc.value.problems == ("collector.yaml: invalid YAML (something odd went wrong)",)


# --- the file is read as UTF-8, whatever the process locale says -----------------


# An ASCII locale, forced: left alone, this interpreter would coerce C to UTF-8 or read
# the file as UTF-8 by its own flag, and nothing would be proved.
LOCALE_REFUSAL = {
    "LC_ALL": "C",
    "PYTHONCOERCECLOCALE": "0",
    "PYTHONUTF8": "0",
}

READ_AS_UTF8 = "\n".join(
    [
        "import sys",
        "from pathlib import Path",
        "from assay.config.loader import read_config_text",
        "try:",
        "    text = read_config_text(Path(sys.argv[1]))",
        "except Exception:",
        "    text = 'REFUSED'",
        "sys.stdout.buffer.write(text.encode('utf-8'))",
    ]
)


def test_a_file_is_read_as_utf8_whatever_the_process_locale(tmp_path: Path) -> None:
    path = tmp_path / "collector.yaml"
    text = "catalog: file:///var/lib/assay/caf\u00e9\n"
    path.write_bytes(text.encode("utf-8"))

    # Read here too, in the test's own process, so this test is one of the reader's:
    # a mutation run chooses the tests of a function from those that called it where
    # the run can see it, and a proof made only in a child process is never chosen.
    assert read_config_text(path) == text

    # The child imports the package this process imported, and no other. Under a
    # mutation run that is the copy holding the mutant; an isolated interpreter (-I)
    # would import the installed one instead and never see it. There the locale is
    # ASCII: a reader that left the encoding to the locale would refuse the file.
    package = str(Path(loader_module.__file__).resolve().parents[2])
    # The child's environment is read as it is started. A mutation run writes the
    # mutant's name into this process's environment after this module was imported,
    # so a copy taken at import would hide the mutant from the child.
    done = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", READ_AS_UTF8, str(path)],
        capture_output=True,
        env={**os.environ, **LOCALE_REFUSAL, "PYTHONPATH": package},
        timeout=25,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout == text.encode("utf-8")


def test_the_text_of_a_file_comes_back_whole(tmp_path: Path) -> None:
    path = tmp_path / "collector.yaml"
    path.write_text("schema_version: 1\n", encoding="utf-8")

    assert read_config_text(path) == "schema_version: 1\n"


# --- the config hash -------------------------------------------------------------


def test_a_half_second_difference_in_a_duration_changes_the_hash() -> None:
    config = parse_config(dict(document()))
    slower = replace(config, rate_limit=RateLimitConfig(reserve=1, max_wait=timedelta(seconds=2)))
    slower_half = replace(
        config,
        rate_limit=RateLimitConfig(reserve=1, max_wait=timedelta(seconds=2, milliseconds=500)),
    )

    assert config_hash(slower_half) != config_hash(slower)


def test_the_hash_refuses_what_is_not_a_config_and_names_its_type() -> None:
    document_dict: Any = dict(document())

    with pytest.raises(TypeError) as exc:
        config_hash(document_dict)

    assert str(exc.value) == "cannot hash a dict"
