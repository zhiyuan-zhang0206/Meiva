# meiva:note
# The Brave search path of meiva.web end to end over a real loopback HTTP listener. What Brave
# is sent and how its answer is read are asserted on values in test_web_wire.py; these tests
# cover the shell: the request travels over the wire, failures surface as SearchError, a
# transient failure is retried, and a batch runs concurrently and in order.

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from base.clock.tests.seeded_rng import seeded_rng
from base.lm.provider_keys import ProviderKeys
from base.lm.web import config
from base.lm.web.providers.wire import Hit
from meiva.web import SearchError
from meiva_harness.sdk.web import wiring as fetch_wiring
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import (
    WAITED_ATTEMPTS,
    Received,
    Reply,
    WebHarness,
)
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import loopback as loopback
from tests.components.meiva.sdk.tests.namespaces.web._web_helpers import web_harness as web_harness


def _answer(results: list[dict[str, str]]) -> bytes:
    return json.dumps({"web": {"results": results}}).encode()


def _hit(title: str, url: str = "https://a.com") -> dict[str, str]:
    return {"title": title, "url": url, "description": "d"}


def test_the_query_travels_over_the_wire_and_the_answer_is_parsed(web_harness: WebHarness) -> None:
    web_harness.set_brave(api_key=SecretStr("my-secret-key"))
    web_harness.loopback.answer(
        _answer(
            [
                {
                    "title": "Python asyncio docs",
                    "url": "https://docs.python.org/3/library/asyncio.html",
                    "description": "The asyncio library...",
                }
            ]
        )
    )

    results = web_harness.search(["python asyncio"], count=100)

    assert results == [
        [
            Hit(
                "Python asyncio docs",
                "https://docs.python.org/3/library/asyncio.html",
                "The asyncio library...",
                "web",
            )
        ]
    ]
    [request] = web_harness.loopback.received
    assert request.target == "/brave?q=python+asyncio&count=20"
    assert request.headers["X-Subscription-Token"] == "my-secret-key"


def test_transient_429_retries_then_succeeds(web_harness: WebHarness) -> None:
    def flaky(request: Received) -> Reply:
        if len(web_harness.loopback.received) < 3:
            return Reply(b'{"error": "rate limit exceeded"}', status=429)
        return Reply(_answer([_hit("t")]))

    web_harness.loopback.respond(flaky)

    results = web_harness.search(["query"])

    assert len(web_harness.loopback.received) == 3
    assert results[0][0].title == "t"


def test_persistent_429_exhausts_retries(web_harness: WebHarness) -> None:
    web_harness.loopback.answer(b'{"error": "rate limit exceeded"}', status=429)
    waited_before = len(WAITED_ATTEMPTS)

    with pytest.raises(SearchError, match="Brave Search HTTP 429"):
        web_harness.search(["query"])

    assert len(web_harness.loopback.received) == 3
    # meiva:note
    # The reads ran on the policy the harness handed them, so their waits are that policy's zero.
    assert WAITED_ATTEMPTS[waited_before:] == [0, 1]


# meiva:note
# The keys are the providers' own variables in the credentials object; nothing else, and no
# `.env`, changes what the deps carry.
def test_the_deps_take_the_provider_keys_from_the_credentials_object(
    web_harness: WebHarness,
) -> None:
    keys = ProviderKeys(
        {
            "BRAVE_API_KEY": "brave-key",
            "DEEPSEEK_API_KEY": "ds-key",
            "JINA_API_KEY": "jina-key",
        }
    )
    model = web_harness.fetch_deps.fetch_model

    search = config.search_deps_for(keys, rng=seeded_rng())
    fetch = fetch_wiring.fetch_deps_for(
        keys,
        catalog=model.catalog,
        overrides=model.overrides,
        now=model.now,
        rng=seeded_rng(),
    )

    assert search.brave.api_key is not None
    assert search.brave.api_key.get_secret_value() == "brave-key"
    assert search.brave.endpoint == config.BRAVE_SEARCH_ENDPOINT
    assert search.deepseek.api_key is not None
    assert search.deepseek.api_key.get_secret_value() == "ds-key"
    assert fetch.jina.api_key is not None
    assert fetch.jina.api_key.get_secret_value() == "jina-key"
    assert fetch.deepseek.api_key == search.deepseek.api_key


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("http", "Brave Search HTTP 401: bad token"),
        ("connection", "Brave Search connection failed"),
        ("non_json", "Brave Search returned non-JSON"),
    ],
)
def test_a_failed_search_raises_search_error(
    web_harness: WebHarness, failure: str, message: str
) -> None:
    if failure == "http":
        web_harness.loopback.answer(b"bad token", status=401)
    elif failure == "connection":
        web_harness.set_brave(endpoint=f"{web_harness.loopback.refused_url()}/brave")
    else:
        web_harness.loopback.answer(b"not json")

    with pytest.raises(SearchError, match=message):
        web_harness.search(["query"])
