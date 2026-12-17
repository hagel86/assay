"""Every page the app serves, asked of the real server one by one.

What the app promises of its pages has to hold of each of them or of none: every answer
carries the content security policy, no page holds a style attribute, a ``<style>`` element,
an inline script or an event handler, and every page carries the same way back — the top nav
of the layout — instead of writing its own. So every page is asked for here, good ones and
refusals, with an eval config and without, and each promise is checked over the whole set.

Held over the same set: every table sits in a region a keyboard enters, named by the table's
caption; the nav says which page it is on and says it once; a notice is spoken as a status
and an error as an alert; and no crumb is a second way back. A site of another kind is walked
too — one whose every stored name is markup — so that no value reaches a page as markup.
"""

from __future__ import annotations

import html
import re
import socket
from collections.abc import Iterator
from html.parser import HTMLParser
from http.client import HTTPResponse
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from test_edit_statement import CLEAN, LEAKY, TASK_ID
from test_web_app import (
    ADMITTED,
    OTHER,
    REFUSED,
    TOKEN,
    TOKEN_ENV,
    Reply,
    Site,
    _declarations,
    _value,
    build,
    item,
    served,
    shown,
    stored,
)
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    DAY,
    HOSTILE,
    RUN,
    eval_runs,
    hostile_runs,
    review_app,
    trial_path,
    write_eval_config,
)

from assay.eval.config import load_eval_config
from assay.web.app import BODY_CAP, DONE, FORM, POLICY
from assay.web.pages import STATUSES

GONE = "github:acme/gone:1"  # no record, no decision
NAV = [("Review", "/")]  # the links every page's nav holds, as (text, href)
WITH_EVALS = [*NAV, ("Evals", "/eval/"), ("Compare", "/eval/compare")]
CATALOG = "catalog"


class Read(HTMLParser):
    """A page as a browser reads it: every tag with its attributes; the links its nav holds,
    each with its text and with what it says is current; the ``href`` of every link outside
    the nav; and the words of each table's caption."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.links: list[tuple[str, str | None]] = []
        # beside ``links``: what each nav link says is current, ``None`` where it says nothing
        self.marks: list[str | None] = []
        self.outside: list[str | None] = []  # the href of every link that is not in the nav
        self.captions: list[str] = []  # the words of each caption, in the order they come
        self._in_nav = False
        self._link: tuple[str, str | None] | None = None  # the link being read: text, href
        self._mark: str | None = None  # what the link being read says is current
        self._caption: str | None = None  # the words of the caption being read

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        self.tags.append((tag, attributes))
        self._in_nav = self._in_nav or tag == "nav"
        if tag == "a" and self._in_nav:
            self._link = ("", attributes.get("href"))
            self._mark = attributes.get("aria-current")
        elif tag == "a":
            self.outside.append(attributes.get("href"))
        elif tag == "caption":
            self._caption = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "nav":
            self._in_nav = False
        if tag == "a" and self._link is not None:
            self.links.append(self._link)
            self.marks.append(self._mark)
            self._link = None
        if tag == "caption" and self._caption is not None:
            self.captions.append(self._caption.strip())
            self._caption = None

    def handle_data(self, data: str) -> None:
        if self._link is not None:
            self._link = (self._link[0] + data.strip(), self._link[1])
        if self._caption is not None:
            self._caption += data


def read(text: str) -> Read:
    """``text``, a page, read to its end."""
    page = Read()
    page.feed(text)
    page.close()
    return page


def tables(text: str) -> list[tuple[dict[str, str | None], dict[str, str | None], str]]:
    """Each table of the page as its reader meets it: the attributes of the box it scrolls in,
    of its caption, and the caption's words. The box is the element just before the table and
    the caption the element just inside it; a page that puts anything else there is said so."""
    page = read(text)
    found = []
    for before, (tag, _), after in zip(page.tags, page.tags[1:], page.tags[2:], strict=False):
        if tag != "table":
            continue
        classes = (before[1].get("class") or "").split()
        assert before[0] == "div" and "table-wrap" in classes, ("not in a scroll box", before)
        assert after[0] == "caption", ("the table opens with", after)
        found.append((before[1], after[1]))
    assert len(page.captions) == len(found), (page.captions, len(found))
    return [
        (box, caption, words) for (box, caption), words in zip(found, page.captions, strict=True)
    ]


def nav_links(text: str) -> list[tuple[str, str | None]]:
    """The links the page's nav holds: the way back every page offers."""
    return read(text).links


def forbidden(text: str) -> list[str]:
    """What the page holds that the policy forbids: a style attribute, a ``<style>`` element,
    a script that is not the app's own file, an event handler. Text a page shows is not read
    as markup, as a browser does not read it."""
    found: list[str] = []
    for tag, attributes in read(text).tags:
        if tag == "style":
            found.append("a <style> element")
        if tag == "script" and attributes.get("src") != "/static/app.js":
            found.append("a script that is not the app's own file")
        for name in attributes:
            if name == "style":
                found.append(f"a style attribute on <{tag}>")
            if name.startswith("on"):
                found.append(f"a {name} handler on <{tag}>")
    return found


def raw(site: Site, request: bytes) -> Reply:
    """The server's answer to ``request``, written to the socket as it stands."""
    with socket.create_connection(site.address, timeout=10) as connection:
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        response = HTTPResponse(connection)
        response.begin()
        return Reply(
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read().decode("utf-8"),
        )


def pages(site: Site, catalog: Path) -> list[tuple[str, Reply]]:
    """Every answer the app gives at ``site``, each with what it was asked by: the queue, an
    item pending and admitted, a decision, the statement texts, every eval page, the refusals,
    the static files and the JSON. Nothing is written: every post is one the app refuses."""
    pending, admitted, refused = item(), item(ADMITTED), item(REFUSED)
    head = f"Host: 127.0.0.1:{site.port}\r\nOrigin: {site.origin}\r\nContent-Type: {FORM}\r\n"
    asked: list[tuple[str, Reply]] = []
    for path in (
        "/",
        "/?status=all",
        "/?status=no-such-status",
        "/?source=payments-core",
        pending,
        f"{pending}?done=approved",
        f"{pending}?done=no-such-word",
        item(OTHER),
        admitted,
        f"{admitted}?done=rejected",
        refused,
        item(GONE),
        f"{pending}/statement/not-a-ref",
        f"{item(GONE)}/statement/not-a-ref",
        "/no-such-page",
        "/item",
        "/static/app.css",
        "/static/app.js",
        "/static/other.js",
        "/static/../app.py",
        "/eval",
        "/eval/",
        f"/eval/run/{RUN}",
        f"/eval/run/{DAY}",
        "/eval/run/no-such-run",
        trial_path(),
        trial_path(RUN, ARM_B, OTHER),
        trial_path(RUN, ARM_A, "github:acme/gone:1"),
        f"/eval/run/no-such-run/trial/{ARM_A}/x/0",
        trial_path() + "x",
        "/eval/compare",
        f"/eval/compare?arm={RUN}:{ARM_A}",
        f"/eval/compare?arm={RUN}:{ARM_A}&arm={RUN}:{ARM_B}",
        "/eval/compare?arm=garbage&arm=also-garbage",
        "/eval/no-such-page",
    ):
        asked.append((path, site.get(path)))
    asked.append(("a foreign Host", site.get("/", host="evil.example")))
    asked.append(("a foreign Host on an eval page", site.get("/eval/", host="evil.example")))
    for path, form in (
        (f"{pending}/reject", {"reviewer": "hana", "reason": "  "}),
        (f"{pending}/approve", {"reviewer": "hana"}),
        (f"{pending}/statement", {"reviewer": "hana", "reason": "  ", "text": CLEAN}),
        (f"{item(GONE)}/reject", {"reviewer": "hana", "reason": "no item"}),
        (f"{pending}/no-such-action", {"reviewer": "hana"}),
        ("/", {"reviewer": "hana"}),
        ("/no-such-page", {"reviewer": "hana"}),
        ("/eval/", {}),
        (f"/eval/run/{RUN}", {}),
        (f"{pending}/statement/preview", {"text": LEAKY}),
        (f"{pending}/statement/preview", {"text": "  "}),
        (f"{item(ADMITTED)}/statement/preview", {"text": CLEAN}),
        ("/item/nope/statement/preview", {"text": CLEAN}),
    ):
        asked.append((f"post {path} {form}", site.post(path, form)))
    for path in (f"{pending}/reject", f"{pending}/approve", "/", "/eval/"):
        asked.append((f"post {path} from no origin", site.post(path, {"a": "b"}, origin="")))
        asked.append((f"post {path} with a wrong token", site.post(path, {"csrf": "no", "a": "b"})))
        asked.append(
            (
                f"post {path} as plain text",
                site.send("POST", path, form={"a": "b"}, headers={"Content-Type": "text/plain"}),
            )
        )
    for path in (f"{pending}/reject", f"{pending}/statement/preview", "/"):
        first = f"POST {path} HTTP/1.1\r\n{head}"
        asked.append((f"post {path} with no length", raw(site, (first + "\r\n").encode())))
        asked.append(
            (
                f"post {path} over the cap",
                raw(site, (first + f"Content-Length: {BODY_CAP + 1}\r\n\r\n").encode()),
            )
        )
    # the statement texts, by the links the item's page holds and by the record's own ref
    record = stored(catalog, TASK_ID)
    texts = re.findall(r'href="(/item/[^"]+/statement/[^"]+)"', site.get(pending).text)
    for path in [*texts, f"{pending}/statement/{record.problem_statement_ref}"]:
        asked.append((path, site.get(path)))
    return asked


@pytest.fixture
def evals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Site, Path]]:
    """The app with an eval config, over the catalog of ``test_web_app`` and the eval runs of
    ``test_web_eval_pages``: with it and its directory."""
    root = tmp_path / "evals"
    root.mkdir()
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    config = load_eval_config(write_eval_config(root))
    eval_runs(root / CATALOG, config)
    with served(review_app(root, config)) as running:
        yield running, root / CATALOG


@pytest.fixture
def plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Site, Path]]:
    """The app with no eval config, over the catalog of ``test_web_app``: with its directory."""
    root = tmp_path / "plain"
    root.mkdir()
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    with served(review_app(root, None)) as running:
        yield running, root / CATALOG


def html_pages(site: Site, catalog: Path) -> list[tuple[str, str]]:
    """Every HTML page among the answers, each with what it was asked by."""
    return [
        (asked_by, reply.text)
        for asked_by, reply in pages(site, catalog)
        if reply.headers.get("content-type", "").startswith("text/html")
    ]


def test_the_pages_asked_for_are_the_pages_the_app_serves(evals: tuple[Site, Path]) -> None:
    """The set is the whole app: each kind of page answers, and answers as it should."""
    site, catalog = evals
    answered = {asked_by: reply.status for asked_by, reply in pages(site, catalog)}
    for path, status in {
        "/": 200,
        item(): 200,
        item(ADMITTED): 200,
        item(REFUSED): 200,
        "/eval/": 200,
        f"/eval/run/{RUN}": 200,
        trial_path(): 200,
        "/eval/compare": 200,
        "/static/app.css": 200,
        "/static/app.js": 200,
        item(GONE): 404,
        f"{item()}/statement/not-a-ref": 404,
        "/no-such-page": 404,
        "/eval/run/no-such-run": 404,
        "/static/other.js": 404,
        "a foreign Host": 403,
        "a foreign Host on an eval page": 403,
        f"post {item()}/reject from no origin": 403,
        f"post {item()}/reject with a wrong token": 403,
        f"post {item()}/reject as plain text": 415,
        f"post {item()}/reject with no length": 411,
        f"post {item()}/reject over the cap": 413,
        f"post {item()}/reject {{'reviewer': 'hana', 'reason': '  '}}": 400,
        f"post {item()}/approve {{'reviewer': 'hana'}}": 400,
        "post /eval/ {}": 405,
        f"post {item()}/statement/preview {{'text': '  '}}": 400,
    }.items():
        assert answered[path] == status, path
    texts = [path for path in answered if "/statement/" in path and answered[path] == 200]
    assert len(texts) >= 3, texts  # the text before an edit, after it, and as it stands


# --- the way back ---------------------------------------------------------------------------------


def test_every_page_carries_the_same_way_back_and_writes_none_of_its_own(
    evals: tuple[Site, Path],
) -> None:
    for asked_by, page in html_pages(*evals):
        assert nav_links(page) == WITH_EVALS, asked_by
        # it opens the page, above the page's own body ...
        assert '</nav>\n<main id="main" tabindex="-1">\n' in page, asked_by
        # ... and is the one place a page says them: no page writes its own link beside it
        assert page.count('href="/eval/"') == 1, asked_by
        assert page.count('href="/"') == 1, asked_by


def test_without_an_eval_config_the_way_back_leads_to_the_queue_alone(
    plain: tuple[Site, Path],
) -> None:
    for asked_by, page in html_pages(*plain):
        assert nav_links(page) == NAV, asked_by
        assert 'href="/eval/"' not in page, asked_by


# --- what a page opens with -----------------------------------------------------------------------

SKIP = '<a class="skip" href="#main">Skip to content</a>\n'  # the first element of a body
MAIN = '<main id="main" tabindex="-1">\n'  # and where its link leads


def test_every_page_opens_with_skip_link(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    """The first element of every page's body is the skip link, before the nav and outside it:
    one press of Tab offers a reader the content. The link leads to the page's one ``main``,
    which a keyboard can land on. A page that refuses what was asked, and one the app could not
    build, open the same way."""
    asked = [
        (asked_by, reply)
        for site, catalog in (evals, plain)
        for asked_by, reply in pages(site, catalog)
    ]
    # the one page no walk asks for: an app that could not read its catalog
    root = evals[1].parent
    broken = root / "unreadable"
    broken.mkdir()
    (broken / "catalog.sqlite").write_bytes(b"not a database" * 100)
    config = load_eval_config(write_eval_config(root, catalog=broken))
    with served(review_app(root, config)) as unfit:
        asked.append(("a config whose catalog cannot be read", unfit.get("/eval/")))
    assert asked[-1][1].status == 500

    for asked_by, reply in asked:
        if not reply.headers.get("content-type", "").startswith("text/html"):
            continue
        body = reply.text.partition("<body>\n")[2]
        assert body.startswith(SKIP), asked_by
        assert body.count(MAIN) == 1, asked_by
        assert reply.text.count('id="main"') == 1, asked_by
        assert read(reply.text).outside[0] == "#main", asked_by  # no link of the nav


# --- nothing inline -------------------------------------------------------------------------------


def test_no_page_holds_a_style_a_style_element_an_inline_script_or_a_handler(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    for site, catalog in (evals, plain):
        for asked_by, page in html_pages(site, catalog):
            assert forbidden(page) == [], (asked_by, forbidden(page))


def test_every_answer_carries_the_content_security_policy_as_it_is_written(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    for site, catalog in (evals, plain):
        for asked_by, reply in pages(site, catalog):
            assert reply.headers.get("content-security-policy") == POLICY, asked_by
    assert POLICY == (
        "default-src 'none'; script-src 'self'; style-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'; connect-src 'self'"
    )
    # a method the server itself refuses carries it too: it is not the app's page to answer
    site = evals[0]
    refused = raw(site, f"FROB / HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n\r\n".encode())
    assert refused.status == 501
    assert refused.headers.get("content-security-policy") == POLICY


def test_the_scan_sees_what_a_browser_would_run_and_nothing_else() -> None:
    """The scan itself: each thing it forbids, and the two things that look like one and are
    not — the app's own script, and a value a page shows escaped."""
    assert forbidden('<p style="color: red">') == ["a style attribute on <p>"]
    assert forbidden("<style>p {}</style>") == ["a <style> element"]
    for script in ("<script>alert(1)</script>", '<script src="/elsewhere.js"></script>'):
        assert forbidden(script) == ["a script that is not the app's own file"]
    assert forbidden("<img src=x onerror=alert(1)>") == ["a onerror handler on <img>"]
    assert forbidden('<body onload="go()">') == ["a onload handler on <body>"]
    assert forbidden("<SCRIPT SRC=/x.js></SCRIPT>") == ["a script that is not the app's own file"]
    own = '<script src="/static/app.js" defer></script>'
    assert forbidden(own) == []
    assert (
        forbidden("<p>&lt;script&gt;x&lt;/script&gt; &lt;p onclick=&quot;x()&quot;&gt;</p>") == []
    )
    assert nav_links("<p>no nav here</p>") == []


# --- what a page holds of a table ----------------------------------------------------------------


def test_every_scrollable_table_is_a_labelled_focusable_region(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    """Every table sits in a box a keyboard can enter, and the box is named by the table's
    caption: who hears the page is told which table was reached before its cells."""
    site, catalog = evals
    compared = site.get(f"/eval/compare?arm={DAY}:{ARM_A}&arm={RUN}:{ARM_A}")
    assert compared.status == 200, compared.text[:200]
    asked = [
        *html_pages(site, catalog),
        *html_pages(*plain),
        (f"{DAY} against {RUN}, compared", compared.text),
    ]
    captions: set[str] = set()
    for asked_by, page in asked:
        for box, caption, words in tables(page):
            where = (asked_by, words or "a caption of no words")
            assert words, where
            assert box.get("tabindex") == "0", where
            assert box.get("role") == "region", where
            assert caption.get("id"), where
            assert box.get("aria-labelledby") == caption["id"], where
            assert sum(one[1].get("id") == caption["id"] for one in read(page).tags) == 1, where
            captions.add(words)
    # the set holds the queue under two filters, the runs, a run's arms and trials, the pairs
    assert {"Pending review items", "All items", "Runs", "Arms", "Trials", "Pairs"} <= captions, (
        captions
    )


KINDS = (
    "queue",
    "runs",
    "arms",
    "pass-rate",
    "trials",
    "pairs",
    "task-diff",
    "time",
    "tokens",
    "cost",
    "cost-rate",
    "tool-calls",
)  # what a table's class names it by


def named_tables(text: str) -> list[tuple[str | None, str | None]]:
    """Each table of the page with the class it was given and the id of its caption."""
    page = read(text)
    return [
        (attributes.get("class"), caption.get("id"))
        for (tag, attributes), (after, caption) in zip(page.tags, page.tags[1:], strict=False)
        if tag == "table" and after == "caption"
    ]


def test_every_table_is_named_by_its_kind_and_its_caption_by_it(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    """A table's class is its kind, which is what the style sheet selects it by, and its
    caption's id is the kind's own: the region around a table is named by nothing else on
    the page, and each kind of table has its caption's id to itself."""
    site, catalog = evals
    compared = site.get(f"/eval/compare?arm={DAY}:{ARM_A}&arm={RUN}:{ARM_A}")
    assert compared.status == 200, compared.text[:200]
    seen: set[str | None] = set()
    for asked_by, page in [
        *html_pages(site, catalog),
        (f"{DAY} against {RUN}, compared", compared.text),
        *html_pages(*plain),
    ]:
        for kind, caption in named_tables(page):
            assert kind in KINDS, (asked_by, kind)
            assert caption == f"{kind}-caption", (asked_by, kind, caption)
            seen.add(kind)

    assert set(KINDS) <= seen, seen


_OUTLINE = re.compile(
    r'<h([1-6])[^>]*>(.*?)</h\1>|<svg role="img" aria-labelledby="([^"]+)-title ', re.S
)


def outline(text: str) -> list[tuple[str, str, int, str, int]]:
    """What a reader moving by headings and by images meets on a page, in order: each heading
    with its level, its words and where it ends, and each drawing of a chart with the name it
    is given — a chart's wide drawing by its own, its narrow one by that and ``-narrow`` — the
    words of its title and where it starts."""
    met: list[tuple[str, str, int, str, int]] = []
    for one in _OUTLINE.finditer(text):
        if one.group(1):
            words = re.sub(r"<[^>]+>", "", one.group(2))
            met.append(("heading", "", int(one.group(1)), html.unescape(words).strip(), one.end()))
        else:
            name = re.escape(one.group(3))
            (title,) = re.findall(rf'<title id="{name}-title">(.*?)</title>', text, re.S)
            met.append(("drawing", one.group(3), 0, html.unescape(title), one.start()))
    return met


def test_every_chart_is_titled_by_a_heading_right_over_it_and_no_level_is_skipped(
    evals: tuple[Site, Path],
    plain: tuple[Site, Path],
    hostile: tuple[Site, Path, dict[str, str]],
) -> None:
    """A chart's title is a heading of the third level right over its first drawing — the
    element before it, with nothing between — with the words of the drawing's own title, so
    that a reader moving by headings is told what is drawn before it is drawn; and on every
    page a heading stands under one a level above it at most, so that no part of a page is
    passed over. The pages of the hostile-values site are read too, its compared page among
    them, which draws the same three charts under names holding markup: a heading's words are
    read as a browser shows them, whatever they hold."""
    site, catalog = evals
    compared = site.get(f"/eval/compare?arm={DAY}:{ARM_A}&arm={RUN}:{ARM_A}")
    assert compared.status == 200, compared.text[:200]
    names = hostile[2]
    under_markup = "/eval/compare?" + urlencode(
        [("arm", f"{names['run']}:{names['arm']}"), ("arm", f"{names['again']}:{names['other']}")]
    )
    titled: dict[str, set[str]] = {}
    for asked_by, page in [
        *html_pages(site, catalog),
        (f"{DAY} against {RUN}, compared", compared.text),
        *html_pages(*plain),
        *html_pages(hostile[0], hostile[1] / CATALOG),
        (under_markup, hostile[0].get(under_markup).text),
    ]:
        met = outline(page)
        levels: list[int] = []
        for at, (kind, name, level, words, place) in enumerate(met):
            if kind == "heading":
                assert not levels or level <= levels[-1] + 1, (asked_by, met)
                levels.append(level)
            elif not name.endswith("-narrow"):
                before = met[at - 1] if at else None
                assert before is not None and before[:4] == ("heading", "", 3, words), (
                    asked_by,
                    met,
                )
                between = page[before[4] : place]
                assert between.strip() == "", (asked_by, between[:200])
                titled.setdefault(asked_by, set()).add(words)

    drawn = {"Pass rate per arm", "Agent time per trial", "Tokens per trial"}
    assert drawn <= set().union(*titled.values()), titled
    assert drawn <= titled[under_markup], titled[under_markup]


def test_outline_reads_an_attributed_heading_and_a_drawing_as_a_browser_shows_them() -> None:
    """A heading with attributes is read by its level and by its words — the markup inside them
    dropped, its entities as a browser shows them — and where it ends; a drawing by the words
    of its title, in the same way, and where it starts."""
    heading = '<h3 id="net-title"><em>Net</em> &lt;gain&gt;</h3>\n'
    drawing = (
        '<svg role="img" aria-labelledby="net-title net-desc" class="chart chart-wide">\n'
        '<title id="net-title">Net &lt;gain&gt;</title>\n'
    )
    assert outline(heading + drawing) == [
        ("heading", "", 3, "Net <gain>", heading.index("\n")),  # the end of the element itself
        ("drawing", "net", 0, "Net <gain>", len(heading)),
    ]


WORDS = {  # each status a queue can be read by, as its caption says it in words
    "candidate": "Candidate",
    "pending_review": "Pending review",
    "admitted": "Admitted",
    "rejected": "Rejected",
    "retired": "Retired",
    "orphaned": "Orphaned",
    "all": "All",
}


@pytest.mark.parametrize("status", list(WORDS))
def test_the_queue_s_caption_names_the_status_it_shows(
    evals: tuple[Site, Path], status: str
) -> None:
    """Each status a queue can be read by, and every status at once, has its caption in words:
    the status's own, capitalised, and the count of items under it."""
    site, _ = evals
    reply = site.get(f"/?status={status}")

    assert reply.status == 200, status
    assert [words for _, _, words in tables(reply.text)] == [f"{WORDS[status]} items"]
    # no status a queue can be read by is left out of the words above
    assert set(WORDS) - {"all"} == set(STATUSES)


# --- the two themes of the style sheet ------------------------------------------------------------

CHART = ("--chart-1", "--chart-2", "--chart-3", "--chart-4", "--chart-grid")


def themes(css: str) -> dict[str, dict[str, str]]:
    """The colour tokens of each theme of a style sheet: ``light``, as the ``:root`` rule sets
    them, and ``dark``, as the ``:root`` of the dark media query does."""
    bare = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    dark = re.search(r"@media \(prefers-color-scheme: dark\)\s*\{\s*:root\s*\{(.*?)\}", bare, re.S)
    light = re.search(r":root\s*\{(.*?)\}", bare, re.S)
    assert dark is not None and light is not None, "no :root rule under each theme"
    token = r"(--[\w-]+)\s*:\s*([^;]+);"
    return {
        name: {one: value.strip() for one, value in re.findall(token, found.group(1))}
        for name, found in (("light", light), ("dark", dark))
    }


def test_chart_tokens_are_defined_for_both_themes(evals: tuple[Site, Path]) -> None:
    site, _ = evals
    found = themes(site.get("/static/app.css").text)

    assert set(found) == {"light", "dark"}
    for theme, tokens in found.items():
        for token in CHART:
            assert re.fullmatch(r"#[0-9a-f]{6}", tokens.get(token, "")), (theme, token)


def _luminance(color: str) -> float:
    """WCAG 2's relative luminance of a ``#rrggbb`` colour."""
    channels = [int(color[at : at + 2], 16) / 255 for at in (1, 3, 5)]
    light = [one / 12.92 if one <= 0.04045 else ((one + 0.055) / 1.055) ** 2.4 for one in channels]
    return 0.2126 * light[0] + 0.7152 * light[1] + 0.0722 * light[2]


def _contrast(one: str, other: str) -> float:
    """WCAG 2's contrast ratio of two colours, 1 to 21."""
    high, low = sorted((_luminance(one), _luminance(other)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_the_contrast_is_the_wcag_ratio() -> None:
    """The measure itself on the cases WCAG 2 names: black on white is 21, a colour on itself
    1, and the two greys either side of its 4.5:1 line for text fall on their own side."""
    assert _contrast("#000000", "#ffffff") == pytest.approx(21, abs=1e-9)
    assert _contrast("#767676", "#ffffff") == pytest.approx(4.54, abs=0.01)
    assert _contrast("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)
    assert _contrast("#123456", "#123456") == 1
    assert _contrast("#ffffff", "#000000") == _contrast("#000000", "#ffffff")


def test_chart_tokens_meet_aa(evals: tuple[Site, Path]) -> None:
    """What a chart draws stands 3:1 out of the page, in both themes, as a mark must; and each
    colour a word is written in stands 4.5:1 out of what it is written on, as text must."""
    site, _ = evals
    for theme, tokens in themes(site.get("/static/app.css").text).items():
        assert set(CHART) <= tokens.keys(), (theme, sorted(set(CHART) - tokens.keys()))
        for token in CHART:
            assert _contrast(tokens[token], tokens["--page"]) >= 3, (theme, token)
        # a word on a button or a badge of one colour, and a word in a box of its own colour
        for ink in ("accent", "danger"):
            assert _contrast(tokens[f"--{ink}-ink"], tokens[f"--{ink}"]) >= 4.5, (theme, ink)
        for kind in ("notice", "error", "warning"):
            assert _contrast(tokens[f"--{kind}-ink"], tokens[f"--{kind}-bg"]) >= 4.5, (theme, kind)
        for text in ("--ink", "--muted"):
            for surface in ("--page", "--panel", "--zebra", "--hover"):
                assert _contrast(tokens[text], tokens[surface]) >= 4.5, (theme, text, surface)
        for surface in ("--page", "--hover"):
            assert _contrast(tokens["--accent"], tokens[surface]) >= 4.5, (theme, surface)


def test_hatch_is_defined_in_the_style_sheet(evals: tuple[Site, Path]) -> None:
    """A hatched bar is filled with a pattern and never with a colour alone: the sheet fills it
    by the pattern's id and draws the pattern's lines in the second chart colour; a solid bar is
    filled with the first; each kind has a swatch of its own kind; and the pattern's own
    drawing takes no room on the page."""
    css = evals[0].get("/static/app.css").text

    def rule(selector: str) -> str:
        return _declarations(css, selector)

    assert _value(rule(".chart .bar-solid"), "fill") == "var(--chart-1)"
    assert _value(rule(".chart .bar-hatch"), "fill") == "url(#hatch)"
    assert _value(rule(".hatch-line"), "stroke") == "var(--chart-2)"
    assert _value(rule(".swatch-solid"), "background-color") == "var(--chart-1)"
    hatched = _value(rule(".swatch-hatch"), "background-image")
    assert "repeating-linear-gradient" in hatched and "var(--chart-2)" in hatched
    assert _value(rule(".hatch-defs"), "position") == "absolute"
    assert _value(rule(".hatch-defs"), "height") == "0"


# --- where the nav says you are ------------------------------------------------------------------


def test_nav_marks_the_current_page_with_aria_current(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    """The link of the nav that opens the page it stands on says so with ``aria-current`` and is
    the only one on the page that says anything: a reader is told where they are, and is not
    told twice. A page that refuses what was asked — a 403, a 404, a 405 — is no page of the
    nav's and marks none, even where it was asked at a page's own path."""
    evals_at = {"/": "/", "/eval": "/eval/", "/eval/": "/eval/", "/eval/compare": "/eval/compare"}
    for site, catalog, destinations in (
        (evals[0], evals[1], evals_at),
        (plain[0], plain[1], {"/": "/"}),
    ):
        for asked_by, reply in pages(site, catalog):
            if not reply.headers.get("content-type", "").startswith("text/html"):
                continue
            page = read(reply.text)
            marked = [
                (href, mark) for (_, href), mark in zip(page.links, page.marks, strict=True) if mark
            ]
            path = asked_by.partition("?")[0]  # a page's filters leave it that page
            given = reply.status == 200 and path in destinations
            assert marked == ([(destinations[path], "page")] if given else []), asked_by


def test_the_nav_s_mark_is_one_attribute_on_its_link_and_nothing_else(
    evals: tuple[Site, Path], plain: tuple[Site, Path]
) -> None:
    """The mark is ``aria-current="page"`` on the link of the page asked for and nothing else
    in the nav: no stray attribute beside a link's address, on a page of the nav's or on a
    refusal. The nav is read as it is written, mark for mark: Review, and with eval pages
    Evals and then Compare."""
    queue = '<a href="/">Review</a>\n'
    here = '<a href="/" aria-current="page">Review</a>\n'
    for site, catalog, evals_on in ((evals[0], evals[1], True), (plain[0], plain[1], False)):
        for asked_by, reply in pages(site, catalog):
            if not reply.headers.get("content-type", "").startswith("text/html"):
                continue
            path = asked_by.partition("?")[0]
            given = reply.status == 200
            links = here if given and path in ("/",) else queue
            if evals_on:
                eval = '<a href="/eval/">Evals</a>\n'
                if given and path in ("/eval", "/eval/"):
                    eval = '<a href="/eval/" aria-current="page">Evals</a>\n'
                compare = '<a href="/eval/compare">Compare</a>\n'
                if given and path == "/eval/compare":
                    compare = '<a href="/eval/compare" aria-current="page">Compare</a>\n'
                links += eval + compare
            (nav,) = re.findall(r"<nav .*?</nav>\n", reply.text, re.S)
            assert nav == f'<nav aria-label="Review app">\n{links}</nav>\n', asked_by


# --- what a page says as it changes ---------------------------------------------------------------


def regions(page: str) -> list[tuple[str, str]]:
    """Each live region of the page — an element with a role of ``status`` or ``alert`` — with
    its role and its words, in the order they come."""
    return [
        (role, re.sub(r"<[^>]+>", "", inner).strip())
        for _, role, inner in re.findall(
            r'<(\w+)[^>]*\brole="(status|alert)"[^>]*>(.*?)</\1>', page, re.S
        )
    ]


def test_preview_status_is_a_status_region(evals: tuple[Site, Path]) -> None:
    """Where the preview of a statement is written is no live region: a reader is not read the
    whole diff again each time a pause in the typing asks for it. One line of its own, empty
    until the script has something to say, is what speaks."""
    site, _ = evals
    for path in (item(), item(OTHER)):  # pending items: the editor is on the page
        tags = read(site.get(path).text).tags
        assert ("p", {"id": "preview-status", "role": "status"}) in tags, path
        assert ("pre", {"id": "diff"}) in tags and ("ul", {"id": "hints"}) in tags, path
        assert not any("aria-live" in attributes for _, attributes in tags), path
    # no editor on an item that waits for nothing, on a decision, or on a page that is none
    for path in (item(ADMITTED), item(REFUSED), "/no-such-page"):
        said = read(site.get(path).text).tags
        assert all(attributes.get("id") != "preview-status" for _, attributes in said), path


def spoken(page: str) -> list[tuple[str, str]]:
    """The live regions of the page that say something."""
    return [one for one in regions(page) if one[1]]


def test_done_notice_has_role_status(evals: tuple[Site, Path]) -> None:
    """The notice a redirect lands on — that the item was approved, or its statement saved — is
    a status region, so that a reader is told it happened."""
    site, _ = evals
    for done, said in DONE.items():
        page = site.get(f"{item()}?done={done}")
        assert page.status == 200, done
        assert spoken(page.text) == [("status", said)], done
    # asked for nothing that was done, the item says nothing in a live region
    assert spoken(site.get(item()).text) == []


def test_form_error_has_role_alert(evals: tuple[Site, Path]) -> None:
    """A form the queue refuses comes back as the item's page with the error as an alert: it is
    what the reviewer has to act on, and it is said at once. The words are the error's, whole."""
    site, _ = evals
    page = site.post(f"{item()}/reject", {"reviewer": "hana", "reason": "  "})

    assert page.status == 400
    (error,) = re.findall(r'<p class="error">(.*?)</p>', page.text, re.S)
    assert error, page.text[:300]
    assert spoken(page.text) == [("alert", html.unescape(error))]


# --- what no page adds of its own -----------------------------------------------------------------


def test_no_page_adds_a_second_nav(evals: tuple[Site, Path], plain: tuple[Site, Path]) -> None:
    """The nav at the top of a page is the one navigation landmark on it: a page that listed its
    own links as a second one would have a reader hear two ways back where there is one."""
    for site, catalog in (evals, plain):
        for asked_by, page in html_pages(site, catalog):
            assert [tag for tag, _ in read(page).tags if tag == "nav"] == ["nav"], asked_by


def test_the_script_writes_text_only(evals: tuple[Site, Path]) -> None:
    """The script puts into the page what it is told as text, never as markup: it names none of
    the ways a page is written as HTML, so nothing the app answers can become a tag."""
    script = evals[0].get("/static/app.js").text

    for way in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert way not in script, way
    assert "textContent" in script and "replaceChildren" in script


def test_crumbs_never_point_at_the_queue_or_the_evals_list(evals: tuple[Site, Path]) -> None:
    """A page that sits under another links up to it with a crumb before its title, and none of
    those crumbs is the way back to the queue or to the eval runs: the nav is the one place a
    page says them. A statement's text links to its item."""
    site, _ = evals
    versions = re.findall(r'href="(/item/[^"]+/statement/[^"]+)"', site.get(item()).text)
    assert len(versions) >= 2, versions
    for path in (f"/eval/run/{RUN}", trial_path(), *versions):
        page = site.get(path)
        assert page.status == 200, path
        outside = read(page.text).outside
        assert "/" not in outside and "/eval/" not in outside, (path, outside)
    for version in versions:
        assert item() in read(site.get(version).text).outside, version


def test_a_statement_s_text_opens_with_a_crumb_to_its_item(evals: tuple[Site, Path]) -> None:
    """A statement's text sits under its item and says so before its title, as an eval page
    does: a plain link to the item on the line above the ``h1``, in no nav of its own. The way
    back at the end of the page stays."""
    site, catalog = evals
    versions = re.findall(r'href="(/item/[^"]+/statement/[^"]+)"', site.get(item()).text)
    assert len(versions) >= 2, versions
    versions.append(f"{item()}/statement/{stored(catalog, TASK_ID).problem_statement_ref}")
    for version in versions:
        page = site.get(version)
        assert page.status == 200, version
        body = page.text.partition("</nav>\n")[2]
        assert body.startswith(
            f'<main id="main" tabindex="-1">\n<a href="{item()}">{shown(TASK_ID)}</a>\n'
            f"<h1>{shown(TASK_ID)}</h1>\n"
        ), version
        assert f'<p><a href="{item()}">Back to the item</a></p>' in page.text, version
        assert [tag for tag, _ in read(page.text).tags if tag == "nav"] == ["nav"], version


def test_the_reading_sees_a_table_s_box_its_caption_and_what_a_link_says_is_current() -> None:
    """The reading itself: a table is met as its box, its caption and the caption's words; a
    link of the nav with what it says is current, and a link outside the nav on its own; a live
    region with its role and its words as the page holds them."""
    page = read(
        '<nav><a href="/">Review queue</a><a href="/eval/" aria-current="page">Eval runs</a>\n'
        "</nav>"
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="arms-caption">\n'
        '<table class="arms">\n<caption id="arms-caption"> Arms </caption><thead></thead>'
        '</table></div>\n<p><a href="/item/x">an item</a></p>'
    )

    assert page.links == [("Review queue", "/"), ("Eval runs", "/eval/")]
    assert page.marks == [None, "page"]
    assert page.outside == ["/item/x"]
    assert tables('<div class="table-wrap"><table><caption id="a">A</caption>') == [
        ({"class": "table-wrap"}, {"id": "a"}, "A")
    ]
    with pytest.raises(AssertionError, match="caption"):  # a table that opens with no caption
        tables('<div class="table-wrap"><table><thead></thead></table></div>')
    assert regions('<div role="status"><p class="notice">Done.</p></div><p role="alert">x</p>') == [
        ("status", "Done."),
        ("alert", "x"),
    ]
    assert regions('<p id="preview-status" role="status"></p><p>none</p>') == [("status", "")]


# --- what a page is given as markup ---------------------------------------------------------------

HOSTILE_DIR = HOSTILE.replace("/", "")  # the same, as a name on disk holds no slash


@pytest.fixture
def hostile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Site, Path, dict[str, str]]]:
    """The app with an eval config — and the catalog the config names — under a directory whose
    name carries ``HOSTILE``, over a run of ``hostile_runs``: with its root and that run's
    names."""
    root = tmp_path / f"eval {HOSTILE_DIR}"
    root.mkdir()
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    config = load_eval_config(write_eval_config(root))
    names = hostile_runs(root / CATALOG, config)
    with served(review_app(root, config)) as running:
        yield running, root, names


def test_hostile_values_never_reach_a_page_as_markup(
    monkeypatch: pytest.MonkeyPatch, hostile: tuple[Site, Path, dict[str, str]]
) -> None:
    """A run, an arm, a task, a model, a harness, a version, a statement ref and the path of a
    config, each holding a script tag, a quote, an ampersand, an event handler and the end of a
    title: no page holds any of it as markup, and where a page shows one of them it shows it
    escaped. The sandbox backend is left out: the store takes none but its two own values."""
    site, root, names = hostile
    run, arm, task, ref = (quote(names[one], safe="") for one in ("run", "arm", "task", "ref"))
    first, second = (f"{names['run']}:{names['arm']}", f"{names['again']}:{names['other']}")
    chosen = urlencode([("arm", first)])
    # the two arms chosen, and their pair named in the query the other way round
    compared = (
        urlencode([("arm", first), ("arm", second)])
        + "&"
        + urlencode([("a", second), ("b", first)])
    )
    asked: list[tuple[str, Reply]] = [
        (path, site.get(path))
        for path in (
            f"/eval/run/{run}",
            f"/eval/run/{run}/trial/{arm}/{quote(TASK_ID, safe='')}/0",
            f"/eval/run/{run}/trial/{arm}/{task}/0",
            f"{item()}/statement/{ref}",
            f"/item/{task}",
            "/eval/compare",
            f"/eval/compare?{chosen}",
            f"/eval/compare?{compared}",
            f"/eval/run/{quote('gone' + HOSTILE, safe='')}",
        )
    ]
    # a config whose catalog cannot be read: the page that says so names the catalog's path
    broken = root / f"unreadable {HOSTILE_DIR}"
    broken.mkdir()
    (broken / "catalog.sqlite").write_bytes(b"not a database" * 100)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    config = load_eval_config(write_eval_config(broken, catalog=broken))
    with served(review_app(root, config)) as unfit:
        asked.append(("a config whose catalog cannot be read", unfit.get("/eval/")))

    assert [reply.status for _, reply in asked] == [
        200,
        200,
        200,
        404,
        404,
        200,
        200,
        200,
        404,
        500,
    ], [(asked_by, reply.status) for asked_by, reply in asked]
    pages = [(asked_by, reply.text) for asked_by, reply in asked]
    for asked_by, page in pages:
        # what the policy forbids, a script tag of the page's own, and one end of a title: the
        # page's own, and the title of each chart's drawing, which alone carries an id
        assert forbidden(page) == [], (asked_by, forbidden(page))
        assert page.count("<script") == 1, asked_by
        assert page.count("</title>") == page.count("<title"), asked_by
        assert page.count("<title") - 1 == page.count('<title id="'), asked_by
        for name, value in names.items():
            assert value not in page, (name, asked_by)
    # each name is on some page — escaped, as the lines above say — so each was given to one
    shown_on = {
        name for name, value in names.items() if any(shown(value) in page for _, page in pages)
    }
    assert shown_on == set(names), sorted(set(names) - shown_on)
    (said,) = [page for asked_by, page in pages if asked_by.startswith("a config")]
    assert shown(str(broken)) in said and str(broken) not in said
    # the compared page names each run and each arm it charts, escaped — in its table of arms,
    # in the head of the paired column and in the warning the two assay versions raise
    (compared_page,) = [page for asked_by, page in pages if asked_by == f"/eval/compare?{compared}"]
    for name in ("run", "again", "arm", "other"):
        assert shown(names[name]) in compared_page, name
