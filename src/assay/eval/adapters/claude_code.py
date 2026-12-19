"""The Claude Code adapter: the CLI adapter's command, run over Claude Code's stream-json, and
what Claude Code printed turned into a transcript and a token count.

With ``--output-format stream-json --verbose`` Claude Code prints one JSON object to a line:
the system's ``init``, each assistant message, each user message that carries tool results, and
the line of result last. Each becomes an event as a transcript stores one: a kind and a text. A
tool call and its result each name the call's span, so that a reader ties them in whichever
order they came. What a subagent said names the subagent and the call that started it. A line
that is no JSON object is kept as it is, under a kind of its own.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

from assay.config.errors import ConfigError
from assay.eval.adapters.base import (
    NO_TOOLS_NAMED,
    AgentProcessResult,
    AgentReport,
    Invocation,
    ReplayEvent,
    TrialContext,
    Usage,
)
from assay.eval.adapters.cli_adapter import CliAdapter
from assay.eval.types import ToolsSpec
from assay.types import EventKind

# The characters of one tool's input or output that a transcript keeps. The rest is left out and
# the event says how much: a whole one could take the transcript past its cap, and an event too
# big for the cap is left out whole.
KEPT = 2_000
_FORMAT = "--output-format"
_STREAM = "stream-json"
_VERBOSE = "--verbose"
# What a usage names: its input and its output, which it always has, and what was written to
# and read from the provider's cache, which a stream may leave out when there was none.
_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
_REQUIRED = frozenset({"input_tokens", "output_tokens"})

# A line that is no JSON object makes an event of a kind the transcript's own.
_UNPARSED = "unparsed"

_Said = tuple[str, str]  # an event before it is numbered: its kind and its text


class ClaudeCodeAdapter(CliAdapter):
    """The CLI adapter, said to run Claude Code for its stream, and reading what it printed."""

    kind: ClassVar[str] = "claude_code"

    # Claude Code's servers' file is named by this adapter's own words, and no harness's: the
    # words a harness names for the generic adapter are not read here.
    reads_mcp_args: ClassVar[bool] = False

    def invocation(self, ctx: TrialContext) -> Invocation:
        invocation = super().invocation(ctx)
        argv = list(invocation.argv)
        written = _written_format(argv)
        # Under another format Claude Code prints no stream, and there would be no transcript.
        if written is not None and written != _STREAM:
            raise ConfigError(
                [
                    f"harnesses.{self.spec.name}.command: the claude_code adapter runs Claude Code "
                    f"with --output-format {_STREAM}; the command asks for {written!r}"
                ]
            )
        if written is None:
            argv += [_FORMAT, _STREAM]
        if _VERBOSE not in argv:
            argv.append(_VERBOSE)
        return replace(invocation, argv=tuple(argv))

    def refused_tools(self, tools: ToolsSpec = NO_TOOLS_NAMED) -> str | None:
        """Claude Code takes MCP servers and hooks: this adapter has a way to give it both."""
        return None

    def given_tools(
        self, tools: ToolsSpec, render: Callable[[str], str], input_dir: str
    ) -> tuple[tuple[str, ...], Mapping[str, bytes]]:
        """The servers and the hooks as Claude Code takes them: the servers in a config file
        the command names with ``--mcp-config``, and ``--strict-mcp-config`` with it so that
        Claude Code loads these alone and none it would otherwise read; the hooks in a
        settings file the command names with ``--settings``. Each file is written among the
        trial's inputs, and made only where the arm names a server or a hook."""
        from shlex import join

        def line(words: Sequence[str]) -> str:
            # A hook runs as one command line, in a shell: its words are quoted as the shell
            # reads them.
            return join([render(word) for word in words])

        argv = (
            ["--mcp-config", f"{input_dir}/assay-mcp.json", "--strict-mcp-config"]
            if tools.mcp_servers
            else []
        )
        files: dict[str, bytes] = {}
        if tools.mcp_servers:
            servers: dict[str, dict[str, Any]] = {}
            for server in tools.mcp_servers:
                if server.url:
                    reached: dict[str, Any] = {"type": "http", "url": render(server.url)}
                    if server.headers:
                        reached["headers"] = {render(k): render(v) for k, v in server.headers}
                    servers[server.name] = reached
                else:
                    run: dict[str, Any] = {
                        "command": render(server.command[0]),
                        "args": [render(word) for word in server.command[1:]],
                    }
                    if server.env:
                        run["env"] = {render(k): render(v) for k, v in server.env}
                    servers[server.name] = run
            files["assay-mcp.json"] = json.dumps({"mcpServers": servers}).encode("utf-8")
        if tools.hooks:
            # Each event's hooks in the order the arm names them; a hook's command is one line.
            events: dict[str, list[dict[str, Any]]] = {}
            for hook in tools.hooks:
                one: dict[str, Any] = {
                    "hooks": [{"type": "command", "command": line(hook.command)}]
                }
                if hook.matcher:
                    one = {"matcher": render(hook.matcher), **one}
                events.setdefault(hook.event, []).append(one)
            files["assay-settings.json"] = json.dumps({"hooks": events}).encode("utf-8")
            argv += ["--settings", f"{input_dir}/assay-settings.json"]
        return tuple(argv), files

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        _ = ctx
        events, usage = _read(result.stdout)
        failed_exit = (
            result.exit_code is not None and result.exit_code != 0 and not result.timed_out
        )
        crashed = failed_exit or (self.spec.usage != "none" and usage is None)
        return AgentReport(usage=usage, events=events, crashed=crashed)

    def bundle_version(self, bundle: str) -> str | None:
        """The version of Claude Code in ``bundle``: the ``version`` its ``package.json`` names,
        as the npm package has it at its root. None where there is none, where it cannot be
        read, or where it names none a page could show."""
        return _version_in(bundle)


def _written_format(argv: list[str]) -> str | None:
    """The output format ``argv`` asks for, as ``--output-format X`` or ``--output-format=X``
    spells it: None when it asks for none, and "" for the flag with no value after it."""
    for number, arg in enumerate(argv):
        if arg == _FORMAT:
            return argv[number + 1] if number + 1 < len(argv) else ""
        if arg.startswith(_FORMAT + "="):
            return arg[len(_FORMAT) + 1 :]
    return None


def _read(stdout: str) -> tuple[tuple[ReplayEvent, ...], Usage | None]:
    """The events of the stream ``stdout`` holds, and the count of its last line of result."""
    said: list[_Said] = []
    usage: Usage | None = None
    for held in _objects(stdout):
        if isinstance(held, str):
            said.append((_UNPARSED, _kept(held, "line")))
        elif held.get("type") == "system" and held.get("subtype") == "init":
            said.append((EventKind.RUN_STARTED.value, _started(held)))
        elif held.get("type") == "assistant":
            said.extend(_assistant_said(held))
        elif held.get("type") == "user":
            said.extend(_results(held))
        elif held.get("type") == "result":
            said.extend(
                (
                    EventKind.PERMISSION_DENIED.value,
                    _kept(
                        _call_text(
                            one.get("tool_use_id"), one.get("tool_name"), one.get("tool_input")
                        ),
                        "tool input",
                    ),
                )
                for one in _each(held.get("permission_denials"))
            )
            said.append((EventKind.RUN_ENDED.value, _ended(held)))
            usage = _usage(held.get("usage"))
    events = tuple(
        ReplayEvent(seq=number, kind=kind, text=_writable(text))
        for number, (kind, text) in enumerate(said, start=1)
    )
    return events, usage


def _objects(stdout: str) -> Iterator[dict[str, Any] | str]:
    """Each JSON object the stream holds, in order; a line that is no object comes as itself.
    What ``--output-format json`` prints is one object over many lines, and comes as one."""
    try:
        whole = json.loads(stdout)
    except (ValueError, RecursionError):  # no JSON, or nested past what a reader will recurse
        whole = None
    if isinstance(whole, dict):
        yield whole
        return
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            held = json.loads(line)
        except (ValueError, RecursionError):  # as above, for the one line
            held = None
        yield held if isinstance(held, dict) else line


def _started(held: dict[str, Any]) -> str:
    tools = held.get("tools")
    named = ", ".join(str(one) for one in tools) if isinstance(tools, list) else "none named"
    return f"model {held.get('model')}; tools: {named}"


def _assistant_said(held: dict[str, Any]) -> list[_Said]:
    """What one assistant message holds, block by block: its text, and the tool calls it makes."""
    blocks = _blocks(held)
    said: list[_Said] = []
    if isinstance(blocks, str):
        said.append((EventKind.ASSISTANT_MESSAGE.value, _under(held, blocks)))
        return said
    for block in _each(blocks):
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            said.append((EventKind.ASSISTANT_MESSAGE.value, _under(held, block["text"])))
        elif block.get("type") == "tool_use":
            text = _call_text(block.get("id"), block.get("name"), block.get("input"))
            said.append((EventKind.TOOL_CALL.value, _kept(_under(held, text), "tool input")))
    return said


def _results(held: dict[str, Any]) -> list[_Said]:
    """The tool results one user message carries, each naming the call it answers."""
    said: list[_Said] = []
    for block in _each(_blocks(held)):
        if block.get("type") != "tool_result":
            continue
        text = f"[{block.get('tool_use_id')}] "
        if block.get("is_error"):
            text += "error: "
        text += _content(block.get("content"))
        said.append((EventKind.TOOL_RESULT.value, _kept(_under(held, text), "tool output")))
    return said


def _blocks(held: dict[str, Any]) -> Any:
    """What the message ``held`` carries: its blocks, or a text."""
    message = held.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _call_text(id: object, name: object, input: object) -> str:
    """A tool call as one line: its span, its tool, and what it was given."""
    return f"[{id}] {name} {json.dumps(input)}"


def _content(content: object) -> str:
    """What a tool returned, as text: the text of its blocks, anything else named by its type,
    and the newlines it ended in left out."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            block["text"]
            if block.get("type") == "text" and isinstance(block.get("text"), str)
            else f"[{block.get('type', 'block')}]"
            for block in content
            if isinstance(block, dict)
        )
    else:
        text = "" if content is None else str(content)
    return text.rstrip("\n")


def _under(held: dict[str, Any], text: str) -> str:
    """``text`` as said by a subagent when the message was one's: naming it and the call that
    started it."""
    parent = held.get("parent_tool_use_id")
    if not parent:
        return text
    agent = held.get("agent_id")
    return f"subagent {agent if agent else 'unnamed'}, started by the call {parent}: {text}"


def _writable(text: str) -> str:
    """``text`` as a text that can be written out. JSON may carry one half of a surrogate pair,
    which is no character: kept as written it would be stored, and would fail every printing
    of the transcript. Each is kept as the character that stands for what cannot be read."""
    return "".join("\ufffd" if 0xD800 <= ord(one) <= 0xDFFF else one for one in text)


def _kept(text: str, what: str) -> str:
    """``text`` up to ``KEPT`` characters, and when any was left out, a line saying how many."""
    if len(text) <= KEPT:
        return text
    return text[:KEPT] + f"\n[{what} truncated: {len(text) - KEPT:,} more characters not kept]"


def _ended(held: dict[str, Any]) -> str:
    """The line of result as an event: how the run ended, what it took, and what it answered."""
    four = _four(held.get("usage"))
    tokens = (
        f"tokens {four[0] + four[1] + four[2]} in ({four[0]} input, "
        f"{four[1]} written to the cache, {four[2]} read from it), {four[3]} out"
        if four is not None
        else "tokens none reported"
    )
    cost = _number(held.get("total_cost_usd"))
    spent = (
        f"cost {cost:.4f} USD, as the harness reports it at the list price"
        if cost is not None
        else "no cost reported"
    )
    turns = held.get("num_turns")
    said = (
        f"{held.get('subtype')}; {turns} {'turn' if turns == 1 else 'turns'}; "
        f"{held.get('duration_ms')} ms; {spent}; {tokens}"
    )
    answered = held.get("result")
    if isinstance(answered, str) and answered:
        said += "\n" + ("error: " if held.get("is_error") else "") + answered
    return said


def _usage(value: object) -> Usage | None:
    """The count of a line of result: its input with what was written to and read from the
    provider's cache taken in, and its output. None when any of them is no count."""
    four = _four(value)
    if four is None:
        return None
    return Usage(input_tokens=four[0] + four[1] + four[2], output_tokens=four[3])


def _four(value: object) -> tuple[int, int, int, int] | None:
    """A usage's input, what was written to the cache, what was read from it, and its output;
    None when any is no count. A count of the cache that the stream leaves out is nothing."""
    if not isinstance(value, dict):
        return None
    counts: list[int] = []
    for key in _KEYS:
        count = _count(value.get(key, 0 if key not in _REQUIRED else None))
        if count is None:
            return None
        counts.append(count)
    return counts[0], counts[1], counts[2], counts[3]


def _count(value: object) -> int | None:
    """A number of tokens: an integer of 0 or more, and no bool (True is an int in Python)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _number(value: object) -> int | float | None:
    """A finite number that is no bool, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _each(value: object) -> Iterator[dict[str, Any]]:
    """Each object of ``value`` when it is a list; nothing otherwise."""
    if isinstance(value, list):
        yield from (one for one in value if isinstance(one, dict))


def _version_in(bundle: str) -> str | None:
    """The ``version`` of the ``package.json`` in ``bundle``, cut of the space about it; None
    where there is no such file, where it is no regular file — a pipe in its place has nothing
    to read until something writes to it, and is not waited for —, where it is no JSON object,
    or where its ``version`` is no text a page could show — not text, blank, or holding a
    character that is none, as a lone surrogate is. A bundle is whatever was put there, under
    whatever path: nothing of it raises, not the system's own error over a path it will not
    name."""
    try:
        kept = Path(f"{bundle}/package.json")
        if not kept.is_file():
            return None
        with kept.open("rb") as held:
            read = json.loads(held.read())
    except (OSError, ValueError, RecursionError):
        return None
    version = read.get("version") if isinstance(read, dict) else None
    if not isinstance(version, str):
        return None
    version = version.strip()
    return version if version and version.isprintable() else None
