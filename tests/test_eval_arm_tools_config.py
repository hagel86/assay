"""The `tools` an arm names in an eval config: the MCP servers and the hooks its harness is
given, and the extra arguments its command is given — per arm, so that two arms which share a
harness and a model can differ in these alone. The config describes a server, a hook and an
argument as any harness would take them; nothing in it names one harness's flags or one MCP
product. An arm that names none is as it was."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_eval_config import _minimal_doc, _write_yaml

from assay.config.errors import ConfigError
from assay.eval.config import (
    config_hash_without_budget,
    eval_config_hash,
    load_eval_config,
    parse_eval_config,
)
from assay.eval.types import (
    Hook,
    McpServer,
    ToolsSpec,
    arm_fingerprint,
    canonical_json,
)

_NOT_A_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"
_SERVER = {
    "name": "memory",
    "command": ["node", "{bundle_dir}/memory/index.js"],
    "env": {"MEMORY_DIR": "{workdir}/.memory"},
}
_REMOTE = {
    "name": "docs",
    "url": "https://mcp.example.com/mcp",
    "headers": {"X-Tenant": "docs"},
}
_HOOK = {
    "event": "PreToolUse",
    "matcher": "Write",
    "command": ["python3", "{bundle_dir}/hooks/log.py"],
}
_TOOLS: dict[str, Any] = {
    "mcp_servers": [_SERVER, _REMOTE],
    "hooks": [_HOOK],
    "args": ["--disallowedTools", "WebFetch"],
}


def _doc(**tools: Any) -> dict[str, Any]:
    """The smallest document with an arm that names ``tools`` (``_doc(tools={...})``), or with
    no `tools` key where none is given."""
    doc = _minimal_doc()
    if tools:
        (doc["arms"][0]["tools"],) = tools.values()
    return doc


def _arm(doc: dict[str, Any]) -> Any:
    return parse_eval_config(doc).arms[0]


def _refused(tools: Any) -> tuple[str, ...]:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_doc(tools=tools))
    return refused.value.problems


def test_an_arm_s_servers_hooks_and_arguments_are_read_as_it_names_them() -> None:
    arm = _arm(_doc(tools=_TOOLS))

    assert arm.tools == ToolsSpec(
        mcp_servers=(
            McpServer(
                "memory",
                ("node", "{bundle_dir}/memory/index.js"),
                (("MEMORY_DIR", "{workdir}/.memory"),),
            ),
            _REMOTE_T,
        ),
        hooks=(_HOOK_T,),
        args=("--disallowedTools", "WebFetch"),
    )
    assert arm.tools.named


def test_an_arm_that_names_no_tools_has_none() -> None:
    arm = _arm(_minimal_doc())

    assert arm.tools == ToolsSpec()
    assert not arm.tools.named


def test_an_empty_tools_block_names_none() -> None:
    arm = _arm(_doc(tools={}))

    assert arm.tools == ToolsSpec() and not arm.tools.named


def test_arguments_alone_are_no_server_and_no_hook() -> None:
    arm = _arm(_doc(tools={"args": ["--quiet"]}))

    assert arm.tools == ToolsSpec(args=("--quiet",))
    assert not arm.tools.named


def test_a_hook_with_no_matcher_is_for_every_tool() -> None:
    arm = _arm(_doc(tools={"hooks": [{"event": "Stop", "command": ["true"]}]}))

    assert arm.tools.hooks == (Hook("Stop", ("true",), ""),)
    assert arm.tools.named


def test_a_server_with_an_environment_of_its_own_and_one_with_no_headers_are_read() -> None:
    arm = _arm(
        _doc(tools={"mcp_servers": [_SERVER, {"name": "plain", "url": "https://mcp.example.com"}]})
    )

    assert arm.tools.mcp_servers == (
        McpServer(
            "memory",
            ("node", "{bundle_dir}/memory/index.js"),
            (("MEMORY_DIR", "{workdir}/.memory"),),
        ),
        McpServer("plain", url="https://mcp.example.com"),
    )


def test_a_server_reached_over_plain_http_is_read_as_one_over_https() -> None:
    arm = _arm(_doc(tools={"mcp_servers": [{"name": "insecure", "url": "http://mcp.example.com"}]}))

    assert arm.tools.mcp_servers == (McpServer("insecure", url="http://mcp.example.com"),)


def test_a_hook_with_no_command_is_refused_as_one_with_no_word() -> None:
    for hooks in ({"event": "Stop"}, {"event": "Stop", "command": []}):
        assert _refused({"hooks": [hooks]}) == (
            "arms[0].tools.hooks[0].command: must not be empty",
        )


def test_a_hook_that_is_no_mapping_keeps_the_hooks_after_it_from_being_read_by_nothing() -> None:
    assert _refused({"hooks": ["x", {"event": "Stop", "command": []}]}) == (
        "arms[0].tools.hooks[0]: expected a mapping",
        "arms[0].tools.hooks[1].command: must not be empty",
    )


def test_a_server_that_is_no_mapping_keeps_the_servers_after_it_from_being_read_by_nothing() -> (
    None
):
    assert _refused({"mcp_servers": ["x", {"name": "memory"}]}) == (
        "arms[0].tools.mcp_servers[0]: expected a mapping",
        "arms[0].tools.mcp_servers[1]: a server is run by a command or reached at a url,"
        " and this one is neither",
    )


def test_an_address_that_is_no_string_is_refused_naming_the_server_s_address() -> None:
    assert _refused({"mcp_servers": [{"name": "memory", "url": 3}]}) == (
        "arms[0].tools.mcp_servers[0].url: expected a string",
        "arms[0].tools.mcp_servers[0]: a server is run by a command or reached at a url,"
        " and this one is neither",
    )


def test_a_placeholder_nothing_fills_in_a_header_is_refused() -> None:
    assert _refused(
        {
            "mcp_servers": [
                {"name": "docs", "url": "https://mcp.example.com", "headers": {"X": "{nope}"}}
            ]
        }
    ) == ("arms[0].tools.mcp_servers[0].headers.X: unknown placeholder '{nope}'",)


def test_a_block_read_from_a_file_is_the_one_read_from_a_document(tmp_path: Path) -> None:
    doc = _doc(tools=_TOOLS)

    assert (
        load_eval_config(_write_yaml(tmp_path, "eval.yaml", doc)).arms[0].tools == _arm(doc).tools
    )


_REFUSED = [
    pytest.param(3, "arms[0].tools: expected a mapping", id="not-a-mapping"),
    pytest.param({"servers": []}, "arms[0].tools.servers: unknown key", id="unknown-key"),
    pytest.param(
        {"mcp_servers": {}}, "arms[0].tools.mcp_servers: expected a list", id="servers-not-a-list"
    ),
    pytest.param(
        {"mcp_servers": ["memory"]},
        "arms[0].tools.mcp_servers[0]: expected a mapping",
        id="a-server-not-a-mapping",
    ),
    pytest.param(
        {"mcp_servers": [{"command": ["node", "x.js"]}]},
        "arms[0].tools.mcp_servers[0].name: expected a non-empty string",
        id="a-server-with-no-name",
    ),
    pytest.param(
        {"mcp_servers": [{"name": "memory", "transport": "stdio", "command": ["node"]}]},
        "arms[0].tools.mcp_servers[0].transport: unknown key",
        id="unknown-key-of-a-server",
    ),
    pytest.param(
        {
            "mcp_servers": [
                {"name": "memory", "url": "https://mcp.example.com/mcp", "command": ["node"]}
            ]
        },
        "arms[0].tools.mcp_servers[0]: a server is run by a command or reached at a url, not both",
        id="a-server-with-both",
    ),
    pytest.param(
        {"mcp_servers": [{"name": "memory"}]},
        "arms[0].tools.mcp_servers[0]: a server is run by a command or reached at a url,"
        " and this one is neither",
        id="a-server-with-neither",
    ),
    pytest.param(
        {"mcp_servers": [{"name": "memory", "url": "ftp://mcp.example.com"}]},
        "arms[0].tools.mcp_servers[0].url: expected an http:// or https:// URL",
        id="a-url-of-no-web-scheme",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "name": _NOT_A_TOKEN}]},
        "arms[0].tools.mcp_servers[0].name: value looks like a credential",
        id="a-credential-for-a-name",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "name": "{credential}"}]},
        "arms[0].tools.mcp_servers[0].name: names {credential}, which a sandbox gives after"
        " the trial's inputs are written",
        id="a-placeholder-for-a-name",
    ),
    pytest.param(
        {"mcp_servers": [_SERVER, {"name": "memory", "url": "https://b.example.com"}]},
        "arms[0].tools.mcp_servers[1].name: two servers are named memory",
        id="two-servers-of-one-name",
    ),
    pytest.param(
        {"mcp_servers": [{"name": "memory", "command": "node x.js"}]},
        "arms[0].tools.mcp_servers[0].command: expected a list of strings",
        id="a-command-not-a-list",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "env": ["A=1"]}]},
        "arms[0].tools.mcp_servers[0].env: expected a mapping",
        id="env-not-a-mapping",
    ),
    pytest.param(
        {"mcp_servers": [{**_REMOTE, "headers": "Bearer x"}]},
        "arms[0].tools.mcp_servers[0].headers: expected a mapping",
        id="headers-not-a-mapping",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "env": {"TOKEN": _NOT_A_TOKEN}}]},
        "arms[0].tools.mcp_servers[0].env.TOKEN: value looks like a credential",
        id="a-credential-in-an-env",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "command": ["node", _NOT_A_TOKEN]}]},
        "arms[0].tools.mcp_servers[0].command[1]: value looks like a credential",
        id="a-credential-in-a-command",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "command": ["node", "{nope}/x.js"]}]},
        "arms[0].tools.mcp_servers[0].command[1]: unknown placeholder '{nope}'",
        id="an-unknown-placeholder",
    ),
    pytest.param(
        {"mcp_servers": [{**_SERVER, "env": {"A": "{nope}"}}]},
        "arms[0].tools.mcp_servers[0].env.A: unknown placeholder '{nope}'",
        id="an-unknown-placeholder-in-an-env",
    ),
    pytest.param({"hooks": {}}, "arms[0].tools.hooks: expected a list", id="hooks-not-a-list"),
    pytest.param(
        {"hooks": ["x"]}, "arms[0].tools.hooks[0]: expected a mapping", id="a-hook-not-a-mapping"
    ),
    pytest.param(
        {"hooks": [{"command": ["true"]}]},
        "arms[0].tools.hooks[0].event: expected a non-empty string",
        id="a-hook-with-no-event",
    ),
    pytest.param(
        {"hooks": [{"event": "Stop", "when": "late", "command": ["true"]}]},
        "arms[0].tools.hooks[0].when: unknown key",
        id="unknown-key-of-a-hook",
    ),
    pytest.param(
        {"hooks": [{"event": "Stop", "command": "true"}]},
        "arms[0].tools.hooks[0].command: expected a list of strings",
        id="a-hook-command-not-a-list",
    ),
    pytest.param(
        {"hooks": [{"event": "Stop", "matcher": 3, "command": ["true"]}]},
        "arms[0].tools.hooks[0].matcher: expected a string",
        id="a-matcher-not-a-string",
    ),
    pytest.param(
        {"hooks": [{"event": "Stop", "command": [_NOT_A_TOKEN]}]},
        "arms[0].tools.hooks[0].command[0]: value looks like a credential",
        id="a-credential-in-a-hook",
    ),
    pytest.param(
        {"args": "--quiet"}, "arms[0].tools.args: expected a list of strings", id="args-not-a-list"
    ),
    pytest.param(
        {"args": [_NOT_A_TOKEN]},
        "arms[0].tools.args[0]: value looks like a credential",
        id="a-credential-in-args",
    ),
    pytest.param(
        {"args": ["{nope}"]},
        "arms[0].tools.args[0]: unknown placeholder '{nope}'",
        id="an-unknown-placeholder-in-args",
    ),
]


@pytest.mark.parametrize(("tools", "line"), _REFUSED)
def test_a_tools_block_that_cannot_be_read_is_refused_naming_what_is_wrong(
    tools: Any, line: str
) -> None:
    assert line in _refused(tools)


# --- what the tools move ------------------------------------------------------------------------


# The tools above, as the types hold them.
_SERVER_T = McpServer(
    "memory", ("node", "{bundle_dir}/memory/index.js"), (("MEMORY_DIR", "{workdir}/.memory"),)
)
_REMOTE_T = McpServer("docs", url="https://mcp.example.com/mcp", headers=(("X-Tenant", "docs"),))
_HOOK_T = Hook("PreToolUse", ("python3", "{bundle_dir}/hooks/log.py"), "Write")
_LOCAL = McpServer("memory", ("node", "x.js"))

_OTHER = [
    pytest.param(ToolsSpec(), id="none"),
    pytest.param(ToolsSpec(mcp_servers=(_LOCAL,)), id="a-local-server"),
    pytest.param(ToolsSpec(mcp_servers=(_REMOTE_T,)), id="a-remote-server"),
    pytest.param(ToolsSpec(hooks=(_HOOK_T,)), id="a-hook"),
    pytest.param(ToolsSpec(args=("--quick",)), id="arguments"),
    pytest.param(
        ToolsSpec(mcp_servers=(_SERVER_T, _REMOTE_T), hooks=(_HOOK_T,), args=("--q",)),
        id="the-same-with-another-argument",
    ),
]


@pytest.mark.parametrize("other", _OTHER)
def test_two_arms_of_one_harness_and_one_model_that_differ_in_their_tools_are_two_configurations(
    other: ToolsSpec,
) -> None:
    doc = _doc(tools=_TOOLS)
    doc["arms"] = [
        {**doc["arms"][0], "id": "terse", "tools": {"args": ["--quiet"]}},
        {**doc["arms"][0], "id": "tooled", "tools": _TOOLS},
    ]
    config = parse_eval_config(doc)
    terse, tooled = config.arms

    assert (terse.harness, terse.model) == (tooled.harness, tooled.model)
    assert tooled.tools.args == ("--disallowedTools", "WebFetch")
    assert arm_fingerprint(config, terse) != arm_fingerprint(config, replace(tooled, tools=other))


def test_the_same_tools_are_the_same_configuration_however_the_arm_is_named() -> None:
    doc = _doc(tools=_TOOLS)
    doc["arms"] = [doc["arms"][0], {**doc["arms"][0], "id": "again"}]

    config = parse_eval_config(doc)
    first, again = config.arms
    named = arm_fingerprint(config, first)
    assert named == arm_fingerprint(config, again)
    assert named == arm_fingerprint(config, replace(again, tools=again.tools))


def test_an_arm_whose_tools_block_names_nothing_hashes_as_an_arm_without_one() -> None:
    without = parse_eval_config(_minimal_doc())
    empty = parse_eval_config(_doc(tools={}))

    assert arm_fingerprint(without, without.arms[0]) == arm_fingerprint(empty, empty.arms[0])
    # ...and as it did before the block existed.
    assert (
        eval_config_hash(without),
        config_hash_without_budget(without),
        arm_fingerprint(without, without.arms[0]),
    ) == (
        "sha256:245fc2a1b6cdcd5ceabdf0dfefcb0cf0b160c46da33f8e43e06120d24524c21c",
        "sha256:211560dec938b1b650322b108db0851b2cba51399e3a43b1351b1ac1771bfe1e",
        "sha256:17ed8921fe2e4050c0e04faa8ade1925e48af56ca59e0bcfc76dd07ddf251ee2",
    )


def test_the_tools_stand_in_the_config_s_form_only_where_any_is_named() -> None:
    assert '"tools":' not in canonical_json(parse_eval_config(_minimal_doc()))
    assert '"tools":{"args":["--quiet"],"hooks":[],"mcp_servers":[]}' in canonical_json(
        parse_eval_config(_doc(tools={"args": ["--quiet"]}))
    )


# --- what a server's and a hook's texts name ----------------------------------------------------


_LATE = "names {{{named}}}, which a sandbox gives after the trial's inputs are written"


@pytest.mark.parametrize(
    ("tools", "path", "named"),
    [
        pytest.param(
            {"mcp_servers": [{**_SERVER, "command": ["node", "{credential}/x.js"]}]},
            "arms[0].tools.mcp_servers[0].command[1]",
            "credential",
            id="a-server-s-command",
        ),
        pytest.param(
            {"mcp_servers": [{**_SERVER, "env": {"TOKEN": "{credential}"}}]},
            "arms[0].tools.mcp_servers[0].env.TOKEN",
            "credential",
            id="a-server-s-environment",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"Authorization": "Bearer {credential}"}}]},
            "arms[0].tools.mcp_servers[0].headers.Authorization",
            "credential",
            id="a-server-s-headers",
        ),
        pytest.param(
            {"mcp_servers": [{"name": "docs", "url": "https://{base_url}/mcp"}]},
            "arms[0].tools.mcp_servers[0].url",
            "base_url",
            id="a-server-s-address",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "command": ["sh", "-c", "curl {base_url}/x"]}]},
            "arms[0].tools.hooks[0].command[2]",
            "base_url",
            id="a-hook-s-command",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "matcher": "{credential}"}]},
            "arms[0].tools.hooks[0].matcher",
            "credential",
            id="a-hook-s-matcher",
        ),
        pytest.param(
            {"mcp_servers": [{**_SERVER, "env": {"TOKEN": "{credential:}"}}]},
            "arms[0].tools.mcp_servers[0].env.TOKEN",
            "credential",
            id="a-format-spec-after-it",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{credential!r}"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            "credential",
            id="a-conversion-after-it",
        ),
        pytest.param(
            {"mcp_servers": [{"name": "docs", "url": "https://{base_url!s}/mcp"}]},
            "arms[0].tools.mcp_servers[0].url",
            "base_url",
            id="a-conversion-after-the-address-s",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{credential:{workdir}}"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            "credential",
            id="a-spec-of-its-own-after-it",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{workdir:{credential}}"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            "credential",
            id="in-the-spec-of-another",
        ),
    ],
)
def test_a_server_s_or_a_hook_s_text_names_no_placeholder_a_sandbox_gives(
    tools: Any, path: str, named: str
) -> None:
    # A server's and a hook's are written among the trial's inputs before any sandbox is
    # made. The gateway's address and the session's placeholder are the sandbox's to give
    # after: in the file they would stand empty, and the harness would read them so.
    assert _refused(tools) == (f"{path}: {_LATE.format(named=named)}",)


def test_an_argument_may_name_what_a_sandbox_gives() -> None:
    # Added to the command, it is filled as the command is, after the sandbox is made.
    args = ["--session", "{credential}", "--gateway", "{base_url}"]

    assert _arm(_doc(tools={"args": args})).tools == ToolsSpec(args=tuple(args))


@pytest.mark.parametrize(
    ("tools", "path"),
    [
        pytest.param(
            {"mcp_servers": [{"name": "docs", "url": "https://{nope}.example.com/mcp"}]},
            "arms[0].tools.mcp_servers[0].url",
            id="a-server-s-address",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "matcher": "{nope}"}]},
            "arms[0].tools.hooks[0].matcher",
            id="a-hook-s-matcher",
        ),
        pytest.param(
            {"mcp_servers": [{**_SERVER, "env": {"{nope}": "x"}}]},
            "arms[0].tools.mcp_servers[0].env.{nope}",
            id="a-server-s-environment-s-key",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X-{nope}": "x"}}]},
            "arms[0].tools.mcp_servers[0].headers.X-{nope}",
            id="a-server-s-headers-name",
        ),
    ],
)
def test_a_server_s_or_a_hook_s_text_names_no_placeholder_nothing_fills(
    tools: Any, path: str
) -> None:
    # Refused as the config loads, and not as every trial fails where its harness is asked
    # for an invocation.
    assert _refused(tools) == (f"{path}: unknown placeholder '{{nope}}'",)


@pytest.mark.parametrize(
    ("tools", "path"),
    [
        pytest.param(
            {"mcp_servers": [{**_SERVER, "command": ["node", "{"]}]},
            "arms[0].tools.mcp_servers[0].command[1]",
            id="a-server-s-command",
        ),
        pytest.param(
            {"mcp_servers": [{**_SERVER, "env": {"TOKEN": "{"}}]},
            "arms[0].tools.mcp_servers[0].env.TOKEN",
            id="a-server-s-environment",
        ),
        pytest.param(
            {"mcp_servers": [{**_SERVER, "env": {"}": "x"}}]},
            "arms[0].tools.mcp_servers[0].env.}",
            id="a-server-s-environment-s-key",
        ),
        pytest.param(
            {"mcp_servers": [{"name": "docs", "url": "https://e.com/m{"}]},
            "arms[0].tools.mcp_servers[0].url",
            id="a-server-s-address",
        ),
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{y!"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            id="a-server-s-headers",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "command": ["sh", "-c", "sed 's/{//'"]}]},
            "arms[0].tools.hooks[0].command[2]",
            id="a-hook-s-command",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "matcher": "{model!r!s}"}]},
            "arms[0].tools.hooks[0].matcher",
            id="a-hook-s-matcher",
        ),
    ],
)
def test_a_text_in_no_form_to_read_is_refused_and_the_loader_does_not_fail(
    tools: Any, path: str
) -> None:
    # A brace never closed and a conversion after a conversion are no placeholder in a form
    # to read: refused as a harness's command's is, naming the text.
    assert _refused(tools) == (f"{path}: invalid placeholder syntax",)


# Made-up values a user may paste where a placeholder's name stands: in the prefix of a
# service's token, and in no shape of one.
_GITHUB_SHAPED = "ghp_0123456789abcdef"
_SLACK_SHAPED = "xoxb-not-a-real-token"


@pytest.mark.parametrize(
    ("tools", "path"),
    [
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{" + _SLACK_SHAPED + "}"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            id="a-server-s-headers",
        ),
        pytest.param(
            {
                "mcp_servers": [
                    {"name": "docs", "url": "https://e.com/mcp?token={" + _GITHUB_SHAPED + "}"}
                ]
            },
            "arms[0].tools.mcp_servers[0].url",
            id="a-server-s-address",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "matcher": "{" + _GITHUB_SHAPED + "}"}]},
            "arms[0].tools.hooks[0].matcher",
            id="a-hook-s-matcher",
        ),
    ],
)
def test_a_credential_written_where_a_placeholder_s_name_stands_is_not_echoed(
    tools: Any, path: str
) -> None:
    # `?token={YOUR_TOKEN}` with the token left inside the braces: refused as a placeholder
    # nothing fills, and the refusal prints none of the token.
    assert _refused(tools) == (f"{path}: unknown placeholder str",)


def test_a_credential_written_where_a_harness_command_s_placeholder_stands_is_not_echoed() -> None:
    doc = _minimal_doc()
    (doc["harnesses"]["fake_cli"]["command"],) = [
        ["/opt/harness/bin/agent", "{" + _GITHUB_SHAPED + "}"]
    ]

    with pytest.raises(ConfigError) as refused:
        parse_eval_config(doc)

    assert refused.value.problems == ("harnesses.fake_cli.command[1]: unknown placeholder str",)


def test_two_servers_named_with_a_credential_are_refused_without_naming_it() -> None:
    # The name is refused as a credential is, and still is never said: the deduplication's
    # words name it as `str`.
    pasted = {"name": _GITHUB_SHAPED, "url": "https://mcp.example.com/mcp"}

    assert _refused({"mcp_servers": [pasted, pasted]}) == (
        "arms[0].tools.mcp_servers[0].name: value looks like a credential",
        "arms[0].tools.mcp_servers[1].name: value looks like a credential",
        "arms[0].tools.mcp_servers[1].name: two servers are named str",
    )


# Tokens in no known prefix's shape: forty lowercase hexadecimal characters, and capital
# letters with digits. Written in parts, so that no line of the tests holds one whole.
_HEX = "ab" * 20
_CAPS = "NOTAREAL" + "7ABC1234DEFG"


@pytest.mark.parametrize(
    ("tools", "path"),
    [
        pytest.param(
            {"mcp_servers": [{**_REMOTE, "headers": {"X": "{" + _HEX + "}"}}]},
            "arms[0].tools.mcp_servers[0].headers.X",
            id="a-server-s-headers",
        ),
        pytest.param(
            {"hooks": [{**_HOOK, "matcher": "{" + _CAPS + "}"}]},
            "arms[0].tools.hooks[0].matcher",
            id="a-hook-s-matcher",
        ),
    ],
)
def test_a_token_in_no_known_shape_where_a_placeholder_s_name_stands_is_not_echoed(
    tools: Any, path: str
) -> None:
    # Not told from a name by any prefix: what is not a plain name is said as `str`.
    assert _refused(tools) == (f"{path}: unknown placeholder str",)


def test_two_servers_named_with_a_token_in_no_known_shape_are_refused_without_naming_it() -> None:
    pasted = {"name": _HEX, "url": "https://mcp.example.com/mcp"}

    assert _refused({"mcp_servers": [pasted, pasted]}) == (
        "arms[0].tools.mcp_servers[1].name: two servers are named str",
    )


def test_a_plain_name_where_a_placeholder_s_name_stands_is_said_as_written() -> None:
    # A plain name is said as written, in either case and with a digit or two, and a server's
    # with a hyphen: it is what the one who wrote the config is to change.
    assert _refused({"hooks": [{**_HOOK, "matcher": "{promptFile2}"}]}) == (
        "arms[0].tools.hooks[0].matcher: unknown placeholder '{promptFile2}'",
    )
    pasted = {"name": "my-server-2", "url": "https://mcp.example.com/mcp"}

    assert _refused({"mcp_servers": [pasted, pasted]}) == (
        "arms[0].tools.mcp_servers[1].name: two servers are named my-server-2",
    )


@pytest.mark.parametrize(
    ("doc", "line"),
    [
        pytest.param(
            _doc(tools={"mcp_servers": [{**_SERVER, "env": {_GITHUB_SHAPED: _NOT_A_TOKEN}}]}),
            "arms[0].tools.mcp_servers[0].env.str: value looks like a credential",
            id="a-server-s-environment-s-key",
        ),
        pytest.param(
            _minimal_doc(
                harnesses={
                    "fake_cli": {
                        **_minimal_doc()["harnesses"]["fake_cli"],
                        "env": {_GITHUB_SHAPED: _NOT_A_TOKEN},
                    }
                }
            ),
            "harnesses.fake_cli.env.str: value looks like a credential (use a reference)",
            id="a-harness-s-environment-s-key",
        ),
        pytest.param(
            {**_minimal_doc(), _GITHUB_SHAPED: 1}, "str: unknown key", id="an-unknown-key"
        ),
        pytest.param(
            _minimal_doc(
                credentials={_GITHUB_SHAPED: {"env_var": "TOKEN", "hosts": ["example.com"]}}
            ),
            "credentials.str.source_env: required for the docker backend",
            id="a-credential-s-name",
        ),
    ],
)
def test_a_key_that_looks_like_a_credential_is_not_echoed_in_the_path_of_a_problem(
    doc: dict[str, Any], line: str
) -> None:
    # A key is the user's to write, and a token may be pasted for one: the refusal names its
    # place and says none of it.
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(doc)

    assert line in refused.value.problems
    assert all(_GITHUB_SHAPED not in one for one in refused.value.problems)


@pytest.mark.parametrize(
    ("doc", "path"),
    [
        pytest.param(
            _doc(tools={"hooks": [{**_HOOK, "matcher": "{a:" * 1200 + "}" * 1200}]}),
            "arms[0].tools.hooks[0].matcher",
            id="a-hook-s-matcher",
        ),
        pytest.param(
            _minimal_doc(
                harnesses={
                    "fake_cli": {
                        **_minimal_doc()["harnesses"]["fake_cli"],
                        "command": ["/opt/harness/bin/agent", "{a:" * 1200 + "}" * 1200],
                    }
                }
            ),
            "harnesses.fake_cli.command[1]",
            id="a-harness-s-command",
        ),
    ],
)
def test_a_format_spec_nested_past_what_the_stack_holds_is_refused(
    doc: dict[str, Any], path: str
) -> None:
    # Refused at every level as a placeholder nothing fills, and not a failure of the loader:
    # each spec is read in its turn, and not inside the one before it.
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(doc)

    assert set(refused.value.problems) == {f"{path}: unknown placeholder '{{a}}'"}
    assert len(refused.value.problems) == 1200


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "https://mcp.example.com/mcp?token=ghp_0123456789abcdefghij", id="a-query-s-value"
        ),
        pytest.param("https://user:hunter2@mcp.example.com/mcp", id="a-password"),
        pytest.param("https://ghp_0123456789abcdefghij@mcp.example.com/mcp", id="the-user-s-name"),
    ],
)
def test_an_address_that_holds_a_credential_is_refused_as_a_word_holding_one_is(url: str) -> None:
    # Kept with the run and written into the sandbox as it is, an address is refused where a
    # word would be.
    assert _refused({"mcp_servers": [{"name": "docs", "url": url}]}) == (
        "arms[0].tools.mcp_servers[0].url: looks like it holds a credential",
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://user@mcp.example.com/mcp",
        "https://mcp.example.com/mcp?id=5&v=1",
        "https://mcp.example.com:8443/mcp",
    ],
)
def test_an_address_with_a_user_s_name_or_a_query_holds_no_credential(url: str) -> None:
    (server,) = _arm(_doc(tools={"mcp_servers": [{"name": "docs", "url": url}]})).tools.mcp_servers

    assert server.url == url


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "https://mcp.example.com/mcp?a=1;token=ghp_0123456789abcdefghij",
            id="a-query-s-value-after-a-semicolon",
        ),
        pytest.param(
            "https://mcp.example.com/mcp?a=1;ghp_0123456789abcdefghij",
            id="a-word-bare-after-a-semicolon",
        ),
        pytest.param(
            "https://user%3Ahunter2@mcp.example.com/mcp", id="a-password-behind-an-encoded-colon"
        ),
    ],
)
def test_an_address_cut_by_semicolons_or_holding_an_encoded_password_is_refused(url: str) -> None:
    # A query's parts are cut by `;` as by `&` where a server reads them so, and a user's
    # name that decodes to hold a colon holds a password behind it.
    assert _refused({"mcp_servers": [{"name": "docs", "url": url}]}) == (
        "arms[0].tools.mcp_servers[0].url: looks like it holds a credential",
    )


def test_an_address_whose_query_is_cut_by_semicolons_holds_no_credential() -> None:
    url = "https://mcp.example.com/mcp?a=1;b=2"

    (server,) = _arm(_doc(tools={"mcp_servers": [{"name": "docs", "url": url}]})).tools.mcp_servers

    assert server.url == url


# --- a server's environment and its headers -----------------------------------------------------


@pytest.mark.parametrize("held", ["env", "headers"])
def test_an_empty_value_of_a_server_s_environment_or_headers_is_read(held: str) -> None:
    arm = _arm(_doc(tools={"mcp_servers": [{**_SERVER, held: {"EMPTY": ""}}]}))

    assert getattr(arm.tools.mcp_servers[0], held) == (("EMPTY", ""),)


@pytest.mark.parametrize("held", ["env", "headers"])
def test_a_value_that_is_no_string_is_refused_and_the_names_after_it_are_read(held: str) -> None:
    # Refused naming it, and the names after it are still read: each says what is wrong with it.
    tools = {"mcp_servers": [{**_SERVER, held: {"A": 3, "B": "{nope}"}}]}

    assert _refused(tools) == (
        f"arms[0].tools.mcp_servers[0].{held}.A: expected a string",
        f"arms[0].tools.mcp_servers[0].{held}.B: unknown placeholder '{{nope}}'",
    )


@pytest.mark.parametrize("held", ["env", "headers"])
def test_an_empty_name_in_a_server_s_environment_or_headers_is_refused(held: str) -> None:
    assert _refused({"mcp_servers": [{**_SERVER, held: {"": "x"}}]}) == (
        f"arms[0].tools.mcp_servers[0].{held}.: expected a non-empty string",
    )


@pytest.mark.parametrize("held", ["env", "headers"])
def test_a_credential_is_refused_and_the_names_after_it_are_read(held: str) -> None:
    tools = {"mcp_servers": [{**_SERVER, held: {"A": _NOT_A_TOKEN, "B": "{nope}"}}]}

    assert _refused(tools) == (
        f"arms[0].tools.mcp_servers[0].{held}.A: value looks like a credential",
        f"arms[0].tools.mcp_servers[0].{held}.B: unknown placeholder '{{nope}}'",
    )


# --- what an address is --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://ghp%5f0123456789abcdefghij@mcp.example.com/mcp", id="a-user-s-name"),
        pytest.param(
            "https://github%5fpat%5f0123456789abcdefghij@mcp.example.com/mcp", id="another"
        ),
        pytest.param("https://mcp.example.com/mcp?ghp_0123456789abcdefghij", id="a-bare-query"),
        pytest.param(
            "https://mcp.example.com/mcp?a=1&ghp_0123456789abcdefghij&v=2", id="bare-in-the-query"
        ),
        pytest.param(
            "https://mcp.example.com/mcp?token=ghp%5f0123456789abcdefghij", id="a-query-s-value"
        ),
    ],
)
def test_an_address_holding_a_credential_written_in_part_in_hex_is_refused(url: str) -> None:
    # A credential written with a character in percent-encoding is the credential still, in
    # the user's name and in a value of the query or bare in it.
    assert _refused({"mcp_servers": [{"name": "docs", "url": url}]}) == (
        "arms[0].tools.mcp_servers[0].url: looks like it holds a credential",
    )


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://[::1/mcp", id="a-bracket-unclosed"),
        pytest.param("https://]x/mcp", id="a-bracket-unopened"),
        pytest.param("ftp://[x", id="no-web-scheme-and-unclosed"),
    ],
)
def test_an_address_in_no_form_to_read_is_refused_naming_it(url: str) -> None:
    # Refused as the config loads, and not a crash of the parser.
    assert _refused({"mcp_servers": [{"name": "docs", "url": url}]}) == (
        "arms[0].tools.mcp_servers[0].url: expected an address",
        "arms[0].tools.mcp_servers[0]: a server is run by a command or reached at a url,"
        " and this one is neither",
    )
