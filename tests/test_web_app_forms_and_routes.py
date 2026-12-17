"""What the review app refuses a post for, where it routes one, and its statement pages.

A refusal is a page that says which refusal it is and why: these tests hold the exact words,
the status, and the title and heading each answer is built under. The app is driven as
``tests/test_web_app.py`` drives it — over the loopback through its ``Site`` — and straight
into ``WebApp.respond`` where a post must lack a header no browser omits.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from test_collect_cli import source_entry
from test_edit_statement import TASK_ID
from test_review import write_config
from test_web_app import SERVED, TOKEN, TOKEN_ENV, Site, build, flat, item, served, shown, stored

from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.web.app import BODY_CAP, FORM, Request, WebApp


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app of ``test_web_app`` over its catalog of four, the credential in the
    environment."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / SERVED)
    with served(WebApp(load_config(str(write_config(tmp_path, [entry]))))) as running:
        yield running


def _post(site: Site, length: int | None) -> Request:
    """A post trusted up to its length: the loopback's own host and origin, a form's content
    type, and ``length`` as the length it declares."""
    headers = {
        "host": f"127.0.0.1:{site.port}",
        "origin": site.origin,
        "content-type": FORM,
    }
    return Request("POST", f"{item()}/reject", {}, headers, length, b"", site.port)


# --- what a post is refused for -------------------------------------------------------------------


def test_a_post_that_declares_no_length_is_refused_and_the_page_says_why(site: Site) -> None:
    """A post that keeps its length to itself cannot be read safely: 411, titled Refused, and
    the page says a post says how long its body is."""
    reply = site.app.respond(_post(site, None))

    assert reply.status == 411, reply.status
    page = reply.body.decode("utf-8")
    assert "<title>assay review – Refused</title>" in page, page
    assert "<h1>Refused</h1>" in page, page
    assert "<p>A post says how long its body is.</p>" in page, page


def test_a_post_longer_than_the_cap_is_refused_and_the_page_says_why(site: Site) -> None:
    """One byte over the cap is refused unread: 413, titled Refused, and the page says the
    post is over one mebibyte."""
    reply = site.app.respond(_post(site, BODY_CAP + 1))

    assert reply.status == 413, reply.status
    page = reply.body.decode("utf-8")
    assert "<title>assay review – Refused</title>" in page, page
    assert "<h1>Refused</h1>" in page, page
    assert "<p>The post is over one mebibyte.</p>" in page, page


def test_a_post_without_a_content_type_is_refused_and_the_page_says_why(site: Site) -> None:
    """A post that carries no content type at all — the header a browser's form always sends —
    is answered with 415 and its own words, whatever the body holds."""
    reply = site.send(
        "POST",
        f"{item()}/reject",
        form={"csrf": site.app.token, "reviewer": "hana", "reason": "why"},
        headers={"Origin": site.origin},  # http.client adds a length but no content type
    )

    assert reply.status == 415, reply.text
    assert "<title>assay review – Refused</title>" in reply.text, reply.text
    assert "<h1>Refused</h1>" in reply.text, reply.text
    assert "<p>A post is a form.</p>" in reply.text, reply.text


# --- where a post is routed -----------------------------------------------------------------------


def test_a_post_to_a_path_the_app_does_not_serve_is_not_found(site: Site) -> None:
    """A post past the token's checks to a path no handler takes is the not-found page: 404,
    titled Not found, and the page says there is no such page."""
    reply = site.post("/nowhere", {"reviewer": "hana", "reason": "why"})

    assert reply.status == 404, reply.text
    assert reply.headers.get("content-type") == "text/html; charset=utf-8"
    assert "<title>assay review – Not found</title>" in reply.text, reply.text
    assert "<h1>Not found</h1>" in reply.text, reply.text
    assert "<p>No such page.</p>" in reply.text, reply.text


def test_statement_preview_is_reached_only_under_item(site: Site) -> None:
    """A path of five segments that ends in ``statement/preview`` but is not under ``/item/``
    is no page of the app — and names no item to preview, whoever the middle segment is."""
    reply = site.post("/no/item/statement/preview", {"reviewer": "hana"})

    assert reply.status == 404, reply.text
    assert reply.headers.get("content-type") == "text/html; charset=utf-8"
    assert "<p>No such page.</p>" in reply.text, reply.text
    assert "No item is stored" not in reply.text, reply.text


def test_a_fifth_segment_that_names_no_page_is_not_found(site: Site) -> None:
    """Of an item's paths only ``statement/preview`` takes a post at five segments: a fifth
    segment that names no action is the not-found page, not a preview of the item."""
    reply = site.post(f"{item()}/statement/bogus", {"reviewer": "hana", "reason": "why"})

    assert reply.status == 404, reply.text
    assert reply.headers.get("content-type") == "text/html; charset=utf-8"
    assert "<p>No such page.</p>" in reply.text, reply.text


def test_a_get_at_five_segments_is_a_statement_page_only_under_item(site: Site) -> None:
    """Of a get, only an item's statement history is served at five segments: another path of
    five is the not-found page and not an item's own, and a statement path with a segment more
    is no page at all."""
    for path in ("/no/item/statement/last", f"{item()}/statement/not-a-ref/more"):
        reply = site.get(path)

        assert reply.status == 404, (path, reply.text)
        assert "<p>No such page.</p>" in reply.text, (path, reply.text)
        assert "No item is stored" not in reply.text, (path, reply.text)


# --- the statement pages --------------------------------------------------------------------------


def test_the_statement_of_an_item_that_is_not_stored_is_not_found(site: Site) -> None:
    """A history for an item the catalog does not hold is the not-found page the item itself
    gets, titled Not found and naming the task."""
    reply = site.get("/item/zzz/statement/not-a-ref")

    assert reply.status == 404, reply.text
    assert "<title>assay review – Not found</title>" in reply.text, reply.text
    assert "<h1>Not found</h1>" in reply.text, reply.text
    assert "<p>No item is stored for zzz.</p>" in reply.text, reply.text


def test_a_statement_ref_the_history_does_not_name_is_not_found_by_name(site: Site) -> None:
    """A ref no edit of the item's history holds — and no standing statement either — is
    refused with the task and the ref named."""
    reply = site.get(f"{item()}/statement/not-a-ref")

    assert reply.status == 404, reply.text
    assert "<title>assay review – Not found</title>" in reply.text, reply.text
    assert "<h1>Not found</h1>" in reply.text, reply.text
    assert f"<p>No statement of {TASK_ID} is named not-a-ref.</p>" in reply.text, reply.text


def test_a_statement_page_is_the_task_page_titled_with_the_task(site: Site, tmp_path: Path) -> None:
    """The statement as it stands, under the task's own title: the page a history link opens,
    with the way back to the item."""
    ref = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref
    reply = site.get(f"{item()}/statement/{ref}")

    assert reply.status == 200, reply.text
    assert f"<title>assay review – {TASK_ID}</title>" in reply.text, reply.text
    body = flat(reply.text)
    assert (
        f'<main id="main" tabindex="-1"><a href="{item()}">{TASK_ID}</a>'
        f"<h1>{TASK_ID}</h1><p>the statement as it stands</p>"
    ) in body, body
    assert f'<p><a href="{item()}">Back to the item</a></p>' in body, body


def test_a_statement_that_is_no_utf8_is_shown_with_the_replacement_character(
    site: Site, tmp_path: Path
) -> None:
    """Bytes that are no text come out of the statement page as the replacement character,
    not as a traceback."""
    with FileCatalog(tmp_path / SERVED) as catalog:
        bare = catalog.put_blob(b"\xff\xfe<b\xff")
        catalog.upsert_record(
            replace(stored(tmp_path / SERVED, TASK_ID), problem_statement_ref=bare)
        )

    reply = site.get(f"{item()}/statement/{bare}")

    assert reply.status == 200, reply.text
    assert "<p>the statement as it stands</p>" in reply.text, reply.text
    replaced = shown("\ufffd\ufffd<b\ufffd")
    assert f'<pre class="statement prose">{replaced}</pre>' in flat(reply.text), reply.text
