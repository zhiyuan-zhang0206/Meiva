# meiva:note
# The pure side of meiva.web: what each provider is sent for a query or a page, what its answer
# carries, which pages are refused, and the effort of the answer call. The tests pass values and
# assert the returned values; no network is involved.

from __future__ import annotations

import pytest

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.lm.web.config import BraveConfig
from base.lm.web.http.errors import FetchError, SearchError
from base.lm.web.providers.deepseek_wire import (
    deepseek_page,
)
from base.lm.web.providers.wire import (
    Hit,
    Page,
    brave_hits,
    brave_request,
    jina_page,
)
from meiva_harness.sdk.web.request import plan_answer


def test_brave_request_needs_a_key() -> None:
    with pytest.raises(SearchError, match="BRAVE_API_KEY"):
        brave_request(BraveConfig(None, "https://x", 1.0, 20), "anything", 3)


def test_brave_hits_collect_every_section_tagged_with_its_kind() -> None:
    answer: dict[str, object] = {
        "web": {"results": [{"title": "W", "url": "https://a.com", "description": "dw"}]},
        "news": {"results": [{"title": "N", "url": "https://b.com", "description": "dn"}]},
        "videos": {"results": [{"title": "V", "url": "https://c.com", "description": "dv"}]},
    }

    assert brave_hits(answer) == [
        Hit("W", "https://a.com", "dw", "web"),
        Hit("N", "https://b.com", "dn", "news"),
        Hit("V", "https://c.com", "dv", "videos"),
    ]


def _jina(content: str, *, title: str = "", url: str = "", code: int = 200) -> dict[str, object]:
    return {"code": code, "data": {"title": title, "url": url, "content": content}}


def test_jina_page_cuts_the_body_and_reports_it() -> None:
    page = jina_page(_jina("x" * 100, title="T", url="https://p"), "https://example.com", 40)

    assert page == Page("T", "https://p", "x" * 40, True)


def test_jina_page_business_error_raises_before_any_page_is_read() -> None:
    answer: dict[str, object] = {"code": 422, "message": "Unable to fetch: 404 Not Found"}

    with pytest.raises(FetchError, match=r"Jina Reader fetch failed \(code=422\)"):
        jina_page(answer, "https://example.com/nonexistent", 1000)


def test_jina_page_refuses_a_bot_challenge_or_login_wall() -> None:
    title = "Just a moment..."
    content = "Performing security verification\nThis website uses a security service to protect against malicious bots."
    with pytest.raises(FetchError, match="bot-challenge or login wall"):
        jina_page(_jina(content, title=title), "https://example.com/a", 1000)


def test_jina_page_lets_a_long_article_that_mentions_a_wall_phrase_through() -> None:
    body = "An article about how Cloudflare shows 'Just a moment...' pages.\n" + ("x" * 5_000)

    page = jina_page(_jina(body, title="On bot challenges"), "https://example.com/blog", 10_000)

    assert "Just a moment" in page.content


def test_deepseek_page_refuses_an_empty_body() -> None:
    with pytest.raises(FetchError, match="no page content"):
        deepseek_page({"title": "t", "content": ""}, "https://example.com/p", 100)


def _page(*, truncated: bool = False) -> Page:
    return Page(
        "PEP 758", "https://peps.python.org/pep-0758/", "except* without parens.", truncated
    )


def test_the_answer_call_uses_the_configured_reasoning_unless_the_caller_gives_effort() -> None:
    page = _page()

    assert plan_answer("m", "high", page, "p", None).effort == "high"
    assert plan_answer("m", "high", page, "p", "low").effort == "low"
    assert plan_answer("m", "none", page, "p", ReasoningEffort.MAX).effort is ReasoningEffort.MAX
