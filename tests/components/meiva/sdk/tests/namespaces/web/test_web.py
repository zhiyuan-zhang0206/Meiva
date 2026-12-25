# meiva:note
# The fetch path of meiva.web end to end over a real loopback HTTP listener (the Jina Reader
# provider) and a scripted chat model for the answer step. What a provider is sent and how its
# answer is read are asserted on values in test_web_wire.py; these tests cover the shell: the
# page travels over the wire, the model answers, failures surface as the right error, and a batch
# runs concurrently and in order.

from __future__ import annotations

import json
import threading
import time
from typing import cast

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import SecretStr

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.clock.tests.seeded_rng import seeded_rng
from base.lm.usage.reading import UsageReading
from base.lm.usage.recording import CallRecorder
from meiva.web import FetchError
from meiva_harness.lm.usage_reading import reading_kwargs
from meiva_harness.sdk.targets import TargetFailure
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import (
    Received,
    Reply,
    WebHarness,
)
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import loopback as loopback
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import web_harness as web_harness


def _page(*, title: str = "", url: str = "", content: str = "", code: int = 200) -> bytes:
    return json.dumps(
        {"code": code, "data": {"title": title, "url": url, "content": content}}
    ).encode()


def test_fetch_effort_invalid_raises_before_any_request(web_harness: WebHarness) -> None:
    with pytest.raises(ValueError, match="effort"):
        web_harness.fetch([("https://example.com", "summarize")], effort="ultra")
    with pytest.raises(TypeError, match="effort"):
        web_harness.fetch([("https://example.com", "summarize")], effort=cast("str", 3))
    with pytest.raises(TypeError, match="effort"):
        web_harness.fetch([("https://example.com", "summarize")], effort=cast("str", None))
    assert web_harness.loopback.received == []


def test_fetch_reads_the_page_over_the_wire_then_the_model_answers(web_harness: WebHarness) -> None:
    web_harness.set_jina(api_key=SecretStr("jina-secret"))
    web_harness.loopback.answer(
        _page(
            title="PEP 758",
            url="https://peps.python.org/pep-0758/",
            content="Abstract\n--------\nexcept* without parens.",
        )
    )
    model = web_harness.script("FAKE ANSWER")

    results = web_harness.fetch(
        [("https://example.com/search?q=hello world", "what does this PEP propose?")]
    )

    assert results == ["FAKE ANSWER"]
    [request] = web_harness.loopback.received
    assert request.target == "/jina/https://example.com/search?q=hello%20world"
    assert request.headers["Authorization"] == "Bearer jina-secret"
    assert "meiva-sdk" in request.headers["User-Agent"]
    assert model.texts() == [
        "# PEP 758\nhttps://peps.python.org/pep-0758/\n\nAbstract\n--------\nexcept* without parens.",
        "what does this PEP propose?",
    ]


def test_each_fetched_page_reports_the_call_that_read_it(web_harness: WebHarness) -> None:
    calls: list[CallUsage] = []
    web_harness.set_model(
        catalog=web_harness.catalog.recording(CallRecorder(calls.append, seeded_rng()))
    )
    web_harness.loopback.answer(_page(content="ok"))
    kept = reading_kwargs(UsageReading(40, 3))

    def answer(_messages: list[BaseMessage]) -> AIMessage:
        return AIMessage(content="ANSWER", additional_kwargs=dict(kept))

    _ = web_harness.script(answer)

    _ = web_harness.fetch([("https://example.com/a", "x"), ("https://example.com/b", "x")])

    assert [(call.tokens_in, call.tokens_out) for call in calls] == [(40, 3)] * 2
    assert len({call.call_id for call in calls}) == 2


def test_fetch_unknown_model_error_preserves_identity_without_retry(
    web_harness: WebHarness,
) -> None:
    error = RuntimeError("rate limit")
    web_harness.loopback.answer(_page(content="ok"))
    model = web_harness.script(error)

    with pytest.raises(type(error)) as raised:
        web_harness.fetch([("https://example.com", "summarize")])

    assert raised.value is error
    assert len(model.requests) == 1


def _echo(messages: list[BaseMessage]) -> str:
    texts: list[str] = []
    for message in messages:
        assert isinstance(message.content, list)
        for block in message.content:
            assert isinstance(block, dict)
            text = block.get("text")
            assert isinstance(text, str)
            texts.append(text)
    return " | ".join(texts)


def test_fetch_batch_returns_results_in_input_order(web_harness: WebHarness) -> None:
    def answer(request: Received) -> Reply:
        site = request.target.split("https://", 1)[1]
        return Reply(_page(title=site, content=f"content of {site}"))

    web_harness.loopback.respond(answer)
    web_harness.script(_echo)

    sent = [("a.com", "summarize a"), ("b.com", "summarize b"), ("c.com", "summarize c")]
    results = web_harness.fetch([(f"https://{site}", prompt) for site, prompt in sent])

    for result, (site, prompt) in zip(results, sent, strict=True):
        assert isinstance(result, str)
        assert f"content of {site}" in result
        assert prompt in result


def test_a_page_that_cannot_be_read_leaves_the_others_alone(web_harness: WebHarness) -> None:
    def answer(request: Received) -> Reply:
        if "gone.com" in request.target:
            return Reply(b"no such page", 404)
        return Reply(_page(content="ok"))

    web_harness.loopback.respond(answer)
    web_harness.script("ANSWER")

    first, failed = web_harness.fetch([("https://a.com", "p"), ("https://gone.com", "p")])

    assert first == "ANSWER"
    assert isinstance(failed, TargetFailure)
    assert "404" in failed.reason


def test_fetch_max_concurrent_caps_inflight(web_harness: WebHarness) -> None:
    lock = threading.Lock()
    inflight = 0
    peak = 0

    def answer(request: Received) -> Reply:
        nonlocal inflight, peak
        with lock:
            inflight += 1
            peak = max(peak, inflight)
        time.sleep(0.05)
        with lock:
            inflight -= 1
        return Reply(_page(content="ok"))

    web_harness.loopback.respond(answer)
    web_harness.script("ANSWER")

    results = web_harness.fetch(
        [(f"https://{name}.com", "p") for name in "abcdef"], max_concurrent=2
    )

    assert results == ["ANSWER"] * 6
    assert peak == 2


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("http", "Jina Reader HTTP 401: bad token"),
        ("connection", "Jina Reader connection failed"),
        ("non_json", "Jina Reader returned non-JSON"),
    ],
)
def test_a_failed_fetch_raises_fetch_error_before_the_model(
    web_harness: WebHarness, failure: str, message: str
) -> None:
    if failure == "http":
        web_harness.loopback.answer(b"bad token", status=401)
    elif failure == "connection":
        web_harness.set_jina(reader_base=f"{web_harness.loopback.refused_url()}/")
    else:
        web_harness.loopback.answer(b"not json")
    model = web_harness.script("never asked")

    with pytest.raises(FetchError, match=message):
        web_harness.fetch([("https://example.com", "summarize")])

    assert model.requests == []
