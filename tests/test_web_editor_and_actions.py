"""The pieces a reviewer acts on, as :mod:`assay.web.pages` renders them.

The three verdict forms, the statement editor and the queue's two selects are what an item's
page holds beside its record: whatever a reviewer typed comes back to the page escaped, in the
field it was typed into; the choice that stands is the one marked; what nobody typed renders
blank. Each test here calls one block function with a record and a form and asserts the HTML
it returns.
"""

from __future__ import annotations

from dataclasses import replace

from conftest import make_task_record
from test_web_app import F2P, HINT, KEPT

from assay.web.pages import Form, Pen, actions_block, editor_block, item_href, queue_page

TOKEN = "T" * 43


def test_a_form_answers_the_first_value_of_a_name_and_an_empty_one_absent() -> None:
    """``Form.get`` is the first value a name was posted with, or ``""`` for one that was not."""
    form = Form((("prune", F2P), ("prune", KEPT), ("reviewer", "hana")))

    assert form.get("prune") == F2P, form.get("prune")
    assert form.get("reviewer") == "hana", form.get("reviewer")
    assert form.get("bucket") == "", form.get("bucket")
    assert form.all("prune") == (F2P, KEPT), form.all("prune")


def test_the_verdict_forms_come_back_with_what_the_reviewer_typed_into_each() -> None:
    """The three forms of a refused post hold what was posted, escaped, each in its own field:
    the bucket marked, the pruned test ticked, the force box ticked, the textareas filled."""
    record = replace(make_task_record(), fail_to_pass=(F2P, KEPT))
    where = item_href(record.task_id)
    typed = Form(
        (
            ("reviewer", 'hana "the reviewer"'),
            ("bucket", "15_min_1_h"),
            ("brief", 'keep it <short> & "dry"'),
            ("prune", F2P),
            ("prune_reason", "flaky on arm"),
            ("force", "yes"),
            ("reason", "not a task <b>"),
            ("note", "say which error & why"),
        )
    )
    block = actions_block(Pen(()), record, TOKEN, typed)

    for action in ("approve", "reject", "request-changes"):
        assert f'<form method="post" action="/item/{where}/{action}">' in block, action
    assert block.count(f'<input type="hidden" name="csrf" value="{TOKEN}">') == 3, block
    reviewer = '<input name="reviewer" value="hana &quot;the reviewer&quot;" required>'
    assert block.count(reviewer) == 3, block
    assert (
        '<select name="bucket"><option value="">none</option>'
        '<option value="under_15_min">under_15_min</option>\n'
        '<option value="15_min_1_h" selected>15_min_1_h</option>\n'
        '<option value="1_4_h">1_4_h</option>\n'
        '<option value="over_4_h">over_4_h</option>\n</select>'
    ) in block, block
    assert (
        '<textarea name="brief" rows="6" cols="80">'
        "keep it &lt;short&gt; &amp; &quot;dry&quot;</textarea>"
    ) in block, block
    assert (
        f'<p><label><input type="checkbox" name="prune" value="{F2P}" checked> {F2P}</label></p>'
        "\n"
        f'<p><label><input type="checkbox" name="prune" value="{KEPT}"> {KEPT}</label></p>'
    ) in block, block
    assert '<p><label>Why <input name="prune_reason" value="flaky on arm"></label></p>' in block
    assert '<input type="checkbox" name="force" value="yes" checked>' in block, block
    assert '<textarea name="reason" rows="3" cols="80">not a task &lt;b&gt;</textarea>' in block
    assert '<textarea name="note" rows="3" cols="80">say which error &amp; why</textarea>' in block


def test_the_verdict_forms_render_blank_what_nobody_has_typed() -> None:
    """A form posted nothing: no field carries a value, no box is ticked, no bucket is marked,
    and no field says ``None`` where its value would go."""
    block = actions_block(Pen(()), make_task_record(), TOKEN, Form(()))

    assert block.count('<input name="reviewer" value="" required>') == 3, block
    assert '<textarea name="brief" rows="6" cols="80"></textarea>' in block, block
    assert '<p><label>Why <input name="prune_reason" value=""></label></p>' in block, block
    assert '<textarea name="reason" rows="3" cols="80"></textarea>' in block, block
    assert '<textarea name="note" rows="3" cols="80"></textarea>' in block, block
    assert " checked" not in block, block
    assert " selected" not in block, block


def test_the_editor_holds_the_tests_the_draft_and_what_the_reviewer_typed() -> None:
    """The editor of a refused edit: the item's fail-to-pass tests beside the box, a draft
    posted back escaped, and the reviewer and the reason still in their fields."""
    record = replace(make_task_record(), fail_to_pass=(F2P, KEPT))
    typed = Form(
        (
            ("reviewer", 'hana "the reviewer"'),
            ("reason", "it showed the fix"),
            ("text", "<b>the draft</b>"),
        )
    )
    editor = editor_block(Pen(()), record, TOKEN, "the statement <as it stands>", typed)

    assert f'<ul class="tests"><li>{F2P}</li><li>{KEPT}</li></ul>' in editor, editor
    assert f'<form method="post" action="/item/{item_href(record.task_id)}/statement">' in editor
    assert editor.count(f'<input type="hidden" name="csrf" value="{TOKEN}">') == 1, editor
    assert '<input name="reviewer" value="hana &quot;the reviewer&quot;" required>' in editor
    assert '<input name="reason" value="it showed the fix" required>' in editor, editor
    assert (
        '<textarea id="draft" name="text" rows="16" cols="80" required>'
        "&lt;b&gt;the draft&lt;/b&gt;</textarea>"
    ) in editor, editor
    assert f'<p class="hint">{HINT}</p>' in editor, editor
    assert '<ul id="hints"></ul>' in editor, editor
    assert '<pre id="diff"></pre>' in editor, editor


def test_the_editor_opens_on_the_statement_and_leaves_the_reviewer_blank() -> None:
    """With nothing posted the box holds the statement as it stands, escaped, and the two
    required inputs carry no value at all."""
    record = make_task_record()
    editor = editor_block(Pen(()), record, TOKEN, "the statement <as it stands>", Form(()))

    assert (
        '<textarea id="draft" name="text" rows="16" cols="80" required>'
        "the statement &lt;as it stands&gt;</textarea>"
    ) in editor, editor
    assert '<input name="reviewer" required>' in editor, editor
    assert '<input name="reason" required>' in editor, editor
    assert f'<form method="post" action="/item/{item_href(record.task_id)}/statement">' in editor


def test_the_queue_selects_mark_only_the_filter_that_stands() -> None:
    """Every source and every status is offered in order; the one the page was asked for is the
    only option its select marks, and none is marked in its place."""
    record = make_task_record()
    body = queue_page(
        Pen(()), [record], ("ledger", "payments-core"), source="", status="pending_review"
    )

    assert (
        '<option value="" selected>every source</option>\n'
        '<option value="ledger">ledger</option>\n'
        '<option value="payments-core">payments-core</option>\n'
    ) in body, body
    assert (
        '<option value="all">every status</option>\n'
        '<option value="candidate">candidate</option>\n'
        '<option value="pending_review" selected>pending_review</option>\n'
        '<option value="admitted">admitted</option>\n'
        '<option value="rejected">rejected</option>\n'
        '<option value="retired">retired</option>\n'
        '<option value="orphaned">orphaned</option>\n'
    ) in body, body

    asked = queue_page(
        Pen(()), [record], ("ledger", "payments-core"), source="ledger", status="all"
    )

    assert (
        '<option value="">every source</option>\n'
        '<option value="ledger" selected>ledger</option>\n'
        '<option value="payments-core">payments-core</option>\n'
    ) in asked, asked
    assert '<option value="all" selected>every status</option>' in asked, asked
    assert '<option value="pending_review" selected>' not in asked, asked
