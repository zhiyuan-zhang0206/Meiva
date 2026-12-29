# meiva:note
# The harness the meiva.web tests share: a real HTTP listener on port 0 that answers the
# providers' requests, a scripted chat model for the answer step, and the SDK calls run against
# deps whose endpoints point at the listener. The helpers use the production config builders
# with the test's catalog and endpoints.

from __future__ import annotations

import dataclasses
import random
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import SecretStr

from base.batching.batch_plan import DEFAULT_BATCH_MAX_CONCURRENT
from base.batching.targets import TargetFailure
from base.clock import SYSTEM_TIMERS, Timers
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests import port_lease
from base.lm.provider_keys import ProviderKeys
from base.lm.web import config, plans
from base.lm.web.config import ReaderProvider, SearchDeps, SearchProvider
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.providers import search
from base.lm.web.providers.wire import Hit
from meiva.tests.fixtures.scripted_chat_model import OVERRIDE, Script, ScriptedModels
from meiva.tests.fixtures.scripted_chat_model import Reply as ScriptedReply
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys
from meiva_harness.sdk.web import runner as fetch_runner
from meiva_harness.sdk.web import wiring as fetch_wiring
from meiva_harness.sdk.web.deps import FetchDeps


@dataclass(frozen=True)
class Received:
    method: str
    target: str
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class Reply:
    body: bytes
    status: int = 200


type Handler = Callable[[Received], Reply]
type HarnessReply = ScriptedReply | Callable[[list[BaseMessage]], AIMessage]


# meiva:note
# An HTTP listener on port 0 whose answer a test chooses and whose requests it can read.
class Loopback:
    def __init__(self) -> None:
        self.received: list[Received] = []
        self._handler: Handler = lambda _request: Reply(b"{}")
        loopback = self

        class _Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                request = Received(
                    method=self.command,
                    target=self.path,
                    headers={name.title(): value for name, value in self.headers.items()},
                    body=self.rfile.read(length) if length else b"",
                )
                loopback.received.append(request)
                reply = loopback._handler(request)
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                self.wfile.write(reply.body)

            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                self._serve()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def refused_url(self) -> str:
        port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
        return f"http://127.0.0.1:{port}"

    def answer(self, body: bytes, status: int = 200) -> None:
        self._handler = lambda _request: Reply(body, status)

    def respond(self, handler: Handler) -> None:
        self._handler = handler

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def loopback() -> Iterator[Loopback]:
    server = Loopback()
    try:
        yield server
    finally:
        server.close()


# meiva:note
# `meiva.web` over deps whose providers all live on one loopback listener.
#
# `set_brave` / `set_jina` / `set_model` change the config values of the deps, `script` scripts
# the answer model the fetch deps name, and `search` / `fetch` run the SDK calls against them.
# meiva:note
# The read policy without its waits: the same attempts and classification, a zero backoff and no
# jitter, so a case that exercises a retry does not spend the backoff. The zero comes from a
# function of this harness, and every read that runs on this policy leaves its attempt index in
# `WAITED_ATTEMPTS`: a reader that ignored the policy it was handed would record nothing.
WAITED_ATTEMPTS: list[int] = []


def _attempt_that_does_not_wait(attempt: int) -> float:
    WAITED_ATTEMPTS.append(attempt)
    return 0.0


NO_WAIT_READ_POLICY = replace(WEB_READ_POLICY, backoff=_attempt_that_does_not_wait, jitter="none")


@dataclass
class WebHarness:
    loopback: Loopback
    scripted_models: ScriptedModels
    catalog: ModelCatalog
    search_deps: SearchDeps
    fetch_deps: FetchDeps
    timers: Timers = SYSTEM_TIMERS

    def set_brave(self, *, api_key: SecretStr | None = None, endpoint: str | None = None) -> None:
        brave = self.search_deps.brave
        if api_key is not None:
            brave = dataclasses.replace(brave, api_key=api_key)
        if endpoint is not None:
            brave = dataclasses.replace(brave, endpoint=endpoint)
        self.search_deps = dataclasses.replace(self.search_deps, brave=brave)

    def set_provider(self, provider: SearchProvider) -> None:
        self.search_deps = dataclasses.replace(self.search_deps, provider=provider)

    def set_reader(self, reader: ReaderProvider) -> None:
        self.fetch_deps = dataclasses.replace(self.fetch_deps, reader=reader)

    def set_deepseek_search(self, *, api_key: SecretStr | None = None) -> None:
        deepseek = self.search_deps.deepseek
        if api_key is not None:
            deepseek = dataclasses.replace(deepseek, api_key=api_key)
        self.search_deps = dataclasses.replace(self.search_deps, deepseek=deepseek)

    def set_deepseek_fetch(self, *, api_key: SecretStr | None = None) -> None:
        deepseek = self.fetch_deps.deepseek
        if api_key is not None:
            deepseek = dataclasses.replace(deepseek, api_key=api_key)
        self.fetch_deps = dataclasses.replace(self.fetch_deps, deepseek=deepseek)

    def set_jina(self, *, api_key: SecretStr | None = None, reader_base: str | None = None) -> None:
        jina = self.fetch_deps.jina
        if api_key is not None:
            jina = dataclasses.replace(jina, api_key=api_key)
        if reader_base is not None:
            jina = dataclasses.replace(jina, reader_base=reader_base)
        self.fetch_deps = dataclasses.replace(self.fetch_deps, jina=jina)

    def set_model(self, *, catalog: ModelCatalog | None = None) -> None:
        fetch_model = self.fetch_deps.fetch_model
        if catalog is not None:
            fetch_model = dataclasses.replace(fetch_model, catalog=catalog)
        self.fetch_deps = dataclasses.replace(self.fetch_deps, fetch_model=fetch_model)

    # meiva:note
    # Script the answer model the fetch deps name.
    def script(self, *replies: HarnessReply) -> Script:
        return self.scripted_models.script(
            self.fetch_deps.fetch_model.model, *cast("tuple[ScriptedReply, ...]", replies)
        )

    def search(
        self,
        queries: list[str],
        count: int = 10,
        max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
    ) -> list[list[Hit]]:
        return search.run_search(
            plans.plan_search(queries, count, max_concurrent),
            self.search_deps,
            timers=self.timers,
            policy=NO_WAIT_READ_POLICY,
        )

    def fetch(
        self,
        targets: list[tuple[str, str]],
        max_chars: int = 50_000,
        effort: str = "none",
        max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
    ) -> list[str | TargetFailure]:
        return fetch_runner.run_fetch(
            plans.plan_fetch(targets, max_chars, effort, max_concurrent),
            self.fetch_deps,
            timers=self.timers,
            policy=NO_WAIT_READ_POLICY,
        )


# meiva:note
# The web deps of the test configuration, every provider pointed at the loopback listener.
@pytest.fixture
def web_harness(
    loopback: Loopback,
    scripted_models: ScriptedModels,
    model_catalog: ModelCatalog,
) -> Iterator[WebHarness]:
    from base.host.env.tests.configuration import model_overrides

    search = config.search_deps_for(ProviderKeys({}), rng=seeded_rng())
    fetch = fetch_wiring.fetch_deps_for(
        inert_keys(model_catalog),
        catalog=model_catalog,
        overrides=model_overrides(),
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        rng=seeded_rng(),
    )
    search = dataclasses.replace(
        search,
        brave=dataclasses.replace(
            search.brave, api_key=SecretStr("fake-key"), endpoint=f"{loopback.url}/brave"
        ),
        deepseek=dataclasses.replace(search.deepseek, endpoint=f"{loopback.url}/deepseek/search"),
    )
    fetch = dataclasses.replace(
        fetch,
        jina=dataclasses.replace(fetch.jina, api_key=None, reader_base=f"{loopback.url}/jina/"),
        deepseek=dataclasses.replace(fetch.deepseek, endpoint=f"{loopback.url}/deepseek/fetch"),
        fetch_model=dataclasses.replace(fetch.fetch_model, llm_override=OVERRIDE),
    )
    harness = WebHarness(
        loopback=loopback,
        scripted_models=scripted_models,
        catalog=model_catalog,
        search_deps=search,
        fetch_deps=fetch,
    )
    yield harness


__all__ = ["Loopback", "Received", "Reply", "WebHarness", "loopback", "web_harness"]
