"""Generic CLI harness adapter driven by HarnessSpec templates (EV5)."""

from __future__ import annotations

import json
import string
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

from assay.config.errors import ConfigError
from assay.eval.adapters.base import (
    NO_TOOLS_NAMED,
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
    Usage,
)
from assay.eval.types import McpServer, ToolsSpec


def _render_template(text: str, values: dict[str, str], params: dict[str, str]) -> str:
    parts: list[str] = []
    for literal, field_name, _, _ in string.Formatter().parse(text):
        parts.append(literal)
        if field_name is None:
            continue
        if field_name.startswith("param."):
            pname = field_name[len("param.") :]
            if pname not in params:
                raise ConfigError([f"params.{pname}: missing parameter referenced by template"])
            parts.append(params[pname])
        elif field_name in values:
            parts.append(values[field_name])
        else:
            raise ConfigError([f"template: unknown placeholder {{{field_name}}}"])
    return "".join(parts)


def _extract_usage(stdout: str, mode: str) -> tuple[Usage | None, bool]:
    """Return ``(usage, parse_ok)`` without raising on malformed output."""
    if mode == "none":
        return None, True
    if not stdout.strip():
        return None, False
    try:
        data: Any = json.loads(stdout)
    except ValueError:
        return None, False
    if not isinstance(data, dict):
        return None, False
    usage_obj = data.get("usage", data)
    if not isinstance(usage_obj, dict):
        return None, False
    if mode == "anthropic_json":
        inp, out = usage_obj.get("input_tokens"), usage_obj.get("output_tokens")
    elif mode == "openai_json":
        inp = usage_obj.get("prompt_tokens", usage_obj.get("input_tokens"))
        out = usage_obj.get("completion_tokens", usage_obj.get("output_tokens"))
    else:
        return None, False
    if (
        isinstance(inp, bool)
        or isinstance(out, bool)
        or not isinstance(inp, int)
        or not isinstance(out, int)
    ):
        return None, False
    if inp < 0 or out < 0:
        return None, False
    return Usage(input_tokens=inp, output_tokens=out), True


def _mcp_servers_file(servers: Sequence[McpServer], render: Callable[[str], str]) -> bytes:
    """The arm's servers as one config file, in the shape most harnesses read: one object
    under ``mcpServers``, each server run by a command of its own, with an environment, or
    reached at an address, with the headers it is reached with. Each text is rendered as the
    command's words are."""
    given: dict[str, dict[str, Any]] = {}
    for server in servers:
        if server.url:
            reached: dict[str, Any] = {"url": render(server.url)}
            if server.headers:
                reached["headers"] = {render(k): render(v) for k, v in server.headers}
            given[server.name] = reached
        else:
            run: dict[str, Any] = {
                "command": render(server.command[0]),
                "args": [render(word) for word in server.command[1:]],
            }
            if server.env:
                run["env"] = {render(k): render(v) for k, v in server.env}
            given[server.name] = run
    return json.dumps({"mcpServers": given}).encode("utf-8")


class CliAdapter(HarnessAdapter):
    """Generic command-line harness adapter configured by HarnessSpec."""

    kind: ClassVar[str] = "cli"

    # The servers' file is this adapter's to name by the harness's words: it reads them, and
    # so does every adapter built on it that does not say otherwise.
    reads_mcp_args: ClassVar[bool] = True

    def invocation(self, ctx: TrialContext) -> Invocation:
        prompt_file = f"{ctx.input_dir.rstrip('/')}/prompt.txt"
        values = {
            "prompt": ctx.prompt,
            "prompt_file": prompt_file,
            "model": ctx.model,
            "workdir": ctx.workdir,
            "base_url": ctx.vars.get("base_url", ""),
            "credential": ctx.vars.get("credential", ""),
            "bundle_dir": ctx.vars.get("bundle_dir", "/opt/harness"),
        }
        params = dict(ctx.params)

        def render(text: str) -> str:
            return _render_template(text, values, params)

        # What the arm's tools add: its arguments to the command, and what the adapter gives
        # the harness for its servers and hooks.
        given, files = self.given_tools(ctx.tools, render, ctx.input_dir)
        argv = tuple(render(arg) for arg in (*self.spec.command, *ctx.tools.args, *given))
        env = {k: render(v) for k, v in self.spec.env}
        stdin = ctx.prompt if self.spec.stdin == "prompt" else None
        return Invocation(
            argv=argv,
            env=env,
            stdin=stdin,
            files={"prompt.txt": ctx.prompt.encode("utf-8"), **files},
        )

    def refused_tools(self, tools: ToolsSpec = NO_TOOLS_NAMED) -> str | None:
        """Why this adapter cannot give *these* tools to its harness, or None where it can.
        The servers are given where the harness's ``mcp_args`` name the words that take the
        config file: that is how a generic command declares it. Hooks have no generic shape,
        and are refused whatever the harness says."""
        if tools.hooks:
            return (
                f"the {self.kind} adapter has no way to give a harness hooks:"
                " no shape of them is generic"
            )
        if tools.mcp_servers and not self.spec.mcp_args:
            return (
                f"the {self.kind} adapter has no way to give a harness MCP servers:"
                " mcp_args under the harness names the words that take an MCP config file"
            )
        return None

    def given_tools(
        self, tools: ToolsSpec, render: Callable[[str], str], input_dir: str
    ) -> tuple[tuple[str, ...], Mapping[str, bytes]]:
        """What an invocation is given for the tools its arm names: the arguments are the
        command's own (:meth:`gives_arguments`), and the arm's servers are given in one config
        file written among the trial's inputs, in the shape most harnesses read — one object
        under ``mcpServers``, each server run by a command of its own or reached at an address
        — named on the command by the words the harness's ``mcp_args`` write, with the file's
        path where ``{mcp_config}`` stands. An arm that names no server is given no file and
        no word, whatever the words say. Hooks are not given: no shape of them is generic, and
        :meth:`refused_tools` says so."""
        refused = self.refused_tools(tools)
        if refused is not None:
            raise ConfigError([f"harnesses.{self.spec.name}: {refused}"])
        if not tools.mcp_servers:
            return (), {}
        # What the config refuses of the words, a harness built in code is refused of too:
        # the servers are not written where the command never reads them.
        if not any(word == "{mcp_config}" for word in self.spec.mcp_args):
            raise ConfigError(
                [
                    f"harnesses.{self.spec.name}.mcp_args: expected {{mcp_config}} once, as a word"
                    " of its own, where the file's path goes"
                ]
            )
        for server in tools.mcp_servers:
            if not server.url and not server.command:
                raise ConfigError(
                    [
                        f"harnesses.{self.spec.name}: a server is run by a command or reached at"
                        " an address, and this one is neither"
                    ]
                )
        path = f"{input_dir.rstrip('/')}/assay-mcp.json"
        words = tuple(
            path if word == "{mcp_config}" else render(word) for word in self.spec.mcp_args
        )
        return words, {"assay-mcp.json": _mcp_servers_file(tools.mcp_servers, render)}

    def gives_arguments(self) -> bool:
        """The extra arguments are added to the command as they are written."""
        return True

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        _ = ctx
        usage, ok = _extract_usage(result.stdout, self.spec.usage)
        failed_exit = (
            result.exit_code is not None and result.exit_code != 0 and not result.timed_out
        )
        # A harness that names no usage never crashes for its output: what it reads of the
        # count is whether the output could be read at all, and that is all `crashed` reads.
        crashed = failed_exit or not ok
        return AgentReport(usage=usage, events=(), crashed=crashed)
