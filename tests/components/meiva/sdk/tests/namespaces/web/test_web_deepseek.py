# meiva:note
# The DeepSeek Search and Fetch providers end to end over a real loopback HTTP listener. What
# the tools are sent and how their answers are read is asserted on values in test_web_wire.py;
# these tests cover the shell: the authenticated POST on the wire and the refusal of an
# unknown provider name.

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

from meiva.web.deps import ReaderProvider, SearchProvider, reader_provider, search_provider
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import (
    WebHarness,
)
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import loopback as loopback
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import web_harness as web_harness


def _payload(results: list[dict[str, Any]]) -> bytes:
    return json.dumps({"results": results}).encode()


def _item(**overrides: Any) -> dict[str, Any]:
    base = {
        "rerank_score": 2.3,
        "title": "deepseek title",
        "url": "https://example.com/result",
        "snippet": "deepseek snippet",
        "summary": "deepseek long summary",
        "site_name": "example",
        "date": None,
        "authority": 3,
    }
    return {**base, **overrides}


def _use_deepseek_search(harness: WebHarness, **changes: Any) -> None:
    harness.set_provider(SearchProvider.DEEPSEEK)
    harness.set_deepseek_search(api_key=SecretStr("ds-key"), **changes)


def _use_deepseek_fetch(harness: WebHarness, **changes: Any) -> None:
    harness.set_reader(ReaderProvider.DEEPSEEK)
    harness.set_deepseek_fetch(api_key=SecretStr("ds-key"), **changes)


def test_search_posts_the_query_with_the_deepseek_key(web_harness: WebHarness) -> None:
    _use_deepseek_search(web_harness)
    web_harness.loopback.answer(
        _payload([_item(), _item(title="second", url="https://b.com", snippet="")])
    )

    results = web_harness.search(["python asyncio"], count=5)

    [request] = web_harness.loopback.received
    assert (request.method, request.target) == ("POST", "/deepseek/search")
    assert request.headers["Authorization"] == "Bearer ds-key"
    assert json.loads(request.body) == {"query": "python asyncio", "count": 5}
    assert [(h.title, h.url, h.snippet, h.kind) for h in results[0]] == [
        ("deepseek title", "https://example.com/result", "deepseek snippet", "web"),
        ("second", "https://b.com", "deepseek long summary", "web"),
    ]


def test_fetch_posts_the_page_url_then_the_model_answers_from_the_body(
    web_harness: WebHarness,
) -> None:
    _use_deepseek_fetch(web_harness)
    web_harness.loopback.answer(json.dumps({"title": "Page", "content": "the page body"}).encode())
    model = web_harness.script("ANSWER")

    answers = web_harness.fetch([("https://example.com/p", "summarize")])

    assert answers == ["ANSWER"]
    [request] = web_harness.loopback.received
    assert (request.method, request.target) == ("POST", "/deepseek/fetch")
    assert json.loads(request.body) == {"url": "https://example.com/p"}
    material = "\n".join(model.texts())
    assert "the page body" in material
    assert "Page" in material


def test_an_unknown_search_provider_text_is_refused() -> None:
    text = "bing"
    with pytest.raises(ValueError, match="web_search_provider must be one of brave, deepseek"):
        search_provider(text)


def test_an_unknown_reader_text_is_refused() -> None:
    text = "firecrawl"
    with pytest.raises(ValueError, match="web_fetch_reader must be one of jina, deepseek"):
        reader_provider(text)
