"""What the generic `cli` adapter gives an arm that names MCP servers: the servers in a config
file written among the trial's inputs, in the shape most harnesses read, and named on the
command by the words the harness's `mcp_args` writes, with the file's path where `{mcp_config}`
stands. The words are rendered as the command's are. An arm that names no server is given no
file and no word, whatever the words say, and hooks are refused on it: no shape of them is
generic. What the config refuses of the words is refused here too. Nothing here spends a token,
starts a container or uses the network."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from test_eval_adapters import _cli_spec, _ctx

from assay.config.errors import ConfigError
from assay.eval.adapters import CliAdapter, check_adapter_contract
from assay.eval.adapters.base import AgentProcessResult, TrialContext
from assay.eval.config import parse_eval_config
from assay.eval.types import HarnessSpec, Hook, McpServer, ToolsSpec

_COMMAND = ("/opt/harness/bin/agent", "-p", "--model", "{model}")
_MCP_ARGS = ("--mcp-config", "{mcp_config}", "--strict-mcp-config")
_SERVER = McpServer(
    "memory", ("node", "{bundle_dir}/memory/index.js"), (("MEMORY_DIR", "{workdir}/.memory"),)
)
_REMOTE = McpServer("docs", url="https://mcp.example.com/mcp", headers=(("X-Tenant", "docs"),))
_BOTH = ToolsSpec(mcp_servers=(_SERVER, _REMOTE))
_HOOK = Hook("Stop", ("true",))
_MCP_FILE = "/assay/in/assay-mcp.json"
_MCP_WORDS = ("--mcp-config", _MCP_FILE, "--strict-mcp-config")
# Why the adapter cannot give these tools, as its refusals say it.
_NO_SERVERS = (
    "the cli adapter has no way to give a harness MCP servers: mcp_args under the harness"
    " names the words that take an MCP config file"
)
_NO_HOOKS = "the cli adapter has no way to give a harness hooks: no shape of them is generic"


def _harness(**what: object) -> HarnessSpec:
    return _cli_spec(name="agent", command=_COMMAND, **what)


def _with(tools: ToolsSpec) -> TrialContext:
    return replace(_ctx(), tools=tools)


def test_the_servers_are_given_in_one_file_of_the_shape_harnesses_read() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    inv = adapter.invocation(_with(_BOTH))

    assert inv.argv == (*_COMMAND[:3], "sonnet-4", *_MCP_WORDS)
    assert set(inv.files) == {"prompt.txt", "assay-mcp.json"}
    # A server run by a command is its command, its words and its environment; one reached at
    # an address is the address and the headers. No kind is named: the shape is the one most
    # harnesses read.
    assert json.loads(inv.files["assay-mcp.json"]) == {
        "mcpServers": {
            "memory": {
                "command": "node",
                "args": ["/opt/harness/memory/index.js"],
                "env": {"MEMORY_DIR": "/work/.memory"},
            },
            "docs": {"url": "https://mcp.example.com/mcp", "headers": {"X-Tenant": "docs"}},
        }
    }


def test_an_arm_that_names_no_server_is_given_no_file_and_no_word() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    quiet = adapter.invocation(_with(ToolsSpec()))
    with_args = adapter.invocation(_with(ToolsSpec(args=("--quick",))))

    assert quiet.argv == (*_COMMAND[:3], "sonnet-4")
    assert with_args.argv == (*_COMMAND[:3], "sonnet-4", "--quick")
    assert set(quiet.files) == {"prompt.txt"}
    assert set(with_args.files) == {"prompt.txt"}


def test_the_arguments_are_given_beside_the_servers() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    inv = adapter.invocation(_with(ToolsSpec(mcp_servers=(_SERVER,), args=("--quick",))))

    assert inv.argv == (*_COMMAND[:3], "sonnet-4", "--quick", *_MCP_WORDS)


def test_the_words_are_rendered_as_the_command_s_are() -> None:
    harness = _harness(mcp_args=("--mcp-config", "{mcp_config}", "--effort", "{param.effort}"))

    inv = CliAdapter(harness).invocation(_with(ToolsSpec(mcp_servers=(_SERVER,))))

    assert inv.argv[-4:] == ("--mcp-config", _MCP_FILE, "--effort", "high")


def test_hooks_are_refused_naming_the_harness() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    with pytest.raises(ConfigError) as refused:
        adapter.invocation(_with(ToolsSpec(hooks=(_HOOK,))))

    assert refused.value.problems == (f"harnesses.agent: {_NO_HOOKS}",)


def test_servers_on_a_harness_that_names_no_words_are_refused_naming_mcp_args() -> None:
    adapter = CliAdapter(_harness())

    with pytest.raises(ConfigError) as refused:
        adapter.invocation(_with(_BOTH))

    assert refused.value.problems == (f"harnesses.agent: {_NO_SERVERS}",)


def test_the_adapter_stands_to_the_contract_with_its_tools() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    check_adapter_contract(adapter, _with(_BOTH))


def test_what_the_adapter_refuses() -> None:
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    assert adapter.refused_tools(ToolsSpec()) is None
    assert adapter.refused_tools(_BOTH) is None
    said = adapter.refused_tools(ToolsSpec(hooks=(_HOOK,)))

    assert said is not None and "hooks" in said


# --- what the config refuses of the words -------------------------------------------------------


def _config(mcp_args: Any) -> Any:
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"agent": {"adapter": "cli", "command": ["agent"], "mcp_args": mcp_args}},
            "arms": [{"id": "one", "harness": "agent", "model": "m"}],
        }
    )


def test_mcp_args_load_as_the_harness_names_them() -> None:
    config = _config(list(_MCP_ARGS))

    assert config.harness_by_name("agent").mcp_args == _MCP_ARGS


@pytest.mark.parametrize(
    ("words", "said"),
    [
        pytest.param(
            ["--mcp-config", "--strict-mcp-config"],
            "harnesses.agent.mcp_args: expected {mcp_config} once, as a word of its own, where"
            " the file's path goes",
            id="none",
        ),
        pytest.param(
            ["{mcp_config}", "{mcp_config}"],
            "harnesses.agent.mcp_args: expected {mcp_config} once, as a word of its own, where"
            " the file's path goes",
            id="two",
        ),
        pytest.param(
            ["--file={mcp_config}"],
            "harnesses.agent.mcp_args: expected {mcp_config} once, as a word of its own, where"
            " the file's path goes",
            id="inside-a-word",
        ),
        pytest.param(
            ["--mcp-config", "{mcp_config}", "--opt", "{nope}"],
            "harnesses.agent.mcp_args[3]: unknown placeholder '{nope}'",
            id="another-placeholder",
        ),
        pytest.param(
            ["--mcp-config", "{mcp_config}", "--token", "sk-ant-api03-CanarySecret99887766"],
            "harnesses.agent.mcp_args[3]: value looks like a credential",
            id="a-pasted-credential",
        ),
        pytest.param(
            ["--mcp-config", "{mcp_config}", ""],
            "harnesses.agent.mcp_args[2]: expected a non-empty string",
            id="an-empty-word",
        ),
        pytest.param(
            "--mcp-config",
            "harnesses.agent.mcp_args: expected a list of strings",
            id="not-a-list",
        ),
        pytest.param(
            [1], "harnesses.agent.mcp_args[0]: expected a non-empty string", id="not-a-word"
        ),
    ],
)
def test_words_that_name_no_file_the_way_a_harness_does_are_refused(words: Any, said: str) -> None:
    with pytest.raises(ConfigError) as refused:
        _config(words)

    assert refused.value.problems == (said,)


def test_a_word_that_names_what_a_sandbox_gives_is_refused() -> None:
    with pytest.raises(ConfigError) as refused:
        _config(["--mcp-config", "{mcp_config}", "--cred", "{credential}"])

    assert refused.value.problems == (
        "harnesses.agent.mcp_args[3]: names {credential}, which a sandbox gives after the"
        " trial's inputs are written",
    )


def test_the_generic_adapter_s_report_holds_no_events() -> None:
    # The transcript is the stream adapters' to keep: the generic adapter's report holds an
    # empty tuple of events, as the trial reads them one by one.
    adapter = CliAdapter(_harness(usage="none"))

    said = adapter.report(
        _with(ToolsSpec()),
        AgentProcessResult(exit_code=0, timed_out=False, stdout="", stderr="", wall_seconds=0.1),
    )

    assert said.events == ()


def test_words_that_name_no_file_refuse_the_servers_built_in_code() -> None:
    # The config refuses such words at load; a harness built in code reaches the adapter as
    # it is written, and an arm's servers are not written where the command never reads them.
    adapter = CliAdapter(_harness(mcp_args=("--verbose",)))

    with pytest.raises(ConfigError) as refused:
        adapter.given_tools(_BOTH, lambda text: text, "/assay/in")

    assert refused.value.problems == (
        "harnesses.agent.mcp_args: expected {mcp_config} once, as a word"
        " of its own, where the file's path goes",
    )


def test_a_server_of_no_command_and_no_address_is_refused_not_crashed() -> None:
    # The config refuses such a server at load; built in code it reaches the adapter, and is
    # refused with the config's words, not the crash of a command taken from nothing.
    adapter = CliAdapter(_harness(mcp_args=_MCP_ARGS))

    with pytest.raises(ConfigError) as refused:
        adapter.given_tools(
            ToolsSpec(mcp_servers=(McpServer("m"),)), lambda text: text, "/assay/in"
        )

    assert refused.value.problems == (
        "harnesses.agent: a server is run by a command or reached at an address,"
        " and this one is neither",
    )
