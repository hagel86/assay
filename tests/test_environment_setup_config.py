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


# --- freeze and mirror (COLLECTOR 5.4, freeze and mirror) ---------------------------


def test_the_freeze_and_mirror_keys_load_with_their_defaults() -> None:
    parsed = parse_environment(golden_document())

    assert parsed.freeze == ()
    assert parsed.mirror_prefix is None


def test_a_freeze_and_a_mirror_prefix_load_as_written() -> None:
    parsed = parse_environment(
        with_environment(
            freeze=["pip", "freeze"],
            mirror_prefix="http://EXample.invalid/",
        )
    )

    assert parsed.freeze == ("pip", "freeze")
    assert parsed.mirror_prefix == "http://EXample.invalid/"


def test_a_freeze_of_no_word_is_refused() -> None:
    problems = problems_of(with_environment(freeze=[]))

    assert problems == ["sources[0].environment.freeze: must contain at least one argument"]


@pytest.mark.parametrize(
    ("prefix", "why"),
    [
        ("ftp://mirror.example.invalid/", "scheme"),
        ("https://user:pw@mirror.example.invalid/", "userinfo"),
        ("https://mirror.example.invalid/?a=b/", "query"),
        ("https://mirror.example.invalid/#f", "fragment"),
        ("https://mirror.example.invalid", "no trailing slash"),
        ("https://mirror.example.invalid /", "whitespace"),
        ("", "empty"),
        ("https:///x/", "no host"),
        ("https://Mirror.Example9.invalid/", "looks like a credential"),
        ("https://mir\nror.example.invalid/", "control character"),
        ("https://mirror.example.invalid/\x7f/", "del character"),
        ("https://ho\u00a0st.example.invalid/", "no-break space"),
        ("https://ho\u0085st.example.invalid/", "next line"),
    ],
    ids=[
        "scheme",
        "userinfo",
        "query",
        "fragment",
        "trailing-slash",
        "whitespace",
        "empty",
        "no-host",
        "credential",
        "control",
        "del",
        "nbsp",
        "nel",
    ],
)
def test_a_mirror_prefix_that_is_not_one_is_refused(prefix: str, why: str) -> None:
    problems = problems_of(with_environment(mirror_prefix=prefix))

    assert problems == [
        "sources[0].environment.mirror_prefix: expected an http:// or https:// URL with a"
        " host, and no userinfo, query, fragment, whitespace or control character, ending in /"
    ], why


def test_a_mirror_prefix_that_is_not_a_string_is_refused_naming_the_key() -> None:
    problems = problems_of(with_environment(mirror_prefix=42))

    assert problems == ["sources[0].environment.mirror_prefix: expected a string"], problems


def test_a_mirror_placeholder_without_a_mirror_is_refused_naming_the_key() -> None:
    problems = problems_of(with_environment(setup=["pip", "install", "--index-url", "{mirror}"]))

    assert problems == [
        "sources[0].environment.setup: '{mirror}' needs environment.mirror_prefix,"
        " which this source does not name"
    ]


def test_a_mirror_placeholder_in_the_freeze_without_a_mirror_is_refused() -> None:
    problems = problems_of(with_environment(freeze=["pip", "freeze", "--index-url", "{mirror}"]))

    assert problems == [
        "sources[0].environment.freeze: '{mirror}' needs environment.mirror_prefix,"
        " which this source does not name"
    ]


def test_a_mirror_placeholder_with_a_mirror_named_loads() -> None:
    parsed = parse_environment(
        with_environment(
            setup=["pip", "install", "--index-url", "{mirror}"],
            freeze=["pip", "freeze"],
            mirror_prefix="https://mirror.example.invalid/",
        )
    )

    assert parsed.setup == ("pip", "install", "--index-url", "{mirror}")
    assert parsed.mirror_prefix == "https://mirror.example.invalid/"


def test_a_credential_placeholder_in_the_setup_is_refused() -> None:
    problems = problems_of(
        with_environment(setup=["pip", "install", "--index-url", "{credential}"])
    )

    assert problems == [
        "sources[0].environment.setup: a word may not name {credential}: no credential"
        " reaches these commands"
    ]


def test_a_credential_placeholder_in_the_freeze_is_refused() -> None:
    problems = problems_of(with_environment(freeze=["pip", "freeze", "{credential}"]))

    assert problems == [
        "sources[0].environment.freeze: a word may not name {credential}: no credential"
        " reaches these commands"
    ]


def test_credential_placeholders_in_the_setup_and_the_freeze_are_refused_in_both() -> None:
    """Both commands' words are read, whatever the first refusal was. Kills
    ``assay.config.schema.x__environment__mutmut_76``: a return where a break stands
    would leave the freeze's words unread and the environment silently dropped."""
    problems = problems_of(
        with_environment(
            setup=["pip", "install", "--index-url", "{credential}"],
            freeze=["pip", "freeze", "{credential}"],
        )
    )

    assert problems == [
        "sources[0].environment.setup: a word may not name {credential}: no credential"
        " reaches these commands",
        "sources[0].environment.freeze: a word may not name {credential}: no credential"
        " reaches these commands",
    ]


def test_an_environment_that_is_not_a_mapping_is_refused_naming_the_key() -> None:
    document = golden_document()
    document["sources"][0]["environment"] = 42

    problems = problems_of(document)

    assert problems == ["sources[0].environment: expected a mapping"], problems


def test_naming_the_freeze_and_mirror_does_not_move_the_digest() -> None:
    plain = golden_document()
    named = with_environment(
        freeze=["pip", "freeze"],
        mirror_prefix="https://mirror.example.invalid/",
    )

    assert config_hash(parse_config(plain)) == config_hash(parse_config(named))
