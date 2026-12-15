"""What the per-trial token cap counts.

The numbers are one real trial's: 30 input tokens, 30,371 written to the provider's cache and
576,327 read from it, cut off by a cap of 600,000. A cache read is charged at about a tenth of
an input token, so a cap that counted every token as one cut that trial off when it had spent
about a seventh of what the cap stood for, and held hardest the arm that leaned most on the
cache.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_edit_statement import TASK_ID
from test_eval_gateway import _JSON, _call, _running, _Upstream
from test_eval_gateway import upstream as upstream
from test_web_app import TOKEN, TOKEN_ENV, Site, build, flat, served, shown
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    make_run,
    make_trial,
    review_app,
    write_eval_config,
)
from test_web_eval_pages import (
    site as site,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.gateway import TokenUsage
from assay.eval.report import per_trial_cap
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web.app import WebApp

CAP = 600_000
# The trial: what the provider moved, and the same with nothing read from the cache.
CUT_OFF = TokenUsage(30, 0, 30_371, 576_327)
NO_CACHE = TokenUsage(30, 0, 30_371, 0)


def _reply(inp: int, out: int, written: int, read: int) -> dict[str, Any]:
    """A JSON reply whose usage is these four counts."""
    usage = (
        f'"input_tokens":{inp},"output_tokens":{out},'
        f'"cache_creation_input_tokens":{written},"cache_read_input_tokens":{read}'
    )
    return {
        "status": 200,
        "headers": _JSON,
        "body": f'{{"id":"msg_1","usage":{{{usage}}}}}'.encode(),
    }


def test_a_token_read_from_the_cache_counts_as_a_tenth_of_one_in_the_cap() -> None:
    assert CUT_OFF.total_tokens == 606_728  # what the provider moved
    assert CUT_OFF.cap_tokens == 88_033  # 30 + 30,371 + 57,632: what the cap counts
    assert NO_CACHE.cap_tokens == 30_401  # and nothing read from the cache: every token as one


@settings(max_examples=500)
@given(
    inp=st.integers(0, 10**9),
    out=st.integers(0, 10**9),
    written=st.integers(0, 10**9),
    read=st.integers(0, 10**9),
)
def test_the_cap_never_counts_more_than_was_moved_and_never_less_than_a_tenth_of_it(
    inp: int, out: int, written: int, read: int
) -> None:
    # A law apart from the code: the counted tokens are the input, the output and the cache
    # writes, each as one, and the cache reads ten to one. Kills the mutants of ``cap_tokens``
    # that count a cache read as one, as none, or that floor somewhere else than the reads.
    spent = TokenUsage(inp, out, written, read)
    assert spent.cap_tokens == inp + out + written + read // 10
    assert inp + out + written <= spent.cap_tokens <= spent.total_tokens


def test_a_trial_cut_off_at_606728_tokens_runs_on_under_a_cap_of_600000(
    upstream: _Upstream,
) -> None:
    upstream.reply(**_reply(30, 0, 30_371, 576_327))
    with _running(upstream, budget=CAP) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens == CUT_OFF

        # 606,728 tokens were moved and the cap is 600,000. Counted as the cap counts them the
        # trial is 88,033 in, so its next call goes on.
        status, headers, _ = _call(gateway, placeholder=session.placeholder)

        assert status == 200
        assert "assay-gateway" not in headers
        assert len(upstream.requests) == 2
        assert session.budget_refusals == 0
        assert session.provider_signal is None


def test_the_cap_still_stops_a_trial_once_what_it_counts_passes_it(upstream: _Upstream) -> None:
    # 30 + 3 + 599,967 reads-as-tenths is 600,000: at the cap exactly, and not over it.
    upstream.reply(**_reply(30, 0, 3, 5_999_670))
    with _running(upstream, budget=CAP) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens.cap_tokens == CAP
        assert session.budget_refusals == 0
    upstream.requests.clear()

    # Three more read: 600,003, over the cap. Every later call is the gateway's own 429.
    upstream.reply(**_reply(30, 0, 3, 5_999_700))
    with _running(upstream, budget=CAP) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        assert session.usage.tokens.total_tokens == 5_999_733
        assert session.usage.tokens.cap_tokens == CAP + 3
        for refused in (1, 2):
            status, headers, body = _call(gateway, placeholder=session.placeholder)
            assert status == 429
            assert headers["assay-gateway"] == "token-budget"
            assert session.budget_refusals == refused
        assert len(upstream.requests) == 1
        assert session.provider_signal == "token_budget_exceeded"


def test_the_gateways_refusal_says_how_the_cap_counts(upstream: _Upstream) -> None:
    upstream.reply(**_reply(30, 0, 3, 5_999_700))
    with _running(upstream, budget=CAP) as (gateway, session):
        assert _call(gateway, placeholder=session.placeholder)[0] == 200
        _, _, body = _call(gateway, placeholder=session.placeholder)

    error = body.decode("utf-8")
    assert "this trial's token budget is spent" in error
    assert "a token read from the provider's cache counts as a tenth of one" in error


def _capped_app(
    root: Path, monkeypatch: pytest.MonkeyPatch, budget_json: str, backend: str = "docker"
) -> WebApp:
    """The review app over a catalog that holds one finished run whose budget block is
    ``budget_json``, on the sandbox backend ``backend``."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    eval_config = load_eval_config(write_eval_config(root))
    with FileCatalog(root / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(
            store,
            catalog,
            eval_config,
            "capped",
            (ARM_A,),
            status="finished",
            budget_json=budget_json,
            backend=backend,
        )
        make_trial(store, "capped", ARM_A, TASK_ID, Outcome.PASSED)
    return review_app(root, eval_config)


def test_a_run_page_says_its_per_trial_token_cap_and_how_the_cap_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _capped_app(tmp_path, monkeypatch, '{"max_tokens_per_trial": 600000}')
    with served(app) as running:
        page = running.get("/eval/run/capped")

    assert page.status == 200
    words = shown("600000 (a token read from the provider's cache counts as a tenth of one)")
    assert f"<dt>Token cap per trial</dt><dd>{words}</dd>" in flat(page.text)


def test_a_run_on_the_backend_that_counts_no_tokens_says_its_cap_enforces_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The OpenShell backend meters nothing, so the cap a run wrote is not held there. The page
    # must not say how the gateway counts when no gateway counts.
    app = _capped_app(
        tmp_path, monkeypatch, '{"max_tokens_per_trial": 600000}', backend="openshell"
    )
    with served(app) as running:
        page = running.get("/eval/run/capped")

    assert page.status == 200
    words = shown("600000 (not enforced: this backend counts no tokens)")
    assert f"<dt>Token cap per trial</dt><dd>{words}</dd>" in flat(page.text)


def test_a_run_page_says_when_a_run_set_no_per_trial_token_cap(site: Site) -> None:
    page = site.get("/eval/run/night-2026-12-09")

    assert page.status == 200
    assert "<dt>Token cap per trial</dt><dd>none</dd>" in flat(page.text)


def test_the_per_trial_cap_is_read_from_what_the_run_stored_as_it_was_written() -> None:
    assert per_trial_cap('{"max_tokens_per_trial": 600000}') == 600_000
    assert per_trial_cap('{"max_tokens_per_trial": 1, "max_tokens": 20000000}') == 1
    for nothing in ("{}", '{"max_tokens": 20000000}', "[]", "null", "", "not json"):
        assert per_trial_cap(nothing) is None, nothing
    for not_a_count in ("true", "600000.0", '"600000"', "null", "[600000]"):
        block = f'{{"max_tokens_per_trial": {not_a_count}}}'
        assert per_trial_cap(block) is None, not_a_count


_blocks = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(10**12), 10**12)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20),
    lambda values: st.lists(values, max_size=4) | st.dictionaries(st.text(max_size=12), values),
    max_leaves=8,
)


@settings(max_examples=300)
@given(value=_blocks)
def test_the_per_trial_cap_is_the_count_the_block_holds_and_otherwise_nothing(
    value: object,
) -> None:
    # The block is read from a stored row, so anything may stand in it. A law apart from the
    # code: the cap is what ``max_tokens_per_trial`` holds when that is an integer — and in
    # Python a bool is one, so not a bool — and otherwise nothing. Kills the mutants of
    # ``per_trial_cap`` that read another key, that take a bool or a float for a count, and
    # that raise on a block that is no mapping.
    counted = value.get("max_tokens_per_trial") if isinstance(value, dict) else None
    expected = counted if isinstance(counted, int) and not isinstance(counted, bool) else None

    assert per_trial_cap(json.dumps(value)) == expected
