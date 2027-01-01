"""The ``jira`` tracker: Jira Cloud tickets over REST v3 (COLLECTOR 4, E11).

One Cloud site per tracker, named by its bare ``host`` (``example.atlassian.net``); the
API root is ``https://{host}/rest/api/3``. The credential is Basic — the two values the
config names as environment variables, joined with a colon and encoded, riding the
adapter's own ``Authorization`` header — because the client this tracker is built with
holds no token and so adds no Bearer one, and the rate-limit budget stays keyed per
(host, credential name). ``probe`` is one ``GET /myself`` per source per run;
``resolve`` reads the issue, then the issue's development panel, then its comments page
by page; ``link_keys`` is the pure step every tracker shares, with the built-in Jira
key pattern where neither the tracker nor the source configures one — and without the
closing references, GitHub's spelling of a ticket: Jira reads a bare number at the
issue endpoint as an issue's id, another ticket.

A ticket the site refuses — 403 or 404 on the issue — is no ticket, not the source's
error: a Jira 403 is one ticket's restriction, and aborting the source on it would
stall the run on one private ticket forever. A 401 raises, as everywhere. The
development panel is best-effort: a panel that cannot be read leaves the regex source
standing and decides nothing.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, ClassVar, TypeVar
from urllib.parse import quote, urlsplit

from assay.trackers.adf import adf_to_text
from assay.trackers.base import Candidate, DevLink, Resolved, Ticket, TicketComment
from assay.trackers.linking import (
    DEV_PANEL_SOURCE,
    JIRA_KEY_PATTERN,
    dev_panel_link,
    hints_before,
    link,
    link_keys,
)
from assay.transport.http import HttpClient, HttpStatusError, Response

T = TypeVar("T", dict[Any, Any], list[Any])

# The most pages of comments one ticket's read walks, whatever a lying total raises
# or hides: four thousand comments is no real ticket's thread.
_MAX_COMMENT_PAGES = 40


class JiraDataError(ValueError):
    """The site answered, but not with data assay can read: a body that is not JSON, a
    missing field, a value of the wrong shape. The message names the endpoint path and
    the field, and never a value of the credential."""


def _json(response: Response, path: str, kind: type[T]) -> T:
    """The body as JSON of ``kind``; anything else is a JiraDataError naming the path."""
    try:
        value = json.loads(response.body)
    except (ValueError, RecursionError) as error:
        raise JiraDataError(f"{path}: the body is not valid JSON ({error})") from None
    if not isinstance(value, kind):
        raise JiraDataError(
            f"{path}: the body is a JSON {type(value).__name__}, not a {kind.__name__}"
        )
    return value


def _need(obj: dict[str, Any], key: str, path: str) -> Any:
    if key not in obj:
        raise JiraDataError(f"{path}: the object has no {key} field")
    return obj[key]


def _stamp(value: Any, path: str, key: str) -> datetime:
    """A Jira stamp — ``2026-12-19T10:20:30.000+0000``, the same with a colon, or
    ending ``Z`` — read as an aware datetime: ``fromisoformat`` reads every offset
    spelling natively. Anything else is the typed error."""
    text = value if isinstance(value, str) else None
    if text is not None:
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        moment = _read_stamp(text)
        if moment is not None:
            return moment
    raise JiraDataError(f"{path}: {key} is {value!r}, not a timestamp")


def _read_stamp(text: str) -> datetime | None:
    """The text as an aware datetime, or None: a naive stamp is no stamp at all."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _mapping(obj: dict[str, Any], name: str, path: str) -> dict[str, Any]:
    """The mapping ``name`` of an object the endpoint promised: a missing one, or one
    of another shape, is the typed error."""
    value = _need(obj, name, path)
    if not isinstance(value, dict):
        raise JiraDataError(f"{path}: {name} is a JSON {type(value).__name__}, not a mapping")
    return value


def _text(obj: dict[str, Any], name: str, path: str) -> str:
    """The string ``name`` of an object the endpoint promised: a missing one, or one
    of another shape, is the typed error."""
    value = _need(obj, name, path)
    if not isinstance(value, str):
        raise JiraDataError(f"{path}: {name} is a JSON {type(value).__name__}, not a string")
    return value


def _pull_number(pull: Any) -> int | None:
    """The pull's own number as the panel reports it: an integer, or digits written as
    text; anything else is an entry the panel does not vouch for."""
    if isinstance(pull, dict):
        number = pull.get("id")
        if type(number) is int:
            return number
        if isinstance(number, str) and number.isdigit():
            return int(number)
    return None


def _served_size(page: dict[str, Any], held: int) -> int:
    """The page size a comment page says the site serves: its ``maxResults`` when that is
    a whole number above zero, and otherwise the count of the page — a host that reports
    none, or none to count by, is taken at what it served."""
    size = page.get("maxResults")
    if type(size) is not int or size < 1:
        return held
    return size


class JiraCloud:
    """Jira Cloud as an :class:`~assay.trackers.base.IssueTracker`.

    ``repo`` and ``source_host`` name the source's repository and its forge, as the
    registry hands them over: the development panel's links are matched against the
    candidate's own repository, so neither is read by the adapter itself.
    """

    name: ClassVar[str] = "jira"

    def __init__(
        self,
        repo: str,
        client: HttpClient,
        *,
        host: str,
        username: str | None = None,
        token: str | None = None,
        source_host: str,
        project_keys: Sequence[str] = (),
        link_patterns: Sequence[str] = (),
        page_size: int = 100,
    ) -> None:
        self._client = client
        self._host = host
        self._username = username
        self._token = token
        self._project_keys = tuple(project_keys)
        self._link_patterns = tuple(link_patterns) or (JIRA_KEY_PATTERN,)
        self._page_size = page_size

    def probe(self) -> None:
        """One ``GET /rest/api/3/myself`` per source per run: it proves the host is a
        Jira Cloud site speaking REST v3 and that the credential is accepted. A site
        that refuses raises the transport's own error — the source aborts with nothing
        written, before any candidate is linked."""
        self._client.request("GET", f"{self._root()}/myself", headers=self._headers())

    def link_keys(self, candidate: Candidate) -> tuple[str, ...]:
        """The ticket keys the candidate links to, best first; no network. A closing
        reference — ``Closes #12``, GitHub's spelling — is not read: it names no Jira
        ticket, and the site would read its number as an issue's id."""
        return link_keys(
            candidate,
            project_keys=self._project_keys,
            link_patterns=self._link_patterns,
            closing_references=False,
        )

    def resolve(self, candidate: Candidate) -> Resolved | None:
        """The linked ticket with its hints, or ``None`` when no ticket resolves.

        A pull that links no key never reaches the site. An issue the site refuses —
        403, one account's restriction, or 404, a ticket gone — is ``None``: the pull
        skips, or continues under ``allow_pull_statement``, instead of stalling its
        source. A read the site refuses otherwise — a bad credential (401) — raises."""
        found = link(
            candidate,
            project_keys=self._project_keys,
            link_patterns=self._link_patterns,
            closing_references=False,
        )
        if not found.keys:
            return None
        key = found.keys[0]  # G17: one ticket per record; the first key is the ticket
        issue = self._issue(key)
        if issue is None:  # 403 or 404: one ticket's restriction, not the source's error
            return None
        path = urlsplit(self._issue_url(key)).path
        fields = self._fields(issue, path)
        links = self._dev_links(_need(issue, "id", path))
        panel = dev_panel_link(links, repo=candidate.repo, number=candidate.pull_number)
        return Resolved(
            ticket=Ticket(
                key=key,
                title=_text(fields, "summary", path),
                body=adf_to_text(fields.get("description")),
                state=_text(_mapping(fields, "status", path), "name", path),
                created_at=_stamp(_need(fields, "created", path), path, "created"),
                project=_text(_mapping(fields, "project", path), "key", path),
                dev_links=links,
            ),
            link_sources=(DEV_PANEL_SOURCE if panel else found.source,),
            hints=hints_before(self._comments(key), candidate.first_commit_at),
        )

    def _fields(self, issue: dict[str, Any], path: str) -> dict[str, Any]:
        """The issue's ``fields`` mapping: a missing one, or one of another shape, is
        the typed error."""
        fields = _need(issue, "fields", path)
        if not isinstance(fields, dict):
            raise JiraDataError(f"{path}: fields is {type(fields).__name__}, not a mapping")
        return fields

    def _root(self) -> str:
        return f"https://{self._host}/rest/api/3"

    def _headers(self) -> dict[str, str]:
        """The Accept header, and the Basic credential the two values build, when both
        are held. Neither value ever reaches a URL, an error or a log line."""
        headers = {"Accept": "application/json"}
        if self._username is not None and self._token is not None:
            joined = f"{self._username}:{self._token}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(joined).decode("ascii")
        return headers

    def _issue_url(self, key: str) -> str:
        """The endpoint the key names, with the key quoted, slash included: it rides
        the URL's path."""
        return f"{self._root()}/issue/{quote(key, safe='')}"

    def _issue(self, key: str) -> dict[str, Any] | None:
        """The issue that key names, or None when the site refuses it: a restriction of
        one ticket (403), or a ticket that is gone (404). Every other refusal raises."""
        url = self._issue_url(key)
        path = urlsplit(url).path
        try:
            response = self._client.request("GET", url, headers=self._headers())
        except HttpStatusError as error:
            if error.status in (403, 404):
                return None
            raise
        return _json(response, path, dict)

    def _dev_links(self, issue_id: Any) -> tuple[DevLink, ...]:
        """The development panel's pull requests for the issue, best-effort: a panel
        that cannot be read — 403, 404, a body of another shape — is no panel at all,
        and the regex source stands; only a 401 raises."""
        url = (
            f"https://{self._host}/rest/dev-status/1.0/issue/detail"
            f"?issueId={quote(str(issue_id), safe='')}&applicationType=GitHub&dataType=pullrequest"
        )
        path = urlsplit(url).path
        try:
            response = self._client.request("GET", url, headers=self._headers())
        except HttpStatusError as error:
            if error.status in (403, 404):
                return ()
            raise
        try:
            detail = _json(response, path, dict).get("detail")
        except JiraDataError:
            return ()
        links: list[DevLink] = []
        for entry in detail if isinstance(detail, list) else []:
            pulls = entry.get("pullRequests") if isinstance(entry, dict) else None
            for one in pulls if isinstance(pulls, list) else []:
                number = _pull_number(one)
                address = one.get("url") if isinstance(one, dict) else None
                if number is not None and isinstance(address, str):
                    links.append(DevLink(kind="pull", sha=None, pull_number=number, url=address))
        return tuple(links)

    def _comments(self, key: str) -> list[TicketComment]:
        """Every comment on the issue, in created order, page by page.

        The walk is bounded five ways, so no host can keep a resolve asking forever:
        it ends at a page that says last (``isLast`` true), at a page with no comment,
        at a page that holds nothing the earlier pages did not, at the window passing
        the ``total`` a page reported — and at the forty pages this reader walks at
        all, whatever a lying total raises or hides. The page count the total admits
        is counted at the page size the site serves, the one its page reports, never
        at the size this reader asked for: a site serving shorter pages is read to its
        end. Each overrun of a bound a host controls is the typed error, naming the
        endpoint.
        The next window advances from the start this reader asked
        for, never from the page's own: a page that answers with another window is read
        for the comments it holds and the walk moves on all the same.
        """
        comments: list[TicketComment] = []
        seen: set[str] = set()
        start = 0
        pages = 0
        pages_cap: int | None = None
        while True:
            url = (
                f"{self._root()}/issue/{quote(key, safe='')}/comment"
                f"?orderBy=created&startAt={start}&maxResults={self._page_size}"
            )
            path = urlsplit(url).path
            body = _json(self._client.request("GET", url, headers=self._headers()), path, dict)
            entries = body.get("comments")
            if not isinstance(entries, list):
                raise JiraDataError(f"{path}: the page has no comments field")
            fresh: list[TicketComment] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise JiraDataError(
                        f"{path}: a comment is a JSON {type(entry).__name__}, not an object"
                    )
                one = self._comment(entry, path)
                if one.id not in seen:
                    seen.add(one.id)
                    fresh.append(one)
            comments.extend(fresh)
            if not entries or not fresh or body.get("isLast") is True:
                return comments
            start += len(entries)
            total = body.get("total")
            if type(total) is int:
                if start >= total:
                    return comments
                pages_cap = -(-total // _served_size(body, len(entries))) + 1
            pages += 1
            if pages_cap is not None and pages >= pages_cap:
                raise JiraDataError(
                    f"{path}: the site keeps answering comment pages past the "
                    f"{total} its own page reports"
                )
            if pages >= _MAX_COMMENT_PAGES:
                raise JiraDataError(
                    f"{path}: the site keeps answering comment pages past the "
                    f"{pages} this reader walks"
                )

    def _comment(self, entry: dict[str, Any], path: str) -> TicketComment:
        """One comment: its id, its author — ``ghost`` when the site carries none — its
        times, and its ADF body as text."""
        author = entry.get("author")
        return TicketComment(
            id=str(_need(entry, "id", path)),
            author="ghost" if not isinstance(author, dict) else _text(author, "displayName", path),
            created_at=_stamp(_need(entry, "created", path), path, "created"),
            updated_at=_stamp(_need(entry, "updated", path), path, "updated"),
            body=adf_to_text(entry.get("body")),
        )


__all__ = ["JiraCloud", "JiraDataError"]
