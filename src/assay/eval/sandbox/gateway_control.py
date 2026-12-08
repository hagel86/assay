"""How the harness talks to the control endpoint of a gateway container (EV14b).

The endpoint sits on the container's own loopback, so the harness cannot connect to it
from the host, and no port is opened to bring it within reach. Instead a short script is
run *in* the container, with ``docker exec``. It makes the one HTTP call and prints what
came back: the status on the first line, the body after it.

The token goes in on the script's stdin. It is in no argv, in no environment, and on no
disk.
"""

from __future__ import annotations

import json
from typing import Any

SCRIPT = """\
import sys, urllib.error, urllib.request
port, method, path, timeout = sys.argv[1:5]
data = sys.stdin.buffer.read()
request = urllib.request.Request(
    "http://127.0.0.1:" + port + path,
    data=data or None,
    method=method,
    headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
)
# No proxy, whatever the environment says: the endpoint is this container's own.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(request, timeout=float(timeout)) as response:
        status, body = response.status, response.read()
except urllib.error.HTTPError as error:
    status, body = error.code, error.read()
except OSError as error:
    sys.stderr.write("cannot reach the gateway's control endpoint: " + type(error).__name__ + "\\n")
    raise SystemExit(3)
sys.stdout.write(str(status) + "\\n")
sys.stdout.flush()
sys.stdout.buffer.write(body)
"""


class ControlError(Exception):
    """A control call that came back with nothing the harness can read."""


class ControlTimedOut(ControlError):
    """A control call that ran over its time box: it was killed before it came back. Of all
    the ways a call can come to nothing, the one worth making again, when it changes
    nothing on the gateway."""


def control_argv(
    container: str, port: int, method: str, *, path: str = "/session", timeout: float = 10.0
) -> list[str]:
    """The ``docker exec`` call that makes one request to a gateway container's endpoint."""
    return [
        "docker",
        "exec",
        "-i",
        container,
        "python",
        "-P",
        "-s",
        "-B",
        "-c",
        SCRIPT,
        str(port),
        method,
        path,
        str(timeout),
    ]


def control_stdin(body: object | None) -> str | None:
    """What the call reads on its stdin: the body of the request, or nothing for a GET."""
    return None if body is None else json.dumps(body)


def read_control(code: int | None, stdout: str, stderr: str) -> tuple[int, Any]:
    """What the script printed, as the HTTP status and the JSON that came with it.

    Only what the script prints on stdout is parsed, and only a script that finished is
    believed. Its stderr, which is the container's complaint, goes into the message when
    it failed; its stdout, which may hold a placeholder, never does.
    """
    status, _, body = stdout.partition("\n")
    if code is not None and code != 0:
        said = stderr.strip().split("\n")[0][:200]
        raise ControlError(
            f"the gateway's control call did not finish (exit {code}): {said or 'nothing said'}"
        )
    if code is None:
        raise ControlTimedOut("the gateway's control call went over its time box")
    if not status.isdigit():
        raise ControlError("the gateway's control call printed no status")
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        raise ControlError(
            "the gateway's control endpoint answered something that is not JSON"
        ) from None
    return int(status), parsed
