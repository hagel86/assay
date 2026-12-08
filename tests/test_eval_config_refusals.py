"""What the eval config says when it refuses a document, and what it keeps of what it takes.

A refusal names the key it is about and says what is wrong with its value: that line is
all a user has to go on. A value the config takes is the one that was written, and where
nothing was written the default is the one the docs name.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from test_eval_config import _minimal_doc

from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config
from assay.eval.types import EvalConfig

_DURATION = "invalid duration (expected a whole number of s, m, h, d or w, such as '15m' or '7d')"
_NOT_A_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
_CREDENTIAL = {"env_var": "TOKEN", "hosts": ["example.com"], "source_env": "TOKEN"}
_CREDENTIAL_LINE = "value looks like a credential (use a reference)"


def _harness(**changes: Any) -> dict[str, Any]:
    """The smallest document's harness with ``changes`` over it, under its own name."""
    return {"fake_cli": {**_minimal_doc()["harnesses"]["fake_cli"], **changes}}


def _refused(**overrides: Any) -> tuple[str, ...]:
    """The lines of the refusal of the smallest valid document with ``overrides`` over it."""
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(**overrides))
    return refused.value.problems


_REFUSED = [
    pytest.param({"workdir": 3}, "workdir: expected a non-empty string", id="workdir"),
    pytest.param({"schema_version": 2}, "schema_version: expected 1", id="schema-version"),
    pytest.param(
        {"collector_config": 3},
        "collector_config: expected a non-empty string",
        id="collector-config",
    ),
    pytest.param({"tasks": 3}, "tasks: expected a mapping", id="tasks"),
    pytest.param(
        {"tasks": {"visibility": ["secret"]}},
        "tasks.visibility[0]: expected public, private, or held_out",
        id="tasks-visibility",
    ),
    pytest.param({"tasks": {"sample": 3}}, "tasks.sample: expected a mapping", id="tasks-sample"),
    pytest.param(
        {"tasks": {"tenant": 3}},
        "tasks.tenant: expected a non-empty string",
        id="tasks-tenant",
    ),
    pytest.param({"prompt": 3}, "prompt: expected a mapping", id="prompt"),
    pytest.param(
        {"prompt": {"include_hints": "yes"}},
        "prompt.include_hints: expected a boolean",
        id="prompt-include-hints",
    ),
    pytest.param(
        {"budget": {"max_trials": 50, "max_wall_hours": 12, "max_tokens": 0}},
        "budget.max_tokens: expected an integer >= 1",
        id="budget-max-tokens",
    ),
    pytest.param({"sandbox": 3}, "sandbox: expected a mapping", id="sandbox"),
    pytest.param(
        {"sandbox": {"memory": "4x"}},
        "sandbox.memory: invalid memory size (expected '<int>m' or '<int>g')",
        id="sandbox-memory",
    ),
    pytest.param(
        {"sandbox": {"openshell": {"binary": ""}}},
        "sandbox.openshell.binary: expected a non-empty string",
        id="sandbox-openshell-binary",
    ),
    pytest.param({"sandbox": {"pids": 0}}, "sandbox.pids: expected an integer >= 1", id="pids"),
    pytest.param(
        {"sandbox": {"tmp_size_mb": 0}},
        "sandbox.tmp_size_mb: expected an integer >= 1",
        id="tmp-size",
    ),
    pytest.param(
        {"sandbox": {"user": ""}}, "sandbox.user: expected a non-empty string", id="sandbox-user"
    ),
    pytest.param(
        {"sandbox": {"default_timeout": "soon"}},
        f"sandbox.default_timeout: {_DURATION}",
        id="default-timeout",
    ),
    pytest.param(
        {"trees": {"history": "full"}},
        "trees.history: expected one of none, shallow",
        id="trees-history",
    ),
    pytest.param({"patch": 3}, "patch: expected a mapping", id="patch"),
    pytest.param(
        {"patch": {"allow_binary": "yes"}},
        "patch.allow_binary: expected a boolean",
        id="patch-allow-binary",
    ),
    pytest.param(
        {"grading": {"protected_globs": "src"}},
        "grading.protected_globs: expected a list of strings",
        id="grading-protected-globs",
    ),
    pytest.param(
        {"credentials": {"tok": {**_CREDENTIAL, "weird": 1}}},
        "credentials.tok.weird: unknown key",
        id="credentials-unknown-key",
    ),
    pytest.param(
        {"credentials": {"tok": {"env_var": "TOKEN", "hosts": ["example.com"]}}},
        "credentials.tok.source_env: required for the docker backend",
        id="credentials-source-env",
    ),
    pytest.param(
        {"credentials": {"tok": {**_CREDENTIAL, "hosts": []}}},
        "credentials.tok.hosts: must not be empty",
        id="credentials-hosts",
    ),
    pytest.param({"gateway": 3}, "gateway: expected a mapping", id="gateway"),
    pytest.param(
        {"gateway": {"upstreams": 3}}, "gateway.upstreams: expected a list", id="gateway-upstreams"
    ),
    pytest.param(
        {
            "credentials": {"tok": _CREDENTIAL},
            "gateway": {"upstreams": [{"credential": "tok", "base_url": "http://example.com"}]},
        },
        "gateway.upstreams[0].base_url: expected an https:// URL",
        id="gateway-base-url",
    ),
    pytest.param({"stats": 3}, "stats: expected a mapping", id="stats"),
    pytest.param(
        {"stats": {"max_excluded_share": 2}},
        "stats.max_excluded_share: expected a number between 0 and 1",
        id="stats-max-excluded-share",
    ),
    pytest.param(
        {"stats": {"permutations": 0}},
        "stats.permutations: expected an integer >= 1",
        id="stats-permutations",
    ),
    pytest.param({"replay": 3}, "replay: expected a mapping", id="replay"),
    pytest.param(
        {"harnesses": _harness(weird=1)}, "harnesses.fake_cli.weird: unknown key", id="harness-key"
    ),
    pytest.param(
        {"harnesses": _harness(command=["/opt/harness/bin/agent", _NOT_A_TOKEN])},
        "harnesses.fake_cli.command[1]: value looks like a credential",
        id="harness-command-credential",
    ),
    pytest.param(
        {"harnesses": _harness(command=["/opt/harness/bin/agent", "{model!r!s}"])},
        "harnesses.fake_cli.command[1]: invalid placeholder syntax",
        id="harness-command-placeholder",
    ),
    pytest.param(
        {"harnesses": _harness(stdin="file")},
        "harnesses.fake_cli.stdin: expected one of prompt, none",
        id="harness-stdin",
    ),
    pytest.param(
        {"arms": [{"id": "arm-a", "harness": "fake_cli", "model": "model-1", "weird": 1}]},
        "arms[0].weird: unknown key",
        id="arm-key",
    ),
    pytest.param(
        {"arms": [{"id": "arm-a", "harness": "fake_cli", "model": "model-1", "timeout": "soon"}]},
        f"arms[0].timeout: {_DURATION}",
        id="arm-timeout",
    ),
]


@pytest.mark.parametrize(("overrides", "line"), _REFUSED, ids=[case.id for case in _REFUSED])
def test_a_refusal_names_its_key_and_says_what_is_wrong_with_it(
    overrides: dict[str, Any], line: str
) -> None:
    assert _refused(**overrides) == (line,)


_KEPT = [
    pytest.param(
        {"collector_config": "/srv/assay/collector.yaml"},
        lambda config: config.collector_config,
        "/srv/assay/collector.yaml",
        id="collector-config",
    ),
    pytest.param(
        {"tasks": {"tenant": "acme"}}, lambda c: c.tasks.tenant, "acme", id="tasks-tenant"
    ),
    pytest.param({"tasks": {}}, lambda c: c.tasks.tenant, "default", id="default-tasks-tenant"),
    pytest.param({"sandbox": {"pids": 600}}, lambda c: c.sandbox.cpus, 2.0, id="default-cpus"),
    pytest.param({"sandbox": {"pids": 600}}, lambda c: c.sandbox.memory, "4g", id="default-memory"),
    pytest.param(
        {"sandbox": {"pids": 600}}, lambda c: c.sandbox.memory_mb, 4096, id="default-memory-mb"
    ),
    pytest.param(
        {"sandbox": {"pids": 600}},
        lambda c: c.sandbox.default_timeout,
        timedelta(minutes=30),
        id="default-timeout",
    ),
    pytest.param(
        {"sandbox": {"pids": 600}}, lambda c: c.sandbox.max_log_mb, 20, id="default-max-log-mb"
    ),
    pytest.param(
        {"sandbox": {"pids": 600}}, lambda c: c.sandbox.max_tree_mb, 500, id="default-max-tree-mb"
    ),
    pytest.param({"sandbox": {"pids": 1}}, lambda c: c.sandbox.pids, 1, id="pids"),
    pytest.param(
        {"sandbox": {"openshell": {"binary": "/usr/local/bin/oshell"}}},
        lambda c: c.sandbox.openshell.binary,
        "/usr/local/bin/oshell",
        id="openshell-binary",
    ),
    pytest.param(
        {"sandbox": {"pids": 600}}, lambda c: c.sandbox.tmp_size_mb, 512, id="default-tmp-size"
    ),
    pytest.param({"sandbox": {"cpus": 1.5}}, lambda c: c.sandbox.cpus, 1.5, id="cpus"),
    pytest.param({"sandbox": {"memory": "8g"}}, lambda c: c.sandbox.memory, "8g", id="memory"),
    pytest.param(
        {"sandbox": {"memory": "8g"}}, lambda c: c.sandbox.memory_mb, 8192, id="memory-gibibytes"
    ),
    pytest.param(
        {"sandbox": {"memory": "8G"}},
        lambda c: c.sandbox.memory_mb,
        8192,
        id="memory-gibibytes-case",
    ),
    pytest.param(
        {"sandbox": {"memory": "512m"}}, lambda c: c.sandbox.memory_mb, 512, id="memory-mebibytes"
    ),
    pytest.param(
        {"sandbox": {"tmp_size_mb": 256}}, lambda c: c.sandbox.tmp_size_mb, 256, id="tmp-size"
    ),
    pytest.param(
        {"sandbox": {"tmp_size_mb": 1}}, lambda c: c.sandbox.tmp_size_mb, 1, id="tmp-size-least"
    ),
    pytest.param({"sandbox": {"user": "runner"}}, lambda c: c.sandbox.user, "runner", id="user"),
    pytest.param(
        {"sandbox": {"max_log_mb": 1}}, lambda c: c.sandbox.max_log_mb, 1, id="max-log-mb-least"
    ),
    pytest.param({"trees": {}}, lambda c: c.trees.history, "none", id="default-trees-history"),
    pytest.param(
        {"trees": {"history": "none"}}, lambda c: c.trees.history, "none", id="trees-history-none"
    ),
    pytest.param(
        {"trees": {"history": "shallow"}}, lambda c: c.trees.history, "shallow", id="trees-history"
    ),
    pytest.param(
        {"trees": {"cache": "/elsewhere/trees"}},
        lambda c: c.trees.cache,
        "/elsewhere/trees",
        id="trees-cache",
    ),
    pytest.param(
        {"patch": {"allow_binary": True}}, lambda c: c.patch.allow_binary, True, id="patch-allow"
    ),
    pytest.param({"patch": {"max_kb": 10}}, lambda c: c.patch.max_kb, 10, id="patch-max-kb"),
    pytest.param(
        {"patch": {"max_kb": 10}}, lambda c: c.patch.allow_binary, False, id="default-patch-allow"
    ),
    pytest.param(
        {"grading": {"protected_globs": ["a", "b"]}},
        lambda c: c.grading.protected_globs,
        ("a", "b"),
        id="grading-protected-globs",
    ),
    pytest.param(
        {"credentials": {"tok": _CREDENTIAL}},
        lambda c: c.credentials[0].openshell_provider,
        None,
        id="credential-no-provider",
    ),
    pytest.param(
        {"replay": {"store": "failures"}}, lambda c: c.replay.store, "failures", id="replay-store"
    ),
    pytest.param(
        {"harnesses": _harness(version="1.2")},
        lambda c: c.harnesses[0].version,
        "1.2",
        id="harness-version",
    ),
    pytest.param({}, lambda c: c.harnesses[0].version, "", id="default-harness-version"),
    pytest.param({}, lambda c: c.harnesses[0].stdin, "prompt", id="harness-stdin"),
    pytest.param(
        {"harnesses": _harness(stdin="none")},
        lambda c: c.harnesses[0].stdin,
        "none",
        id="stdin-none",
    ),
    pytest.param(
        {"stats": {"permutations": 1}}, lambda c: c.stats.permutations, 1, id="least-permutations"
    ),
]


@pytest.mark.parametrize(("overrides", "take", "value"), _KEPT, ids=[case.id for case in _KEPT])
def test_a_value_written_is_the_one_kept(
    overrides: dict[str, Any], take: Callable[[EvalConfig], Any], value: object
) -> None:
    assert take(parse_eval_config(_minimal_doc(**overrides))) == value


def test_a_root_document_that_is_no_mapping_is_said_to_be_that() -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config([])
    assert refused.value.problems == ("config: root document must be a mapping",)


def test_a_mapping_whose_keys_are_not_all_strings_is_said_to_be_that() -> None:
    document = {**_minimal_doc(), "tasks": {1: "x"}}
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(document)
    assert refused.value.problems == ("tasks: mapping keys must be strings",)


@pytest.mark.parametrize(
    ("first", "second", "lines"),
    [
        pytest.param(
            3,
            _NOT_A_TOKEN,
            (
                "harnesses.fake_cli.env.A: expected a string",
                f"harnesses.fake_cli.env.B: {_CREDENTIAL_LINE}",
            ),
            id="a-value-that-is-no-string",
        ),
        pytest.param(
            _NOT_A_TOKEN,
            "{unknown}",
            (
                f"harnesses.fake_cli.env.A: {_CREDENTIAL_LINE}",
                "harnesses.fake_cli.env.B: unknown placeholder '{unknown}'",
            ),
            id="a-value-that-looks-like-a-credential",
        ),
    ],
)
def test_a_bad_value_in_a_map_of_strings_does_not_hide_the_ones_after_it(
    first: object, second: str, lines: tuple[str, ...]
) -> None:
    assert _refused(harnesses=_harness(env={"A": first, "B": second})) == lines


def test_an_arm_with_a_credential_on_the_docker_backend_is_told_what_image_is_missing() -> None:
    arm = {"id": "arm-a", "harness": "fake_cli", "model": "model-1", "credential": "tok"}
    assert _refused(credentials={"tok": _CREDENTIAL}, arms=[arm]) == (
        "sandbox.gateway_image: required when an arm has a credential on the docker backend:"
        " the stock Python image the gateway runs in, pinned by digest",
        "budget.max_tokens: required for gateway-backed Docker arms",
        "budget.max_tokens_per_trial: required for gateway-backed Docker arms",
    )
