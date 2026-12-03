"""A git credential helper answering from one named environment variable (COLLECTOR 3, E3).

Run as ``python -m assay.credential_helper <ENVVAR> get`` — the ``assay`` CLI's parser is
untouched. Git invokes the command its ``credential.helper`` configuration names once per
credential it needs, appending the verb (``get``, ``store`` or ``erase``) as the last
argument and writing the request as ``key=value`` lines, ended by a blank line, on stdin.
For ``get`` the answer is written to stdout as ``username=...`` and ``password=...`` lines
followed by a blank line; ``store`` and ``erase`` read the request and do nothing, exiting 0.

The token is read from the environment variable the command names — the variable's *name*
is the only thing on the command line, so the value appears in no argv and no log line, and
the helper writes nothing but the protocol answer. The default username is
``x-access-token`` (GitHub and GitHub Enterprise accept it; GitLab accepts any non-empty
username with a token; Bitbucket access tokens authenticate as ``x-token-auth``), overridden
by the optional ``--username-env`` flag naming a second variable.

The helper answers only for ``protocol=https`` and only for the host given with ``--host``
(the clone URL's host, compared without case): any other request — another host, another
protocol, no ``--host`` at all — gets no password, a short note on stderr and a non-zero
exit, so the token is never handed to a redirect target or another host. A missing or empty
variable does the same, naming the variable and never a value.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from typing import TextIO

DEFAULT_USERNAME = "x-access-token"
_VERBS = ("get", "store", "erase")
_USAGE = (
    "usage: python -m assay.credential_helper"
    " <ENVVAR> [--host HOST] [--username-env VAR] <get|store|erase>"
)
_REFUSED = "credential helper: the request is not the configured https host"


def _parse(args: Sequence[str]) -> tuple[str, str | None, str | None, str | None]:
    """The named variable, the optional username variable, the configured host, the verb.

    The first positional argument is the variable name, the last is the verb (git appends
    it); anything else positional is a usage error. A repeated flag keeps its last value.
    """
    variable, username_var, host, verb = "", None, None, None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--host" or arg == "--username-env":
            if index + 1 >= len(args):
                return "", None, None, None
            if arg == "--host":
                host = args[index + 1]
            else:
                username_var = args[index + 1]
            index += 2
        elif arg.startswith("-"):
            return "", None, None, None
        elif not variable:
            variable = arg
            index += 1
        elif verb is None and arg in _VERBS:
            verb = arg
            index += 1
        else:
            return "", None, None, None
    if not variable or verb is None:
        return "", None, None, None
    return variable, username_var, host, verb


def _read_request(stream: TextIO) -> dict[str, str]:
    """The request's ``key=value`` lines up to the blank line (or end of stream)."""
    request: dict[str, str] = {}
    for line in stream:
        line = line.rstrip("\n")
        if not line:
            break
        key, sep, value = line.partition("=")
        if sep:
            request.setdefault(key, value)
    return request


def _drain(stream: TextIO) -> None:
    """Read and discard everything written (``store``/``erase`` must not break git's pipe)."""
    for _ in stream:
        pass


def _refuse(note: str) -> int:
    print(note, file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Handle one credential-helper invocation; the exit code."""
    variable, username_var, host, verb = _parse(sys.argv[1:] if argv is None else argv)
    if verb is None:
        print(_USAGE, file=sys.stderr)
        return 2
    if verb != "get":
        _drain(sys.stdin)  # store and erase keep no credential
        return 0
    if not host:
        return _refuse(_REFUSED)  # configured for no host: answer for none
    request = _read_request(sys.stdin)
    if request.get("protocol") != "https" or request.get("host", "").lower() != host.lower():
        return _refuse(_REFUSED)
    token = os.environ.get(variable, "")
    if not token:
        return _refuse(f"{variable}: environment variable is not set or is empty")
    username = DEFAULT_USERNAME
    if username_var is not None:
        username = os.environ.get(username_var, "")
        if not username:
            return _refuse(f"{username_var}: environment variable is not set or is empty")
    sys.stdout.write(f"username={username}\npassword={token}\n\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
