"""What an adapter makes of the tools its arm names. The `claude_code` adapter gives the MCP
servers and the hooks to Claude Code by Claude Code's own mechanism: the servers in a config
file and the hooks in a settings file, each written among the trial's inputs and named on the
command line; the extra arguments go to the command as they are written. The core of assay
names no harness's flag and no MCP product: an adapter that knows no way to pass servers or
hooks refuses them and says so, as the generic `cli` adapter does. Where an arm names none the
invocation is what it was. Nothing here spends a token, starts a container or uses the network."""

from __future__ import annotations

import json
import shlex
from dataclasses import replace
from typing import Any, ClassVar

import pytest
from test_eval_adapters import _cli_spec, _ctx

from assay.config.errors import ConfigError
from assay.eval.adapters import CliAdapter, HarnessAdapter, check_adapter_contract
from assay.eval.adapters.base import AgentProcessResult, AgentReport, Invocation, TrialContext
from assay.eval.adapters.claude_code import ClaudeCodeAdapter
from assay.eval.config import parse_eval_config
from assay.eval.types import EvalConfig, HarnessSpec, Hook, McpServer, ToolsSpec

_COMMAND = ("/opt/harness/bin/claude", "-p", "--model", "{model}")
_STREAM = ("--output-format", "stream-json", "--verbose")
_SERVER = McpServer(
    "memory", ("node", "{bundle_dir}/memory/index.js"), (("MEMORY_DIR", "{workdir}/.memory"),)
)
_REMOTE = McpServer("docs", url="https://mcp.example.com/mcp", headers=(("X-Tenant", "docs"),))
_HOOK = Hook("PreToolUse", ("python3", "{bundle_dir}/hooks/log.py"), "Write")
_ARGS = ("--disallowedTools", "WebFetch")
_SERVER_YAML: dict[str, Any] = {"name": "memory", "url": "https://mcp.example.com"}
_NAMED = ToolsSpec(mcp_servers=(_SERVER, _REMOTE), hooks=(_HOOK,), args=_ARGS)
_MCP_FILE = "/assay/in/assay-mcp.json"
_SETTINGS_FILE = "/assay/in/assay-settings.json"
_MCP_FLAGS = ("--mcp-config", _MCP_FILE, "--strict-mcp-config")
_SETTINGS_FLAGS = ("--settings", _SETTINGS_FILE)
_REFUSED = "the {kind} adapter has no way to give a harness MCP servers or hooks"
# What the generic adapter refuses, now it has a way to give the servers: one that names no
# words for the config file, and hooks, which have no generic shape.
_NO_WORDS = (
    "the cli adapter has no way to give a harness MCP servers: mcp_args under the harness"
    " names the words that take an MCP config file"
)
_NO_HOOKS = "the cli adapter has no way to give a harness hooks: no shape of them is generic"


def _spec(**what: Any) -> Any:
    return _cli_spec(adapter="claude_code", command=_COMMAND, **what)


def _with(tools: ToolsSpec) -> TrialContext:
    return replace(_ctx(), tools=tools)


def _file(inv: Invocation, name: str) -> Any:
    return json.loads(inv.files[name])


class _Bare(HarnessAdapter):
    """An adapter of another kind, which says nothing of an arm's tools."""

    kind: ClassVar[str] = "bare"

    def invocation(self, ctx: TrialContext) -> Invocation:
        return Invocation(argv=("/bin/agent", "--model", ctx.model), env={}, stdin=None, files={})

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        return AgentReport(usage=None, events=(), crashed=False)


# --- what Claude Code is given ------------------------------------------------------------------


def test_the_servers_and_the_hooks_are_given_to_claude_code_by_its_own_mechanism() -> None:
    inv = ClaudeCodeAdapter(_spec()).invocation(_with(_NAMED))

    assert inv.argv == (
        "/opt/harness/bin/claude",
        "-p",
        "--model",
        "sonnet-4",
        "--disallowedTools",
        "WebFetch",
        *_MCP_FLAGS,
        *_SETTINGS_FLAGS,
        *_STREAM,
    )
    assert set(inv.files) == {"prompt.txt", "assay-mcp.json", "assay-settings.json"}
    # A server run by a command is its command, its words and its environment; one reached at
    # an address is of Claude Code's HTTP kind, with the address and the headers. Each as the
    # trial fills it.
    assert _file(inv, "assay-mcp.json") == {
        "mcpServers": {
            "memory": {
                "command": "node",
                "args": ["/opt/harness/memory/index.js"],
                "env": {"MEMORY_DIR": "/work/.memory"},
            },
            "docs": {
                "type": "http",
                "url": "https://mcp.example.com/mcp",
                "headers": {"X-Tenant": "docs"},
            },
        }
    }
    # A hook is a command hook of the event it names, for the tool its matcher names.
    assert _file(inv, "assay-settings.json") == {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 /opt/harness/hooks/log.py",
                        }
                    ],
                }
            ]
        }
    }


def test_the_hooks_of_one_event_are_listed_under_it_and_a_hook_for_every_tool_has_no_matcher() -> (
    None
):
    tools = ToolsSpec(
        hooks=(
            Hook("Stop", ("true",)),
            Hook("PreToolUse", ("a",)),
            Hook("PreToolUse", ("b",), "Edit"),
        )
    )

    inv = ClaudeCodeAdapter(_spec()).invocation(_with(tools))

    assert _file(inv, "assay-settings.json") == {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": "a"}]},
                {"matcher": "Edit", "hooks": [{"type": "command", "command": "b"}]},
            ],
            "Stop": [{"hooks": [{"type": "command", "command": "true"}]}],
        }
    }
    assert inv.argv[-5:] == (*_SETTINGS_FLAGS, *_STREAM)
    assert set(inv.files) == {"prompt.txt", "assay-settings.json"}


def test_servers_alone_bring_the_config_file_and_no_settings_file() -> None:
    inv = ClaudeCodeAdapter(_spec()).invocation(_with(ToolsSpec(mcp_servers=(_SERVER,))))

    assert inv.argv == (*_COMMAND[:3], "sonnet-4", *_MCP_FLAGS, *_STREAM)
    assert set(inv.files) == {"prompt.txt", "assay-mcp.json"}


def test_a_hook_command_is_one_command_line_quoted_for_a_shell() -> None:
    # A hook runs as one command line, in Claude Code's shell: the words are quoted as a shell
    # reads them, whatever they hold.
    tools = ToolsSpec(hooks=(Hook("Stop", ("sh", "-c", "echo 'a b'; echo $HOME")),))

    inv = ClaudeCodeAdapter(_spec()).invocation(_with(tools))

    said = _file(inv, "assay-settings.json")["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert said == shlex.join(("sh", "-c", "echo 'a b'; echo $HOME"))
    assert shlex.split(said) == ["sh", "-c", "echo 'a b'; echo $HOME"]


def test_the_servers_config_names_no_server_but_the_arm_s() -> None:
    inv = ClaudeCodeAdapter(_spec()).invocation(_with(ToolsSpec(mcp_servers=(_REMOTE,))))

    assert list(_file(inv, "assay-mcp.json")) == ["mcpServers"]
    assert list(_file(inv, "assay-mcp.json")["mcpServers"]) == ["docs"]


def test_where_the_arm_names_no_tools_the_invocation_is_what_it_was() -> None:
    adapter = ClaudeCodeAdapter(_spec())

    as_always = adapter.invocation(_ctx())
    with_none = adapter.invocation(_with(ToolsSpec()))
    empty_block = adapter.invocation(_with(ToolsSpec(args=())))

    assert as_always == with_none == empty_block
    assert as_always.argv == (*_COMMAND[:3], "sonnet-4", *_STREAM)
    assert set(as_always.files) == {"prompt.txt"}


def test_the_extra_arguments_go_to_the_command_as_they_are_written() -> None:
    inv = ClaudeCodeAdapter(_spec()).invocation(
        _with(ToolsSpec(args=("--effort", "{param.effort}")))
    )

    assert inv.argv == (*_COMMAND[:3], "sonnet-4", "--effort", "high", *_STREAM)
    assert set(inv.files) == {"prompt.txt"}


def test_two_arms_of_one_harness_differ_in_what_they_give_it() -> None:
    adapter = ClaudeCodeAdapter(_spec())

    bare = adapter.invocation(replace(_ctx(), arm_id="bare"))
    with_memory = adapter.invocation(replace(_ctx(), arm_id="memory", tools=_NAMED))

    assert with_memory.argv[:4] == bare.argv[:4] == (*_COMMAND[:3], "sonnet-4")
    assert "--mcp-config" in with_memory.argv and "--mcp-config" not in bare.argv
    assert "--settings" in with_memory.argv and "--settings" not in bare.argv
    check_adapter_contract(adapter, _with(_NAMED))


# --- what the others give -----------------------------------------------------------------------


def test_the_generic_adapter_gives_the_extra_arguments_to_its_command() -> None:
    inv = CliAdapter(_cli_spec()).invocation(_with(ToolsSpec(args=("--quick", "{param.effort}"))))

    assert inv.argv == (
        "/opt/harness/bin/agent",
        "--model",
        "sonnet-4",
        "--prompt-file",
        "/assay/in/prompt.txt",
        "--workdir",
        "/work",
        "--effort",
        "high",
        "--quick",
        "high",
    )
    assert set(inv.files) == {"prompt.txt"}


@pytest.mark.parametrize(
    ("tools", "said"),
    [
        pytest.param(
            ToolsSpec(mcp_servers=(_SERVER,)),
            _NO_WORDS,
            id="a-server",
        ),
        pytest.param(
            ToolsSpec(mcp_servers=(_REMOTE,)),
            _NO_WORDS,
            id="a-remote-server",
        ),
        pytest.param(
            ToolsSpec(hooks=(Hook("Stop", ("true",)),)),
            _NO_HOOKS,
            id="a-hook",
        ),
    ],
)
def test_the_generic_adapter_refuses_servers_and_hooks_naming_its_harness(
    tools: ToolsSpec, said: str
) -> None:
    # The harness names no mcp_args, and hooks have no generic shape: nothing is silently
    # left out.
    with pytest.raises(ConfigError) as refused:
        CliAdapter(_spec()).invocation(_with(tools))

    assert refused.value.problems == (f"harnesses.claude_code: {said}",)


def test_an_adapter_that_says_nothing_of_tools_says_it_cannot_give_servers_and_hooks() -> None:
    # Such an adapter never asks for an arm's tools, so it cannot refuse them at an
    # invocation: asked of tools that name anything, it says it has no way, and a run refuses
    # the arm before any trial. Tools that name nothing ask for nothing.
    bare = _Bare(HarnessSpec(name="bare", adapter="bare"))
    named = ToolsSpec(mcp_servers=(_SERVER,))

    assert bare.refused_tools(named) == _REFUSED.format(kind="bare")
    assert bare.refused_tools(ToolsSpec()) is None
    assert CliAdapter(_spec()).refused_tools(named) == _NO_WORDS
    assert ClaudeCodeAdapter(_spec()).refused_tools(named) is None


def test_the_default_gives_nothing_and_refuses_named_tools_naming_the_harness() -> None:
    # An adapter that does not say how it gives tools has the interface's own: nothing is
    # given where the arm names nothing, and an arm that names anything is refused in the
    # harness's name, by the adapter's own answer.
    bare = _Bare(HarnessSpec(name="bare", adapter="bare"))

    assert bare.given_tools(ToolsSpec(), lambda text: text, "/assay/in") == ((), {})

    with pytest.raises(ConfigError) as refused:
        bare.given_tools(ToolsSpec(hooks=(_HOOK,)), lambda text: text, "/assay/in")

    assert refused.value.problems == ("harnesses.bare: " + _REFUSED.format(kind="bare"),)


def test_an_adapter_says_whether_it_gives_a_command_extra_arguments() -> None:
    # The generic adapter gives them, and each built on it. An adapter of another kind gives
    # none unless it says so: a run refuses an arm that names them on such a one before any
    # trial, rather than record as given what the command never had.
    assert CliAdapter(_spec()).gives_arguments() is True
    assert ClaudeCodeAdapter(_spec()).gives_arguments() is True
    assert _Bare(HarnessSpec(name="bare", adapter="bare")).gives_arguments() is False


def test_what_is_said_of_a_run_whose_adapter_cannot_give_an_arm_its_tools() -> None:
    from assay.eval import tools as arm_tools

    claude = ClaudeCodeAdapter(_spec())
    generic = CliAdapter(_spec(name="generic"))
    bare = _Bare(HarnessSpec(name="bare", adapter="bare"))
    adapters = {"claude": claude, "generic": generic, "bare": bare}

    def config(*arms: dict[str, Any]) -> EvalConfig:
        return parse_eval_config(
            {
                "schema_version": 1,
                "catalog": "file:///srv/assay/catalog",
                "workdir": "/srv/assay/eval-work",
                "budget": {"max_trials": 50, "max_wall_hours": 12},
                "harnesses": {
                    name: {"adapter": one.spec.adapter, "command": list(one.spec.command)}
                    for name, one in adapters.items()
                },
                "arms": list(arms),
            }
        )

    ok: dict[str, Any] = {
        "id": "ok",
        "harness": "claude",
        "model": "m",
        "tools": {"mcp_servers": [_SERVER_YAML]},
    }
    quiet: dict[str, Any] = {
        "id": "quiet",
        "harness": "generic",
        "model": "m",
        "tools": {"args": ["--quick"]},
    }
    lost: dict[str, Any] = {
        "id": "lost",
        "harness": "bare",
        "model": "m",
        "tools": {"hooks": [{"event": "Stop", "command": ["true"]}]},
    }

    assert arm_tools.unsupported(adapters, config(ok, quiet, lost).arms) == (
        "arm lost: " + _REFUSED.format(kind="bare") + " (harness bare)"
    )
    # Arguments alone are every command's to give, and an adapter that has a way takes servers.
    assert arm_tools.unsupported(adapters, config(ok, quiet).arms) is None
    # The harness's adapter is the one asked, whoever serves it.
    assert arm_tools.unsupported({"claude": generic}, config(ok, quiet).arms) == (
        "arm ok: " + _NO_WORDS + " (harness claude)"
    )


def test_an_arm_whose_harness_has_no_adapter_here_is_passed_over() -> None:
    # A run makes an adapter for every harness the config names, so no arm of a run lacks
    # one. Asked of fewer, an arm whose harness is not among them is passed over, and the
    # arms after it are asked.
    from assay.eval import tools as arm_tools

    first, second = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {
                "gone": {"adapter": "cli", "command": ["/gone"]},
                "generic": {"adapter": "cli", "command": ["/bin/agent"]},
            },
            "arms": [
                {
                    "id": "first",
                    "harness": "gone",
                    "model": "m",
                    "tools": {"mcp_servers": [_SERVER_YAML]},
                },
                {
                    "id": "second",
                    "harness": "generic",
                    "model": "m",
                    "tools": {"mcp_servers": [_SERVER_YAML]},
                },
            ],
        }
    ).arms

    said = arm_tools.unsupported({"generic": CliAdapter(_spec(name="generic"))}, [first, second])

    assert said == f"arm second: {_NO_WORDS} (harness generic)"


def test_a_harness_naming_words_its_adapter_does_not_read_is_refused() -> None:
    # `mcp_args` is how the generic adapter's harness declares the words that take the
    # servers' file. An adapter that writes no such file reads none: a harness that names the
    # words to it is refused before any trial, naming the harness and the adapter's kind, and
    # an arm of it is never run on servers the harness would silently never see.
    from assay.eval import tools as arm_tools

    _WORDS = ["--mcp-config", "{mcp_config}"]

    def config(harness: dict[str, Any], arm: dict[str, Any]) -> Any:
        return parse_eval_config(
            {
                "schema_version": 1,
                "catalog": "file:///srv/assay/catalog",
                "workdir": "/srv/assay/eval-work",
                "budget": {"max_trials": 50, "max_wall_hours": 12},
                "harnesses": {"cc": harness},
                "arms": [arm],
            }
        )

    said = arm_tools.unsupported(
        {"cc": ClaudeCodeAdapter(_spec(mcp_args=tuple(_WORDS)))},
        config(
            {"adapter": "claude_code", "command": list(_COMMAND), "mcp_args": _WORDS},
            {"id": "quiet", "harness": "cc", "model": "m"},
        ).arms,
    )
    assert said == "arm quiet: the claude_code adapter does not read mcp_args (harness cc)"

    # The generic adapter reads them, and the servers are given: nothing is refused.
    assert (
        arm_tools.unsupported(
            {"cc": CliAdapter(_spec(name="generic", mcp_args=tuple(_WORDS)))},
            config(
                {"adapter": "cli", "command": list(_COMMAND), "mcp_args": _WORDS},
                {
                    "id": "quiet",
                    "harness": "cc",
                    "model": "m",
                    "tools": {"mcp_servers": [_SERVER_YAML]},
                },
            ).arms,
        )
        is None
    )

    # A harness that names no words asks nothing of its adapter.
    assert (
        arm_tools.unsupported(
            {"cc": ClaudeCodeAdapter(_spec())},
            config(
                {"adapter": "claude_code", "command": list(_COMMAND)},
                {
                    "id": "quiet",
                    "harness": "cc",
                    "model": "m",
                    "tools": {"mcp_servers": [_SERVER_YAML]},
                },
            ).arms,
        )
        is None
    )


def test_who_reads_the_words_of_a_harness() -> None:
    # The generic adapter and each built on it read `mcp_args`; one that writes the servers'
    # file itself does not; the interface's own reads none.
    assert CliAdapter(_spec()).reads_mcp_args is True
    assert ClaudeCodeAdapter(_spec()).reads_mcp_args is False
    assert _Bare(HarnessSpec(name="bare", adapter="bare")).reads_mcp_args is False
