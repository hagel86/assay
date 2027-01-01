"""The config rules of a ``type: jira`` tracker (E11): the site's host is a bare name,
the tracker authenticates basically on its own or not at all, and every refusal names
its path and quotes no value.

The loader-level behaviour the rules build on — a valid block's digest, an existing
refusal beside the new ones — is pinned here too, since these tests are the ones that
read a jira block through the loader.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from test_config import drop, problems_of, reverse_order

from assay.config.errors import ConfigError
from assay.config.loader import config_hash, load_config
from assay.config.schema import AuthConfig, IssueTrackerConfig
from assay.config.secrets import SecretRef


def source(**tracker: Any) -> dict[str, Any]:
    """A private GitHub source tracked in Jira Cloud: the combination the rules are for."""
    return {
        "id": "payments-core",
        "provider": "github",
        "repo": "acme/payments-core",
        "visibility": "private",
        "tenant": "payments",
        "default_branch": "main",
        "auth": {"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        "issue_tracker": {
            "type": "jira",
            "host": "acme.atlassian.net",
            "auth": {
                "method": "basic",
                "username_env": "ASSAY_JIRA_USER",
                "token_env": "ASSAY_JIRA_TOKEN",
            },
            "project_keys": ["PAY"],
            "link_patterns": [r"\b(PAY-\d+)\b"],
            **tracker,
        },
        "environment": {
            "dockerfile": "env/payments-core.Dockerfile",
            "test_cmd": ["python", "-m", "pytest", "tests"],
            "log_parser": "pytest_json",
        },
    }


def document(**tracker: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "sources": [source(**tracker)],
    }


def write(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "collector.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def load(tmp_path: Path, data: dict[str, Any]) -> Any:
    return load_config(write(tmp_path, data))


# --- the valid block ---------------------------------------------------------------


def test_the_valid_jira_block_loads_as_written(tmp_path: Path) -> None:
    loaded = load(tmp_path, document())

    assert loaded.sources[0].issue_tracker == IssueTrackerConfig(
        type="jira",
        host="acme.atlassian.net",
        auth=AuthConfig(
            method="basic",
            token_env=SecretRef("env", "ASSAY_JIRA_TOKEN"),
            username_env=SecretRef("env", "ASSAY_JIRA_USER"),
        ),
        project_keys=("PAY",),
        link_patterns=(r"\b(PAY-\d+)\b",),
    )


def test_the_digest_moves_with_the_host_and_the_reference_names_not_the_key_order(
    tmp_path: Path,
) -> None:
    base = load(tmp_path, document())

    moved_host = document(host="other.atlassian.net")
    moved_reference = document(
        auth={
            "method": "basic",
            "username_env": "ASSAY_JIRA_OTHER_USER",
            "token_env": "ASSAY_JIRA_TOKEN",
        }
    )
    reordered = reverse_order(document())

    assert config_hash(load(tmp_path, moved_host)) != config_hash(base)
    assert config_hash(load(tmp_path, moved_reference)) != config_hash(base)
    assert config_hash(load(tmp_path, reordered)) == config_hash(base)


def test_an_auth_block_absent_or_none_means_anonymous_requests(tmp_path: Path) -> None:
    quiet = document()
    drop(quiet, ("sources", 0, "issue_tracker", "auth"))
    declared = document(auth={"method": "none"})

    assert load(tmp_path, quiet).sources[0].issue_tracker.auth is None
    tracker = load(tmp_path, declared).sources[0].issue_tracker
    assert tracker.auth is not None and tracker.auth.method == "none"


# --- the host ----------------------------------------------------------------------


def test_a_jira_tracker_names_its_host(tmp_path: Path) -> None:
    hostless = document()
    drop(hostless, ("sources", 0, "issue_tracker", "host"))

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, hostless)

    assert problems_of(exc) == ["sources[0].issue_tracker.host: required for the jira tracker"]


@pytest.mark.parametrize("host", [None, ""])
def test_a_host_of_no_value_is_required_like_an_absent_one(host: Any, tmp_path: Path) -> None:
    data = document()
    data["sources"][0]["issue_tracker"]["host"] = host

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == ["sources[0].issue_tracker.host: required for the jira tracker"]


@pytest.mark.parametrize(
    ("host", "at"),
    [
        ("https://acme.atlassian.net", "a scheme"),
        ("acme.atlassian.net/", "a path"),
        ("acme.atlassian.net/rest/api/3", "a path"),
        ("collector@acme.atlassian.net", "userinfo"),
        ("acme.atlassian.net:8443", "a port"),
        ("acme.atlassian.net?where=1", "a query"),
        ("acme.atlassian.net#rest", "a fragment"),
        ("acme atlassian.net", "a space"),
    ],
)
def test_a_host_that_is_not_a_bare_site_name_is_refused_without_its_value(
    host: str, at: str, tmp_path: Path
) -> None:
    data = document()
    data["sources"][0]["issue_tracker"]["host"] = host

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].issue_tracker.host: expected the site's bare host name,"
        " and no scheme, path, userinfo, query, fragment, port, bracket or backslash"
    ]
    assert str(host) not in problems_of(exc)[0]


def test_a_host_of_printing_punctuation_loads(tmp_path: Path) -> None:
    # The shape is what is pinned: every printable, non-space character that is no
    # separator is the site's to spell its host with.
    loaded = load(tmp_path, document(host="acme~atlassian.net"))

    assert loaded.sources[0].issue_tracker.host == "acme~atlassian.net"


@pytest.mark.parametrize("host", ["[", "]", "[]", "[::1]", "a[b", "a]b", "a\\b", "\\"])
def test_a_host_with_a_bracket_or_a_backslash_is_refused_without_its_value(
    host: str, tmp_path: Path
) -> None:
    # A bracket is where the URL reader looks for an IPv6 literal. A host carrying one
    # loaded, and the run's first request failed inside that reader - "Invalid IPv6
    # URL" - a source abort that named neither the path nor the rule. A backslash is
    # no character of a host name. Both are the config's own refusal.
    data = document()
    data["sources"][0]["issue_tracker"]["host"] = host

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].issue_tracker.host: expected the site's bare host name,"
        " and no scheme, path, userinfo, query, fragment, port, bracket or backslash"
    ]
    assert host not in problems_of(exc)[0].partition(": ")[2]  # the path carries brackets


@pytest.mark.parametrize(
    "host",
    ["acme.atlassian.net", "Example.Atlassian.Net", "acme.atlassian.net.", "eXample.net"],
)
def test_a_host_the_loader_accepts_builds_a_root_the_url_reader_reads(
    host: str, tmp_path: Path
) -> None:
    # What the rule stands for: the adapter joins endpoint paths onto https://{host},
    # and the URL reader has to read what it builds.
    loaded = load(tmp_path, document(host=host)).sources[0].issue_tracker

    assert loaded is not None and loaded.host == host
    assert urlsplit(f"https://{loaded.host}/rest/api/3/myself").netloc == host


# --- the credential ----------------------------------------------------------------


def test_method_token_is_refused_with_what_to_write_instead(tmp_path: Path) -> None:
    data = document(
        auth={"method": "token", "token_env": "ASSAY_JIRA_TOKEN"},
    )

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].issue_tracker.auth.method: the jira tracker authenticates with"
        " method 'basic': username_env and token_env"
    ]


def test_use_source_auth_is_refused_for_jira(tmp_path: Path) -> None:
    data = document(auth={"use_source_auth": True})

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].issue_tracker.auth.use_source_auth: the jira tracker cannot reuse"
        " the host credential: the host's bearer token must not leave its host"
    ]


def test_a_basic_block_without_a_username_is_refused_as_before(tmp_path: Path) -> None:
    data = document(auth={"method": "basic", "token_env": "ASSAY_JIRA_TOKEN"})

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].issue_tracker.auth: method 'basic' requires username_env and token_env"
    ]


# --- beside the other rules ---------------------------------------------------------


def test_a_tracker_block_that_is_no_mapping_is_refused_and_hides_nothing(tmp_path: Path) -> None:
    data = document()
    data["sources"][0]["issue_tracker"] = "jira"
    data["sources"][0]["repo"] = 7

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].repo: expected a string",
        "sources[0].issue_tracker: expected a mapping",
    ]


def test_a_jira_refusal_stands_beside_the_source_s_other_problems(tmp_path: Path) -> None:
    data = document()
    data["sources"][0]["issue_tracker"]["host"] = "https://acme.atlassian.net"
    data["sources"][0]["cutoff_date"] = "not a date"

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    # The rules are read after the fields, so a cross-field refusal follows the
    # per-field ones it stands beside.
    assert problems_of(exc) == [
        "sources[0].cutoff_date: expected an ISO date such as 2025-01-01",
        "sources[0].issue_tracker.host: expected the site's bare host name,"
        " and no scheme, path, userinfo, query, fragment, port, bracket or backslash",
    ]
