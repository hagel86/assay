"""The `tools` an arm names in an eval config: the MCP servers and the hooks its harness is
given, and the extra arguments its command is given — per arm, so that two arms which share a
harness and a model can differ in these alone. The config describes a server, a hook and an
argument as any harness would take them; nothing in it names one harness's flags or one MCP
product. An arm that names none is as it was."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_eval_config import _minimal_doc, _write_yaml

from assay.config.errors import ConfigError
from assay.eval.config import load_eval_config, parse_eval_config
from assay.eval.types import (
    Hook,
    McpServer,
    ToolsSpec,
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
    "headers": {"Authorization": "Bearer {credential}"},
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
            McpServer(
                "docs", url=_REMOTE["url"], headers=(("Authorization", "Bearer {credential}"),)
            ),
        ),
        hooks=(Hook("PreToolUse", ("python3", "{bundle_dir}/hooks/log.py"), "Write"),),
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
        "arms[0].tools.mcp_servers[0]: a server is run by a command or reached at a url, not both",
        id="a-server-with-neither",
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
        "arms[0].tools.mcp_servers[0].env.TOKEN: value looks like a credential (use a reference)",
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
