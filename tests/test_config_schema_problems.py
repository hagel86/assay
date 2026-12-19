"""The schema's own problem lines: what each validation message says, at the path it names.

Beside the messages, the identity spellings the rules compare with (host, repository, API
base) and the references the parsed config keeps, with the block they were parsed at.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_config import all_public_document, document, entry, problems_of, public_entry

from assay.config import ConfigError, parse_config


def one_public(**overrides: Any) -> dict[str, Any]:
    """A document with one public source, edited by the given top-level keys of the entry."""
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "sources": [public_entry() | overrides],
    }


def tracker_reusing(tracker_host: str | None = "tracker.other.example") -> dict[str, Any]:
    """An issue_tracker of the E1 type that reuses the host source's credential."""
    tracker: dict[str, Any] = {"type": "github_issues", "auth": {"use_source_auth": True}}
    if tracker_host is not None:
        tracker["host"] = tracker_host
    return tracker


# --- messages of the scalar parsers ----------------------------------------------


def test_a_catalog_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["catalog"] = 7

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["catalog: expected a file:// URI with an absolute path"]


def test_a_catalog_without_a_scheme_is_refused_as_no_file_uri() -> None:
    data = document()
    data["catalog"] = "var/lib/assay/catalog"

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["catalog: expected a file:// URI with an absolute path"]


def test_a_collector_version_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["collector_version"] = 7

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["collector_version: expected a string"]


def test_a_schedule_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["schedule"] = 7

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].schedule: expected a string"]


def test_a_duration_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["watermark_overlap"] = 15

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].watermark_overlap: expected a duration such as '15m' or '7d'"
    ]


def test_an_auth_block_that_is_not_a_mapping_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["auth"] = "nope"

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].auth: expected a mapping"]


def test_a_tracker_use_source_auth_that_is_not_a_boolean_is_refused() -> None:
    data = document()
    data["sources"][0]["issue_tracker"]["auth"] = {"use_source_auth": "yes", "method": "none"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: expected a boolean"
    ]


def test_an_auth_method_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["auth"] = {"method": 7}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].auth.method: expected a string"]


def test_a_reference_that_is_not_a_string_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["auth"]["token_env"] = 7

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].auth.token_env: expected a string"]


def test_the_token_combination_message_names_the_last_reference_field() -> None:
    data = document()
    data["sources"][0]["auth"] = {
        "method": "token",
        "token_env": "A",
        "token_file": "B",
        "token_secret": "C",
    }

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].auth.token_secret: method 'token' takes exactly one of "
        "token_env, token_file, token_secret"
    ]


def test_a_pull_links_entry_that_is_not_a_list_of_strings_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["pull_links"] = [7]

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].pull_links: expected a list of strings"]


# --- the blocks ------------------------------------------------------------------


def test_an_environment_that_is_not_a_mapping_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["environment"] = "nope"

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].environment: expected a mapping"]


def test_a_source_that_is_not_a_mapping_is_refused_at_its_path() -> None:
    data = document()
    data["sources"] = ["nope"]

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0]: expected a mapping"]


def test_sources_that_is_not_a_list_is_refused_at_its_path() -> None:
    data = document()
    data["sources"] = "nope"

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources: expected a list"]


def test_an_acl_that_is_not_a_mapping_is_refused_at_its_path() -> None:
    data = document()
    data["sources"][0]["acl"] = "x"

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].acl: expected a mapping"]


def test_an_unknown_acl_key_is_refused_at_its_dotted_path() -> None:
    data = document()
    data["sources"][0]["acl"] = {"write": "x", "read": "*"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].acl.write: unknown key"]


def test_a_source_that_fails_to_parse_does_not_stop_the_report() -> None:
    data = document()
    del data["sources"][0]["repo"]
    del data["sources"][1]["tenant"]

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].repo: required",
        "sources[1].tenant: required",
    ]


# --- what the parsed config keeps --------------------------------------------------


def test_the_parsed_config_keeps_the_acl_read_list() -> None:
    data = document()
    data["sources"][0]["acl"] = {"read": ["payments", "ai-enablement"]}

    config = parse_config(data)

    assert config.sources[0].acl_read == ("payments", "ai-enablement"), (
        f"the acl read list must reach the source as a tuple, got {config.sources[0].acl_read}"
    )


def test_a_reference_answers_none_outside_the_reference_fields() -> None:
    auth = parse_config(document()).sources[0].auth
    assert auth is not None

    assert auth.ref("method") is None, "the method is no credential reference"
    assert auth.ref("use_source_auth") is None
    assert auth.ref("token_file") is None
    assert auth.ref("dockerfile") is None

    ref = auth.ref("token_env")
    assert ref is not None
    assert (ref.kind, ref.name) == ("env", "ASSAY_GH_TOKEN")


def test_a_reference_names_the_auth_block_it_was_parsed_at() -> None:
    config = parse_config(document())

    auth = config.sources[0].auth
    assert auth is not None
    ref = auth.ref("token_env")
    assert ref is not None
    assert (ref.path, ref.field) == ("sources[0].auth", "token_env"), (
        f"the host reference must name the block it was parsed at, got {ref.path}"
    )

    tracker_auth = config.sources[0].issue_tracker.auth
    assert tracker_auth is not None
    username = tracker_auth.ref("username_env")
    assert username is not None
    assert (username.path, username.field) == (
        "sources[0].issue_tracker.auth",
        "username_env",
    )


def test_a_tracker_auth_may_pair_use_source_auth_false_with_a_method() -> None:
    # The pairing is the tracker's own to make; a jira tracker cannot pair any method
    # with the reuse flag at all (E11 refuses both), so the example is github_issues.
    data = document()
    data["sources"][0]["issue_tracker"] = {
        "type": "github_issues",
        "auth": {
            "use_source_auth": False,
            "method": "token",
            "token_env": "ASSAY_JIRA_TOKEN",
        },
    }

    config = parse_config(data)

    tracker_auth = config.sources[0].issue_tracker.auth
    assert tracker_auth is not None
    assert tracker_auth.use_source_auth is False
    assert tracker_auth.method == "token"
    ref = tracker_auth.ref("token_env")
    assert ref is not None and ref.name == "ASSAY_JIRA_TOKEN"


# --- review.mode auto ---------------------------------------------------------------


def test_auto_mode_names_the_required_key_in_its_problem() -> None:
    data = all_public_document()
    data["review"] = {"mode": "auto"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["review.required: must be false when review.mode is auto"]


def test_auto_mode_names_every_private_source_separated_by_commas() -> None:
    data = document()
    data["sources"][1] = entry(id="other", repo="acme/other")
    data["review"] = {"required": False, "mode": "auto"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "review.mode: mode auto requires every source to be public "
        "(payments-core (private), other (private))"
    ]


# --- the collector version comparison -------------------------------------------------


def test_a_shorter_collector_version_equal_to_the_running_build_loads() -> None:
    data = document()
    data["collector_version"] = "1"

    config = parse_config(data, running_version="1.0")

    assert config.collector_version == "1", "1 and 1.0 are the same version"


def test_a_longer_collector_version_equal_to_the_running_build_loads() -> None:
    data = document()
    data["collector_version"] = "1.0.0"

    config = parse_config(data, running_version="1.0")

    assert config.collector_version == "1.0.0", "1.0.0 and 1.0 are the same version"


# --- the API base's host bind ---------------------------------------------------------


def test_an_api_base_host_spelled_with_its_scheme_binds_to_the_base() -> None:
    config = parse_config(
        one_public(
            host="https://ghe.example.com",
            api_base_url="https://ghe.example.com/api/v3",
        )
    )

    assert config.sources[0].api_base_url == "https://ghe.example.com/api/v3", (
        "the host compared without its scheme is the base's host, so it binds"
    )


def test_a_trailing_slash_on_the_host_is_no_part_of_the_api_binding() -> None:
    config = parse_config(
        one_public(
            host="ghe.example.com/",
            api_base_url="https://ghe.example.com/api/v3",
        )
    )

    assert config.sources[0].api_base_url == "https://ghe.example.com/api/v3", (
        "the host compared without its trailing slash is the base's host, so it binds"
    )


def test_a_host_with_two_scheme_separators_is_compared_whole() -> None:
    data = one_public(host="https://a://b", api_base_url="https://a/api/v3")

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].api_base_url: expected an https:// URL on a://b (the source's host)"
    ]


def test_a_rejected_host_does_not_bind_the_api_base_check() -> None:
    data = one_public(host=None, api_base_url="https://else.example/api")

    config = parse_config(data)

    assert config.sources[0].api_base_url == "https://else.example/api", (
        "a source whose host was rejected is not judged again by the API base's host rule"
    )


def test_a_rejected_provider_ends_the_api_base_binding() -> None:
    data = one_public(
        provider=7,
        host="ghe.example.com",
        api_base_url="https://else.example/api",
    )

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[0].provider: expected a string"], (
        "the host bind is not judged for a source whose provider was rejected"
    )


# --- the tracker's credential host binding (E1) ----------------------------------------


def test_a_named_host_binds_the_trackers_host_check() -> None:
    data = one_public(
        host="ghe.example.com",
        auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        issue_tracker=tracker_reusing(),
    )

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: the tracker's host "
        "'tracker.other.example' is not the source's (ghe.example.com); "
        "the source's credential must not leave its host"
    ]


def test_a_source_without_a_default_host_names_the_omission_in_words() -> None:
    data = one_public(
        provider="git_http",
        auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        issue_tracker=tracker_reusing(),
    )

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: the tracker's host "
        "'tracker.other.example' is not the source's (its provider's default host); "
        "the source's credential must not leave its host"
    ]


def test_an_ipv6_host_with_a_port_is_one_identity_with_the_bare_host() -> None:
    config = parse_config(
        one_public(
            host="[::1]",
            auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
            issue_tracker=tracker_reusing("[::1]:8080"),
        )
    )

    tracker_auth = config.sources[0].issue_tracker.auth
    assert tracker_auth is not None
    assert tracker_auth.use_source_auth is True, (
        "[::1]:8080 is the host [::1] with a port: the credential may be reused"
    )


def test_a_port_with_a_non_digit_tail_is_part_of_the_host() -> None:
    data = one_public(
        host="ghe.example.com",
        auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        issue_tracker=tracker_reusing("ghe.example.com:8443a"),
    )

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: the tracker's host "
        "'ghe.example.com:8443a' is not the source's (ghe.example.com); "
        "the source's credential must not leave its host"
    ]


def test_a_rejected_host_does_not_bind_the_trackers_host_check() -> None:
    data = one_public(
        host=None,
        auth={"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        issue_tracker=tracker_reusing(),
    )

    config = parse_config(data)

    tracker_auth = config.sources[0].issue_tracker.auth
    assert tracker_auth is not None
    assert tracker_auth.use_source_auth is True, (
        "a source whose host was rejected is not judged again by the tracker's host rule"
    )


# --- what names a credential for the tracker to reuse -----------------------------------


def test_a_null_auth_names_no_credential_for_the_tracker_to_reuse() -> None:
    data = one_public(auth=None, issue_tracker=tracker_reusing(tracker_host=None))

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: "
        "the host source names no credential to reuse"
    ]


def test_a_none_method_names_no_credential_for_the_tracker_to_reuse() -> None:
    data = one_public(
        auth={"method": "none"},
        issue_tracker=tracker_reusing(tracker_host=None),
    )

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.auth.use_source_auth: "
        "the host source names no credential to reuse"
    ]


# --- one repository, one host: the identity spellings ------------------------------------


def test_two_spellings_of_one_host_that_only_an_esszet_tells_apart_are_refused() -> None:
    data = all_public_document()
    data["sources"][0]["host"] = "ßx.example.com"
    data["sources"][1] = public_entry() | {"id": "b", "host": "SSx.example.com"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from "
        "ßx.example.com by source 'docs-site'; one repository must not be collected "
        "from two hosts"
    ]


def test_two_hosts_where_one_is_spelled_with_two_scheme_separators_are_refused() -> None:
    data = all_public_document()
    data["sources"][0]["host"] = "https://a://b"
    data["sources"][1] = public_entry() | {"id": "b", "host": "a"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from "
        "https://a://b by source 'docs-site'; one repository must not be collected "
        "from two hosts"
    ]


def test_two_repositories_that_only_an_esszet_tells_apart_are_two_repositories() -> None:
    data = all_public_document()
    data["sources"][0]["repo"] = "ßx/y"
    data["sources"][1] = public_entry() | {"id": "b", "repo": "SSx/y", "host": "ghe.example.com"}

    config = parse_config(data)

    assert [source.repo for source in config.sources] == ["ßx/y", "SSx/y"], (
        "case-folded differently from upper-cased, these are two repositories on two hosts"
    )


def test_the_two_api_bases_message_names_the_first_hosts_words() -> None:
    data = all_public_document()
    data["sources"][0] = public_entry() | {"provider": "gitlab"}
    data["sources"][1] = public_entry() | {
        "id": "b",
        "provider": "gitlab",
        "api_base_url": "https://gitlab.example.net/api/v4",
    }

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from "
        "its provider's default host with its provider's default API base by source "
        "'docs-site'; one repository must not be collected from two API bases"
    ]


def test_a_source_entry_that_is_not_a_mapping_does_not_stop_the_report() -> None:
    # A non-mapping entry is no source at all; the sources after it are still reported.
    data = document()
    data["sources"] = ["nope", entry(id="b") | {"tenant": None}]

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[0]: expected a mapping",
        "sources[1].tenant: required",
    ]


def test_a_source_whose_repo_was_rejected_still_walks_the_review_rule() -> None:
    # The source stands in the config's sources while its problems are reported; the
    # review rule that names sources by id walks them all, so it must not trip on it.
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "b", "repo": 7}
    data["review"] = {"required": False, "mode": "auto"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == ["sources[1].repo: expected a string"]


def test_two_hosts_whose_spellings_share_only_the_last_scheme_separator_are_refused() -> None:
    # Everything up to the LAST "://" is dropped, not everything up to the first: the
    # spelling "https://a://b" is the host "a://b", not the host "b".
    data = all_public_document()
    data["sources"][0]["host"] = "https://a://b"
    data["sources"][1] = public_entry() | {"id": "b", "host": "b"}

    with pytest.raises(ConfigError) as raised:
        parse_config(data)

    assert problems_of(raised) == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from "
        "https://a://b by source 'docs-site'; one repository must not be collected "
        "from two hosts"
    ]
