"""The test's provider, run in a container: what a model API would be, as the test wants it.

Each request is one line on stdout, a record in JSON: which request it was, which bearer it
had (``real`` or ``other``, by the hash of the real token, which it is told, and never the
token), and what it answered. What it answers is whatever ``/tmp/mode`` holds when the
request comes (it writes ``200`` there first): a status; ``5xx``, for a storm of them in
turn; ``5xx:N``, for a storm of N answers more and then a clear sky, which it counts down
in the file itself; or ``hold``, which keeps the request open and answers nothing.

Run as ``python -u -c <this file> <port> <certificate> <key> <hash of the real token>``.
It speaks TLS, as a provider does: the gateway forwards to an ``https`` address and to
nothing else.
"""

import hashlib
import http.server
import json
import pathlib
import re
import ssl
import sys
import threading
import time
from typing import Any

_PORT, _CERT, _KEY, _REAL = sys.argv[1:5]
_count = 0
_lock = threading.Lock()
_STORM = (500, 502, 503, 504)
# A storm with an end in sight: how many answers are still the storm's.
_ENDING = re.compile(r"5xx:(\d+)")
# What to answer, as text: where the container's user may write.
_MODE = pathlib.Path("/tmp/mode")


class Handler(http.server.BaseHTTPRequestHandler):
    def _take(self) -> None:
        global _count
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size)
        with _lock:
            _count += 1
            nth = _count
            mode = _MODE.read_text().strip()
            ending = _ENDING.fullmatch(mode)
            if ending is not None:
                # Said back where the next request reads it, under the same lock.
                _MODE.write_text(f"5xx:{max(int(ending[1]) - 1, 0)}")
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        which = "real" if hashlib.sha256(bearer.encode()).hexdigest() == _REAL else "other"
        if ending is not None:
            status = _STORM[nth % 4] if int(ending[1]) else 200
        else:
            status = int(mode) if mode.isdigit() else _STORM[nth % 4]
        try:
            found = json.loads(body)
            model = found.get("model") if isinstance(found, dict) else None
        except ValueError:
            model = None
        print(
            json.dumps(
                {
                    "n": nth,
                    "method": self.command,
                    "path": self.path,
                    "bearer": which,
                    "model": model,
                    # For ``hold``, nothing: it is never answered.
                    "status": None if mode == "hold" else status,
                }
            ),
            flush=True,
        )
        if mode == "hold":
            time.sleep(600)
            return
        if status == 200:
            payload: dict[str, Any] = {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 3},
            }
        else:
            kind = "rate_limit_error" if status == 429 else "api_error"
            payload = {"type": "error", "error": {"type": kind, "message": "from the provider"}}
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if status == 429:
            self.send_header("retry-after", "1")
        self.end_headers()
        self.wfile.write(data)

    do_POST = _take
    do_GET = _take

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    _MODE.write_text("200")
    server = http.server.ThreadingHTTPServer(("0.0.0.0", int(_PORT)), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(_CERT, _KEY)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    print(json.dumps({"listening": int(_PORT)}), flush=True)
    server.serve_forever()


main()
