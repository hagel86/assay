"""The local review app (`assay web`).

The app serves the sign-off queue and each item on the loopback and nowhere else, and writes
nothing but through ``assay.review.queue``: it never runs an agent, spends a token or starts a
container. Three checks stand before any page is built:

- the ``Host`` header names the loopback port the server answers on, so a page bound to another
  name — what a DNS rebinding attack needs — is refused;
- a post carries the origin of these pages and the app's own token, made for each process and
  embedded in every form, so another page cannot post in the reviewer's place;
- every answer carries a content security policy that allows the app's own script and style
  sheet, a connection to its own origin, and nothing inline; all that a page shows of a pull
  is escaped, and scrubbed of the config's credential values, in :mod:`assay.web.pages`.
"""

from __future__ import annotations

import difflib
import hmac
import os
import secrets
import socket
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, parse_qsl, unquote

from assay.catalog.blobs import BlobStoreError
from assay.catalog.decisions import decision_view
from assay.catalog.errors import CatalogError
from assay.catalog.records import AdmissionStatus, RecordFilter, StatementEdit, TaskRecord
from assay.catalog.store import FileCatalog
from assay.config.schema import CollectorConfig
from assay.eval.run import known_secrets
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig
from assay.review import queue
from assay.review.errors import BriefGuardrail, ReviewError
from assay.web import eval_pages, pages
from assay.web.pages import Form, Pen, Response

DEFAULT_PORT = 8765
BODY_CAP = 1024 * 1024
_LINGER = 1.0  # seconds of silence that end the wait for a body the app never read
FORM = "application/x-www-form-urlencoded"
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'; connect-src 'self'"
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
EVAL = "/eval"  # where the eval pages live, under a slash of their own
_READ_ONLY = "These pages are read-only: they answer a GET and nothing else."
_NO_EVAL = "No eval config was given: start the app with --eval-config FILE."
DONE = {
    "approved": "Approved: the item is admitted.",
    "rejected": "Rejected: the item is review_rejected.",
    "request_changes": "Changes requested; the item still waits.",
    "statement_saved": "Statement saved.",
    "statement_unchanged": "The statement is the same; nothing was written.",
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
    # Every value of each query name, in the order they came: a page asks for a list by it.
    lists: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def _is_eval(path: str) -> bool:
    """Whether ``path`` is one of the eval pages."""
    return path == EVAL or path.startswith(EVAL + "/")


def _names(port: int) -> tuple[str, str]:
    """The two Host headers the app answers: the loopback address and ``localhost``."""
    return f"127.0.0.1:{port}", f"localhost:{port}"


def _origins(port: int) -> tuple[str, str]:
    """The two origins a post may come from."""
    return f"http://127.0.0.1:{port}", f"http://localhost:{port}"


def _not_found(t: Pen, task_id: str) -> Response:
    return pages.said(t, 404, "Not found", f"No item is stored for {task_id}.")


def _untrusted_form(t: Pen, request: Request) -> Response | None:
    """Why a post is refused before it is read as a form, or ``None`` when it is not."""
    if request.length is None:
        return pages.said(t, 411, "Refused", "A post says how long its body is.")
    if request.length > BODY_CAP:
        return pages.said(t, 413, "Refused", "The post is over one mebibyte.")
    if not request.headers.get("content-type", "").startswith(FORM):
        return pages.said(t, 415, "Refused", "A post is a form.")
    return None


class WebApp:
    """The app over the catalog one collector config names; with an eval config, also over the
    eval runs of the catalog it names, read-only."""

    def __init__(
        self,
        config: CollectorConfig,
        *,
        token: str | None = None,
        eval_config: EvalConfig | None = None,
        eval_config_path: str | None = None,
    ) -> None:
        self.config = config
        self.token = token or secrets.token_urlsafe(32)
        self.eval_config = eval_config
        self.eval_config_path = eval_config_path  # the path it was given by, as it was given

    def listen(self, port: int, address: str = "127.0.0.1") -> ThreadingHTTPServer:
        """A server of this app at ``address``; port 0 takes a free one."""
        return _Server(self, address, port)

    @contextmanager
    def _open(self) -> Iterator[FileCatalog]:
        """The config's catalog, opened for one request."""
        with FileCatalog(queue._catalog_root(self.config)) as catalog:
            yield catalog

    def _credentials(self) -> tuple[str, ...]:
        """The config's resolved credential values, read as the review commands read them."""
        return queue._secrets(self.config, os.environ)

    def _eval_runs(self) -> str | None:
        """The path of the eval pages, for the nav of every page; ``None`` without an eval
        config, when there are none to go to."""
        return None if self.eval_config is None else f"{EVAL}/"

    def _pen(self, secrets: Sequence[str], path: str) -> Pen:
        """The pen every page of one request is written with, which knows the path asked for:
        the nav it writes marks the link to it."""
        return Pen(secrets, eval_runs=self._eval_runs(), current=path)

    def respond(self, request: Request) -> Response:
        """Answer one request. A refusal writes nothing and says nothing of the catalog."""
        t = self._pen(self._credentials(), request.path)
        if request.headers.get("host") not in _names(request.port):
            return pages.said(t, 403, "Refused", "This address does not serve the app.")
        if _is_eval(request.path):
            return self._eval(request)
        pairs: list[tuple[str, str]] = []
        if request.method == "POST":
            untrusted = _untrusted_form(t, request)
            if untrusted is not None:
                return untrusted
            pairs = parse_qsl(request.body.decode("utf-8", "replace"), keep_blank_values=True)
            if not self._trusted(request, Form(pairs).get("csrf")):
                return pages.said(t, 403, "Refused", "The post did not come from these pages.")
        try:
            return self._route(request, t, Form(pairs))
        except (BlobStoreError, CatalogError) as error:
            return pages.said(t, 500, "Not built", f"The catalog could not be read: {error}")

    def _eval(self, request: Request) -> Response:
        """An eval page: read-only, so a GET and nothing else; no page without an eval config."""
        values = self._credentials()
        if self.eval_config is not None:
            values += known_secrets(self.eval_config)
        t = self._pen(values, request.path)
        if request.method != "GET":
            return pages.said(t, 405, "Read-only", _READ_ONLY, allow="GET")
        if self.eval_config is None:
            return pages.said(t, 404, "Not found", _NO_EVAL)
        asked = (request.path, request.lists)
        try:
            with FileCatalog(self.eval_config.catalog_path()) as catalog:
                return eval_pages.answer(
                    EvalStore(catalog),
                    catalog,
                    self.eval_config,
                    asked,
                    t,
                    config_path=self.eval_config_path,
                )
        except (BlobStoreError, CatalogError) as error:
            return pages.said(t, 500, "Not built", f"The eval catalog could not be read: {error}")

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
        if len(parts) == 4 and parts[1] == "item" and parts[3] in (*ACTIONS, "statement"):
            return self._act(unquote(parts[2]), parts[3], t, form)
        if len(parts) == 5 and parts[1] == "item" and parts[3:] == ["statement", "preview"]:
            return self._preview(unquote(parts[2]), form)
        return pages.said(t, 404, "Not found", "No such page.")

    def _get(self, request: Request, t: Pen) -> Response:
        if request.path == "/":
            return self._queue(request, t)
        if request.path.startswith("/static/"):
            return _static(request.path[len("/static/") :], t)
        parts = request.path.split("/")
        if len(parts) == 3 and parts[1] == "item":
            return self._item(unquote(parts[2]), t, request.query.get("done"))
        if len(parts) == 5 and parts[1] == "item" and parts[3] == "statement":
            return self._statement(unquote(parts[2]), unquote(parts[4]), t)
        return pages.said(t, 404, "Not found", "No such page.")

    def _queue(self, request: Request, t: Pen) -> Response:
        status = request.query.get("status") or AdmissionStatus.PENDING_REVIEW.value
        if status != "all" and status not in pages.STATUSES:
            return pages.said(t, 404, "Not found", f"No status is called {status}.")
        source = request.query.get("source", "")
        wanted = RecordFilter(
            source_id=source or None,
            statuses=() if status == "all" else (AdmissionStatus(status),),
        )
        with self._open() as catalog:
            records = catalog.list_records(wanted)
            every = catalog.list_records()
            sources = sorted({record.source.source_id for record in every})
        return pages.page(
            t,
            200,
            "Queue",
            pages.queue_page(
                t,
                records,
                sources,
                source=source,
                status=status,
                chips=pages.status_chips(
                    t, [record.admission_status.value for record in every], status
                ),
            ),
        )

    def _item(self, task_id: str, t: Pen, done: str | None = None) -> Response:
        """An item's page; ``done`` is the verdict a redirect just recorded, if it names one."""
        with self._open() as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                decision = catalog.get_decision(task_id)
                if decision is None:
                    return _not_found(t, task_id)
                body = pages.decision_page(t, decision_view(catalog, decision, log=True))
                return pages.page(t, 200, task_id, body)
            note = None if done is None or done not in DONE else ("notice", DONE[done])
            return self._show(catalog, record, t, note)

    def _act(self, task_id: str, action: str, t: Pen, form: Form) -> Response:
        """Record the verdict or the statement edit a form posted, then send the reviewer back
        to the item. What the queue refuses is said on the item's page, with the form as it
        was posted."""
        with self._open() as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                return _not_found(t, task_id)
            try:
                if action == "statement":
                    done = self._edit(catalog, record, form)
                else:
                    done = self._verdict(catalog, record, action, form)
            except ReviewError as error:
                return self._show(catalog, record, t, ("error", str(error)), form, status=400)
        return Response(303, b"", location=f"/item/{pages.item_href(task_id)}?done={done}")

    def _edit(self, catalog: FileCatalog, record: TaskRecord, form: Form) -> str:
        """The statement edit through the queue's own function, and the word the page says."""
        moved = queue.edit_statement(
            catalog,
            record.task_id,
            reviewer=form.get("reviewer"),
            text=form.get("text"),
            reason=form.get("reason"),
            secrets=self._credentials(),
        )
        saved = moved.problem_statement_ref != record.problem_statement_ref
        return "statement_saved" if saved else "statement_unchanged"

    def _preview(self, task_id: str, form: Form) -> Response:
        """What a draft would make, as one JSON object: its diff against the statement, where it
        shows the fix — a hint — and the flags and severity the item would then carry. Nothing
        is stored."""
        with self._open() as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                return pages.json_answer(404, {"error": f"No item is stored for {task_id}."})
            try:
                statement, moved = queue.reread_statement(
                    catalog,
                    task_id,
                    form.get("text"),
                    secrets=self._credentials(),
                )
            except ReviewError as error:
                return pages.json_answer(400, {"error": str(error)})
            current = catalog.get_blob(record.problem_statement_ref).decode("utf-8", "replace")
        return pages.json_answer(
            200,
            {
                "diff": _diff(current, statement),
                "diff_lines": _lines(current, statement),
                "hints": [
                    {"kind": one.kind, "detail": one.detail} for one in moved.statement_leaks
                ],
                "flags": list(moved.gates.leak_flags),
                "note": pages.HINT,
                "severity": queue.item_severity(moved),
            },
        )

    def _statement(self, task_id: str, ref: str, t: Pen) -> Response:
        """One text of an item's statement history; a ref the history does not name is no page."""
        with self._open() as catalog:
            record = catalog.get_record(task_id)
            if record is None:
                return _not_found(t, task_id)
            said = _version(record, catalog.statement_edits(task_id), ref)
            if said is None:
                return pages.said(t, 404, "Not found", f"No statement of {task_id} is named {ref}.")
            text = catalog.get_blob(ref).decode("utf-8", "replace")
        return pages.page(t, 200, task_id, pages.version_page(t, task_id, said, text))

    def _verdict(self, catalog: FileCatalog, record: TaskRecord, action: str, form: Form) -> str:
        """The verdict through the queue's own function, and the word the item page says."""
        task_id, reviewer = record.task_id, form.get("reviewer")
        secrets = self._credentials()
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
        # the way on: the first pending item whose task id sorts after this one, as the
        # catalog lists them in that order, and where there is none, the first other one
        pending = catalog.list_records(RecordFilter(statuses=(AdmissionStatus.PENDING_REVIEW,)))
        after = [one.task_id for one in pending if one.task_id > record.task_id]
        nxt = (
            after[0]
            if after
            else next((one.task_id for one in pending if one.task_id != record.task_id), "")
        )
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
            typed = form or Form(())
            actions = pages.actions_block(t, record, self.token, typed)
            actions += pages.editor_block(
                t,
                record,
                self.token,
                texts[record.problem_statement_ref],
                typed,
            )
        elif record.admission_status is AdmissionStatus.ADMITTED:
            actions = pages.RETIRE_HINT
        body = pages.item_page(
            t, record, texts.__getitem__, verdicts, edits, note, actions, nxt=nxt
        )
        return pages.page(t, status, record.task_id, body)


def _unified(current: str, draft: str) -> Iterator[str]:
    """The draft against the statement as it stands, as ``diff -u`` writes it: one string
    per line, a line that ends without a line break written without one."""
    return difflib.unified_diff(
        current.splitlines(keepends=True),
        draft.splitlines(keepends=True),
        fromfile="statement",
        tofile="draft",
    )


def _diff(current: str, draft: str) -> str:
    """The draft against the statement as it stands, as ``diff -u`` writes it."""
    return "".join(_unified(current, draft))


_KINDS = {" ": "context", "@": "hunk", "+": "add", "-": "del"}


def _lines(current: str, draft: str) -> list[dict[str, str]]:
    """``_diff`` of the same two texts, one line at a time: each with its kind — ``header``
    for the two lines that name the files, ``hunk`` for a hunk's, ``add`` for a line the
    draft adds, ``del`` for one it drops and ``context`` for one both share — and its text,
    the diff's marker included and its line break not. The kind is read off the marker the
    diff writes, so a line whose own text begins with any of them is still read right."""
    lines = []
    for number, line in enumerate(_unified(current, draft)):
        kind = "header" if number < 2 else _KINDS[line[:1]]
        lines.append({"kind": kind, "text": line[:-1] if line.endswith("\n") else line})
    return lines


def _version(record: TaskRecord, edits: Sequence[StatementEdit], ref: str) -> str | None:
    """What ``ref`` is in an item's statement history — the text before an edit, after one, or
    the statement as it stands — or ``None`` when the history does not name it."""
    before = [number for number, one in enumerate(edits, start=1) if one.old_ref == ref]
    after = [number for number, one in enumerate(edits, start=1) if one.new_ref == ref]
    if ref == record.problem_statement_ref:
        return "the statement as it stands" + "".join(f", after edit {n}" for n in after)
    if not before and not after:
        return None
    places = [f"after edit {n}" for n in after] + [f"before edit {n}" for n in before]
    return "the text " + ", ".join(places)


def _static(name: str, t: Pen) -> Response:
    content_type = _STATIC.get(name)
    if content_type is None:
        return pages.said(t, 404, "Not found", "No such page.")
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
        # a body is read only as a post's, within the cap: one over the cap is refused unread,
        # as it may never finish arriving, and a get's is never the app's
        read = self.command == "POST" and length is not None and length <= BODY_CAP
        body = self.rfile.read(length) if read else b""
        query_values = parse_qs(query, keep_blank_values=True)
        request = Request(
            self.command or "",
            target,
            {key: found[0] for key, found in query_values.items()},
            {key.lower(): value for key, value in self.headers.items()},
            length,
            body,
            self.server.server_address[1],
            {key: tuple(found) for key, found in query_values.items()},
        )
        response = self.server.app.respond(request)
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        if response.location is not None:
            self.send_header("Location", response.location)
        if response.allow is not None:
            self.send_header("Allow", response.allow)
        self.end_headers()
        self.wfile.write(response.body)
        if length is not None and not read:
            # what was not read may still be arriving: the client is let finish before the
            # connection closes, or the close would reset it at the client's end first
            self._linger()

    def _linger(self) -> None:
        """Let the client finish a body the app never read, before the connection closes:
        closed over it, the connection is reset at the client's end, and the answer with it.
        The end of the answer is signed first, so a client is not kept waiting for it, and a
        client that falls silent for a second is let go."""
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(_LINGER)
            while self.rfile.read1():
                pass
        except OSError:
            pass

    def end_headers(self) -> None:
        """Every answer carries the app's headers, the server's own refusals included."""
        for name, value in _HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format: str, *args: object) -> None:
        """Never log a request: nothing of a reviewer's, a pull's or a credential's is written."""


def _declared(value: str | None) -> int | None:
    """The body length a post declares; ``None`` when it declares none. A number with more
    digits than the cap has is over the cap whatever its digits are, and is answered so without
    being read as a number: ``int`` refuses a long one."""
    if value is None or not (value.isascii() and value.isdigit()):
        return None
    digits = value.lstrip("0")
    return BODY_CAP + 1 if len(digits) > len(str(BODY_CAP)) else int(digits or "0")


def run_web(
    config: CollectorConfig,
    *,
    host: str = "127.0.0.1",
    port: int,
    eval_config: EvalConfig | None = None,
    eval_config_path: str | None = None,
) -> int:
    """`assay web --config FILE [--eval-config FILE]`: serve the app until Ctrl-C. The eval
    config's path, as it was given, is kept for the plan page's command."""
    address = bind_address(host)
    with WebApp(config, eval_config=eval_config, eval_config_path=eval_config_path).listen(
        port, address
    ) as server:
        print(f"assay web: listening on http://{address}:{server.server_address[1]}")
        sys.stdout.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
