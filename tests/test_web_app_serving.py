"""The review app's serving corners: where its server stands, what it serves from the package,
and the exact pages and answers its refusals carry.

These hold what the pages tests touch only in passing: the server ``listen`` starts and the
address it takes, the two assets served from ``assay.web``, the page an unknown item, an
unknown static name and an unknown status are answered with, the queue page's title and its
default source filter, what a preview says of an unknown item and of a draft that carries a
credential, and the sentence the statement history says of the text as it stands.
"""

from __future__ import annotations

import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from test_edit_statement import CLEAN, TASK_ID
from test_review import write_config
from test_web_app import (
    LATER_TEXT,
    SERVED,
    TOKEN,
    Site,
    edits_of,
    flat,
    item,
    served,
    stored,
)
from test_web_app import site as site  # the fixture: pytest resolves it from this module

from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.web.app import WebApp

# --- where it listens -----------------------------------------------------------------------------


def test_the_app_answers_on_the_loopback_port_its_server_took(tmp_path: Path) -> None:
    """``listen`` on a free port serves the loopback, the one address the app may take."""
    with served(WebApp(load_config(str(write_config(tmp_path))))) as running:
        assert running.address == ("127.0.0.1", running.port), running.address
        assert running.port > 0, running.address
        reply = running.get("/")
        assert reply.status == 200, reply.status
        assert "<h1>Queue</h1>" in reply.text


# --- what it serves from the package --------------------------------------------------------------


def test_the_two_assets_are_served_from_the_package_and_no_other_name_is(site: Site) -> None:
    for name, kind in (
        ("app.css", "text/css; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
    ):
        reply = site.get(f"/static/{name}")
        assert (reply.status, reply.headers.get("content-type")) == (200, kind), name
        asset = files("assay.web").joinpath("static", name).read_bytes().decode("utf-8")
        assert reply.text == asset, name

    unknown = site.get("/static/other.js")
    assert unknown.status == 404
    assert "<title>assay review – Not found</title>" in unknown.text
    assert "<h1>Not found</h1>" in unknown.text
    assert "<p>No such page.</p>" in unknown.text


# --- what it refuses ------------------------------------------------------------------------------


def test_an_item_that_is_not_stored_is_not_found_saying_so(site: Site) -> None:
    reply = site.get("/item/nope")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "<p>No item is stored for nope.</p>" in reply.text


def test_the_queue_titles_its_page_defaults_to_every_source_and_refuses_an_unknown_status(
    site: Site,
) -> None:
    page = site.get("/")

    assert "<title>assay review – Queue</title>" in page.text
    assert '<option value="" selected>every source</option>' in page.text

    reply = site.get("/?status=finished")

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert "<h1>Not found</h1>" in reply.text
    assert "<p>No status is called finished.</p>" in reply.text


# --- what a preview says --------------------------------------------------------------------------


def test_a_preview_of_an_item_that_is_not_stored_is_one_json_object_saying_so(
    site: Site,
) -> None:
    reply = site.post("/item/nope/statement/preview", {"text": CLEAN})

    assert reply.status == 404
    assert reply.headers.get("content-type") == "application/json; charset=utf-8"
    assert reply.text == '{"error": "No item is stored for nope."}'


def test_a_draft_that_carries_a_credential_is_scrubbed_before_it_is_diffed(site: Site) -> None:
    reply = site.post(f"{item()}/statement/preview", {"text": f"Use {TOKEN} to read the logs."})

    assert reply.status == 200
    assert TOKEN not in reply.text
    assert "***" in reply.text


def test_a_preview_refuses_a_statement_that_is_no_utf8_text(site: Site, tmp_path: Path) -> None:
    with FileCatalog(tmp_path / SERVED) as catalog:
        record = catalog.get_record(TASK_ID)
        assert record is not None, "no record is stored"
        bare = catalog.put_blob(b"\xff\xfe no text")
        catalog.upsert_record(replace(record, problem_statement_ref=bare))

    reply = site.post(f"{item()}/statement/preview", {"text": CLEAN})

    assert reply.status == 400
    assert json.loads(reply.text) == {
        "error": f"cannot edit the statement of {TASK_ID}: the stored statement cannot be read: "
        "it is not UTF-8 text"
    }


# --- what the statement history says --------------------------------------------------------------


def test_the_statement_as_it_stands_says_after_which_edits_it_stands(
    site: Site, tmp_path: Path
) -> None:
    site.post(f"{item()}/statement", {"reviewer": "hana", "reason": "first", "text": CLEAN})
    site.post(f"{item()}/statement", {"reviewer": "mio", "reason": "second", "text": LATER_TEXT})
    site.post(f"{item()}/statement", {"reviewer": "hana", "reason": "back", "text": CLEAN})
    current = stored(tmp_path / SERVED, TASK_ID).problem_statement_ref
    edits = edits_of(tmp_path / SERVED, TASK_ID)
    assert len(edits) == 3 and (edits[0].new_ref, edits[2].new_ref) == (current, current), edits

    page = flat(site.get(f"{item()}/statement/{current}").text)

    assert "<p>the statement as it stands, after edit 1, after edit 3</p>" in page
