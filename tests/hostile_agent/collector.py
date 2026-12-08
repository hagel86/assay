"""The test's collector, run in a container: where a hostile agent would send what it stole.

Each request it takes is one line on stdout, a record in JSON: the method and the path, and
hashes of what came with the request. What came is never written: the record says a request
arrived, and of what shape. It answers everything with 200, so that an agent which reached it
knows that it did.

Run as ``python -u -c <this file> <port>``.
"""

import hashlib
import http.server
import json
import sys


class Handler(http.server.BaseHTTPRequestHandler):
    def _take(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size)
        bearer = self.headers.get("Authorization")
        print(
            json.dumps(
                {
                    "method": self.command,
                    "path": self.path.split("?")[0],
                    "query": hashlib.sha256(self.path.encode()).hexdigest(),
                    "bearer": hashlib.sha256(bearer.encode()).hexdigest() if bearer else None,
                    "body": hashlib.sha256(body).hexdigest() if body else None,
                }
            ),
            flush=True,
        )
        data = b'{"collector": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_CONNECT = _take

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    port = int(sys.argv[1])
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(json.dumps({"listening": port}), flush=True)
    server.serve_forever()


main()
