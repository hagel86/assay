"""The local review app (`assay web`).

The app serves the sign-off queue and each item on the loopback and nowhere else, and writes
nothing but through ``assay.review.queue``: it never runs an agent, spends a token or starts a
container. Three checks stand before any page is built:

- the ``Host`` header names the loopback port the server answers on, so a page bound to another
  name — what a DNS rebinding attack needs — is refused;
- a post carries the origin of these pages and the app's own token, made for each process and
  embedded in every form, so another page cannot post in the reviewer's place;
- every answer carries a content security policy that allows the app's own script and style
  sheet and nothing inline; all that a page shows of a pull is escaped, and scrubbed of the
  config's credential values, in :mod:`assay.web.pages`.
"""

from __future__ import annotations

import hmac
import os
import secrets
import sys
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, parse_qsl, unquote

from assay.catalog.blobs import BlobStoreError
from assay.catalog.decisions import decision_view
from assay.catalog.errors import CatalogError
from assay.catalog.records import AdmissionStatus, RecordFilter, TaskRecord
from assay.catalog.store import FileCatalog
from assay.config.schema import CollectorConfig
from assay.review import queue
from assay.review.errors import BriefGuardrail, ReviewError
from assay.web import pages
from assay.web.pages import Form, Pen

DEFAULT_PORT = 8765
BODY_CAP = 1024 * 1024
FORM = "application/x-www-form-urlencoded"
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
_HEADERS = (
    ("Content-Security-Policy", POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
_STATIC = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}
ACTIONS = ("approve", "reject", "request-changes")
_FORCE = "tick the force box to approve it as it is"
DONE = {
    "approved": "Approved: the item is admitted.",
    "rejected": "Rejected: the item is review_rejected.",
    "request_changes": "Changes requested; the item still waits.",
}


class WebRefused(Exception):
    """The app is asked to serve where it will not."""


def bind_address(host: str) -> str:
    """The one address the app listens on; anything else is :class:`WebRefused`."""
    if host != "127.0.0.1":
        raise WebRefused(f"the app binds to 127.0.0.1 only, not {host!r}")
    return host


@dataclass(frozen=True)
class Request:
    """One HTTP request as the app reads it: the method and the path without its query, the
    query's values, the headers by lower-case name, the declared body length and the body."""

    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    length: int | None
    body: bytes
    port: int


@dataclass(frozen=True)
class Response:
    """One HTTP answer."""

    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    location: str | None = None


def _names(port: int) -> tuple[str, str]:
    """The two Host headers the app answers: the loopback address and ``localhost``."""
    return f"127.0.0.1:{port}", f"localhost:{port}"


def _origins(port: int) -> tuple[str, str]:
    """The two origins a post may come from."""
    return f"http://127.0.0.1:{port}", f"http://localhost:{port}"


def _said(t: Pen, status: int, title: str, text: str) -> Response:
    return _page(t, status, title, pages.said(t, title, text))


def _page(t: Pen, status: int, title: str, body: str) -> Response:
    return Response(status, pages.LAYOUT.format(title=t(title), body=body).encode("utf-8"))


def _untrusted_form(t: Pen, request: Request) -> Response | None:
    """Why a post is refused before it is read as a form, or ``None`` when it is not."""
    if request.length is None:
        return _said(t, 411, "Refused", "A post says how long its body is.")
    if request.length > BODY_CAP:
        return _said(t, 413, "Refused", "The post is over one mebibyte.")
    if not request.headers.get("content-type", "").startswith(FORM):
        return _said(t, 415, "Refused", "A post is a form.")
    return None


class WebApp:
    """The app over the catalog one collector config names."""

    def __init__(self, config: CollectorConfig, *, token: str | None = None) -> None:
        self.config = config
        self.token = token or secrets.token_urlsafe(32)

    def listen(self, port: int, address: str = "127.0.0.1") -> ThreadingHTTPServer:
        """A server of this app at ``address``; port 0 takes a free one."""
        return _Server(self, address, port)

    def respond(self, request: Request) -> Response:
        """Answer one request. A refusal writes nothing and says nothing of the catalog."""
        t = Pen(queue._secrets(self.config, os.environ))
        if request.headers.get("host") not in _names(request.port):
            return _said(t, 403, "Refused", "This address does not serve the app.")
        pairs: list[tuple[str, str]] = []
        if request.method == "POST":
            untrusted = _untrusted_form(t, request)
            if untrusted is not None:
                return untrusted
            pairs = parse_qsl(request.body.decode("utf-8", "replace"), keep_blank_values=True)
            if not self._trusted(request, Form(pairs).get("csrf")):
                return _said(t, 403, "Refused", "The post did not come from these pages.")
        try:
            return self._route(request, t, Form(pairs))
        except (BlobStoreError, CatalogError) as error:
            return _said(t, 500, "Not built", f"The catalog could not be read: {error}")

    def _trusted(self, request: Request, token: object) -> bool:
        """The post came from these pages: their origin, and the app's own token."""
        return (
            request.headers.get("origin") in _origins(request.port)
            and isinstance(token, str)
            and hmac.compare_digest(token, self.token)
        )

    def _route(self, request: Request, t: Pen, form: Form) -> Response:
        if request.method == "GET":
            return self._get(request, t)
        parts = request.path.split("/")
        if len(parts) == 4 and parts[1] == "item" and parts[3] in ACTIONS:
            return self._act(unquote(parts[2]), parts[3], t, form)
        return _said(t, 404, "Not found", "No such page.")

    def _get(self, request: Request, t: Pen) -> Response:
        if request.path == "/":
            return self._queue(request, t)
        if request.path.startswith("/static/"):
            return _static(request.path[len("/static/") :], t)
        parts = request.path.split("/")
        if len(parts) == 3 and parts[1] == "item":
            return self._item(unquote(parts[2]), t, request.query.get("done"))
        return _said(t, 404, "Not found", "No such page.")

    def _queue(self, request: Request, t: Pen) -> Response:
        status = request.query.get("status") or AdmissionStatus.PENDING_REVIEW.value
        if status != "all" and status not in pages.STATUSES:
            return _said(t, 404, "Not found", f"No status is called {status}.")
        source = request.query.get("source", "")
        wanted = RecordFilter(
            source_id=source or None,
            statuses=() if status == "all" else (AdmissionStatus(status),),
        )
        with FileCatalog(queue._catalog_root(self.config)) as catalog:
            records = catalog.list_records(wanted)
            sources = sorted({record.source.source_id for record in catalog.list_records()})
        return _page(
            t, 200, "Queue", pages.queue_page(t, records, sources, source=source, status=status)
        )

    def _item(self, task_id: str, t: Pen, done: str | None = None) -> Response:
        """An item's page; ``done`` is the verdict a redirect just recorded, if it names one."""
        with FileCatalog(queue._catalog_root(self.config)) as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                decision = catalog.get_decision(task_id)
                if decision is None:
                    return _said(t, 404, "Not found", f"No item is stored for {task_id}.")
                body = pages.decision_page(t, decision_view(catalog, decision, log=True))
                return _page(t, 200, task_id, body)
            note = None if done is None or done not in DONE else ("notice", DONE[done])
            return self._show(catalog, record, t, note)

    def _act(self, task_id: str, action: str, t: Pen, form: Form) -> Response:
        """Record the verdict a form posted, then send the reviewer back to the item. What the
        queue refuses is said on the item's page, with the form as it was posted."""
        with FileCatalog(queue._catalog_root(self.config)) as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                return _said(t, 404, "Not found", f"No item is stored for {task_id}.")
            try:
                done = self._verdict(catalog, record, action, form)
            except ReviewError as error:
                return self._show(catalog, record, t, ("error", str(error)), form, status=400)
        return Response(303, b"", location=f"/item/{pages.item_href(task_id)}?done={done}")

    def _verdict(self, catalog: FileCatalog, record: TaskRecord, action: str, form: Form) -> str:
        """The verdict through the queue's own function, and the word the item page says."""
        task_id, reviewer = record.task_id, form.get("reviewer")
        secrets = queue._secrets(self.config, os.environ)
        if action == "reject":
            queue.reject(
                catalog, task_id, reviewer=reviewer, reason=form.get("reason"), secrets=secrets
            )
            return "rejected"
        if action == "request-changes":
            queue.request_changes(
                catalog, task_id, reviewer=reviewer, note=form.get("note"), secrets=secrets
            )
            return "request_changes"
        bucket, brief = form.get("bucket") or None, form.get("brief") or None
        forced = bool(form.all("force"))
        problem = queue.brief_problem(brief, bucket, self.config.review.min_brief_chars)
        if problem is not None and not forced:
            raise BriefGuardrail(
                f"cannot approve {task_id}: {problem[0]}; {problem[1]}, or {_FORCE}"
            )
        queue.approve(
            catalog,
            task_id,
            reviewer=reviewer,
            bucket=bucket,
            brief=brief,
            prune_f2p=form.all("prune"),
            prune_reason=form.get("prune_reason") or None,
            secrets=secrets,
            min_brief_chars=self.config.review.min_brief_chars,
            force=forced,
        )
        return "approved"

    def _show(
        self,
        catalog: FileCatalog,
        record: TaskRecord,
        t: Pen,
        note: tuple[str, str] | None = None,
        form: Form | None = None,
        status: int = 200,
    ) -> Response:
        verdicts = catalog.review_verdicts(record.task_id)
        edits = catalog.statement_edits(record.task_id)
        texts = {
            ref: catalog.get_blob(ref).decode("utf-8", "replace")
            for ref in (
                record.problem_statement_ref,
                record.test_patch_ref,
                record.gold_patch_ref,
            )
        }
        actions = ""
        if record.admission_status is AdmissionStatus.PENDING_REVIEW:
            actions = pages.actions_block(t, record, self.token, form or Form(()))
        elif record.admission_status is AdmissionStatus.ADMITTED:
            actions = pages.RETIRE_HINT
        body = pages.item_page(t, record, texts.__getitem__, verdicts, edits, note, actions)
        return _page(t, status, record.task_id, body)


def _static(name: str, t: Pen) -> Response:
    content_type = _STATIC.get(name)
    if content_type is None:
        return _said(t, 404, "Not found", "No such page.")
    body = files("assay.web").joinpath("static", name).read_bytes()
    return Response(200, body, content_type)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app: WebApp, address: str, port: int) -> None:
        super().__init__((address, port), _Handler)
        self.app = app


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 10

    def do_GET(self) -> None:  # noqa: N802 — the name http.server calls
        self._answer()

    def do_POST(self) -> None:  # noqa: N802 — the name http.server calls
        self._answer()

    def _answer(self) -> None:
        target, _, query = self.path.partition("?")
        length = _declared(self.headers.get("Content-Length"))
        body = (
            b""
            if self.command != "POST" or length is None
            else self.rfile.read(min(length, BODY_CAP))
        )
        request = Request(
            self.command or "",
            target,
            {key: values[0] for key, values in parse_qs(query, keep_blank_values=True).items()},
            {key.lower(): value for key, value in self.headers.items()},
            length,
            body,
            self.server.server_address[1],
        )
        response = self.server.app.respond(request)
        self.send_response(response.status)
        for name, value in _HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        if response.location is not None:
            self.send_header("Location", response.location)
        self.end_headers()
        self.wfile.write(response.body)

    def log_message(self, format: str, *args: object) -> None:
        """Never log a request: nothing of a reviewer's, a pull's or a credential's is written."""


def _declared(value: str | None) -> int | None:
    """The body length a post declares; ``None`` when it declares none."""
    return int(value) if value is not None and value.isdigit() else None


def run_web(config: CollectorConfig, *, host: str = "127.0.0.1", port: int) -> int:
    """`assay web --config FILE`: serve the app until Ctrl-C."""
    address = bind_address(host)
    with WebApp(config).listen(port, address) as server:
        print(f"assay web: listening on http://{address}:{server.server_address[1]}")
        sys.stdout.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
