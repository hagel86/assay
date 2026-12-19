"""The collector config's ``environment.setup``, ``environment.setup_timeout`` and
``environment.lockfiles`` (COLLECTOR 5.4, reuse before rebuild): their defaults, their
refusals, and what a config that names none of them hashes to.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import yaml
from test_config import GOLDEN_DOCS_SITE_HASH, GOLDEN_DOCUMENT_HASH
from test_config import document as golden_document

from assay.config.errors import ConfigError
from assay.config.loader import config_hash, effective_source_config, parse_config


def with_environment(**extra: Any) -> dict[str, Any]:
    """The golden document, its first source's environment carrying ``extra``."""
    document = golden_document()
    entry = dict(document["sources"][0])
    entry["environment"] = {**entry["environment"], **extra}
    document["sources"] = [entry, *document["sources"][1:]]
    return document


def parse_environment(document: dict[str, Any]) -> Any:
    return parse_config(document).sources[0].environment


def problems_of(document: dict[str, Any]) -> list[str]:
    try:
        parse_config(document)
    except ConfigError as error:
        return list(error.problems)
    return []


# --- the defaults and the values ----------------------------------------------------


def test_the_new_keys_load_with_their_defaults() -> None:
    parsed = parse_environment(golden_document())

    assert parsed.setup == ()
    assert parsed.setup_timeout == timedelta(minutes=10)
    assert parsed.lockfiles == ()


def test_a_setup_a_timeout_and_lockfiles_load_as_written() -> None:
    parsed = parse_environment(
        with_environment(
            setup=["pip", "install", "-e", "."],
            setup_timeout="30m",
            lockfiles=["**/conan.lock", "vendor/*.lock"],
        )
    )

    assert parsed.setup == ("pip", "install", "-e", ".")
    assert parsed.setup_timeout == timedelta(minutes=30)
    assert parsed.lockfiles == ("**/conan.lock", "vendor/*.lock")


# --- the refusals -------------------------------------------------------------------


def test_a_setup_of_no_word_is_refused() -> None:
    problems = problems_of(with_environment(setup=[]))

    assert problems == ["sources[0].environment.setup: must contain at least one argument"]


@pytest.mark.parametrize("timeout", ["0s", "-5m"])
def test_a_timeout_that_is_not_positive_is_refused(timeout: str) -> None:
    # The shared duration parser is the positive-duration rule: it reads a whole number
    # of s, m, h, d or w and refuses zero and anything negative as no duration at all.
    problems = problems_of(with_environment(setup=["pip", "install"], setup_timeout=timeout))

    assert problems == [
        "sources[0].environment.setup_timeout: invalid duration"
        " (expected a whole number of s, m, h, d or w, such as '15m' or '7d')"
    ]


def test_a_setup_that_is_not_a_list_of_words_is_refused() -> None:
    problems = problems_of(with_environment(setup="pip install"))

    assert problems == ["sources[0].environment.setup: expected a list of strings"]


def test_lockfiles_that_are_not_a_list_of_strings_are_refused() -> None:
    problems = problems_of(with_environment(setup=["pip", "install"], lockfiles=[1]))

    assert problems == ["sources[0].environment.lockfiles: expected a list of strings"]


# --- the digest ---------------------------------------------------------------------


def test_a_config_naming_none_of_the_new_keys_hashes_as_it_did() -> None:
    document = golden_document()
    config = parse_config(document)

    assert config_hash(config) == GOLDEN_DOCUMENT_HASH
    assert config_hash(effective_source_config(config, "docs-site")) == GOLDEN_DOCS_SITE_HASH


def test_naming_the_new_keys_does_not_move_the_digest() -> None:
    # The new keys are left out of the digest on purpose: a stored digest never moves
    # because the collector gained a reading, and what a record was built under is
    # pinned on the record's own environment, not on the config's digest.
    plain = golden_document()
    named = with_environment(
        setup=["pip", "install", "-e", "."],
        setup_timeout="30m",
        lockfiles=["**/conan.lock"],
    )

    assert config_hash(parse_config(plain)) == config_hash(parse_config(named))
    assert yaml.safe_dump(plain) != yaml.safe_dump(named)
